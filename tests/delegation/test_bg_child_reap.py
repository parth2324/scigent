"""DL-2 / DL-3: child deadlines preempt the in-flight turn, and a reaped background child stays held.

* DL-2: ``_arm_deadline_watchdog`` calls ``inflight.abort_inflight(child_sid)`` when
  ``min(child_deadline, tree_deadline)`` passes, and does nothing once cancelled.
* DL-3: when the rail's ``join(timeout)`` returns with the worker alive it stops the child first,
  reports ``child_timeout`` promptly, but keeps the session slot, the process-wide permit, the
  stop-registry entry and the cancel Event until the worker thread really exits. The child's late
  ``completed`` stamp does not overwrite ``timeout`` (sqlite StateDB, the real CAS).

No kernel, no CLI, no model call: ``_run_one_brief`` is replaced by a fake that blocks.
"""

from __future__ import annotations

import threading
import time
import types
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.delegation import spawn, stop_registry
from scigent.model import inflight


@pytest.fixture(autouse=True)
def _clean_inflight() -> Any:
    inflight.reset_for_tests()
    yield
    inflight.reset_for_tests()


def _wait(predicate: Any, timeout: float = 30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# --- DL-2 ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("child_in", "tree_in", "reason"),
    [(0.15, None, "wall_clock_timeout"), (30.0, 0.15, "tree_timeout")],
)
def test_watchdog_aborts_inflight_at_the_earliest_deadline(child_in: float, tree_in: float | None, reason: str) -> None:
    closed = threading.Event()
    token = inflight.register_stream("wd-child", closed.set)
    now = time.monotonic()
    child = types.SimpleNamespace(
        session_id="wd-child",
        _child_deadline=now + child_in,
        _tree_deadline=None if tree_in is None else now + tree_in,
    )

    watchdog = spawn._arm_deadline_watchdog(child)
    try:
        assert watchdog is not None
        assert closed.wait(3.0), "the deadline did not abort the in-flight turn"
        assert inflight.stream_aborted(token)
        assert watchdog.fired == reason
    finally:
        spawn._cancel_deadline_watchdog("wd-child")
        inflight.unregister_stream("wd-child", token)


def test_cancelled_watchdog_never_aborts() -> None:
    closed = threading.Event()
    token = inflight.register_stream("wd-cancel", closed.set)
    child = types.SimpleNamespace(session_id="wd-cancel", _child_deadline=time.monotonic() + 0.2, _tree_deadline=None)

    watchdog = spawn._arm_deadline_watchdog(child)
    spawn._cancel_deadline_watchdog("wd-cancel")

    assert watchdog is not None
    assert not closed.wait(0.5)
    assert watchdog.fired is None
    inflight.unregister_stream("wd-cancel", token)


# --- DL-3 ------------------------------------------------------------------------------------------


def test_reaped_child_keeps_its_holds_until_the_thread_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Warm the reap path's lazy imports so the "prompt" assertions time the reap, not module loading.
    import scigent.delegation.child_events  # noqa: F401
    import scigent.delegation.child_streams  # noqa: F401
    import scigent.delegation.query  # noqa: F401
    import scigent.kernel.activity  # noqa: F401
    import scigent.state.db  # noqa: F401

    db = make_sqlite_state_db()
    add_session(db, "child-1")
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: db)

    pool = spawn._BackgroundChildPool()
    monkeypatch.setattr(spawn, "_BG_POOL", pool)
    monkeypatch.setattr(spawn, "_BG_JOIN_GRACE_S", 0.0)

    release_child = threading.Event()
    child_exited = threading.Event()

    def _fake_run_one_brief(**kwargs: Any) -> dict[str, Any]:
        kwargs["on_session_id"]("child-1")
        try:
            release_child.wait(60)
            # The late, "successful" finish a wedged child produces once it unsticks.
            spawn._stamp_child_outcome("child-1", status="completed", exit_reason="completed")
            return {"ok": True, "child_session_id": "child-1", "exit_reason": "completed"}
        finally:
            child_exited.set()

    stops: list[str] = []
    finished: list[dict[str, Any]] = []
    emitted = threading.Event()

    def _fake_stop(child_sid: str, *, user_requested: bool = True) -> Any:
        assert user_requested is False, "a deadline reap is not a user stop"
        stops.append(child_sid)  # the stop "fails" to unstick the child: it stays alive

    def _fake_emit(**kwargs: Any) -> None:
        finished.append(kwargs["result"])
        emitted.set()

    monkeypatch.setattr(spawn, "_run_one_brief", _fake_run_one_brief)
    monkeypatch.setattr(spawn, "stop_child_execution", _fake_stop)
    monkeypatch.setattr(spawn, "_emit_child_finished", _fake_emit)

    config = types.SimpleNamespace(
        max_background_delegates=1,
        max_total_background_delegates=3,
        delegate_child_timeout_s=0.2,
    )
    handle = spawn._launch_background_child(
        task_id="t-reap",
        task_brief="brief",
        persona="analyst",
        tool_allowlist="",
        max_iterations=4,
        config=config,
        parent_ctx={"parent_session_id": "parent-1"},
    )
    assert handle["ok"] is True
    try:
        assert emitted.wait(30.0), "ChildFinished was not emitted promptly on the reap"
        assert finished[0]["error"] == "child_timeout"
        assert finished[0]["child_session_id"] == "child-1"
        assert stops == ["child-1"]
        assert not child_exited.is_set()

        # Still held while the worker thread lives.
        cancels = pool.child_events("parent-1")
        assert len(cancels) == 1 and cancels[0].is_set()
        assert stop_registry.sessions_for_events(cancels) == ["child-1"]
        assert pool._active.get("parent-1") == 1
        assert pool._global is not None and pool._global._value == 2
        assert _status(db) == ("timeout", "child_timeout")

        release_child.set()
        assert child_exited.wait(30.0)
        assert _wait(lambda: pool._active.get("parent-1") is None), "slot not released after the thread exited"
        assert pool._global._value == 3
        assert pool.child_events("parent-1") == []
        assert stop_registry.sessions_for_events(cancels) == []
        # The late "completed" did not overwrite the reap.
        assert _status(db) == ("timeout", "child_timeout")
    finally:
        release_child.set()
        stop_registry.unregister("child-1")


