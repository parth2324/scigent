"""X3 deep fan-out in process B: CLI depth env, adopting a nested child into a running B, nested
placement (same B else new B) and the supervisor's bottom-up cascade stop. No CLI process."""

from __future__ import annotations

import dataclasses
from typing import Any

from fanout.fanout_support import CoordinatorTestGate, make_child
from fanout_bridge.bridge_support import FakeStore

from scigent.config import ScigentConfig
from scigent.delegation.depth import CLI_SPAWN_DEPTH_ENV
from scigent.delegation.fanout import (
    CoordinatorState,
    FanoutHandle,
    FanoutRequest,
    FanoutSession,
    FanoutSupervisor,
    FanoutTimers,
)
from scigent.delegation.fanout_bridge import FanoutBridge


def _session(wp_manager: Any, n: int = 2, *, parent_depth: int = 0, store: FakeStore | None = None) -> FanoutSession:
    store = store or FakeStore()
    specs = [make_child(f"b{k}") for k in range(n)]
    for s in specs:
        store.mint(s.child_session_id)
    request = FanoutRequest(
        fanout_id="fo-x3", host_session_id="host", children=specs, mode="fresh", cwd=".", parent_depth=parent_depth
    )
    return FanoutSession(
        request,
        manager=wp_manager,
        capacity=None,
        timers=FanoutTimers(tick_s=0.05),
        bridge_factory=lambda r: FanoutBridge(
            fanout_id=r.fanout_id, parent_session_id=r.host_session_id, store=store, publish=lambda e: True
        ),
        gate_factory=CoordinatorTestGate,
        store=store,
    )


def test_b_env_sets_the_cli_spawn_depth_from_the_one_counter(wp_manager: Any) -> None:
    cap = ScigentConfig.from_env().max_delegation_depth
    assert _session(wp_manager)._env({})[CLI_SPAWN_DEPTH_ENV] == str(cap)
    assert _session(wp_manager, parent_depth=1)._env({})[CLI_SPAWN_DEPTH_ENV] == str(max(1, cap - 1))
    # B always keeps one level for its own dispatch, even at the cap (the gate denies deeper calls).
    assert _session(wp_manager, parent_depth=cap + 4)._env({})[CLI_SPAWN_DEPTH_ENV] == "1"


def _connected(s: FanoutSession) -> FanoutSession:
    """Mark B as connected with the definitions / tools / served specs it registered at connect."""
    s.client = object()
    s._state = CoordinatorState.WAITING
    s._agent_names = frozenset(spec.definition.name for spec in s.request.children)
    s._session_tools_at_start = frozenset({"Agent", "Read"})
    s._served_tool_names = frozenset()
    return s


def test_adopt_registers_a_nested_child_that_b_can_serve(wp_manager: Any) -> None:
    s = _connected(_session(wp_manager))
    # Same definition B registered at connect (e.g. a per-persona definition) -> adoptable.
    nested = dataclasses.replace(make_child("n0"), parent_session_id="child-b0")
    nested = dataclasses.replace(nested, dispatch=dataclasses.replace(nested.dispatch, subagent_type="scigent-worker-b0"))
    s.bridge._store.mint(nested.child_session_id)
    assert s.can_adopt(nested)
    assert s.adopt(nested)
    assert s.owns(nested.child_session_id)
    assert s.bridge.child_by_brief("n0") is not None
    assert "n0" in s._next_wave()  # offered by the next follow-up wave like any queued brief
    assert not s.can_adopt(nested)  # never twice


def test_adopt_refuses_what_b_cannot_serve(wp_manager: Any) -> None:
    s = _session(wp_manager)
    unknown_def = make_child("n1")  # its per-brief definition is not registered in B
    assert not s.can_adopt(unknown_def)  # not connected yet
    s = _connected(s)
    assert not s.can_adopt(unknown_def)
    known = dataclasses.replace(unknown_def, dispatch=dataclasses.replace(unknown_def.dispatch, subagent_type="scigent-worker-b0"))
    assert s.can_adopt(known)
    wider = dataclasses.replace(known, builtin_tools=frozenset({"Read", "Bash"}))
    assert not s.can_adopt(wider)  # Bash is not in B's session tools
    served = dataclasses.replace(known, tool_specs=(type("T", (), {"name": "probe"})(),))
    assert not s.can_adopt(served)  # B's MCP server does not serve 'probe'
    s._finishing = True
    assert not s.can_adopt(known)  # a draining B adopts nothing
    assert not s.adopt(known)


