"""Workstream A seams without a CLI: router ``session_key`` gating (flags off = unchanged extra),
the Q-11 agent-router routing rules and fail-closed denials in the LiveSession trampolines, release
listeners, eviction guards, the agents fingerprint digest, boot reconcile, one-shot capacity
permits and the gateway hooks' flags-off no-ops."""

from __future__ import annotations

import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
from claude_agent_sdk import AgentDefinition, PermissionResultAllow

from scigent.model.providers import worker_process as wp
from scigent.model.providers.base import ProviderResponse, ProviderUsage
from scigent.model.providers.claude_code import ClaudeCodeProvider

# ---------------------------------------------------------------------------------------------
# Router: extra["session_key"] (plan 1.4)
# ---------------------------------------------------------------------------------------------


class _CapturingProvider(ClaudeCodeProvider):
    """The real provider's contract (capabilities, vocabulary, live eligibility) with a capturing send."""

    def __init__(self) -> None:
        super().__init__()
        self.extras: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> ProviderResponse:
        self.extras.append(dict(kwargs.get("extra") or {}))
        return ProviderResponse(
            text="ok", thinking=None, tool_calls=[], stop_reason="end_turn", usage=ProviderUsage(), raw={}
        )

    def pricing(self, model: str) -> dict[str, float]:
        from scigent.model.cost import ZERO_PRICING

        return ZERO_PRICING


