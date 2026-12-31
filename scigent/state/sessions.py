"""Each session's home folder on disk, created with its three folders (layout: :mod:`scigent.artifacts`)."""

from __future__ import annotations

from pathlib import Path

from scigent.config import ScigentConfig


def ensure_session_home(session_id: str, *, config: ScigentConfig | None = None) -> Path:
    """Return the session's home folder, creating it and its scratchpad, artifacts and child_sessions folders."""
    from scigent.artifacts import artifacts_dir, child_sessions_dir, resolve_session_home, scratchpad_dir

    home = resolve_session_home(session_id=session_id, config=config)
    for folder in (scratchpad_dir(home), artifacts_dir(home), child_sessions_dir(home)):
        folder.mkdir(parents=True, exist_ok=True)
    return home
