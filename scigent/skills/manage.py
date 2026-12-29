"""Skill write path (f2, SOFT-1320) — the single audited runtime writer.

Pure domain logic: create a skill into a config root (atomic, validated,
containment-checked by ``fs_policy``, content-scanned by ``extension_guard``) and
promote a draft to active. The agent-facing TOOL wrappers live in
``scigent/bio_tools/skills_runtime.py``; these functions take all session context as
parameters so they are unit-testable without the tool layer.

Provenance (``created_by``) is recorded in the f4 ``skill_usage`` telemetry table
at create time (best-effort, mapped from the f3 write-origin ContextVar), and
**never** in the SKILL.md frontmatter — a hand-edited frontmatter could otherwise
forge agent ownership and defeat the curator's safety filter.

PARTITION (SOFT-3175). Every writer here takes ``user_id``/``project_id`` and files BOTH the
file (``_skills_root``) and the ``skill_usage`` row into that partition — the two can never
disagree. The ``local``/``default`` defaults survive only as defaults for the local CLI entrypoints
``scigent skills curator archive``/``prune``, both of which accept ``--project-id``; they are NOT a
fallback for a caller that is inside a session. A session-side caller MUST pass its live partition — the tool
wrapper (``bio_tools/skills_runtime.py``) reads it from the ambient profile, the kernel and the
curator pass theirs down — because a hardcoded default is precisely how a skill authored in
project X ended up filed, and counted, in ``default``.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

import yaml

from scigent import resolve_ids
from scigent.config import ScigentConfig
from scigent.kernel import extension_guard
from scigent.kernel.fs_policy import is_within_any
from scigent.skills.index import get_skills_index, reload_skills_index
from scigent.state.db import get_state_db

logger = logging.getLogger(__name__)

MAX_SKILL_CHARS = 100_000
_VALID_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
_VALID_SCOPES = ("project", "user")
_VALID_STATUSES = ("active", "draft")


def _skills_root(config: ScigentConfig, scope: str, user_id: str, project_id: str) -> Path:
    if scope == "user":
        return config.skills_user_dir(user_id)
    return config.skills_project_dir(user_id, project_id)


def _validate(name: str, description: str, slash: str, body: str) -> str | None:
    # ``fullmatch`` (not ``match``) so a trailing newline cannot slip through ``$``.
    if not name or len(name) > 64 or not _VALID_NAME.fullmatch(name):
        return f"invalid skill name {name!r} (must match [a-z0-9][a-z0-9._-]*, <=64 chars)"
    if not description:
        return "a skill requires a non-empty description"
    # Frontmatter string fields MUST be single-line: a newline (esp. a ``---``
    # line) in a dumped scalar desyncs the YAML-aware compose from the naive
    # ``partition("---")`` readers (index + promote), producing an invisible skill.
    if "\n" in description:
        return "skill description must be a single line"
    if slash and any(c in slash for c in " \t\n"):
        return "skill slash must be a single whitespace-free token"
    if not body or not body.strip():
        return "a skill requires a non-empty body"
    if len(body) + len(description) > MAX_SKILL_CHARS:
        return f"skill too large (> {MAX_SKILL_CHARS} chars) — a skill is a recipe, not a transcript"
    return None


def _compose(name: str, description: str, slash: str, status: str, body: str) -> str:
    fm: dict[str, object] = {"name": name, "description": description}
    if slash:
        fm["slash"] = slash
    if status == "draft":
        fm["status"] = "draft"
    fm_text = yaml.safe_dump(fm, sort_keys=False).strip()
    return f"---\n{fm_text}\n---\n{body.rstrip()}\n"


def _atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())  # durable before the rename (no zero-length target on power loss)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _invalidate_index(user_id: str, project_id: str, scope: str) -> None:
    """Invalidate the in-process index for the partition this write landed in.

    SOFT-3175: the index is cached PER partition, so a write into project X refreshes X's index
    — the old form refreshed only ``local``/``default`` and left every other partition serving a
    pre-write scan (a skill authored in X was not merely stale there, it was never indexed at all).
    ``scope`` is passed through because a ``user``-lane write is visible from every project of that
    user; :func:`reload_skills_index` owns that fan-out.
    """
    reload_skills_index(user_id, project_id, scope=scope)


def _record_created(user_id: str, project_id: str, scope: str, name: str, source: str | None) -> None:
    """Best-effort: stamp ``created_by`` in the f4 ``skill_usage`` table — the SOLE
    writer of skill ownership. Maps the provenance origin (explicit ``source`` or the
    active write-origin ContextVar) to the curator filter value. A failure leaves the
    skill un-owned, so it is conservatively NOT auto-curated.
    """
    try:
        from scigent.skills.provenance import AGENT_AUTHORED, current_source

        origin = source or current_source()
        created_by = "agent" if origin == AGENT_AUTHORED else "user"
        user_id_int, project_id_int = resolve_ids(user_id, project_id)
        get_state_db().record_skill_created(
            user_id_int=user_id_int, project_id_int=project_id_int, root=scope, name=name, created_by=created_by
        )
    except Exception:  # best-effort: ownership stamp never breaks a write
        logger.debug("skill_usage created-stamp failed for %s/%s", scope, name, exc_info=True)


def archive_skill(
    name: str,
    *,
    scope: str = "project",
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
) -> dict:
    """Recoverable archive (f5, SOFT-1323): mv ``<root>/<name>/`` →
    ``<root>/.archive/<name>/``, flip the ``skill_usage`` state to ``archived``,
    invalidate the index. **mv-first** — a move failure leaves the DB untouched.
    Never deletes. The single audited path that retires a skill from a root.
    """
    config = config or ScigentConfig.from_env()
    if scope not in _VALID_SCOPES:
        return {"ok": False, "error": f"invalid scope {scope!r} (expected {_VALID_SCOPES})"}
    root = _skills_root(config, scope, user_id, project_id)
    src = root / name
    if not is_within_any(src, [root]):  # WHERE guard — same containment create_skill enforces
        return {"ok": False, "error": f"path escapes the skills root: {src}"}
    if not src.is_dir():
        return {"ok": False, "error": f"no skill {name!r} in {scope} root to archive"}

    archive_root = root / ".archive"
    archive_root.mkdir(parents=True, exist_ok=True)
    dest = archive_root / name
    n = 1
    while dest.exists():  # deterministic collision suffix (donor uses a timestamp)
        dest = archive_root / f"{name}-{n}"
        n += 1

    try:
        shutil.move(str(src), str(dest))  # cross-device safe; moves the whole dir
    except OSError as exc:
        return {"ok": False, "error": f"archive move failed: {exc}"}

    user_id_int, project_id_int = resolve_ids(user_id, project_id)
    get_state_db().set_skill_state(
        user_id_int=user_id_int, project_id_int=project_id_int, root=scope, name=name, state="archived"
    )
    _invalidate_index(user_id, project_id, scope)
    return {"ok": True, "name": name, "root": scope, "archived_to": str(dest)}


def create_skill(
    name: str,
    body: str,
    *,
    description: str,
    slash: str = "",
    scope: str = "project",
    status: str = "active",
    source: str | None = None,
    role: str = "user",
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
) -> dict:
    config = config or ScigentConfig.from_env()
    if scope not in _VALID_SCOPES:
        return {"ok": False, "error": f"invalid scope {scope!r} (expected {_VALID_SCOPES})"}
    if status not in _VALID_STATUSES:
        return {"ok": False, "error": f"invalid status {status!r} (expected {_VALID_STATUSES})"}
    err = _validate(name, description, slash, body)
    if err:
        return {"ok": False, "error": err}

    # Trust boundary: never let an authored skill shadow a shipped bundled skill
    # (authored roots out-rank bundled in SkillsIndex._resolve, so an unguarded
    # write could silently override a vetted recipe with attacker-controlled prose).
    if name in get_skills_index(config, user_id=user_id, project_id=project_id).bundled_names():
        return {"ok": False, "error": f"{name!r} shadows a bundled skill; choose another name"}

    root = _skills_root(config, scope, user_id, project_id)
    target = root / name / "SKILL.md"
    if not is_within_any(target, [root]):  # WHERE guard (realpath; escape -> reject)
        return {"ok": False, "error": f"path escapes the skills root: {target}"}
    # create never silently clobbers/demotes an existing skill (edit lands in f2b).
    if target.exists():
        return {"ok": False, "error": f"skill {name!r} already exists in {scope} root; edit is not supported in f2"}

    content = _compose(name, description, slash, status, body)
    result = extension_guard.scan_extension(content, "skill", source=source, name=name)  # WHAT guard
    if extension_guard.verdict_policy(result.verdict, result.source, role) == "block":
        extension_guard.quarantine(result, config=config)
        return {
            "ok": False,
            "error": "blocked by extension scanner",
            "report": extension_guard.format_scan_report(result),
        }

    _atomic_write(target, content)
    _invalidate_index(user_id, project_id, scope)
    _record_created(user_id, project_id, scope, name, source)
    return {"ok": True, "root": scope, "name": name, "path": str(target), "status": status}


def promote_skill(
    name: str,
    *,
    scope: str = "project",
    source: str | None = None,
    role: str = "user",
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
) -> dict:
    config = config or ScigentConfig.from_env()
    if scope not in _VALID_SCOPES:
        return {"ok": False, "error": f"invalid scope {scope!r} (expected {_VALID_SCOPES})"}
    root = _skills_root(config, scope, user_id, project_id)
    target = root / name / "SKILL.md"
    if not target.exists():
        return {"ok": False, "error": f"no skill {name!r} in {scope} root to promote"}

    text = target.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {"ok": False, "error": f"{name!r} has no frontmatter"}
    _, _, after = text.partition("---")
    fm_raw, _, body = after.partition("---")
    # Defensive parse — a draft can be hand-edited (a supported, tested flow), so
    # malformed/non-dict frontmatter must return an error, never raise into the tool.
    try:
        fm = yaml.safe_load(fm_raw)
    except yaml.YAMLError as exc:
        return {"ok": False, "error": f"{name!r} frontmatter is not valid YAML: {exc}"}
    if not isinstance(fm, dict):
        return {"ok": False, "error": f"{name!r} frontmatter is not a mapping"}
    if fm.get("status") != "draft":
        return {"ok": False, "error": f"{name!r} is not a draft (status={fm.get('status')!r})"}

    result = extension_guard.scan_extension(target, "skill", source=source, name=name)  # re-scan on promote
    if extension_guard.verdict_policy(result.verdict, result.source, role) == "block":
        extension_guard.quarantine(result, config=config)
        return {
            "ok": False,
            "error": "blocked by extension scanner; not promoted",
            "report": extension_guard.format_scan_report(result),
        }

    fm.pop("status", None)
    new_fm = yaml.safe_dump(fm, sort_keys=False).strip()
    _atomic_write(target, f"---\n{new_fm}\n---\n{body.strip()}\n")
    _invalidate_index(user_id, project_id, scope)
    return {"ok": True, "name": name, "root": scope, "status": "active"}


def patch_skill(
    name: str,
    new_body: str,
    *,
    scope: str = "project",
    role: str = "user",
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
) -> dict:
    """In-place audited body edit (f2b, SOFT-1325): replace the BODY of an existing
    skill, preserving its frontmatter VERBATIM (every key — name/description/slash/status
    AND domain/tags/triggers/any other index field, not just a fixed subset). Re-validates,
    re-scans (WHAT guard), atomic-writes, invalidates the index, and bumps
    ``patch_count``. **Never re-stamps ``created_by``** — provenance is recorded at
    create only, so a curator/agent edit of a user-owned umbrella keeps its ownership
    (the curator's safety filter must not be forgeable by an edit). The single audited
    path that mutates a skill body; f7's consolidation merges siblings via this.
    """
    config = config or ScigentConfig.from_env()
    if scope not in _VALID_SCOPES:
        return {"ok": False, "error": f"invalid scope {scope!r} (expected {_VALID_SCOPES})"}
    root = _skills_root(config, scope, user_id, project_id)
    target = root / name / "SKILL.md"
    if not is_within_any(target, [root]):  # WHERE guard (realpath; escape -> reject)
        return {"ok": False, "error": f"path escapes the skills root: {target}"}
    if not target.exists():
        return {"ok": False, "error": f"no skill {name!r} in {scope} root to patch"}
    # Parity with create_skill's trust boundary (I1): never let an edit re-write a config-root
    # file that shadows a vetted bundled skill (authored roots out-rank bundled in _resolve).
    if name in get_skills_index(config, user_id=user_id, project_id=project_id).bundled_names():
        return {"ok": False, "error": f"{name!r} shadows a bundled skill; cannot patch"}

    text = target.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {"ok": False, "error": f"{name!r} has no frontmatter"}
    _, _, after = text.partition("---")
    fm_raw, _, _ = after.partition("---")
    try:
        fm = yaml.safe_load(fm_raw)
    except yaml.YAMLError as exc:
        return {"ok": False, "error": f"{name!r} frontmatter is not valid YAML: {exc}"}
    if not isinstance(fm, dict):
        return {"ok": False, "error": f"{name!r} frontmatter is not a mapping"}

    # Validate with the existing (unchanged) description/slash + the new body.
    description = fm.get("description", "")
    slash = fm.get("slash", "") or ""
    # A hand-edited frontmatter can carry a non-string scalar (e.g. `description: 1`); `_validate` does
    # `"\n" in description`, which raises TypeError on a non-str. Return a clean {ok:false} instead of raising
    # (the malformed-frontmatter no-raise contract; SOFT-2104 / Codex diff F2).
    if not isinstance(description, str) or not isinstance(slash, str):
        return {"ok": False, "error": f"{name!r} frontmatter description/slash must be strings"}
    err = _validate(name, description, slash, new_body)
    if err:
        return {"ok": False, "error": err}

    # C1 fix — preserve the FULL existing frontmatter verbatim (name/description/slash/status
    # AND domain/tags/triggers and any other key index.py parses); replace ONLY the body.
    # Reconstructing from a fixed field list silently drops discovery fields (data loss).
    fm_text = yaml.safe_dump(fm, sort_keys=False).strip()
    content = f"---\n{fm_text}\n---\n{new_body.rstrip()}\n"
    status = "draft" if fm.get("status") == "draft" else "active"
    result = extension_guard.scan_extension(content, "skill", source=None, name=name)  # WHAT guard
    if extension_guard.verdict_policy(result.verdict, result.source, role) == "block":
        extension_guard.quarantine(result, config=config)
        return {
            "ok": False,
            "error": "blocked by extension scanner; not patched",
            "report": extension_guard.format_scan_report(result),
        }

    _atomic_write(target, content)
    _invalidate_index(user_id, project_id, scope)
    try:
        user_id_int, project_id_int = resolve_ids(user_id, project_id)
        get_state_db().bump_skill_patch(user_id_int=user_id_int, project_id_int=project_id_int, root=scope, name=name)
    except Exception:  # best-effort telemetry; never breaks the write
        logger.debug("skill_usage patch-bump failed for %s/%s", scope, name, exc_info=True)
    return {"ok": True, "name": name, "root": scope, "status": status}
