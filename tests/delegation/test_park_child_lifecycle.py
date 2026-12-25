"""Findings 19-21, 23: a parked delegated child keeps its park, is not woken, can be resumed, and the
legacy rail honours usage admission.

sqlite StateDB harness; no kernel, no CLI, no model call (the resumed child is a fake).
"""

from __future__ import annotations

import threading
import types
from collections import defaultdict
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.delegation import depth, spawn
from scigent.delegation.query import terminal_status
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


class _LegacyChildPorts:
    """A legacy-rail child whose stop unwinds through the spawn-side stamp (the real code path)."""

    def __init__(self) -> None:
        self.busy = {"child"}

    def is_busy(self, sid: str) -> bool:
        return sid in self.busy

    def interrupt(self, sid: str, status: str) -> bool:
        self.busy.discard(sid)
        spawn._stamp_child_outcome(
            sid, status=terminal_status("interrupted_by_user"), exit_reason="interrupted_by_user", iterations_used=3
        )
        return True


# -- 19: the unwind keeps the park ------------------------------------------------------------------


def test_legacy_child_unwind_keeps_the_park(db: Any) -> None:
    _add(db, "host")
    _add(db, "child", parent="host")
    res = park.park_session(db, "child", reason="quota", ports=_LegacyChildPorts(), unwind_s=1, poll_s=0.01)
    assert res.outcome == "parked" and _status(db, "child") == park.PAUSED_QUOTA


@pytest.mark.parametrize("stamp", ["outcome", "interrupted", "pending"])
def test_spawn_stamps_never_overwrite_a_paused_row(db: Any, stamp: str) -> None:
    _add(db, "host")
    _add(db, "child", parent="host", status=park.PAUSED_MEMORY)
    if stamp == "outcome":
        spawn._stamp_child_outcome("child", status="completed", exit_reason="interrupted_by_user")
    elif stamp == "interrupted":
        spawn._stamp_child_interrupted("child")
    else:
        spawn._stamp_child_pending("child")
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


# -- 21: a parked child is resumable -----------------------------------------------------------------


class _FakeChild:
    def __init__(self, sid: str) -> None:
        self.session_id = sid
        self.config = types.SimpleNamespace(mute_delegated_children=True)
        self.prompts: list[str] = []

    def run_conversation(self, text: str, **_kw: Any) -> Any:
        self.prompts.append(text)
        return types.SimpleNamespace(
            session_id=self.session_id,
            text="done",
            tool_calls=0,
            iterations_used=1,
            cost_usd=0.0,
            exit_reason="completed",
        )


def _resume_env(monkeypatch: pytest.MonkeyPatch, child: _FakeChild) -> None:
    gateway = types.SimpleNamespace(get_or_create_agent=lambda ctx: child)
    monkeypatch.setattr(spawn, "_resolve_parent_context", lambda: {"parent_session_id": "host", "gateway": gateway})
    monkeypatch.setattr(spawn, "_autonomy_refusal", lambda ctx: None)
    monkeypatch.setattr(spawn, "_bind_child_stream_callbacks", lambda c: None)
    monkeypatch.setattr(spawn, "rearm_delegation_seatbelts", lambda c, **kw: None)
    monkeypatch.setattr(spawn, "_stamp_and_retain_after_run", lambda c, r, g, **kw: False)
    monkeypatch.setattr(spawn, "_artifact_manifest_for_child", lambda *a, **kw: [])


def test_parked_child_resumes_with_its_checkpoint(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(db, "host")
    _add(db, "child", parent="host")
    ports = types.SimpleNamespace(is_busy=lambda sid: False, interrupt=lambda sid, st: False)
    assert park.park_session(db, "child", reason="quota", ports=ports).outcome == "parked"
    child = _FakeChild("child")
    _resume_env(monkeypatch, child)

    out = spawn._resume_delegation_impl("child")

    assert out["ok"] is True and out["resumed"] is True and out["text"] == "done"
    assert _status(db, "child") == "active"  # unparked (the fake stamp leaves the outcome alone)
    (prompt,) = child.prompts
    assert prompt.startswith(spawn._RESUME_NUDGE)
    assert park.CHECKPOINT_TITLE_PREFIX in prompt and "Parked as paused_quota" in prompt


def test_parked_child_with_a_running_job_returns_to_waiting(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(db, "host")
    _add(db, "child", parent="host", status=park.PAUSED_QUOTA)
    child = _FakeChild("child")
    _resume_env(monkeypatch, child)
    monkeypatch.setattr(spawn, "_child_left_inflight_background_run", lambda sid: True)

    out = spawn._resume_delegation_impl("child")

    assert out["pending"] is True and out["status"] == "awaiting_background"
    assert _status(db, "child") == "awaiting_background" and child.prompts == []


def test_resume_is_refused_at_the_usage_limit(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(db, "host")
    _add(db, "child", parent="host", status=park.PAUSED_QUOTA)
    _resume_env(monkeypatch, _FakeChild("child"))
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: False)
    out = spawn._resume_delegation_impl("child")
    assert out["error"] == "delegation_capacity" and _status(db, "child") == park.PAUSED_QUOTA


# -- 23: the legacy rail consults usage admission ----------------------------------------------------


def test_legacy_spawns_consult_usage_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: False)
    common = dict(task_brief="t", persona="p", tool_allowlist="", max_iterations=8, config=types.SimpleNamespace())
    ctx = {"parent_session_id": "host", "parent_tools": []}
    for out in (
        spawn._spawn_background_child(**common, parent_ctx=ctx),
        spawn._run_one_brief(**common, parent_ctx=ctx),
        spawn._launch_in_host_child(**common, scope={}, parent_ctx=ctx),
    ):
        assert out == depth.usage_refusal()
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: True)
    assert depth.usage_refusal() is None
