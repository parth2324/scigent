"""Per-session artifact directories (Plan 02 + SOFT-2643 + SOFT-2918).

Each SCIGENT session gets a durable working dir at
``<SCIGENT_ARTIFACTS_ROOT>/<user>/<ancestor>/…/<session>/`` — ``plan.md``, ``figures/``, ``data/``,
``code/``, and downloaded artifacts land here. A top-level session collapses to the familiar
``<user>/<session>/``; a delegate carries its parent-chain between ``<user>`` and ``<session>``
so its outputs nest under the parent's tree (SOFT-2918). The state DB holds structured
metadata; the filesystem holds unstructured artifacts. Layout + root selection live in
:mod:`scigent.artifacts`.
"""

from __future__ import annotations

from pathlib import Path

from scigent.config import ScigentConfig


def ensure_session_artifact_dir(session_id: str, *, config: ScigentConfig | None = None) -> Path:
    """Return the per-session artifact dir under ``SCIGENT_ARTIFACTS_ROOT``, creating it if absent.

    SOFT-2643: delegates to :func:`scigent.artifacts.resolve_artifact_dir` (single source of truth
    for the shared layout). Only the session root is created; subdirs (``figures/``, ``data/``,
    ``code/``, ``experiments/``) are made lazily on first write.
    """
    from scigent.artifacts import resolve_artifact_dir

    path = resolve_artifact_dir(session_id=session_id, config=config)
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_scratchpad(artifact_dir: str | Path) -> Path:
    """Return ``<artifact_dir>/scratchpad``, a session's always-writable work area, creating it if absent."""
    path = Path(artifact_dir) / "scratchpad"
    path.mkdir(parents=True, exist_ok=True)
    return path
