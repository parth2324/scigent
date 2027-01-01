"""Findings 19, 20, 23: a parked delegated child keeps its park, is not woken, and spawns honour usage admission.

sqlite StateDB harness; no kernel, no CLI, no model call.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.config import ScigentConfig
from scigent.delegation import depth, spawn
from scigent.runtime import park, plan_usage, usage_governor


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Any:
    state_db = make_sqlite_state_db()
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: state_db)
    yield state_db
    state_db._engine.dispose()  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _usage_clean() -> Any:
    plan_usage.reset_for_tests()
    usage_governor.reset_for_tests()
    yield
    plan_usage.reset_for_tests()
    usage_governor.reset_for_tests()


def _add(db: Any, sid: str, *, parent: str | None = None, status: str = "active") -> None:
    add_session(db, sid)
    with db._engine.begin() as conn:
        conn.execute(
            sa.text("UPDATE sessions SET parent_session_id = :p, spawn_kind = :k, status = :s WHERE id = :id"),
            {"p": parent, "k": "delegate" if parent else None, "s": status, "id": sid},
        )


def _status(db: Any, sid: str) -> str | None:
    return (db.get_session(sid) or {}).get("status")


# -- 19: a spawn-side stamp keeps the park -----------------------------------------------------------


def test_spawn_stamps_never_overwrite_a_paused_row(db: Any) -> None:
    _add(db, "host")
    _add(db, "child", parent="host", status=park.PAUSED_MEMORY)
    spawn._stamp_child_outcome("child", status="completed", exit_reason="interrupted_by_user")
    assert _status(db, "child") == park.PAUSED_MEMORY


def test_unparked_child_still_stamps(db: Any) -> None:
    _add(db, "host")
    _add(db, "child", parent="host")
    spawn._stamp_child_outcome("child", status="completed", exit_reason="completed")
    assert _status(db, "child") == "completed"


# -- 20: wake paths refuse parked sessions -----------------------------------------------------------


def _gateway(db: Any) -> Any:
    from scigent.gateway.runner import ScigentGateway

    gw = ScigentGateway.__new__(ScigentGateway)
    gw._pending_lock = threading.Lock()
    gw._session_locks = {}
    gw._lifecycles = {}
    gw._session_wake_fences = set()
    gw._pending_children = defaultdict(list)
    gw._pending_host_tools = defaultdict(list)
    gw._state_db = db
    gw.turns = []
    gw.run_turn = lambda ctx, **kw: gw.turns.append((ctx.session_id, kw.get("rails"))) or {"text": "ran"}
    gw._begin_wake_stream = lambda sid, rail: None
    return gw


def test_wake_paths_do_not_run_turns_on_a_parked_session(db: Any) -> None:
    _add(db, "host", status=park.PAUSED_QUOTA)
    gw = _gateway(db)
    gw._pending_children["host"].append(object())
    gw._pending_host_tools["host"].append(object())
    assert gw.inject_child_turn("host") is None
    assert gw.inject_host_tool_turn("host") is None
    assert gw.turns == []
    assert gw._pending_children["host"] and gw._pending_host_tools["host"]  # owed events are kept
    # after the user's resume (unpark) the same wake runs
    assert park.unpark(db, "host")
    assert gw.inject_child_turn("host") == {"text": "ran"}
    assert gw.turns == [("host", {"child"})]


# -- 23: every spawn path consults usage admission -------------------------------------------------


def test_spawns_consult_usage_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: False)
    ctx = {"parent_session_id": "host", "parent_tools": []}
    tasks, refusals, _warnings = spawn._launch_background(
        [(0, {"task": "t"}, {})], parent_ctx=ctx, config=ScigentConfig(), max_iterations=8, tree_deadline=None
    )
    assert tasks == [] and refusals == [{"brief_index": 0, **depth.usage_refusal()}]
    waited = spawn._run_and_wait(
        [(0, {"task": "t"}, {})], parent_ctx=ctx, config=ScigentConfig(), max_iterations=8, nested=False
    )
    assert waited[0]["error"] == depth.usage_refusal()["error"]
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: True)
    assert depth.usage_refusal() is None