def _status(db: Any) -> tuple[str, str]:
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        row = conn.execute(sa.text("SELECT status, exit_reason FROM sessions WHERE id = 'child-1'")).one()
    return row[0], row[1]


def test_reap_whose_stop_unsticks_the_child_still_reports_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # The realistic race: the reap's stop ends the child's turn at once, and the child's interrupted
    # handler publishes its own envelope (and stamps `interrupted`) while the stop is still running.
    # The rail must still report and keep the TIMEOUT, never a resumable interrupted child.
    import scigent.delegation.child_events  # noqa: F401
    import scigent.delegation.child_streams  # noqa: F401
    import scigent.delegation.query  # noqa: F401
    import scigent.kernel.activity  # noqa: F401

    db = make_sqlite_state_db()
    add_session(db, "child-1")
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: db)
    pool = spawn._BackgroundChildPool()
    monkeypatch.setattr(spawn, "_BG_POOL", pool)
    monkeypatch.setattr(spawn, "_BG_JOIN_GRACE_S", 0.0)

    release_child = threading.Event()
    child_exited = threading.Event()

    def _fake_run_one_brief(**kwargs: Any) -> dict[str, Any]:
        kwargs["on_session_id"]("child-1")
        try:
            release_child.wait(60)
            spawn._stamp_child_interrupted("child-1")
            return {
                "ok": False,
                "error": "StreamAborted: x",
                "child_session_id": "child-1",
                "status": "interrupted",
                "resumable": True,
            }
        finally:
            child_exited.set()

    def _unsticking_stop(child_sid: str, *, user_requested: bool = True) -> Any:
        assert user_requested is False
        release_child.set()
        assert child_exited.wait(10)
        time.sleep(0.3)  # the child's envelope is published well before the stop returns

    finished: list[dict[str, Any]] = []
    emitted = threading.Event()

    def _fake_emit(**kwargs: Any) -> None:
        finished.append(kwargs["result"])
        emitted.set()

    monkeypatch.setattr(spawn, "_run_one_brief", _fake_run_one_brief)
    monkeypatch.setattr(spawn, "stop_child_execution", _unsticking_stop)
    monkeypatch.setattr(spawn, "_emit_child_finished", _fake_emit)
    config = types.SimpleNamespace(
        max_background_delegates=1, max_total_background_delegates=3, delegate_child_timeout_s=0.2
    )
    try:
        spawn._launch_background_child(
            task_id="t-race",
            task_brief="brief",
            persona="analyst",
            tool_allowlist="",
            max_iterations=4,
            config=config,
            parent_ctx={"parent_session_id": "parent-1"},
        )
        assert emitted.wait(30.0)
        assert finished[0]["error"] == "child_timeout"
        assert finished[0]["child_session_id"] == "child-1"
        assert _status(db) == ("timeout", "child_timeout")
        assert _wait(lambda: pool._active.get("parent-1") is None)
    finally:
        release_child.set()
        stop_registry.unregister("child-1")


