"""A session's home folder and its three folders: scratchpad, artifacts and child_sessions."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from scigent.config import ScigentConfig

SCRATCHPAD_DIR = "scratchpad"
ARTIFACTS_DIR = "artifacts"
CHILD_SESSIONS_DIR = "child_sessions"


def session_home_rel(*, user: str = "", session_id: str = "", config: ScigentConfig | None = None) -> str:
    """The home of ``session_id`` under ``sessions_root``: ``<user or 'local'>/<root>/child_sessions/<child>/…``."""
    cfg = config or ScigentConfig.from_env()
    if session_id:
        from scigent.state.db import get_state_db

        db = get_state_db(cfg)
        if not user:
            user = db.get_session_owner(session_id, default="") or ""
        chain = list(reversed(list(db.session_ancestors(session_id)))) or [session_id]
    else:
        chain = ["unscoped"]
    rel = PurePosixPath(user or "local", chain[0])
    for segment in chain[1:]:
        rel = rel / CHILD_SESSIONS_DIR / segment
    return rel.as_posix()


def resolve_session_home(*, user: str = "", session_id: str = "", config: ScigentConfig | None = None) -> Path:
    """The absolute home folder of ``session_id``: ``sessions_root`` joined to :func:`session_home_rel`."""
    cfg = config or ScigentConfig.from_env()
    return cfg.sessions_root / session_home_rel(user=user, session_id=session_id, config=cfg)


def home_of_row(row: Mapping[str, Any] | None, config: ScigentConfig | None = None) -> Path | None:
    """The absolute home folder a session row records, or ``None`` when it records none."""
    rel = row.get("home_dir") if row else None
    if not rel:
        return None
    return (config or ScigentConfig.from_env()).sessions_root / str(rel)


def scratchpad_dir(home: str | Path) -> Path:
    """The session's work area inside ``home``."""
    return Path(home) / SCRATCHPAD_DIR


def artifacts_dir(home: str | Path) -> Path:
    """The session's polished outputs inside ``home`` (``$ARTIFACT_DIR`` in its shell)."""
    return Path(home) / ARTIFACTS_DIR


def child_sessions_dir(home: str | Path) -> Path:
    """The folder inside ``home`` that holds each delegated child's home, named by child session id."""
    return Path(home) / CHILD_SESSIONS_DIR
