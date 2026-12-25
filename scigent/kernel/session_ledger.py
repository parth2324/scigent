"""The automatic writer of the always-present session ledger (LEDGER_V2_PLAN.md section 4.1).

The session ledger (``scigent/state/session_ledger.py``) exists for every session by construction;
nothing here creates it. Ledger v2 drives the graph from structured reply envelopes
(``scigent.kernel.ledger_units``): ideas, questions and contracts. Tool calls and delegations no
longer become ledger nodes (they live in the Subagents tab), and user asks no longer become
``goal`` nodes. What stays here is the turn-end workspace scan: each newly seen workspace file
becomes one ``artifact`` node (the Artifacts tab derives from them), parented under the open
contract when one exists. After a write the deterministic fold pass runs (``plan_ledger_folds`` via
``StateDB.apply_ledger_folds``).

The collector is downstream of persistence. It never receives model prose or controls turn success:
each boundary logs and counts its own failure, then returns ``None``.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import Counter
from collections.abc import Collection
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
                elif entry.is_file(follow_symlinks=False):
                    if os.path.splitext(name)[1].lower() not in ARTIFACT_FILE_EXTS:
                        continue
                    if len(_FILE_REF_PREFIX) + len(rel) > MAX_LEDGER_SOURCE_REF_CHARS:
                        continue
                    found.append(rel)
            except OSError:
                continue
        # Depth-first in sorted order: push in reverse so the smallest name is walked first.
        stack.extend(reversed(subdirs))
    return sorted(found)


def _workspace_root(session_id: str) -> Path:
    """The session's workspace (artifact dir). A seam so tests never touch the real config."""
    from scigent.state.sessions import ensure_session_artifact_dir

    return ensure_session_artifact_dir(session_id)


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
    """Turn-end scan: write one ``artifact`` node per newly seen workspace file; return the count."""
    try:
        rels = scan_workspace_artifacts(_workspace_root(session_id), skip_top_dirs=_child_session_ids(db, session_id))
        if not rels:
            return 0
        refs = [_FILE_REF_PREFIX + rel for rel in rels]
        existing = set(db.ledger_existing_source_refs(session_id, "file", refs))
    except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
        _record_failure(session_id, stage, "file_scan", exc)
        return 0
    missing = [ref for ref in refs if ref not in existing][:FILE_SCAN_MAX_NEW]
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