def test_reap_stop_is_not_recorded_as_a_user_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_sqlite_state_db()
    add_session(db, "child-r")
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: db)
    cancel = threading.Event()
    stop_registry.register("child-r", cancel)
    closed = threading.Event()
    token = inflight.register_stream("child-r", closed.set)
    try:
        outcome = spawn.stop_child_execution("child-r", user_requested=False)

        assert outcome.signalled and outcome.inflight_io_aborted
        assert cancel.is_set() and closed.is_set()
        assert not stop_registry.stop_requested("child-r")
        assert not spawn._stop_requested_on_record("child-r")
    finally:
        inflight.unregister_stream("child-r", token)
        stop_registry.unregister("child-r")
        stop_registry.forget("child-r")


# --- DL-2: deadline outcome / watchdog re-arm --------------------------------------------------------


def _interrupted_envelope(sid: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "StreamAborted: x",
        "persona": "analyst",
        "child_session_id": sid,
        "status": "interrupted",
        "resumable": True,
        "partial_text": "partial",
        "hint": "Call resume_delegation(child_session_id) to continue",
    }


def test_deadline_outcome_stamps_and_rebuilds_a_timeout_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_sqlite_state_db()
    add_session(db, "child-1")
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: db)
    spawn._stamp_child_interrupted("child-1")
    watchdog = types.SimpleNamespace(fired="wall_clock_timeout")

    out = spawn._deadline_outcome(_interrupted_envelope("child-1"), inflight.StreamAborted("child-1"), watchdog)

    assert out["status"] == "timeout" and out["exit_reason"] == "wall_clock_timeout"
    assert out["resumable"] is False
    assert out["ok"] is True  # classify_exit: a timeout keeps its usable partial work
    assert "hint" not in out and "error" not in out
    assert out["text"] == out["partial_text"] == "partial"
    assert _status(db) == ("timeout", "wall_clock_timeout")


@pytest.mark.parametrize(
    ("envelope_extra", "exc", "fired"),
    [
        ({"exit_reason": "stopped_by_user"}, inflight.StreamAborted("child-1"), "wall_clock_timeout"),
        ({}, RuntimeError("model fault"), "wall_clock_timeout"),
        ({}, inflight.StreamAborted("child-1"), None),
    ],
)
def test_deadline_outcome_leaves_stops_faults_and_unfired_alone(envelope_extra: Any, exc: Any, fired: Any) -> None:
    envelope = {**_interrupted_envelope("child-1"), **envelope_extra}
    assert spawn._deadline_outcome(envelope, exc, types.SimpleNamespace(fired=fired)) is envelope


def test_watchdog_never_arms_and_catches_a_turn_that_registers_late() -> None:
    child = types.SimpleNamespace(session_id="wd-late", _child_deadline=time.monotonic() + 0.05, _tree_deadline=None)
    watchdog = spawn._arm_deadline_watchdog(child)
    try:
        assert watchdog is not None
        assert _wait(lambda: watchdog.fired is not None, 5.0)
        assert inflight.disarm("wd-late") is False, "the watchdog must not leave an arm behind"
        closed = threading.Event()
        token = inflight.register_stream("wd-late", closed.set)  # a turn that was still connecting
        assert not inflight.stream_aborted(token)
        assert closed.wait(5.0), "the polling watchdog did not abort the late-registering turn"
        inflight.unregister_stream("wd-late", token)
    finally:
        spawn._cancel_deadline_watchdog("wd-late")


def test_rearm_disarms_a_stale_abort_and_arms_a_fresh_watchdog() -> None:
    config = types.SimpleNamespace(delegate_child_timeout_s=60.0, max_delegation_tree_s=0)
    child = types.SimpleNamespace(session_id="wd-rearm", config=config, _child_deadline=0.0, _tree_deadline=None)
    assert inflight.abort_inflight("wd-rearm") is False  # a stop between turns: armed
    try:
        spawn.rearm_delegation_seatbelts(child)

        token = inflight.register_stream("wd-rearm", lambda: None)
        assert not inflight.stream_aborted(token), "the re-driven turn inherited the previous turn's stop"
        inflight.unregister_stream("wd-rearm", token)
        with spawn._DEADLINE_WATCHDOGS_LOCK:
            assert "wd-rearm" in spawn._DEADLINE_WATCHDOGS
    finally:
        spawn._cancel_deadline_watchdog("wd-rearm")
