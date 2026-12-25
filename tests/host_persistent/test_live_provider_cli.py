"""Workstream A acceptance against the real CLI (2.1.337) and the mock Messages API.

The production ``ClaudeCodeProvider.send`` with ``extra["session_key"]`` (the live path, plan
1.2-1.5): several host turns on ONE process, the provider-only resume/reseed rule, MCP calls bound
per turn through the connect-time ``dispatch_resolver`` (turn N's ContextVars, turn N's buffers),
the inflight-closer interrupt, Q-8 user resume, and flag-off = the wave-1 one-shot path.
"""

from __future__ import annotations

import contextvars
import json
import threading
import time
from typing import Any

import pytest
from support.host_persistent import HOST_KEY, Spec
from support.mock_messages_api import MockMessagesAPI, MockRequest, text, tool_result_text, tool_use

import scigent.model.providers.claude_code as cc
from scigent.model import inflight
from scigent.model.providers import worker_process as wp

pytestmark = pytest.mark.cli

RAW_KEYS = {
    "model",
    "total_cost_usd",
    "cumulative_total_cost_usd",
    "model_usage",
    "terminal_reason",
    "claude_code_version",
    "system_prompt_snapshot",
    "session_id",
}

PROBE: contextvars.ContextVar[str] = contextvars.ContextVar("wave2_probe", default="unset")


def _host(mock_api: MockMessagesAPI) -> list[MockRequest]:
    return [r for r in mock_api.requests() if "HOSTMARK" in r.system_text]


def _echo(mock_api: MockMessagesAPI) -> None:
    mock_api.on(lambda r: text("ECHO " + r.last_text.strip().splitlines()[-1][:60]), system="HOSTMARK", label="echo")


