"""The automatic writer of the always-present session ledger (LEDGER_V2_PLAN.md section 4.1).

The session ledger (``scigent/state/session_ledger.py``) exists for every session by construction;
nothing here creates it. Ledger v2 drives the graph from structured reply envelopes
(``scigent.kernel.ledger_units``): ideas, questions and contracts. Tool calls and delegations no
longer become ledger nodes (they live in the Subagents tab), and user asks no longer become
``goal`` nodes. What stays here is the turn-end workspace record: each newly seen workspace file
becomes one ``artifact`` node (the Artifacts tab derives from them), parented under the open
contract when one exists. Files written through the workspace are learned from its change feed
(:mod:`scigent.workspace.changes`); the directory walk is the fallback for a session's first record in
this process, after an external op (a shell or ``fs_effect: external`` tool) whose scope may touch
the workspace, and when the feed's bounded log overflowed. After a write the deterministic fold pass runs (``plan_ledger_folds`` via
``StateDB.apply_ledger_folds``).

The collector is downstream of persistence. It never receives model prose or controls turn success:
each boundary logs and counts its own failure, then returns ``None``.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import Counter, deque
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from scigent.state.session_ledger import (
    ARTIFACT_FILE_EXTS,
    MAX_LEDGER_DETAIL_CHARS,
    MAX_LEDGER_SOURCE_REF_CHARS,
    LedgerNodeCreate,
    ledger_title,
    plan_ledger_folds,
)
from scigent.workspace import changes
from scigent.workspace.active_dir import is_within, realpath

logger = logging.getLogger(__name__)

_failure_counts: Counter[str] = Counter()
_failure_counts_lock = threading.Lock()


def _record_failure(
    session_id: str,
    stage: str,
    failure: str,
    exc: Exception,
    *,
    source_range: str = "unavailable",
) -> None:
    with _failure_counts_lock:
        _failure_counts[failure] += 1
    logger.warning(
        "session_ledger_recorder_failure session_id=%s stage=%s failure=%s source_range=%s error_type=%s",
        session_id,
        stage,
        failure,
        source_range,
        type(exc).__name__,
    )


def _existing_goals(db: Any, session_id: str) -> tuple[dict[int, Any], Any]:
    """Map turn_id -> newest goal node of that turn, plus the latest goal overall.

    Read directly (``StateDB.get_ledger_goal_index``), never through the size-truncated view, so the
    current turn's goal is found at any ledger size. The recorder no longer writes goals (ledger v2);
    this read stays for legacy ledgers and their tests.
    """
    by_turn, latest = db.get_ledger_goal_index(session_id)
    return dict(by_turn), latest


#: Workspace scan bounds (LEDGER_ONLY.md 4.2).
FILE_SCAN_MAX_ENTRIES = 5000
FILE_SCAN_MAX_NEW = 32
_FILE_REF_PREFIX = "file:"


def scan_workspace_artifacts(root: Path, *, skip_top_dirs: Collection[str] = ()) -> list[str]:
    """Sorted POSIX relpaths of the artifact-like regular files under ``root``.

    Deterministic: directories are walked in sorted name order and the walk stops after
    ``FILE_SCAN_MAX_ENTRIES`` directory entries. Skips any path component starting with ``.`` and
    ``__pycache__``, never follows symlinks (a symlinked file or directory is skipped), keeps only
    suffixes in ``ARTIFACT_FILE_EXTS`` (case-insensitive) and drops paths whose ``file:<rel>`` ref
    would exceed the source-ref limit. A missing root yields ``[]``.

    ``skip_top_dirs``: directory names directly under ``root`` that are not walked at all (and do
    not count toward the entry budget beyond their own entry). The recorder passes the session's
    child session ids: a delegate's or fork's artifact dir nests under its parent's (SOFT-2918), and
    those files belong to the child's own ledger, not the parent's.
    """
    skip = frozenset(skip_top_dirs)
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        return []
    found: list[str] = []
    seen = 0
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subdirs: list[tuple[Path, str]] = []
        for entry in entries:
            seen += 1
            if seen > FILE_SCAN_MAX_ENTRIES:
                return sorted(found)
            name = entry.name
            if name.startswith(".") or name == "__pycache__":
                continue
            try:
                if entry.is_symlink():
                    continue
                rel = f"{prefix}{name}"
                if entry.is_dir(follow_symlinks=False):
                    if not prefix and name in skip:
                        continue
                    subdirs.append((Path(entry.path), rel + "/"))
                elif entry.is_file(follow_symlinks=False) and _is_artifact_rel(rel, skip_top_dirs=()):
                    found.append(rel)
            except OSError:
                continue
        # Depth-first in sorted order: push in reverse so the smallest name is walked first.
        stack.extend(reversed(subdirs))
    return sorted(found)


def _is_artifact_rel(rel: str, *, skip_top_dirs: Collection[str]) -> bool:
    """The scan's filters for one POSIX relpath: no hidden or ``__pycache__`` component, not under a
    skipped top-level directory, an artifact suffix, and a ``file:<rel>`` ref within the limit."""
    parts = rel.split("/")
    if any(not part or part.startswith(".") or part == "__pycache__" for part in parts):
        return False
    if len(parts) > 1 and parts[0] in skip_top_dirs:
        return False
    if os.path.splitext(parts[-1])[1].lower() not in ARTIFACT_FILE_EXTS:
        return False
    return len(_FILE_REF_PREFIX) + len(rel) <= MAX_LEDGER_SOURCE_REF_CHARS


def written_workspace_artifacts(root: Path, paths: Iterable[str], *, skip_top_dirs: Collection[str] = ()) -> list[str]:
    """Sorted POSIX relpaths of the artifact-like regular files among ``paths`` under ``root``, with the
    same filters as :func:`scan_workspace_artifacts` (no symlinked file or directory on the way)."""
    real_root = realpath(os.path.abspath(os.fspath(root)))
    root_key = os.path.normcase(real_root)
    found: set[str] = set()
    for path in paths:
        try:
            real = realpath(os.path.abspath(path))
        except OSError:
            continue
        if not is_within(os.path.normcase(real), root_key) or os.path.normcase(real) == root_key:
            continue
        rel = real[len(real_root) :].lstrip("\\/").replace(os.sep, "/")
        if not _is_artifact_rel(rel, skip_top_dirs=skip_top_dirs):
            continue
        parts = rel.split("/")
        hops = [os.path.join(real_root, *parts[: i + 1]) for i in range(len(parts))]
        try:
            if any(os.path.islink(h) for h in hops) or not os.path.isfile(hops[-1]):
                continue
        except OSError:
            continue
        found.add(rel)
    return sorted(found)


class _ChangeLog:
    """The workspace change feed since each session's last record (bounded, thread-safe)."""

    MAX_CHANGES = 4096
    MAX_SESSIONS = 4096

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._log: deque[tuple[int, changes.FileChange]] = deque(maxlen=self.MAX_CHANGES)
        self._seq = 0
        self._cursors: dict[str, int] = {}
        self._unsubscribe: Any = None

    def start(self) -> None:
        """Subscribe to the feed once; idempotent."""
        with self._lock:
            if self._unsubscribe is None:
                self._unsubscribe = changes.subscribe(self._on_change)

    def stop(self) -> None:
        """Unsubscribe and forget everything (tests)."""
        with self._lock:
            unsubscribe, self._unsubscribe = self._unsubscribe, None
            self._log.clear()
            self._cursors.clear()
        if unsubscribe is not None:
            unsubscribe()

    def _on_change(self, change: changes.FileChange) -> None:
        with self._lock:
            self._seq += 1
            self._log.append((self._seq, change))

    def take(self, session_id: str) -> list[changes.FileChange] | None:
        """The changes since the session's last call, advancing its cursor; ``None`` when they are not
        all known (its first call, or the bounded log dropped some), so the caller must walk."""
        with self._lock:
            cursor = self._cursors.pop(session_id, None)
            self._cursors[session_id] = self._seq
            if len(self._cursors) > self.MAX_SESSIONS:
                del self._cursors[next(iter(self._cursors))]
            if cursor is None or (self._log and self._log[0][0] > cursor + 1):
                return None
            return [change for seq, change in self._log if seq > cursor]

    def forget(self, session_id: str) -> None:
        """Make the session's next :meth:`take` return ``None`` (some changes were not recorded)."""
        with self._lock:
            self._cursors.pop(session_id, None)


