"""WorkerProcessManager against the real CLI (claude.exe) and the mock Messages API.

Covers plan Phase 1 acceptance for items 1.1/1.7: 20 turns on one pid, interrupt then continue,
mid-turn and idle crash recovery via resume (prompt not resent), idle eviction -> resume,
fingerprint change -> respawn, recycle, stale-generation callbacks denied, capacity pairing.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext
from support.mock_messages_api import MockMessagesAPI, MockRequest, text, tool_use

from scigent.model.providers import worker_process as wp

pytestmark = pytest.mark.cli

KEY = "sess-A"
SLOW = text("S" * 80, chunks=40, delay=0.15)  # ~6 s stream: long enough to interrupt or kill


class RecordingCapacity:
    def __init__(self) -> None:
        self.held = 0.0
        self.acquires = 0
        self.releases = 0

    def acquire(self, weight_mb: float) -> None:
        self.acquires += 1
        self.held += weight_mb

    def release(self, weight_mb: float) -> None:
        self.releases += 1
        self.held -= weight_mb


@pytest.fixture
def capacity() -> RecordingCapacity:
    return RecordingCapacity()


@pytest.fixture
def make_manager(capacity: RecordingCapacity, claude_cli: str) -> Iterator[Callable[..., wp.WorkerProcessManager]]:
    made: list[wp.WorkerProcessManager] = []

    def make(**cfg: Any) -> wp.WorkerProcessManager:
        cfg.setdefault("sweep_interval_s", None)
        mgr = wp.WorkerProcessManager(wp.WorkerProcessConfig(**cfg), capacity)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        mgr.close()


def _echo(mock_api: MockMessagesAPI) -> None:
    mock_api.on(SLOW, system="HOSTMARK", text="SLOW-", label="slow")
    mock_api.on(lambda r: text("ECHO " + r.last_text.strip().splitlines()[-1][:60]), system="HOSTMARK", label="echo")


def _host_requests(mock_api: MockMessagesAPI) -> list[MockRequest]:
    return [r for r in mock_api.requests() if "HOSTMARK" in r.system_text]


def _wait_for_text(mock_api: MockMessagesAPI, needle: str) -> None:
    mock_api.wait_for(lambda log: any(r.is_messages and needle in r.last_text for r in log), timeout=60)


def _in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, dict[str, Any]]:
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def test_twenty_turns_same_pid_with_per_turn_context(
    mock_api: MockMessagesAPI, make_sdk_options, make_manager, capacity: RecordingCapacity
) -> None:
    _echo(mock_api)
    mgr = make_manager()
    opts = make_sdk_options()
    pids, sids = set(), set()
    t0 = time.perf_counter()
    for i in range(20):
        r = mgr.run_turn(KEY, opts, f"turn number {i}", binding=wp.TurnBinding(additional_context=f"CTXMARK-{i}"))
        assert not r.interrupted and not r.recovered and r.result is not None and not r.result.is_error
        assert f"turn number {i}" in r.text
        pids.add(r.pid)
        sids.add(r.session_id)
    elapsed = time.perf_counter() - t0
    live = mgr.get(KEY)
    assert len(pids) == 1 and len(sids) == 1 and live.spawns == 1 and live.turns == 20
    assert r.gen == 20
    assert capacity.acquires == 1 and capacity.held == 420
    last = _host_requests(mock_api)[-1]
    assert "CTXMARK-19" in last.all_text  # UserPromptSubmit additionalContext reached the model
    assert "turn number 0" in last.all_text  # one conversation
    assert elapsed < 60

    mgr.release(KEY)
    assert mgr.get(KEY) is None and capacity.held == 0 and capacity.releases == 1
    assert not psutil.pid_exists(next(iter(pids))) or psutil.Process(next(iter(pids))).status() == "zombie"


def test_interrupt_then_continue(mock_api: MockMessagesAPI, make_sdk_options, make_manager) -> None:
    _echo(mock_api)
    mgr = make_manager()
    opts = make_sdk_options()
    first = mgr.run_turn(KEY, opts, "warm up")
    t, box = _in_thread(lambda: mgr.run_turn(KEY, opts, "SLOW-interrupt me"))
    _wait_for_text(mock_api, "SLOW-interrupt me")
    time.sleep(0.5)
    t_int = time.perf_counter()
    assert mgr.interrupt(KEY) is True
    t.join(15)
    assert "error" not in box, box.get("error")
    r = box["result"]
    assert r.interrupted and time.perf_counter() - t_int < 3
    assert r.pid == first.pid and mgr.get(KEY).state is wp.SessionState.IDLE

    after = mgr.run_turn(KEY, opts, "after the interrupt")
    assert "after the interrupt" in after.text and not after.interrupted
    assert after.pid == first.pid and after.session_id == first.session_id
    assert mgr.interrupt(KEY) is False  # nothing running


def test_mid_turn_crash_recovers_without_resending_prompt(
    mock_api: MockMessagesAPI, make_sdk_options, make_manager
) -> None:
    _echo(mock_api)
    mgr = make_manager()
    opts = make_sdk_options()
    first = mgr.run_turn(KEY, opts, "before the crash")
    t, box = _in_thread(lambda: mgr.run_turn(KEY, opts, "SLOW-crash during me"))
    _wait_for_text(mock_api, "SLOW-crash during me")
    time.sleep(0.5)
    psutil.Process(first.pid).kill()
    t.join(60)
    assert "error" not in box, box.get("error")
    r = box["result"]
    assert r.recovered and not r.interrupted and r.result is not None
    assert r.pid != first.pid and r.session_id == first.session_id
    assert mgr.get(KEY).recoveries == 1

    reqs = _host_requests(mock_api)
    assert sum("SLOW-crash during me" in q.last_text for q in reqs) == 1  # never resent
    cont = [q for q in reqs if "[runtime]" in q.last_text]
    assert len(cont) == 1 and "before the crash" in cont[0].all_text and "SLOW-crash during me" in cont[0].all_text

    nxt = mgr.run_turn(KEY, opts, "after recovery")
    assert nxt.pid == r.pid and "after recovery" in nxt.text


def test_idle_crash_is_transparent(mock_api: MockMessagesAPI, make_sdk_options, make_manager) -> None:
    _echo(mock_api)
    mgr = make_manager()
    opts = make_sdk_options()
    first = mgr.run_turn(KEY, opts, "remember IDLEFACT")
    psutil.Process(first.pid).kill()
    psutil.Process(first.pid).wait(10) if psutil.pid_exists(first.pid) else None
    r = mgr.run_turn(KEY, opts, "after idle kill")
    assert not r.recovered and "after idle kill" in r.text
    assert r.pid != first.pid and r.session_id == first.session_id
    assert "remember IDLEFACT" in _host_requests(mock_api)[-1].all_text
    assert sum("after idle kill" in q.last_text for q in _host_requests(mock_api)) == 1


def test_idle_eviction_then_resume(
    mock_api: MockMessagesAPI, make_sdk_options, make_manager, capacity: RecordingCapacity
) -> None:
    _echo(mock_api)
    mgr = make_manager(idle_ttl_s=0.3)
    opts = make_sdk_options()
    first = mgr.run_turn(KEY, opts, "remember EVICTFACT")
    assert mgr.sweep() == {}  # not idle long enough
    time.sleep(0.5)
    assert mgr.sweep() == {KEY: "evicted"}
    live = mgr.get(KEY)
    assert live.state is wp.SessionState.EVICTED and live.pid is None
    assert capacity.held == 0 and capacity.releases == 1
    psutil.wait_procs([psutil.Process(first.pid)], timeout=10) if psutil.pid_exists(first.pid) else None
    assert not psutil.pid_exists(first.pid)

    r = mgr.run_turn(KEY, opts, "after eviction")
    assert r.pid != first.pid and r.session_id == first.session_id
    assert "remember EVICTFACT" in _host_requests(mock_api)[-1].all_text
    assert capacity.acquires == 2 and capacity.held == 420


def test_busy_session_is_never_evicted(mock_api: MockMessagesAPI, make_sdk_options, make_manager) -> None:
    _echo(mock_api)
    mgr = make_manager(idle_ttl_s=0.0)
    opts = make_sdk_options()
    mgr.run_turn(KEY, opts, "warm")
    t, box = _in_thread(lambda: mgr.run_turn(KEY, opts, "SLOW-busy"))
    _wait_for_text(mock_api, "SLOW-busy")
    assert mgr.sweep() == {}
    mgr.interrupt(KEY)
    t.join(15)
    assert box["result"].interrupted


def test_fingerprint_change_respawns_with_resume(mock_api: MockMessagesAPI, make_sdk_options, make_manager) -> None:
    _echo(mock_api)
    mgr = make_manager()
    first = mgr.run_turn(KEY, make_sdk_options(), "remember FPFACT")
    same = mgr.run_turn(KEY, make_sdk_options(model="claude-haiku-4-5"), "same shape")
    assert same.pid == first.pid
    r = mgr.run_turn(KEY, make_sdk_options(tools=["Read", "Glob"]), "with glob now")
    assert r.pid != first.pid and r.session_id == first.session_id
    last = _host_requests(mock_api)[-1]
    assert "Glob" in last.tool_names and "remember FPFACT" in last.all_text
    assert mgr.get(KEY).recycles == 1


def test_recycle_after_n_turns(mock_api: MockMessagesAPI, make_sdk_options, make_manager) -> None:
    _echo(mock_api)
    mgr = make_manager(recycle_turns=2)
    opts = make_sdk_options()
    a = mgr.run_turn(KEY, opts, "recycle one")
    mgr.run_turn(KEY, opts, "recycle two")
    assert mgr.sweep() == {KEY: "recycled"}
    live = mgr.get(KEY)
    assert live.pid != a.pid and live.state is wp.SessionState.IDLE and live.turns_since_spawn == 0
    r = mgr.run_turn(KEY, opts, "recycle three")
    assert r.session_id == a.session_id and "recycle one" in _host_requests(mock_api)[-1].all_text


def test_gate_binding_generation_and_stale_callback_denied(
    mock_api: MockMessagesAPI, make_sdk_options, make_manager, work_dir: Path
) -> None:
    target = work_dir / "out.txt"
    mock_api.on(
        tool_use(("Write", {"file_path": str(target), "content": "GATED"})),
        system="HOSTMARK", text="WRITE-IT", tool_result=False, label="write",
    )
    mock_api.on(text("WROTE"), system="HOSTMARK", tool_result=True, label="after_write")
    _echo(mock_api)
    mgr = make_manager(tool_id_wait_s=0.5)
    opts = make_sdk_options(permission_mode="default", tools=["Write"])

    var: contextvars.ContextVar[str] = contextvars.ContextVar("turn_var", default="unset")
    calls: list[dict[str, Any]] = []

    def gate(name: str, inp: dict[str, Any], ctx: ToolPermissionContext) -> PermissionResultAllow:
        calls.append({"name": name, "id": ctx.tool_use_id, "var": var.get(), "thread": threading.get_ident()})
        return PermissionResultAllow()

    var.set("turn-1")
    r1 = mgr.run_turn(KEY, opts, "WRITE-IT please", binding=wp.TurnBinding(gate=gate))
    assert "WROTE" in r1.text and target.read_text() == "GATED"
    assert len(calls) == 1 and calls[0]["name"] == "Write"
    assert calls[0]["var"] == "turn-1" and calls[0]["thread"] == threading.get_ident()
    stale_id = calls[0]["id"]

    var.set("turn-2")
    b2 = wp.TurnBinding(gate=gate)
    r2 = mgr.run_turn(KEY, opts, "a plain turn", binding=b2)
    assert r2.gen == r1.gen + 1 and r2.pid == r1.pid
    live = mgr.get(KEY)

    async def late_callbacks() -> list[Any]:
        live.binding.closed = False  # simulate: turn 2 still running when turn 1's callback lands
        ctx = ToolPermissionContext(tool_use_id=stale_id)
        return [
            await live._can_use_tool("Write", {"file_path": "x"}, ctx),
            await live._hook_pre_tool_use({"tool_name": "Write"}, stale_id, {"signal": None}),
            await live._can_use_tool("Write", {}, ToolPermissionContext(tool_use_id="toolu_unknown")),
        ]

    denied_gate, denied_hook, denied_unknown = live.lt.call(late_callbacks(), 10)
    assert isinstance(denied_gate, PermissionResultDeny) and isinstance(denied_unknown, PermissionResultDeny)
    assert denied_hook["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert len(calls) == 1  # the stale callback never reached turn 2's gate

    # deny_all_tools: a grace turn denies the tool without respawning
    target.unlink()
    r3 = mgr.run_turn(KEY, opts, "WRITE-IT again", binding=wp.TurnBinding(gate=gate, deny_all_tools=True))
    assert r3.pid == r1.pid and not target.exists() and len(calls) == 1
