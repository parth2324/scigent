"""Wave-2 fixer: host-persistent / Q-11 seams pinned without a CLI.

* Host PreToolUse fails CLOSED (S1c/S10) on every host: Q-11 hosts and, since the code-dev flush
  fence rides it (I5), wave-1 hosts too.
* An in-host subagent's MCP call never falls through to the host turn binding (fail closed).
* A late callback against a closed turn binding is refused.
* A Stop that arrives while a turn waits (op_lock / bg reader / spawn) is latched and applied.
* A host that died idle with live in-host children is found by the sweeper (lost path).
* A cache-pressure release keeps a host with live in-host children.
* ``H_hw`` release is test-and-set and never taken from a pinned session.
* In-host spend offsets the host's cumulative turn delta; legacy children never take a 2nd permit.
* A fan-out child's dispatch Context publishes the CHILD's per-send ContextVars.
* The gate denies an ``Agent`` call carrying keys outside the rewritten set.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.model.providers import worker_process as wp


class _Router:
    def __init__(self, live: int = 1, *, resolve: Any = None) -> None:
        self.live = live
        self._resolve = resolve

    async def pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        return {}

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        return None

    async def hook(self, event: str, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        return {}

    def on_message(self, message: Any) -> None:
        pass

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any:
        return self._resolve

    def live_count(self) -> int:
        return self.live


@pytest.fixture
def live_session() -> Any:
    lt = wp.LoopThread("fixer-unit")
    live = wp.LiveSession(
        "k", SimpleNamespace(model=None, resume=None, session_id=None, hooks=None), "fp", lt,
        wp.WorkerProcessConfig(tool_id_wait_s=0.05),
    )  # fmt: skip
    yield live
    lt.stop()


@pytest.fixture
def bare_manager() -> Any:
    mgr = wp.WorkerProcessManager(wp.WorkerProcessConfig(sweep_interval_s=None))
    yield mgr
    mgr.close()


def _pre_matchers(options: Any, lt: Any) -> list[Any]:
    live = wp.LiveSession("m", options, "fp", lt, wp.WorkerProcessConfig())
    return live._build_options().hooks["PreToolUse"]


def test_host_pre_tool_use_fails_closed_on_every_host(live_session: Any) -> None:
    from claude_agent_sdk import ClaudeAgentOptions

    from scigent.delegation.fanout_gate import PRE_TOOL_USE_HOOK_TIMEOUT_S

    (wave1,) = _pre_matchers(ClaudeAgentOptions(), live_session.lt)
    assert wave1.timeout == PRE_TOOL_USE_HOOK_TIMEOUT_S and wave1.on_failure == "block"
    (q11,) = _pre_matchers(ClaudeAgentOptions(agents={"scigent-x": object()}), live_session.lt)  # type: ignore[dict-item]
    assert q11.timeout == PRE_TOOL_USE_HOOK_TIMEOUT_S and q11.on_failure == "block"


def test_late_callback_against_a_closed_binding_is_refused(live_session: Any) -> None:
    binding = wp.TurnBinding()
    live_session._install(binding)
    live_session._tool_gen["t1"] = binding.gen
    assert live_session.lt.call(live_session.resolve_binding("t1")) is binding
    binding.closed = True  # the turn's ResultMessage arrived; the binding is not replaced yet
    assert live_session.lt.call(live_session.resolve_binding("t1")) is None


def test_subagent_tool_ids_are_the_routers_and_never_reach_the_host_binding(
    live_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    import scigent.model.providers.claude_code as cc

    live_session.agent_router = _Router(resolve=None)  # the child was forgotten / stopped
    live_session._install(wp.TurnBinding())
    msg = AssistantMessage(content=[ToolUseBlock(id="T-sub", name="mcp__scigent_tools__x", input={})], model="m",
                           parent_tool_use_id="P")  # fmt: skip
    live_session.lt.call(live_session._register_tool_ids(msg))
    assert "T-sub" not in live_session._tool_gen and live_session.is_router_tool_use("T-sub")

    host_binding = SimpleNamespace(deny_all_tools=False, scratch={"ws": object()})

    async def resolve_binding(tid: str | None, **_: Any) -> Any:
        return host_binding  # what the wave-2 fall-through would have used

    monkeypatch.setattr(live_session, "resolve_binding", resolve_binding)
    monkeypatch.setattr(wp, "current_manager", lambda: SimpleNamespace(get=lambda key: live_session))
    monkeypatch.setattr(cc, "_live_dispatch_context", lambda b, tid: ("HOST", tid))
    resolve = cc._live_dispatch_resolver("k")
    assert asyncio.run(resolve("T-sub", "x")) is None  # refused, never the host's identity
    assert asyncio.run(resolve("T-host", "x")) == ("HOST", "T-host")


def test_stop_while_a_turn_waits_is_latched_and_nothing_is_written(live_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []

    async def noop(*a: Any, **k: Any) -> None:
        return None

    async def write(prompt: str) -> None:
        written.append(prompt)

    monkeypatch.setattr(live_session, "_stop_bg_reader", noop)
    monkeypatch.setattr(live_session, "ensure_ready", noop)
    monkeypatch.setattr(live_session, "_write", write)

    async def scenario() -> Any:
        await live_session.op_lock.acquire()  # e.g. a spawn / the sweeper holds the session
        turn = asyncio.ensure_future(live_session.turn("hello", wp.TurnBinding()))
        await asyncio.sleep(0.05)
        assert await live_session.interrupt() is True  # latched, not dropped
        live_session.op_lock.release()
        return await turn

    result = live_session.lt.call(scenario(), 10)
    assert result.interrupted and result.result is None and written == []
    assert live_session._pending_interrupt is False and live_session._turns_waiting == 0
    assert live_session.lt.call(live_session.interrupt()) is False  # nothing running, nothing waiting


def test_sweeper_finds_a_dead_idle_host_with_live_in_host_children(bare_manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    lost: list[tuple[str, str]] = []
    bare_manager.add_release_listener(lambda key, reason: lost.append((key, reason)))
    live = bare_manager._get_or_create("k", SimpleNamespace(model=None, resume=None, session_id=None), "fp")

    class _DeadClient:
        async def disconnect(self) -> None:
            return None

    live.client, live.state = _DeadClient(), wp.SessionState.IDLE
    live.agent_router = _Router(live=1)
    monkeypatch.setattr(live, "alive", lambda: False)
    assert not bare_manager._evictable(live)  # children keep it from eviction...
    assert bare_manager.sweep(10) == {"k": "dead"}  # ...but not from the liveness check
    deadline = time.monotonic() + 5  # the lost listener runs off the loop
    while not lost and time.monotonic() < deadline:
        time.sleep(0.02)
    assert lost == [("k", "fanout_process_lost")] and live.client is None


def test_cache_release_keeps_a_host_with_live_in_host_children(bare_manager: Any) -> None:
    released: list[str] = []
    bare_manager.add_release_listener(lambda key, reason: released.append(reason))
    live = bare_manager._get_or_create("k", SimpleNamespace(model=None, resume=None, session_id=None), "fp")
    live.agent_router = _Router(live=1)
    assert bare_manager.release("k", if_idle_only=True) is False
    assert bare_manager.get("k") is live and released == []
    live.agent_router.live = 0
    assert bare_manager.release("k", if_idle_only=True) is True and released == ["fanout_stopped"]


def test_host_weight_release_is_test_and_set_and_spares_pinned(bare_manager: Any) -> None:
    events: list[str] = []
    bare_manager.capacity = SimpleNamespace(acquire=lambda w: events.append("acq"), release=lambda w: events.append("rel"))
    live = bare_manager._get_or_create("k", SimpleNamespace(model=None, resume=None, session_id=None), "fp")
    bare_manager._admit(live)
    bare_manager._admit(live)
    assert events == ["acq"] and live.holds_weight
    live.pinned = 1  # a turn is about to spawn on it
    bare_manager._unadmit(live, only_if_gone=True)
    assert events == ["acq"] and live.holds_weight
    live.pinned = 0
    bare_manager._unadmit(live, only_if_gone=True)
    bare_manager._unadmit(live)
    assert events == ["acq", "rel"] and not live.holds_weight


def test_in_host_spend_offsets_the_hosts_turn_delta(live_session: Any) -> None:
    import scigent.model.providers.claude_code as cc

    live_session.add_in_host_spend(0.30)
    assert live_session.consume_in_host_spend(0.10) == pytest.approx(0.10)  # the rest waits
    ws = cc.WorkerSession.__new__(cc.WorkerSession)
    ws.session_id = "sdk-1"
    ws._options = SimpleNamespace(resume=None, extra_args={}, model="claude-haiku-4-5")
    ws._prompt_digest = "d"
    ws._cost_offset = live_session.consume_in_host_spend
    ledger = cc._SdkSessionLedger()
    old = cc._SESSION_LEDGER
    cc._SESSION_LEDGER = ledger
    try:
        from scigent.model.providers.base import ProviderUsage

        cost, _, _ = ws._account_turn(
            cumulative_cost=1.0, cumulative_model_usage=None, usage=ProviderUsage(input_tokens=1), terminal_reason=None
        )
    finally:
        cc._SESSION_LEDGER = old
    assert cost == pytest.approx(1.0 - 0.20)  # host spend = delta minus the in-host children
    assert live_session.consume_in_host_spend(5.0) == 0.0


def test_legacy_child_with_capacity_only_never_takes_a_second_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.model.providers.claude_code as cc
    from scigent.delegation import spawn
    from scigent.runtime import capacity

    kinds: list[str] = []

    class _Sem:
        def acquire(self, weight: float, *, kind: str, label: str = "") -> Any:
            kinds.append(kind)
            return SimpleNamespace(release=lambda: None)

    monkeypatch.setattr(
        capacity, "get_capacity_manager", lambda cfg=None: SimpleNamespace(semaphore=_Sem(), ephemeral_weight_mb=lambda: 1.0)
    )
    config = SimpleNamespace(persistent_sessions=False, capacity_manager=True)

    def body(**_: Any) -> dict[str, Any]:
        assert wp.LIVE_SESSION_ELIGIBLE.get() is True  # persistent off: untouched
        assert cc._acquire_oneshot_permit(True) is None  # rides the child's permit
        return {"ok": True}

    assert spawn._scoped_legacy_child(body)(config=config) == {"ok": True}
    assert kinds == ["legacy_child"] and wp.HOLDS_CHILD_PERMIT.get() is False


def test_fanout_child_dispatch_ctx_publishes_the_childs_values() -> None:
    from scigent.delegation import spawn
    from scigent.kernel.agent import ScigentAgent
    from scigent.kernel.session_context import active_session_id

    cancel = object()
    spawn.set_parent_context(parent_session_id="HOST", parent_tools=["host-tool"], cancel_event="host-cancel")

    class _Child:
        session_id = "CHILD"
        _skill_scope = None

        def publish_worker_dispatch_context(self) -> None:
            spawn.set_parent_context(parent_session_id=self.session_id, parent_tools=[], cancel_event=cancel)

    ctx = spawn._child_dispatch_ctx("CHILD", _Child())
    parent = ctx.run(spawn._resolve_parent_context)
    assert parent["parent_session_id"] == "CHILD" and parent["cancel_event"] is cancel
    assert ctx.run(active_session_id.get) == "CHILD"
    assert spawn._resolve_parent_context()["parent_session_id"] == "HOST"  # the host's own ctx untouched
    # One home: the kernel's per-send publish is the method the fan-out path reuses.
    src = inspect.getsource(ScigentAgent._call_llm)
    assert "self.publish_worker_dispatch_context()" in src and "set_parent_context(" not in src


def test_gate_denies_agent_with_extra_input_keys() -> None:
    from scigent.delegation.fanout_gate import AGENT_INPUT_KEYS, DENY_AGENT_EXTRA_INPUT, FanoutGate

    gate = FanoutGate.__new__(FanoutGate)
    gate._policy = "coordinator"
    recorded: list[Any] = []
    gate._record = lambda tid, verdict: recorded.append(verdict)  # type: ignore[method-assign]
    out = gate._dispatch_agent({}, "P0", {"prompt": "BRIEF:b0", "model": "opus"})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == DENY_AGENT_EXTRA_INPUT
    assert AGENT_INPUT_KEYS == {"subagent_type", "prompt", "description", "run_in_background"}


def test_graceful_teardown_reaps_the_windows_job(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    tree = SimpleNamespace(job=123, kill=lambda timeout_s: calls.append("kill"), close=lambda: calls.append("close"))
    monkeypatch.setattr(wp.proc_tree, "IS_WINDOWS", True)
    wp._reap_after_exit(tree)
    monkeypatch.setattr(wp.proc_tree, "IS_WINDOWS", False)
    wp._reap_after_exit(tree)
    assert calls == ["kill", "close"]