_change_log = _ChangeLog()


def _needs_walk(seen: list[changes.FileChange] | None, root: Path) -> bool:
    """Whether the workspace must be walked: unknown changes, or an external op that may touch ``root``."""
    if seen is None:
        return True
    root_key = os.path.normcase(realpath(os.path.abspath(os.fspath(root))))
    for change in seen:
        if change.stage != "external":
            continue
        if change.path is None:
            return True
        scope = os.path.normcase(realpath(os.path.abspath(change.path)))
        if is_within(scope, root_key) or is_within(root_key, scope):
            return True
    return False


def _workspace_root(session_id: str) -> Path:
    """The session's artifacts folder, a seam so tests never touch the real config."""
    from scigent.artifacts import artifacts_dir
    from scigent.state.sessions import ensure_session_home

    return artifacts_dir(ensure_session_home(session_id))


def _child_session_ids(db: Any, session_id: str) -> frozenset[str]:
    """Ids of the session's lineage children (their artifact dirs nest under this workspace)."""
    lister = getattr(db, "list_child_sessions", None)
    if lister is None:
        return frozenset()
    return frozenset(str(row["id"]) for row in lister(session_id) if row.get("id"))


def _detail(text: str) -> str:
    return text if len(text) <= MAX_LEDGER_DETAIL_CHARS else text[: MAX_LEDGER_DETAIL_CHARS - 1] + "\u2026"