def test_three_host_turns_run_on_one_process(
    live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    _echo(mock_api)
    r1 = live_send("turn one")
    sid = r1.raw["session_id"]
    live = manager.get(HOST_KEY)
    assert live is not None and live.connected
    pid = live.pid
    r2 = live_send("turn two", resume=sid)
    r3 = live_send("turn three", resume=sid)
    r4 = live_send("turn four", resume=sid)

    assert manager.get(HOST_KEY).pid == pid and live.spawns == 1  # one process for every turn
    assert {r.raw["session_id"] for r in (r1, r2, r3, r4)} == {sid}
    assert [r.text for r in (r1, r2, r3, r4)] == ["ECHO turn one", "ECHO turn two", "ECHO turn three", "ECHO turn four"]
    for r in (r1, r2, r3, r4):
        assert set(r.raw) == RAW_KEYS and r.tool_calls == [] and r.stop_reason == "end_turn"

    reqs = _host(mock_api)
    assert len(reqs) == 4
    # The process holds the history: turn 4's request carries turns 1-3, and only the delta was sent.
    assert len(reqs[3].messages) > len(reqs[0].messages)
    assert "turn one" in reqs[3].all_text and reqs[3].last_text.strip().endswith("turn four")
    assert "turn three" not in reqs[3].last_text  # the delta, not a re-flattened transcript
    # Plan 0.1 on one live process: per-turn deltas of the cumulative CLI figure.
    cumulative = [r.raw["cumulative_total_cost_usd"] for r in (r1, r2, r3, r4)]
    assert cumulative == sorted(cumulative) and cumulative[0] > 0
    assert sum(r.raw["total_cost_usd"] for r in (r1, r2, r3, r4)) == pytest.approx(cumulative[-1])


def test_mcp_calls_bind_to_their_own_turn(
    live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    calls: list[tuple[str, str]] = []
    gate_seen: list[str] = []

    def probe(args: dict[str, Any]) -> str:
        calls.append((PROBE.get(), threading.current_thread().name))
        return json.dumps({"ok": True, "seen": PROBE.get()})

    spec = Spec(name="probe", description="probe tool", input_schema={"type": "object", "properties": {}}, func=probe)

    async def gate(tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        from claude_agent_sdk import PermissionResultAllow

        gate_seen.append(f"{tool_name}:{PROBE.get()}")
        return PermissionResultAllow()

    mock_api.on(tool_use(("mcp__scigent_tools__probe", {})), system="HOSTMARK", text="CALLPROBE", tool_result=False)
    mock_api.on(
        lambda r: text("GOT " + tool_result_text(r.tool_results[-1])[-200:]), system="HOSTMARK", tool_result=True
    )

    PROBE.set("turn-1")
    r1 = live_send("CALLPROBE one", tool_specs=[spec], can_use_tool=gate)
    sid = r1.raw["session_id"]
    pid = manager.get(HOST_KEY).pid
    PROBE.set("turn-2")
    r2 = live_send("CALLPROBE two", resume=sid, tool_specs=[spec], can_use_tool=gate)

    assert manager.get(HOST_KEY).pid == pid
    assert [c[0] for c in calls] == ["turn-1", "turn-2"]  # each call ran in ITS turn's context
    assert gate_seen == ["mcp__scigent_tools__probe:turn-1", "mcp__scigent_tools__probe:turn-2"]
    assert "turn-1" in r1.text and "turn-2" in r2.text
    # Each turn's tool events land in that turn's response only.
    assert [e["name"] for e in r1.tool_events] == ["probe"] and [e["name"] for e in r2.tool_events] == ["probe"]


def test_reseed_and_rebind_follow_the_kernel(
    live_send: Any, oneshot_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    _echo(mock_api)
    r1 = live_send("alpha")
    sid1 = r1.raw["session_id"]
    # No kernel resume (compression / first turn after a restart): a fresh CLI session.
    r2 = live_send("beta")
    sid2 = r2.raw["session_id"]
    assert sid2 != sid1 and "alpha" not in _host(mock_api)[-1].all_text
    # The kernel holds another id (a one-shot send started it): rebind to it with --resume.
    other = oneshot_send("gamma").raw["session_id"]
    r3 = live_send("delta", resume=other)
    assert r3.raw["session_id"] == other
    assert "gamma" in _host(mock_api)[-1].all_text and manager.get(HOST_KEY).sdk_sid == other


def test_interrupt_through_the_inflight_closer(
    live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    mock_api.on(text("S" * 80, chunks=40, delay=0.15), system="HOSTMARK", text="SLOW", label="slow")
    _echo(mock_api)
    r1 = live_send("warm up")
    sid = r1.raw["session_id"]
    pid = manager.get(HOST_KEY).pid
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["r"] = live_send("SLOW please", resume=sid)
        except BaseException as exc:  # noqa: BLE001
            box["e"] = exc

    t = threading.Thread(target=run)
    t.start()
    mock_api.wait_for(lambda log: any(r.is_messages and "SLOW" in r.last_text for r in log), timeout=60)
    time.sleep(0.5)
    t0 = time.monotonic()
    assert inflight.abort_inflight(HOST_KEY)
    t.join(30)
    assert not t.is_alive()
    assert time.monotonic() - t0 < 5.0
    assert isinstance(box.get("e"), inflight.StreamAborted)
    # The process survives the interrupt and the next turn works on it.
    r3 = live_send("after", resume=sid)
    assert r3.text == "ECHO after" and manager.get(HOST_KEY).pid == pid


def test_late_tool_from_an_interrupted_turn_never_lands_in_the_next(
    live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    """Plan Phase 1 late-callback acceptance: interrupt during a slow MCP tool, start the next turn
    at once; the late call stays attributed to turn 1 (its context, its buffer)."""
    started, finished = threading.Event(), threading.Event()
    seen: list[str] = []

    def slow(args: dict[str, Any]) -> str:
        started.set()
        time.sleep(3.0)
        seen.append(PROBE.get())
        finished.set()
        return json.dumps({"ok": True})

    spec = Spec(name="slowprobe", description="slow", input_schema={"type": "object", "properties": {}}, func=slow)
    mock_api.on(tool_use(("mcp__scigent_tools__slowprobe", {})), system="HOSTMARK", text="SLOWTOOL", tool_result=False)
    _echo(mock_api)
    r0 = live_send("warm up", tool_specs=[spec])
    sid = r0.raw["session_id"]
    box: dict[str, Any] = {}

    def turn_one() -> None:
        PROBE.set("turn-1")
        try:
            box["r"] = live_send("SLOWTOOL now", resume=sid, tool_specs=[spec])
        except BaseException as exc:  # noqa: BLE001
            box["e"] = exc

    t = threading.Thread(target=turn_one)
    t.start()
    assert started.wait(60)
    assert inflight.abort_inflight(HOST_KEY)
    t.join(30)
    assert isinstance(box.get("e"), inflight.StreamAborted)
    PROBE.set("turn-2")
    r2 = live_send("next turn", resume=sid, tool_specs=[spec])
    assert finished.wait(30)
    assert seen == ["turn-1"]
    assert all(e["name"] != "slowprobe" for e in r2.tool_events)
    assert r2.text == "ECHO next turn"


def test_user_resume_after_restart_reattaches(
    live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    _echo(mock_api)
    r1 = live_send("remember PELICAN")
    sid = r1.raw["session_id"]
    wp.shutdown_manager()  # the server restarted: no live process, the CLI transcript remains
    wp.get_manager(wp.WorkerProcessConfig(sweep_interval_s=None))
    wp.offer_user_resume(HOST_KEY, sid)
    history = [
        {"role": "user", "content": "remember PELICAN"},
        {"role": "assistant", "content": r1.text},
        {"role": "user", "content": "what next"},
    ]
    r2 = live_send("what next", messages=history)
    last = _host(mock_api)[-1]
    assert r2.raw["session_id"] == sid  # reattached, not reseeded
    assert "PELICAN" in last.all_text and last.last_text.strip().endswith("what next")
    assert "PELICAN" not in last.last_text  # only the new message was sent


def test_flag_off_is_the_one_shot_path(oneshot_send: Any, live_env: Any, mock_api: MockMessagesAPI) -> None:
    wp.shutdown_manager()
    cc._WIRING.clear()
    _echo(mock_api)
    r1 = oneshot_send("one")
    r2 = oneshot_send("two", resume=r1.raw["session_id"])
    assert wp.current_manager() is None  # no manager, no loop thread, no live process
    assert set(r1.raw) == RAW_KEYS == set(r2.raw)
    assert r2.raw["session_id"] == r1.raw["session_id"] and r2.text == "ECHO two"
    assert not cc._WIRING  # the live MCP wiring is never built
