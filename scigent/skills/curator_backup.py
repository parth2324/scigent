"""Per-project curator snapshot + rollback (f7, SOFT-1325).

A pre-run tar.gz snapshot of ``project_dir(pid)/skills/`` is taken before any
mutating curator pass. Snapshots live under ``project_dir(pid)/.curator_backups/
<utc-id>/`` (a SIBLING of skills/, so the skill-tree snapshot needs no
self-exclusion) with a companion ``manifest.json``. ``rollback`` moves the
current skills tree aside (into a staging dir) and extracts a chosen snapshot,
taking a safety snapshot first so the rollback itself is undoable.

Ported from Hermes ``agent/curator_backup.py``, cron-stripped (SCIGENT has no cron
daemon: the ``cron-jobs.json`` capture + ``_restore_cron_skill_links`` are
dropped) and re-homed from ``~/.hermes`` to per-project SCIGENT roots.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scigent.config import ScigentConfig

logger = logging.getLogger(__name__)

# Snapshot id: UTC ISO with colons -> dashes (filesystem-safe), optional ``-NN``
# suffix for two snapshots in the same wallclock second.
_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z(-\d{2})?$")


def _backups_dir(config: ScigentConfig, project_id: str) -> Path:
    return config.project_dir(project_id) / ".curator_backups"


def _skills_dir(config: ScigentConfig, project_id: str) -> Path:
    return config.skills_project_dir(project_id)


def is_enabled(config: ScigentConfig) -> bool:
    return bool(config.curator_backup_enabled)


def get_keep(config: ScigentConfig) -> int:
    return max(1, int(config.curator_backup_keep))


def _utc_id(now: datetime | None = None) -> str:
    """UTC ISO-ish filesystem-safe timestamp: ``2026-05-01T13-05-42Z``."""
    if now is None:
        now = datetime.now(timezone.utc)
    s = now.replace(microsecond=0).isoformat()
    if s.endswith("+00:00"):
        s = s[:-6]
    return s.replace(":", "-") + "Z"


def _count_skill_files(base: Path) -> int:
    try:
        return sum(1 for _ in base.glob("*/SKILL.md"))  # depth-1 live skills; excludes .archive/
    except OSError:
        return 0


def _write_manifest(dest: Path, reason: str, archive_path: Path, skills_counted: int) -> None:
    manifest = {
        "id": dest.name,
        "reason": reason,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "archive": archive_path.name,
        "archive_bytes": archive_path.stat().st_size,
        "skill_files": skills_counted,
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


def snapshot_skills(
    *, config: ScigentConfig, project_id: str, reason: str = "manual", protect: frozenset[str] = frozenset()
) -> Path | None:
    """Create a tar.gz snapshot of the project skill tree and prune old ones.

    Returns the snapshot dir, or ``None`` if skipped (disabled, no skills dir,
    or an IO error) — never raises, so a backup failure never aborts a curator
    pass.
    """
    if not is_enabled(config):
        logger.debug("Curator backup disabled by config; skipping snapshot")
        return None

    skills = _skills_dir(config, project_id)
    if not skills.exists():
        logger.debug("No skills dir for project %s — nothing to back up", project_id)
        return None

    backups = _backups_dir(config, project_id)
    try:
        backups.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.debug("Failed to create backups dir %s: %s", backups, e)
        return None

    base_id = _utc_id()
    snap_id = base_id
    counter = 1
    while (backups / snap_id).exists():
        snap_id = f"{base_id}-{counter:02d}"
        counter += 1

    dest = backups / snap_id
    try:
        dest.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        logger.debug("Failed to create snapshot dir %s: %s", dest, e)
        return None

    archive = dest / "skills.tar.gz"
    try:
        with tarfile.open(archive, "w:gz", compresslevel=6) as tf:
            for entry in sorted(skills.iterdir()):
                # arcname relative to skills/ so extraction drops cleanly back in.
                tf.add(str(entry), arcname=entry.name, recursive=True)
        _write_manifest(dest, reason, archive, _count_skill_files(skills))
    except (OSError, tarfile.TarError) as e:
        logger.debug("Curator snapshot failed: %s", e, exc_info=True)
        shutil.rmtree(dest, ignore_errors=True)
        return None

    _prune_old(config=config, project_id=project_id, keep=get_keep(config), protect=protect)
    logger.info("Curator snapshot created: %s (%s)", snap_id, reason)
    return dest


def _prune_old(*, config: ScigentConfig, project_id: str, keep: int, protect: frozenset[str] = frozenset()) -> list[str]:
    """Delete snapshots beyond the newest *keep*; clean stale staging dirs. Ids in *protect*
    are NEVER deleted (rollback shields its target from the pre-rollback safety snapshot pushing
    it past *keep*). Returns deleted ids."""
    backups = _backups_dir(config, project_id)
    if not backups.exists():
        return []
    entries: list[tuple[str, Path]] = []
    stale_staging: list[Path] = []
    for child in backups.iterdir():
        if not child.is_dir():
            continue
        if child.name.startswith(".rollback-staging-"):
            stale_staging.append(child)
            continue
        if _ID_RE.match(child.name):
            entries.append((child.name, child))
    entries.sort(key=lambda t: t[0], reverse=True)  # newest first (UTC ISO sorts lexicographically)
    deleted: list[str] = []
    for _, path in entries[keep:]:
        if path.name in protect:
            continue
        try:
            shutil.rmtree(path)
            deleted.append(path.name)
        except OSError as e:
            logger.debug("Failed to prune %s: %s", path, e)
    for path in stale_staging:
        shutil.rmtree(path, ignore_errors=True)
    return deleted


def _read_manifest(snap_dir: Path) -> dict[str, Any]:
    mf = snap_dir / "manifest.json"
    if not mf.exists():
        return {}
    try:
        return json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def list_backups(*, config: ScigentConfig, project_id: str) -> list[dict[str, Any]]:
    """Restorable snapshots, newest first. Only dirs with a real ``skills.tar.gz``
    are listed (transient ``.rollback-staging-*`` dirs are implementation detail)."""
    backups = _backups_dir(config, project_id)
    if not backups.exists():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(backups.iterdir(), reverse=True):
        if not child.is_dir() or not _ID_RE.match(child.name):
            continue
        if not (child / "skills.tar.gz").exists():
            continue
        mf = _read_manifest(child)
        mf.setdefault("id", child.name)
        mf.setdefault("path", str(child))
        if "archive_bytes" not in mf:
            try:
                mf["archive_bytes"] = (child / "skills.tar.gz").stat().st_size
            except OSError:
                mf["archive_bytes"] = 0
        out.append(mf)
    return out


def _resolve_backup(*, config: ScigentConfig, project_id: str, backup_id: str | None) -> Path | None:
    backups = _backups_dir(config, project_id)
    if not backups.exists():
        return None
    if backup_id:
        target = backups / backup_id
        if target.is_dir() and _ID_RE.match(backup_id) and (target / "skills.tar.gz").exists():
            return target
        return None
    candidates = [
        c
        for c in sorted(backups.iterdir(), reverse=True)
        if c.is_dir() and _ID_RE.match(c.name) and (c / "skills.tar.gz").exists()
    ]
    return candidates[0] if candidates else None


def rollback(*, config: ScigentConfig, project_id: str, backup_id: str | None = None) -> tuple[bool, str, Path | None]:
    """Restore the project skill tree from a snapshot. Takes a safety snapshot of the CURRENT
    tree first (shielding the target from its own prune), stages current entries aside, then
    extracts the chosen snapshot. On extract failure it clears any partial output and restores
    the staged tree. Returns ``(ok, message, path)``."""
    target = _resolve_backup(config=config, project_id=project_id, backup_id=backup_id)
    if target is None:
        suffix = f" for id {backup_id!r}" if backup_id else ""
        return (False, f"no matching backup found{suffix}", None)
    archive = target / "skills.tar.gz"
    if not archive.exists():
        return (False, f"snapshot {target.name} has no skills.tar.gz — corrupted?", None)

    skills = _skills_dir(config, project_id)
    skills.mkdir(parents=True, exist_ok=True)
    backups = _backups_dir(config, project_id)
    backups.mkdir(parents=True, exist_ok=True)

    # Safety snapshot FIRST, SHIELDING the target so this snapshot's prune cannot delete it (C1).
    safety = snapshot_skills(
        config=config,
        project_id=project_id,
        reason=f"pre-rollback to {target.name}",
        protect=frozenset({target.name}),
    )
    if safety is None and is_enabled(config):
        # snapshot_skills returns None (never raises) on genuine failure; with backups enabled
        # that means no undo net was created — abort rather than risk an irreversible restore (I1).
        return (False, "pre-rollback safety snapshot failed; aborting (no undo available)", None)

    staged = backups / f".rollback-staging-{_utc_id()}"
    try:
        staged.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        return (False, f"failed to create staging dir: {e}", None)

    moved: list[tuple[Path, Path]] = []
    try:
        for entry in list(skills.iterdir()):
            dest = staged / entry.name
            shutil.move(str(entry), str(dest))
            moved.append((entry, dest))
    except OSError as e:
        for orig, dest in moved:
            try:
                shutil.move(str(dest), str(orig))
            except OSError:
                pass
        shutil.rmtree(staged, ignore_errors=True)
        return (False, f"failed to stage current skills: {e}", None)

    try:
        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                if member.name.startswith("/") or ".." in Path(member.name).parts:
                    raise tarfile.TarError(f"refusing to extract unsafe path: {member.name!r}")
            tf.extractall(str(skills), filter="data")
    except (OSError, tarfile.TarError) as e:
        # extractall may have PARTIALLY populated skills/ before failing; clear it so the staged
        # move-back doesn't nest a dir inside a same-named partial dir (C2: skills/x/x/SKILL.md).
        for entry in list(skills.iterdir()):
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                try:
                    entry.unlink()
                except OSError:
                    pass
        recovered = True
        for orig, dest in moved:
            try:
                shutil.move(str(dest), str(orig))
            except OSError:
                recovered = False
        shutil.rmtree(staged, ignore_errors=True)
        note = "state restored" if recovered else "PARTIAL recovery — restore from the pre-rollback safety snapshot"
        return (False, f"snapshot extract failed ({note}): {e}", None)

    shutil.rmtree(staged, ignore_errors=True)
    logger.info("Curator rollback: restored project %s from %s", project_id, target.name)
    return (True, f"restored from snapshot {target.name}", target)


def format_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def summarize_backups(*, config: ScigentConfig, project_id: str) -> str:
    rows = list_backups(config=config, project_id=project_id)
    if not rows:
        return "No curator snapshots yet."
    header = f"{'id':<24}  {'reason':<40}  {'skills':>6}  {'size':>8}"
    lines = [header, "-" * len(header)]
    for r in rows:
        lines.append(
            f"{r.get('id', '?'):<24}  "
            f"{(r.get('reason', '?') or '?')[:40]:<40}  "
            f"{r.get('skill_files', 0):>6}  "
            f"{format_size(int(r.get('archive_bytes', 0))):>8}"
        )
    return "\n".join(lines)