def _open_contract(db: Any, session_id: str, stage: str) -> Any:
    """The open contract (``db.get_ledger_unit_state(...).open_contract``), else ``None``."""
    try:
        return db.get_ledger_unit_state(session_id).open_contract
    except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
        _record_failure(session_id, stage, "unit_state_read", exc)
        return None


def _turn_anchor(db: Any, session_id: str, stage: str) -> tuple[int | None, int | None]:
    """``(turn_id, message_id)`` of the CURRENT turn (``db.latest_ledger_anchor``): the turn the
    scan found the files in. Never the open contract's anchor, which can be many turns old -- the
    fork copy decides by anchor, so an artifact must anchor to the turn that produced it. A read
    failure is counted and yields ``(None, None)``."""
    try:
        anchor = db.latest_ledger_anchor(session_id)
    except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
        _record_failure(session_id, stage, "anchor_read", exc)
        return None, None
    return anchor.turn_id, anchor.message_id


def _record_new_files(db: Any, session_id: str, stage: str) -> int:
    """Turn-end record: write one ``artifact`` node per newly seen workspace file; return the count."""
    try:
        _change_log.start()
        seen = _change_log.take(session_id)
        root = _workspace_root(session_id)
        skip = _child_session_ids(db, session_id)
        if _needs_walk(seen, root):
            rels = scan_workspace_artifacts(root, skip_top_dirs=skip)
        else:
            written = [c.path for c in seen or () if c.stage == "written" and c.path]
            rels = written_workspace_artifacts(root, written, skip_top_dirs=skip) if written else []
        if not rels:
            return 0
        refs = [_FILE_REF_PREFIX + rel for rel in rels]
        existing = set(db.ledger_existing_source_refs(session_id, "file", refs))
    except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
        _change_log.forget(session_id)
        _record_failure(session_id, stage, "file_scan", exc)
        return 0
    missing = [ref for ref in refs if ref not in existing]
    if len(missing) > FILE_SCAN_MAX_NEW:
        _change_log.forget(session_id)  # the rest are recorded by the next turn's walk
        missing = missing[:FILE_SCAN_MAX_NEW]
    if not missing:
        return 0
    parent = _open_contract(db, session_id, stage)
    anchor_turn, anchor_message = _turn_anchor(db, session_id, stage)
    written = 0
    for ref in missing:
        rel = ref[len(_FILE_REF_PREFIX) :]
        request = LedgerNodeCreate(
            kind="artifact",
            title=ledger_title(rel) or "file",
            detail=_detail(rel),  # line 1 is the workspace relpath (Qt/web rely on it)
            parent_id=parent.node_id if parent is not None else None,
            source_kind="file",
            source_ref=ref,
            anchor_turn_id=anchor_turn,
            anchor_message_id=anchor_message,
        )
        try:
            db.add_ledger_node(session_id, request)
        except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
            _record_failure(session_id, stage, "node_insert", exc, source_range=ref)
            continue
        written += 1
    return written


def record_session_ledger(db: Any, session_id: str, *, stage: str) -> None:
    """Record the turn-end workspace artifacts, then fold; never raises.

    Only ``stage == "turn_end"`` writes: new workspace files become ``artifact`` nodes under the
    open contract (else roots, which the graph hides; the Artifacts tab still lists them), anchored
    to the current turn (so a fork cut before the turn never lists them). The ``ingress`` and ``tool_batch`` stages are no-ops: the reply envelope
    (``scigent.kernel.ledger_units``) drives the graph. After any write the fold pass runs
    (``db.apply_ledger_folds(session_id, plan_ledger_folds)``); its failure is counted as ``fold``.
    """
    if stage != "turn_end":
        return
    if not _record_new_files(db, session_id, stage):
        return
    try:
        db.apply_ledger_folds(session_id, plan_ledger_folds)
    except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
        _record_failure(session_id, stage, "fold", exc)


def session_ledger_recorder_failure_counts() -> dict[str, int]:
    with _failure_counts_lock:
        return dict(_failure_counts)


def _reset_session_ledger_recorder_failure_counts_for_tests() -> None:
    with _failure_counts_lock:
        _failure_counts.clear()
