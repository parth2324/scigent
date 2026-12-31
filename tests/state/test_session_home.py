"""A session's home folder: its three folders, child nesting, and the relative path its row stores."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from scigent import artifacts as A
from scigent.config import ScigentConfig
from scigent.state import db as state_db
from scigent.state.db import StateDB
from scigent.state.sessions import ensure_session_home

PARENTS = {"child": "root", "grand": "child"}


class _LineageDB:
    def get_session_owner(self, session_id: str, default: Any = None) -> Any:
        return "ada" if session_id in ("root", "child", "grand") else default

    def session_ancestors(self, session_id: str) -> list[str]:
        chain = [session_id]
        while chain[-1] in PARENTS:
            chain.append(PARENTS[chain[-1]])
        return chain


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScigentConfig:
    monkeypatch.setattr(state_db, "get_state_db", lambda _cfg=None: _LineageDB())
    return ScigentConfig(scigent_home=tmp_path)


def test_the_three_folders_sit_directly_in_the_home(tmp_path: Path) -> None:
    assert A.scratchpad_dir(tmp_path) == tmp_path / "scratchpad"
    assert A.artifacts_dir(tmp_path) == tmp_path / "artifacts"
    assert A.child_sessions_dir(tmp_path) == tmp_path / "child_sessions"


def test_children_nest_in_their_parent_s_child_sessions_folder(cfg: ScigentConfig) -> None:
    assert A.session_home_rel(session_id="root", config=cfg) == "ada/root"
    assert A.session_home_rel(session_id="grand", config=cfg) == "ada/root/child_sessions/child/child_sessions/grand"
    child = A.resolve_session_home(session_id="child", config=cfg)
    assert child == A.child_sessions_dir(cfg.sessions_root / "ada" / "root") / "child"
    assert A.resolve_session_home(session_id="grand", config=cfg) == A.child_sessions_dir(child) / "grand"


def test_ensure_session_home_creates_exactly_the_three_folders(cfg: ScigentConfig) -> None:
    home = ensure_session_home("child", config=cfg)
    assert sorted(p.name for p in home.iterdir()) == ["artifacts", "child_sessions", "scratchpad"]


def test_a_row_s_relative_home_joins_sessions_root(cfg: ScigentConfig) -> None:
    rel = "ada/root/child_sessions/child"
    assert A.home_of_row({"home_dir": rel}, cfg) == cfg.sessions_root / rel
    assert A.home_of_row({"home_dir": None}, cfg) is None
    assert A.home_of_row(None, cfg) is None


def test_set_session_home_stores_the_relative_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Session:
        def execute(self, stmt: Any, params: dict[str, Any]) -> None:
            calls.append((str(stmt), params))

    @contextmanager
    def session() -> Iterator[_Session]:
        yield _Session()

    db = StateDB.__new__(StateDB)
    monkeypatch.setattr(db, "_session", session)
    monkeypatch.setattr(state_db, "_reach_changed", lambda _sid: None)
    db.set_session_home("child", "ada/root/child_sessions/child")
    [(sql, params)] = calls
    assert "SET home_dir = :home_dir" in sql
    assert params == {"home_dir": "ada/root/child_sessions/child", "id": "child"}
