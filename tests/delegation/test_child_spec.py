"""``ChildSpec``: a delegated child's session row, home and gated on-behalf runner, with no kernel agent."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.delegation.child_spec import ChildSpec


class _DB:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.homes: dict[str, str] = {}

    def get_session_identity(self, sid: str) -> dict[str, str] | None:
        return {"user_id": "ana", "project_id": "p1"} if sid == "host" else None

    def create_session(self, **kw: Any) -> str:
        self.created.append(kw)
        return "child-1"

    def set_session_home(self, sid: str, rel: str) -> None:
        self.homes[sid] = rel

    def get_session(self, sid: str) -> dict[str, Any]:
        return {"id": sid, "user_id": 4}


def _mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: _DB, manifest: Any = None) -> ChildSpec:
    monkeypatch.setattr("scigent.state.sessions.ensure_session_home", lambda sid, config: tmp_path / "sessions" / sid)
    return ChildSpec.mint(
        config=SimpleNamespace(sessions_root=tmp_path / "sessions"),
        state_db=db,
        parent_session_id="host",
        agent_id="delegated_worker",
        manifest=manifest,
        tools=[SimpleNamespace(name="probe")],
        brief_prefix="PREFIX",
        worker_runtime=SimpleNamespace(model="m", effort="low"),
    )


def test_mint_inserts_a_delegate_row_under_the_parent_with_its_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _DB()
    child = _mint(tmp_path, monkeypatch, db, manifest=SimpleNamespace(model="sonnet", tool_scope=["probe"]))
    (row,) = db.created
    assert row["parent_session_id"] == "host" and row["spawn_kind"] == "delegate" and row["inherit_context"] is False
    assert (row["active_agent_id"], row["worker_model_pin"], row["worker_effort_pin"]) == ("delegated_worker", "m", "low")
    assert db.homes == {"child-1": "child-1"}
    assert (child.session_id, child.user_id, child.project_id, child.user_id_int) == ("child-1", "ana", "p1", 4)
    assert child.worker_model_override == "sonnet" and [t.name for t in child.tools] == ["probe"]


def test_mint_refuses_an_unknown_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _DB()
    with pytest.raises(RuntimeError):
        ChildSpec.mint(
            config=SimpleNamespace(sessions_root=tmp_path),
            state_db=db,
            parent_session_id="nobody",
            agent_id="w",
            manifest=None,
            tools=[],
            brief_prefix="",
            worker_runtime=None,
        )
    assert db.created == []


def test_request_tool_runs_only_through_the_childs_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    child = _mint(tmp_path, monkeypatch, _DB())
    ran: list[dict[str, Any]] = []
    spec = SimpleNamespace(name="probe", func=lambda **kw: ran.append(kw) or "RESULT", volatile=True)
    monkeypatch.setattr(child, "reachable_specs", lambda name: [spec] if name == "probe" else [])
    deny = SimpleNamespace(decide=lambda name, args, on_behalf: SimpleNamespace(allow=False, ask=False, message="no"))
    allow = SimpleNamespace(decide=lambda name, args, on_behalf: SimpleNamespace(allow=True, ask=False, message=""))
    with pytest.raises(LookupError):
        child.run_tool_on_behalf("missing", {}, allow)
    with pytest.raises(PermissionError):
        child.run_tool_on_behalf("probe", {"x": 1}, deny)
    assert ran == []
    assert "RESULT" in child.run_tool_on_behalf("probe", {"x": 1}, allow) and ran == [{"x": 1}]
