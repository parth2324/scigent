"""Q-11 join seams without a CLI (WAVE2_INTERFACES.md §6): the host server serves in-host children's
tools but never to the host's own turn, definitions are snapshotted per host process, a swept
router never detaches its successor, and a stale ``InHostDelegates`` is replaced."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from support.host_persistent import Spec

import scigent.model.providers.claude_code as cc
from scigent.delegation import fanout
from scigent.model.providers import worker_process as wp


def _spec(name: str) -> Spec:
    return Spec(
        name=name, description=name, input_schema={"type": "object", "properties": {}}, func=lambda a: json.dumps({})
    )


def _decision(out: dict[str, Any]) -> str | None:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision")


@pytest.fixture
def live_session() -> Any:
    lt = wp.LoopThread("q11-unit")
    live = wp.LiveSession(
        "k",
        SimpleNamespace(model=None, resume=None, session_id=None),
        "fp",
        lt,
        wp.WorkerProcessConfig(tool_id_wait_s=0.05),
    )
    yield live
    lt.stop()


def test_child_only_mcp_tools_are_denied_on_the_host_main_thread(live_session: Any) -> None:
    live_session.host_denied_mcp = frozenset({"mcp__scigent_tools__pubmed"})
    out = live_session.lt.call(live_session._hook_pre_tool_use({"tool_name": "mcp__scigent_tools__pubmed"}, "t1", None))
    assert _decision(out) == "deny"
    # A subagent call is the router's (none attached here → denied as unbound, never the host's gate).
    out = live_session.lt.call(
        live_session._hook_pre_tool_use({"tool_name": "mcp__scigent_tools__pubmed", "agent_id": "a"}, "t2", None)
    )
    assert _decision(out) == "deny"


def test_live_wiring_serves_child_specs_but_the_resolver_refuses_them_to_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiring = cc._LiveWiring(
        "w",
        tool_specs=[_spec("host_tool")],
        child_specs=[_spec("host_tool"), _spec("child_tool")],
        authoritative_session_id="w",
        active_agent_id="",
        with_meta=False,
        with_expand=False,
    )
    assert wiring.tool_names == ["child_tool", "host_tool"]
    assert wiring.child_only == frozenset({"child_tool"})
    assert wiring.child_only_mcp == frozenset({"mcp__scigent_tools__child_tool"})

    child_ctx = object()
    binding = SimpleNamespace(deny_all_tools=False, scratch={"ws": object()})

    class _Router:
        def resolve_dispatch(self, tid: str | None, tool_name: str | None = None) -> Any:
            return child_ctx if tid == "child-call" else None

    class _Live:
        agent_router = _Router()

        async def resolve_binding(self, tid: str | None) -> Any:
            return binding

    monkeypatch.setattr(wp, "current_manager", lambda: SimpleNamespace(get=lambda key: _Live()))
    monkeypatch.setattr(cc, "_live_dispatch_context", lambda b, tid: ("host-ctx", tid))
    resolve = cc._live_dispatch_resolver("w", child_only=wiring.child_only)
    assert asyncio.run(resolve("child-call", "child_tool")) is child_ctx  # router-owned: served
    assert asyncio.run(resolve("host-call", "child_tool")) is None  # the host's turn: refused
    assert asyncio.run(resolve("host-call", "host_tool")) == ("host-ctx", "host-call")


def test_in_host_definitions_are_snapshotted_per_host_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "_IN_HOST_CACHE", type(cc._IN_HOST_CACHE)())
    monkeypatch.setattr(cc, "_HOST_AGENTS_FACTORY", None)
    calls: list[str] = []

    def default(sid: str, parent_tools: Any) -> Any:
        calls.append(sid)
        return {"scigent-x": SimpleNamespace(tools=("Read",), structural_digest=f"d{len(calls)}")}, (_spec("c"),)

    monkeypatch.setattr(cc, "_default_host_agents", default)
    first = cc._in_host_definitions("h", (), refresh=True)
    assert cc._in_host_definitions("h", (), refresh=False) is first and calls == ["h"]  # connected: reuse
    again = cc._in_host_definitions("h", (), refresh=True)  # a spawn is pending: re-snapshot
    assert again is not first and calls == ["h", "h"]


def test_apply_in_host_options_is_inert_with_flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCIGENT_FANOUT_SINGLE", raising=False)
    monkeypatch.setattr(cc, "_in_host_definitions", lambda *a, **k: pytest.fail("definitions built with flags off"))
    options = SimpleNamespace(tools=["Read"], disallowed_tools=["Agent"], env={}, agents=None)
    assert cc._apply_in_host_options(options, None, "h") == (None, [], ())
    assert options.tools == ["Read"] and options.agents is None and options.disallowed_tools == ["Agent"]


def test_a_swept_router_never_detaches_its_successor(live_session: Any) -> None:
    old, new = object(), object()
    live_session.agent_router = new
    assert live_session.detach_agent_router(old) is None and live_session.agent_router is new
    assert live_session.detach_agent_router(new) is new and live_session.agent_router is None


def test_in_host_replaces_delegates_bound_to_a_replaced_live_session() -> None:
    from scigent.config import ScigentConfig

    sessions: dict[str, Any] = {}

    class _Mgr:
        def get(self, key: str) -> Any:
            return sessions.get(key)

    class _Live:
        def __init__(self) -> None:
            self.router: Any = None

        def attach_agent_router(self, router: Any) -> None:
            self.router = router

        def detach_agent_router(self, router: Any = None) -> Any:
            if router is None or self.router is router:
                self.router = None
            return router

    class _Bridge:
        def children(self) -> list[Any]:
            return []

        def sweep(self, reason: str) -> list[str]:
            return []

    from spawn_fanout.spawn_support import FakeDB

    sup = fanout.FanoutSupervisor(
        config=ScigentConfig(),
        manager=_Mgr(),
        capacity=None,
        session_kwargs={"store": FakeDB()},  # type: ignore[arg-type]
    )
    bridge = lambda ih: _Bridge()  # noqa: E731
    sessions["h"] = first_live = _Live()
    ih = fanout.InHostDelegates(
        "h", first_live, timers=sup.timers, bridge_factory=bridge, gate_factory=lambda ih: object()
    )  # type: ignore[arg-type]
    sup._in_host["h"] = ih
    assert sup.in_host("h", create=True) is ih  # same LiveSession: kept
    sessions["h"] = second_live = _Live()
    fresh = sup.in_host("h", create=True)
    assert fresh is not ih and fresh.live is second_live and second_live.router is fresh
    assert first_live.router is None  # the swept one detached itself, from ITS session only
    sup.shutdown()
