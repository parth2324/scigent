"""X3: the fan-out gate admits a child's delegate_* by depth check + capacity admission (no CLI)."""

from __future__ import annotations

import dataclasses

from fanout_gate.gate_support import decision, dispatch_and_start, make_rig, pre, reason

from scigent.delegation.fanout_gate import (
    DENY_DEPTH_LIMIT,
    DENY_HOST_ONLY,
    DENY_NO_CAPACITY,
    DENY_OUT_OF_SCOPE,
    FanoutGate,
)

DELEGATE = "mcp__scigent_tools__delegate_task"
PARALLEL = "mcp__scigent_tools__delegate_parallel"


async def _rig(*, depth: int, max_depth: int = 3, admission=lambda: None, mcp=frozenset({"probe", "delegate_task"})):
    rig = make_rig(("b0",), mcp=mcp)
    rig.gate._max_depth = max_depth  # the ctor reads it from config; pinned here per case
    rig.gate._nested_admission = admission
    sid = next(iter(rig.entries))
    rig.entries[sid] = dataclasses.replace(rig.entries[sid], depth=depth)
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    return rig


async def _verdict(rig, tool: str, tid: str = "T1") -> tuple[str, str | None]:
    out = await rig.gate.pre_tool_use(pre(tool, {"task_brief": "x"}, agent_id="A0", tid=tid), tid, None)
    verdict = decision(out) or ("allow" if out == {} else "unknown")  # {} = no opinion (the CLI flow follows)
    return verdict, (reason(out) if verdict == "deny" else None)


async def test_granted_child_below_the_cap_may_delegate_and_binds_its_dispatch() -> None:
    rig = await _rig(depth=1)
    assert await _verdict(rig, DELEGATE) == ("allow", None)
    # S1: the delegate call resolves to THIS child's DispatchContext (its depth rides that Context).
    dc = rig.gate.resolve_dispatch("T1", "delegate_task")
    assert dc is not None and dc.tool_use_id == "T1"


async def test_depth_cap_denies_at_and_above_max() -> None:
    for depth in (3, 4):
        rig = await _rig(depth=depth, max_depth=3)
        assert await _verdict(rig, DELEGATE) == ("deny", DENY_DEPTH_LIMIT)
    rig = await _rig(depth=2, max_depth=3)
    assert await _verdict(rig, DELEGATE) == ("allow", None)


async def test_invalid_depth_fails_closed() -> None:
    for bad in (0, -1, True, None):
        rig = await _rig(depth=bad)  # type: ignore[arg-type]
        assert await _verdict(rig, DELEGATE) == ("deny", DENY_DEPTH_LIMIT)


async def test_capacity_admission_runs_after_the_depth_check() -> None:
    calls: list[int] = []

    def full() -> str:
        calls.append(1)
        return DENY_NO_CAPACITY

    rig = await _rig(depth=1, admission=full)
    assert await _verdict(rig, DELEGATE) == ("deny", DENY_NO_CAPACITY)
    rig = await _rig(depth=3, admission=full)
    calls.clear()
    assert await _verdict(rig, DELEGATE) == ("deny", DENY_DEPTH_LIMIT)
    assert calls == []  # over the cap: capacity is never consulted


async def test_a_raising_admission_probe_admits() -> None:
    def boom() -> str:
        raise RuntimeError("probe down")

    rig = await _rig(depth=1, admission=boom)
    assert await _verdict(rig, DELEGATE) == ("allow", None)


async def test_ungranted_delegation_tool_is_out_of_scope_and_agent_stays_denied() -> None:
    rig = await _rig(depth=1)
    assert await _verdict(rig, PARALLEL, "T2") == ("deny", DENY_OUT_OF_SCOPE)  # not in this child's grant
    assert await _verdict(rig, "Agent", "T3") == ("deny", DENY_HOST_ONLY)  # nested dispatch only via delegate_*
    assert await _verdict(rig, "mcp__scigent_tools__host_only_probe", "T4") == ("deny", DENY_HOST_ONLY)


def test_gate_default_max_depth_comes_from_config() -> None:
    rig = make_rig(("b0",))
    gate = FanoutGate(
        bridge=rig.bridge, briefs=rig.book, child_entry=rig.entries.get, main_thread_policy="coordinator",
        host_only_tools=frozenset(),
    )  # fmt: skip
    from scigent.config import ScigentConfig

    assert gate._max_depth == ScigentConfig.from_env().max_delegation_depth