class _Owning:
    """A live B as the supervisor sees it (placement only)."""

    def __init__(self, adoptable: bool) -> None:
        self.fanout_id = "fo-owner"
        self.creation = "fresh"
        self.adoptable = adoptable
        self.adopted: list[str] = []

    def can_adopt(self, spec: Any) -> bool:
        return self.adoptable

    def adopt(self, spec: Any) -> bool:
        self.adopted.append(spec.child_session_id)
        return self.adoptable


def _supervisor(wp_manager: Any) -> FanoutSupervisor:
    return FanoutSupervisor(config=ScigentConfig.from_env(), manager=wp_manager, capacity=None)


def _nested_request() -> FanoutRequest:
    child = dataclasses.replace(make_child("g0"), parent_session_id="child-b0")
    return FanoutRequest(fanout_id="fo-nested", host_session_id="child-b0", children=[child], mode="fresh", cwd=".")


def test_submit_nested_uses_the_delegators_b_when_it_can_adopt(wp_manager: Any) -> None:
    sup = _supervisor(wp_manager)
    owner = _Owning(adoptable=True)
    sup._by_child["child-b0"] = owner  # type: ignore[assignment]
    sup._live[owner.fanout_id] = owner  # type: ignore[assignment]
    sup.submit = lambda request: (_ for _ in ()).throw(AssertionError("must not start a new B"))  # type: ignore[method-assign]
    handle = sup.submit_nested(_nested_request())
    assert handle.fanout_id == "fo-owner" and owner.adopted == ["child-g0"]
    assert [t["status"] for t in handle.tasks] == ["launching"]
    assert sup._by_child["child-g0"] is owner and sup._parent_of["child-g0"] == "child-b0"


def test_submit_nested_starts_a_new_b_when_the_owner_cannot_adopt(wp_manager: Any) -> None:
    sup = _supervisor(wp_manager)
    owner = _Owning(adoptable=False)
    sup._by_child["child-b0"] = owner  # type: ignore[assignment]
    sup._live[owner.fanout_id] = owner  # type: ignore[assignment]
    seen: list[FanoutRequest] = []

    def submit(request: FanoutRequest) -> FanoutHandle:
        seen.append(request)
        return FanoutHandle(fanout_id=request.fanout_id, creation="fresh", tasks=())

    sup.submit = submit  # type: ignore[method-assign]
    assert sup.submit_nested(_nested_request()).fanout_id == "fo-nested"
    assert len(seen) == 1 and owner.adopted == []
    # A delegator with no live B at all (e.g. its B already closed) also gets a new B.
    sup2 = _supervisor(wp_manager)
    sup2.submit = submit  # type: ignore[method-assign]
    sup2.submit_nested(_nested_request())
    assert len(seen) == 2


def test_cascade_stop_is_bottom_up_through_nested_b_children(wp_manager: Any) -> None:
    sup = _supervisor(wp_manager)
    # host -> c1 -> (g1 -> gg1, g2) ; host -> c2
    sup._parent_of.update({"c1": "host", "c2": "host", "g1": "c1", "g2": "c1", "gg1": "g1"})
    assert sup.descendants("c1") == ["gg1", "g1", "g2"]
    assert sup.descendants("host")[-1] in {"c1", "c2"} and sup.descendants("host").index("gg1") < sup.descendants(
        "host"
    ).index("c1")
    stopped: list[str] = []
    sup._stop_one = lambda sid, reason: stopped.append(sid) or True  # type: ignore[method-assign]
    assert sup.stop_child("c1", "fanout_stopped") is True
    assert stopped == ["gg1", "g1", "g2", "c1"]  # every child stopped before its parent


def test_descendants_is_cycle_safe(wp_manager: Any) -> None:
    sup = _supervisor(wp_manager)
    sup._parent_of.update({"a": "b", "b": "a"})
    assert sup.descendants("a") == ["b"]