async def _gate(tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
    return PermissionResultAllow()


def _router_extra(
    monkeypatch: pytest.MonkeyPatch, *, flag: bool, gate: Any = _gate, eligible: bool = True
) -> dict[str, Any]:
    from scigent.config import ScigentConfig
    from scigent.model.router import ModelRouter

    if flag:
        monkeypatch.setenv("SCIGENT_PERSISTENT_SESSIONS", "1")
    else:
        monkeypatch.delenv("SCIGENT_PERSISTENT_SESSIONS", raising=False)
    monkeypatch.setenv("SCIGENT_WORKER_BACKEND", "claude_code")
    router = ModelRouter(config=ScigentConfig.from_env())
    fake = _CapturingProvider()
    router._providers["claude_code"] = fake  # type: ignore[assignment]
    token = wp.LIVE_SESSION_ELIGIBLE.set(eligible)
    try:
        router.send(
            role="worker",
            system="s",
            messages=[{"role": "user", "content": "hi"}],
            can_use_tool=gate,
            session_id="S1",
            active_agent_id="",
        )
    finally:
        wp.LIVE_SESSION_ELIGIBLE.reset(token)
    return fake.extras[-1]


def test_router_flag_off_extra_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    off = _router_extra(monkeypatch, flag=False)
    assert "session_key" not in off
    on = _router_extra(monkeypatch, flag=True)
    assert on.pop("session_key") == "S1"
    assert set(on) == set(off)  # the flag adds exactly one key and nothing else


def test_router_keeps_text_only_and_legacy_children_one_shot(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "session_key" not in _router_extra(monkeypatch, flag=True, gate=None)  # _call_llm_text_only
    assert "session_key" not in _router_extra(monkeypatch, flag=True, eligible=False)  # legacy child thread


# ---------------------------------------------------------------------------------------------
# LiveSession trampolines: the Q-11 router seam (WAVE2 §6.2) and fail-closed denials
# ---------------------------------------------------------------------------------------------


class FakeRouter:
    def __init__(self, live: int = 1) -> None:
        self.live = live
        self.calls: list[tuple[str, Any]] = []
        self.messages: list[Any] = []

    async def pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        self.calls.append(("pre", hook_input.get("tool_name")))
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        self.calls.append(("can", tool_name))
        return PermissionResultAllow()

    async def hook(self, event: str, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        self.calls.append((event, hook_input.get("tool_name")))
        return {}

    def on_message(self, message: Any) -> None:
        self.messages.append(message)

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any:
        return None

    def live_count(self) -> int:
        return self.live


class BoomRouter(FakeRouter):
    async def pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        raise RuntimeError("gate exploded")


@pytest.fixture
def live_session() -> Any:
    lt = wp.LoopThread("unit-host")
    live = wp.LiveSession(
        "k",
        SimpleNamespace(model=None, resume=None, session_id=None),
        "fp",
        lt,
        wp.WorkerProcessConfig(tool_id_wait_s=0.05),
    )
    yield live
    lt.stop()


def _decision(out: dict[str, Any]) -> str | None:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision")


def test_subagent_and_main_thread_agent_go_to_the_router(live_session: Any) -> None:
    router = FakeRouter()
    live_session.attach_agent_router(router)
    call = live_session.lt.call
    out = call(live_session._hook_pre_tool_use({"tool_name": "Read", "agent_id": "a1"}, "t1", None))
    assert _decision(out) == "allow"
    out = call(live_session._hook_pre_tool_use({"tool_name": "Agent"}, "t2", None))
    assert _decision(out) == "allow"
    call(live_session._can_use_tool("Bash", {}, SimpleNamespace(tool_use_id="t3", agent_id="a1")))
    call(live_session._hook_post_tool_use({"tool_name": "Read", "agent_id": "a1"}, "t1", None))
    assert router.calls == [("pre", "Read"), ("pre", "Agent"), ("can", "Bash"), ("PostToolUse", "Read")]
    # A main-thread non-Agent call is the turn binding's: with no turn it is denied, never routed.
    out = call(live_session._hook_pre_tool_use({"tool_name": "mcp__scigent_tools__x"}, "t4", None))
    assert _decision(out) == "deny" and len(router.calls) == 4


def test_fail_closed_without_or_with_a_broken_router(live_session: Any) -> None:
    call = live_session.lt.call
    # No router: main-thread Agent is never dispatched.
    assert _decision(call(live_session._hook_pre_tool_use({"tool_name": "Agent"}, "t1", None))) == "deny"
    # Q-11 widened tools: the host has no CLI tool of its own, so every main-thread one (incl. S5
    # SendMessage/TaskStop) is denied.
    live_session.host_builtins = frozenset()
    for name in ("Bash", "SendMessage", "TaskStop"):
        assert _decision(call(live_session._hook_pre_tool_use({"tool_name": name}, "t2", None))) == "deny"
    # ... and a subagent call with no router attached.
    assert (
        _decision(call(live_session._hook_pre_tool_use({"tool_name": "Read", "agent_id": "x"}, "t3", None))) == "deny"
    )
    # A raising router denies.
    live_session.attach_agent_router(BoomRouter())
    assert (
        _decision(call(live_session._hook_pre_tool_use({"tool_name": "Read", "agent_id": "x"}, "t4", None))) == "deny"
    )


def test_delegate_messages_are_fed_to_the_router(live_session: Any) -> None:
    from claude_agent_sdk import AssistantMessage, SystemMessage, TextBlock

    router = FakeRouter()
    live_session.attach_agent_router(router)
    sub = AssistantMessage(content=[TextBlock("child")], model="m", parent_tool_use_id="P1")
    task = SystemMessage(subtype="task_started", data={"task_id": "x"})
    main = AssistantMessage(content=[TextBlock("host")], model="m", parent_tool_use_id=None)
    assert live_session._feed_router(sub) and live_session._feed_router(task)
    assert not live_session._feed_router(main)
    assert router.messages == [sub, task]


# ---------------------------------------------------------------------------------------------
# Manager: release listeners, eviction guard, agents fingerprint, process recorder
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def bare_manager() -> Any:
    mgr = wp.WorkerProcessManager(wp.WorkerProcessConfig(sweep_interval_s=None))
    yield mgr
    mgr.close()


def test_release_fires_listeners_and_detaches_the_router(bare_manager: Any) -> None:
    seen: list[tuple[str, str]] = []
    bare_manager.add_release_listener(lambda key, reason: seen.append((key, reason)))
    live = bare_manager._get_or_create("k", SimpleNamespace(model=None, resume=None, session_id=None), "fp")
    live.attach_agent_router(FakeRouter(live=0))
    bare_manager.release("k")
    assert seen == [("k", "fanout_stopped")] and live.agent_router is None


def test_hosts_with_live_in_host_children_are_never_evictable(bare_manager: Any) -> None:
    live = bare_manager._get_or_create("k", SimpleNamespace(model=None, resume=None, session_id=None), "fp")
    live.client, live.state = object(), wp.SessionState.IDLE
    try:
        assert bare_manager._evictable(live)
        router = FakeRouter(live=2)
        live.agent_router = router
        assert not bare_manager._evictable(live)
        router.live = 0
        assert bare_manager._evictable(live)
    finally:
        live.client = None


def test_release_live_session_never_creates_a_manager() -> None:
    wp.shutdown_manager()
    wp.release_live_session("nobody")
    assert wp.current_manager() is None


def test_agents_fingerprint_ignores_prompt_bodies() -> None:
    def opts(prompt: str, tools: list[str]) -> Any:
        return SimpleNamespace(agents={"scigent-a": AgentDefinition(description="d", prompt=prompt, tools=tools)})

    base = wp.options_fingerprint(opts("memory v1", ["Read"]))
    assert wp.options_fingerprint(opts("memory v2 with new findings", ["Read"])) == base
    assert wp.options_fingerprint(opts("memory v1", ["Read", "Bash"])) != base
    assert wp.options_fingerprint(SimpleNamespace(agents=None)) == wp.options_fingerprint(SimpleNamespace())


def test_boot_reconcile_kills_only_matching_orphans() -> None:
    procs = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) for _ in range(2)]
    try:
        ct = [psutil.Process(p.pid).create_time() for p in procs]
        updates: list[tuple[int, str]] = []
        rows = [
            {"id": 1, "pid": procs[0].pid, "create_time": ct[0]},
            {"id": 2, "pid": procs[1].pid, "create_time": ct[1] - 1000.0},  # PID reused: not ours
        ]
        db = SimpleNamespace(
            live_worker_processes=lambda *, exclude_generation: rows if exclude_generation == "g2" else [],
            update_worker_process=lambda row_id, *, state, sdk_session_id=None: updates.append((row_id, state)),
        )
        assert wp.reconcile_orphaned_worker_processes(db, owner_generation="g2") == 1
        procs[0].wait(10)
        assert procs[0].returncode is not None and procs[1].poll() is None
        assert updates == [(1, "reaped"), (2, "gone")]
        assert wp.reconcile_orphaned_worker_processes(SimpleNamespace(), owner_generation="g2") == 0  # pre-wave-2 DB
    finally:
        for p in procs:
            p.kill()
            p.wait(10)


def test_state_db_recorder_is_duck_typed() -> None:
    rec = wp.StateDBProcessRecorder(SimpleNamespace(), owner_generation="g")
    live = SimpleNamespace(pid=123, session_key="k", sdk_sid=None, process_row_id=None)
    rec.on_spawn(live)  # no wave-2 API on the DB: a no-op
    rec.on_exit(live, "closed")
    calls: list[Any] = []
    db = SimpleNamespace(
        record_worker_process=lambda **kw: calls.append(("rec", kw["kind"], kw["pid"])) or 7,
        update_worker_process=lambda row_id, **kw: calls.append(("upd", row_id, kw["state"])),
    )
    rec = wp.StateDBProcessRecorder(db, owner_generation="g")
    live.pid = psutil.Process().pid
    rec.on_spawn(live)
    rec.on_exit(live, "closed")
    assert calls == [("rec", "host", live.pid), ("upd", 7, "closed")] and live.process_row_id is None


# ---------------------------------------------------------------------------------------------
# Capacity (plan 2.3): one-shot permits
# ---------------------------------------------------------------------------------------------


def test_oneshot_permit_only_with_the_capacity_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.model.providers.claude_code as cc
    from scigent.runtime import capacity

    acquired: list[tuple[float, str]] = []

    class _Sem:
        def acquire(self, weight: float, *, kind: str, label: str = "") -> Any:
            acquired.append((weight, kind))
            return SimpleNamespace(release=lambda: acquired.append((-weight, kind)))

    fake = SimpleNamespace(semaphore=_Sem(), ephemeral_weight_mb=lambda: 155.0)
    monkeypatch.setattr(capacity, "get_capacity_manager", lambda cfg=None: fake)
    monkeypatch.delenv("SCIGENT_CAPACITY_MANAGER", raising=False)
    assert cc._acquire_oneshot_permit() is None and acquired == []
    monkeypatch.setenv("SCIGENT_CAPACITY_MANAGER", "1")
    permit = cc._acquire_oneshot_permit()
    permit.release()
    assert acquired == [(155.0, "oneshot"), (-155.0, "oneshot")]
    token = wp.HOLDS_CHILD_PERMIT.set(True)  # inside a legacy child: its own permit covers it
    try:
        assert cc._acquire_oneshot_permit() is None
    finally:
        wp.HOLDS_CHILD_PERMIT.reset(token)
    # The router's config is the single source when it threads the flag (``extra``): env is ignored.
    assert cc._acquire_oneshot_permit(False) is None
    monkeypatch.delenv("SCIGENT_CAPACITY_MANAGER", raising=False)
    cc._acquire_oneshot_permit(True).release()
    assert acquired[-2:] == [(155.0, "oneshot"), (-155.0, "oneshot")]


# ---------------------------------------------------------------------------------------------
# Gateway hooks: flags off = no manager, no supervisor, no lock
# ---------------------------------------------------------------------------------------------


def test_gateway_hooks_are_no_ops_with_flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import fanout
    from scigent.gateway.runner import ScigentGateway

    wp.shutdown_manager()
    assert fanout.current_fanout_supervisor() is None

    def _no_lock(session_id: str) -> Any:
        raise AssertionError("the epilogue took lock_for with no supervisor")

    ScigentGateway._release_live_session("s1")
    ScigentGateway._fanout_turn_epilogue(SimpleNamespace(lock_for=_no_lock), "s1")  # type: ignore[arg-type]
    assert ScigentGateway._interrupt_live_session("s1") is False
    cfg = SimpleNamespace(persistent_sessions=False, fanout_mode="legacy", session_resume_after_restart=False)
    gw = SimpleNamespace(config=cfg, _state_db=SimpleNamespace())
    ScigentGateway._wire_worker_processes(gw, "g1")  # type: ignore[arg-type]
    resumable = SimpleNamespace(_worker_contract=SimpleNamespace(supports_session_resume=True))
    ScigentGateway._offer_user_resume(gw, "s1", resumable)  # type: ignore[arg-type]
    assert wp.current_manager() is None and wp.take_user_resume("s1") is None


def test_user_resume_is_offered_only_for_a_cold_user_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.gateway.runner import ScigentGateway

    wp.shutdown_manager()
    cfg = SimpleNamespace(persistent_sessions=True, session_resume_after_restart=True)
    gw = SimpleNamespace(config=cfg, _worker_live_sessions=lambda: wp)
    resumable = SimpleNamespace(supports_session_resume=True)
    hot = SimpleNamespace(_worker_contract=resumable, _worker_session_live=True, _worker_sdk_session_id="sid-1")
    cold = SimpleNamespace(_worker_contract=resumable, _worker_session_live=False, _worker_sdk_session_id="sid-1")
    ScigentGateway._offer_user_resume(gw, "s1", hot)  # type: ignore[arg-type]
    assert wp.take_user_resume("s1") is None
    ScigentGateway._offer_user_resume(gw, "s1", cold)  # type: ignore[arg-type]
    assert wp.take_user_resume("s1") == "sid-1" and wp.take_user_resume("s1") is None
    time.sleep(0)


def test_user_resume_follows_the_provider_contract_not_a_backend_name() -> None:
    """X1: a cold turn is offered a resume only when the worker provider declares
    ``supports_session_resume``; the live-session manager comes from the provider hook."""
    from scigent.gateway.runner import ScigentGateway

    wp.shutdown_manager()
    cfg = SimpleNamespace(persistent_sessions=True, session_resume_after_restart=True)
    gw = SimpleNamespace(config=cfg, _worker_live_sessions=lambda: wp)
    no_resume = SimpleNamespace(supports_session_resume=False)
    cold = SimpleNamespace(_worker_contract=no_resume, _worker_session_live=False, _worker_sdk_session_id="sid-2")
    ScigentGateway._offer_user_resume(gw, "s2", cold)  # type: ignore[arg-type]
    legacy = SimpleNamespace(_worker_backend="claude_code", _worker_session_live=False, _worker_sdk_session_id="sid-2")
    ScigentGateway._offer_user_resume(gw, "s2", legacy)  # type: ignore[arg-type]
    assert wp.take_user_resume("s2") is None
    # A provider without a live-session manager: nothing to offer, nothing raised.
    resumable = SimpleNamespace(
        _worker_contract=SimpleNamespace(supports_session_resume=True),
        _worker_session_live=False,
        _worker_sdk_session_id="sid-2",
    )
    ScigentGateway._offer_user_resume(SimpleNamespace(config=cfg, _worker_live_sessions=lambda: None), "s2", resumable)  # type: ignore[arg-type]
    assert wp.take_user_resume("s2") is None


def test_worker_live_sessions_comes_from_the_worker_provider_hook() -> None:
    from scigent.gateway.runner import ScigentGateway

    manager = object()
    provider = SimpleNamespace(live_session_manager=lambda: manager)
    gw = SimpleNamespace(_router=SimpleNamespace(resolve=lambda role: (provider, "m")))
    assert ScigentGateway._worker_live_sessions(gw) is manager  # type: ignore[arg-type]
    bare = SimpleNamespace(_router=SimpleNamespace(resolve=lambda role: (SimpleNamespace(), "m")))
    assert ScigentGateway._worker_live_sessions(bare) is None  # type: ignore[arg-type]
    assert ScigentGateway._worker_live_sessions(SimpleNamespace(_router=None)) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------------------------
# Live wiring: rebuilt at every connect (stale ToolSpec callables never survive a process)
# ---------------------------------------------------------------------------------------------


def test_live_wiring_is_rebuilt_when_no_process_is_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same session key + same tool names but new ToolSpec callables (e.g. an agent rebuilt after
    eviction): a connecting turn (``refresh``) must not reuse the earlier process's server, whose
    tools close over the old callables. A connected process keeps its server."""
    from support.host_persistent import Spec

    import scigent.model.providers.claude_code as cc

    monkeypatch.setattr(cc, "_WIRING", type(cc._WIRING)())
    schema = {"type": "object", "properties": {}}

    def wire(func: Any, *, refresh: bool) -> Any:
        return cc._live_wiring(
            "wiring-key",
            refresh=refresh,
            tool_specs=[Spec(name="t", description="d", input_schema=schema, func=func)],
            authoritative_session_id="s",
            active_agent_id="",
            with_meta=False,
            with_expand=False,
        )

    first = wire(lambda **_: "old", refresh=True)
    assert wire(lambda **_: "old-again", refresh=False) is first  # connected: same server
    rebuilt = wire(lambda **_: "new", refresh=True)
    assert rebuilt is not first and cc._WIRING["wiring-key"] is rebuilt
    assert rebuilt.tool_names == first.tool_names  # same advertised surface -> same fingerprint
