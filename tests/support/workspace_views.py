"""Workspace test seams: a fixed view of one session whose active directory is ``root``, and a stubbed broker and mode."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from scigent.permissions.state import PermissionState
from scigent.workspace import authority, step_mode
from scigent.workspace.access import AccessResolver
from scigent.workspace.authority import AccessView

PARENT = "parent-session"


def fixed_view(
    session_id: str,
    root: str | Path,
    *,
    cur: str | Path | None = None,
    child: bool = False,
    grants: Iterable[tuple[str | Path, bool]] = (),
) -> AccessView:
    """``session_id`` with ``root`` as its active directory (read-write) and ``grants`` as user contracts; a
    ``child`` is delegated by a parent working in the same ``root``; ``cur`` is the view's base directory."""
    root = os.path.normpath(str(root))
    active = {session_id: root, PARENT: root}
    res = AccessResolver(
        PermissionState(None),
        ancestors=lambda sid: [PARENT] if child and sid == session_id else [],
        active_dir_of=active.get,
    )
    owner = PARENT if child else session_id
    for path, write in grants:
        res.grant("session", owner, os.path.normpath(str(path)), write=write, granted_by="user")
    return AccessView(session_id, os.path.normpath(str(cur or root)), res)


def stub_authority(monkeypatch: pytest.MonkeyPatch, *, mode: int | None = None, allow: bool = False) -> list[dict[str, Any]]:
    """Fix the autonomy mode and answer every broker ask with ``allow``; returns the asks seen."""
    asks: list[dict[str, Any]] = []

    async def ask(session_id: str, category: str, **kw: Any) -> tuple[bool, str]:
        asks.append({"session_id": session_id, "category": category, **kw})
        return allow, "" if allow else "permission broker not available"

    monkeypatch.setattr(step_mode, "mode_of", lambda _sid: mode)
    monkeypatch.setattr(authority, "ask_broker", ask)
    return asks
