"""FanoutGate policy, fail-closed matrix and S1 binding (no CLI; the real bridge over FakeStore)."""

from __future__ import annotations

import asyncio
import random
import time

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from fanout_gate.gate_support import (
    CHILD_MARK,
    Ctx,
    TaskStarted,
    child_sid,
    decision,
    dispatch_and_start,
    make_rig,
    pre,
    reason,
)

from scigent.delegation import fanout_gate as fg
from scigent.delegation.fanout_gate import (
    DENY_COORDINATOR,
    DENY_FORK_NOT_OPTED_IN,
    DENY_GATE_ERROR,
    DENY_HOST_ONLY,
    DENY_MAIN_THREAD_CONTROL,
    DENY_OUT_OF_SCOPE,
    DENY_UNBOUND,
    ToolUseBindingTable,
)

MCP_PROBE = "mcp__scigent_tools__probe"
READ = "mcp__scigent_tools__contract_read"
WRITE = "mcp__scigent_tools__contract_write_file"
BASH = "mcp__scigent_tools__contract_bash"


# -- coordinator main thread -----------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["Read", "Bash", "Write", "Glob", MCP_PROBE, "WebFetch"])
async def test_coordinator_non_agent_calls_are_denied(tool: str) -> None:
    rig = make_rig()
    out = await rig.gate.pre_tool_use(pre(tool, {"file_path": "x"}, tid="T1"), "T1", None)
    assert decision(out) == "deny" and reason(out) == DENY_COORDINATOR
    assert isinstance(await rig.gate.can_use_tool(tool, {}, Ctx("T1", None)), PermissionResultDeny)
    assert rig.gate.resolve_dispatch("T1", "probe") is None


@pytest.mark.parametrize("policy", ["coordinator", "host"])
async def test_task_stop_denied_on_every_main_thread(policy: str) -> None:
    rig = make_rig(policy=policy)
    assert fg.MAIN_THREAD_DENIED_TOOLS == frozenset({"TaskStop"})
    out = await rig.gate.pre_tool_use(pre("TaskStop", {"task_id": "x"}, tid="T1"), "T1", None)
    assert decision(out) == "deny" and reason(out) == DENY_MAIN_THREAD_CONTROL


@pytest.mark.parametrize("policy", ["coordinator", "host"])
async def test_send_message_reaches_a_running_own_child_and_lands_in_its_transcript(policy: str) -> None:
    rig = make_rig(policy=policy)
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    out = await rig.gate.pre_tool_use(
        pre("SendMessage", {"to": "A0", "summary": "golgi", "message": "Also look up golgi."}, tid="T1"), "T1", None
    )
    assert decision(out) == "allow"
    assert isinstance(await rig.gate.can_use_tool("SendMessage", {}, Ctx("T1", None)), PermissionResultAllow)
    assert rig.store.messages[child_sid("b0")][-1] == {"role": "user", "turn_id": 1, "content": "Also look up golgi."}


@pytest.mark.parametrize("policy", ["coordinator", "host"])
@pytest.mark.parametrize(
    "tool_input",
    [
        {"to": "A1", "message": "not started"},
        {"to": "stranger", "message": "not a child"},
        {"to": "*", "message": "broadcast"},
        {"to": "A0", "message": "   "},
        {"to": "A0", "message": {"type": "shutdown_request"}},
        {"message": "no target"},
    ],
)
async def test_send_message_to_anything_but_a_running_own_child_is_denied(policy: str, tool_input: dict) -> None:
    rig = make_rig(policy=policy)
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    before = list(rig.store.messages.get(child_sid("b0"), []))
    out = await rig.gate.pre_tool_use(pre("SendMessage", tool_input, tid="T1"), "T1", None)
    assert decision(out) == "deny" and reason(out) == fg.DENY_RELAY_TARGET
    assert isinstance(await rig.gate.can_use_tool("SendMessage", {}, Ctx("T1", None)), PermissionResultDeny)
    assert rig.store.messages.get(child_sid("b0"), []) == before


async def test_send_message_to_a_finished_child_is_denied() -> None:
    rig = make_rig()
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    rig.bridge.finalize_child(child_sid("b0"), None, "fanout_stopped")
    out = await rig.gate.pre_tool_use(pre("SendMessage", {"to": "A0", "message": "hi"}, tid="T1"), "T1", None)
    assert decision(out) == "deny" and reason(out) == fg.DENY_RELAY_TARGET


async def test_host_policy_leaves_main_thread_tools_to_the_turn_binding() -> None:
    rig = make_rig(policy="host")
    assert await rig.gate.pre_tool_use(pre(BASH, {"command": "ls"}, tid="T1"), "T1", None) == {}
    assert rig.gate.resolve_dispatch("T1", "probe") is None  # A's turn binding serves main-thread MCP


@pytest.mark.parametrize("background", [True, False])
async def test_agent_dispatch_rewrites_to_the_full_brief_with_explicit_background(background: bool) -> None:
    rig = make_rig(run_in_background=background)
    out = await rig.gate.pre_tool_use(
        pre(
            "Agent",
            {"prompt": "BRIEF:b0", "description": "m", "subagent_type": "general-purpose"},
            tid="P0",
        ),
        "P0",
        None,
    )
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["updatedInput"] == {
        "subagent_type": "scigent-data_specialist",
        "prompt": "FULL BRIEF for b0",
        "description": "task b0",
        "run_in_background": background,
    }
    assert rig.bridge.child_by_brief("b0").call_id == "P0"
    assert rig.book.claims == {"b0": "P0"}


async def test_agent_dispatch_with_keys_outside_the_rewrite_is_denied() -> None:
    """``updatedInput`` rewrites exactly the four dispatch keys; whether the CLI REPLACES or MERGES the
    input is not pinned, so any other key (``model``, isolation/permission-style keys) is denied
    rather than trusted to be dropped, and nothing is claimed."""
    from scigent.delegation.fanout_gate import DENY_AGENT_EXTRA_INPUT

    rig = make_rig()
    tool_input = {"prompt": "BRIEF:b0", "description": "m", "subagent_type": "general-purpose", "model": "opus"}
    out = await rig.gate.pre_tool_use(pre("Agent", tool_input, tid="P0"), "P0", None)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == DENY_AGENT_EXTRA_INPUT
    assert rig.book.claims == {} and rig.bridge.child_by_brief("b0").call_id is None


@pytest.mark.parametrize("policy", ["coordinator", "host"])
async def test_agent_with_unknown_or_ambiguous_brief_is_denied(policy: str) -> None:
    rig = make_rig(policy=policy)
    for tid, prompt in (("P1", "BRIEF:nope"), ("P2", "no tag at all"), ("P3", "BRIEF:b0 and BRIEF:b1")):
        out = await rig.gate.pre_tool_use(pre("Agent", {"prompt": prompt}, tid=tid), tid, None)
        assert decision(out) == "deny"
    assert rig.book.claims == {}


async def test_duplicate_dispatch_and_slot_cap_are_denied_and_do_not_bind() -> None:
    rig = make_rig(("b0", "b1"), slots=1)
    assert decision(await rig.gate.pre_tool_use(pre("Agent", {"prompt": "BRIEF:b0"}, tid="P0"), "P0", None)) == "allow"
    dup = await rig.gate.pre_tool_use(pre("Agent", {"prompt": "BRIEF:b0"}, tid="P9"), "P9", None)
    assert decision(dup) == "deny"
    capped = await rig.gate.pre_tool_use(pre("Agent", {"prompt": "BRIEF:b1"}, tid="P1"), "P1", None)
    assert decision(capped) == "deny" and "slot" in reason(capped)
    assert rig.bridge.child_by_brief("b1").call_id is None  # a refused claim never binds the bridge


async def test_bridge_refusal_after_claim_releases_the_claim() -> None:
    rig = make_rig(("b0",))
    rig.bridge.finalize_child(child_sid("b0"), "stopped", "fanout_stopped")
    out = await rig.gate.pre_tool_use(pre("Agent", {"prompt": "BRIEF:b0"}, tid="P0"), "P0", None)
    assert decision(out) == "deny"
    assert rig.book.claims == {} and rig.book.released == [("b0", "P0")]


async def test_fork_subagent_type_needs_the_brief_opt_in() -> None:
    rig = make_rig(("b0", "b1"))
    rig.entries[child_sid("b1")].allow_fork_subagent = True
    out = await rig.gate.pre_tool_use(
        pre("Agent", {"prompt": "BRIEF:b0", "subagent_type": "fork"}, tid="P0"), "P0", None
    )
    assert decision(out) == "deny" and reason(out) == DENY_FORK_NOT_OPTED_IN
    ok = await rig.gate.pre_tool_use(
        pre("Agent", {"prompt": "BRIEF:b1", "subagent_type": "fork"}, tid="P1"), "P1", None
    )
    assert decision(ok) == "allow"


# -- subagents ---------------------------------------------------------------------------------------


async def test_child_calls_of_every_class_are_gated_and_attributed() -> None:
    rig = make_rig(("b0", "b1"))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    await dispatch_and_start(rig, "b1", call_id="P1", agent_id="A1")
    calls = [
        ("A0", "T0r", READ, {"file_path": "d.txt"}),
        ("A0", "T0w", WRITE, {"file_path": "o.txt", "content": "x"}),
        ("A0", "T0m", MCP_PROBE, {"q": 0}),
        ("A1", "T1m", MCP_PROBE, {"q": 1}),
    ]
    for agent, tid, tool, inp in calls:
        assert await rig.gate.pre_tool_use(pre(tool, inp, agent_id=agent, tid=tid), tid, None) == {}
    # S1: each MCP tool_use id resolves to ITS child's DispatchContext, with T stamped.
    dc0, dc1 = rig.gate.resolve_dispatch("T0m", "probe"), rig.gate.resolve_dispatch("T1m", "probe")
    assert (dc0.session_id, dc0.tool_use_id) == (child_sid("b0"), "T0m")
    assert (dc1.session_id, dc1.tool_use_id) == (child_sid("b1"), "T1m")
    assert dc0.ctx.run(CHILD_MARK.get) == child_sid("b0")
    # The name must match the recorded call.
    assert rig.gate.resolve_dispatch("T0r", "probe") is None
    assert rig.gate.resolve_dispatch("T0m", "other") is None
    # Second layer: the full ToolGate.decide runs for the child that owns T, and audits under it.
    assert isinstance(
        await rig.gate.can_use_tool(WRITE, {"file_path": "o.txt"}, Ctx("T0w", "A0")), PermissionResultAllow
    )
    assert isinstance(await rig.gate.can_use_tool(MCP_PROBE, {"q": 1}, Ctx("T1m", "A1")), PermissionResultAllow)
    assert [(a["child"], a["tool_name"]) for a in rig.audits] == [
        (child_sid("b0"), "contract_write_file"),
        (child_sid("b1"), "probe"),
    ]
    # The bridge got the activity beat for every allowed call (open calls per child).
    assert set(rig.bridge.child_by_brief("b0").open_calls) == {"T0r", "T0w", "T0m"}


async def test_out_of_scope_host_only_and_nested_dispatch_are_denied() -> None:
    rig = make_rig(("b0",), mcp=frozenset({"probe", "contract_read"}))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    cases = {
        WRITE: DENY_OUT_OF_SCOPE,
        "Read": DENY_OUT_OF_SCOPE,  # no native CLI tool is ever in a child's scope
        "mcp__scigent_tools__analyze": DENY_OUT_OF_SCOPE,
        "mcp__other_server__x": DENY_OUT_OF_SCOPE,
        # X3: no longer a blanket one-level deny; a child without the depth grant is simply out of scope.
        "mcp__scigent_tools__delegate_task": DENY_OUT_OF_SCOPE,
        "mcp__scigent_tools__host_only_probe": DENY_HOST_ONLY,
        "Agent": DENY_HOST_ONLY,
        "SendMessage": DENY_HOST_ONLY,
    }
    for k, (tool, why) in enumerate(cases.items()):
        out = await rig.gate.pre_tool_use(pre(tool, {}, agent_id="A0", tid=f"T{k}"), f"T{k}", None)
        assert (decision(out), reason(out)) == ("deny", why), tool


async def test_cheap_layers_deny_in_pre_tool_use_without_auditing() -> None:
    """S1c: PreToolUse runs the ToolGate's cheap layers, without auditing."""
    rig = make_rig(("b0",))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    soul = await rig.gate.pre_tool_use(
        pre(MCP_PROBE, {"method": "single cell wilcoxon"}, agent_id="A0", tid="T2"), "T2", None
    )
    assert decision(soul) == "deny" and "Soul violation" in reason(soul)
    assert rig.audits == []  # cheap_decide is side-effect free; the one audited verdict is can_use_tool's
    assert rig.gate.resolve_dispatch("T2", "probe") is None
    assert isinstance(await rig.gate.can_use_tool(MCP_PROBE, {}, Ctx("T2", "A0")), PermissionResultDeny)


async def test_seatbelt_breach_denies_and_reports() -> None:
    rig = make_rig(("b0",), seatbelts={"b0": lambda: "child deadline passed"})
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    out = await rig.gate.pre_tool_use(pre(READ, {"file_path": "x"}, agent_id="A0", tid="T1"), "T1", None)
    assert (decision(out), reason(out)) == ("deny", "child deadline passed")
    assert rig.breaches == [(child_sid("b0"), "child deadline passed")]


# -- fail-closed matrix (§5.C acceptance) -----------------------------------------------------------------


async def test_unknown_tool_use_id_is_denied_everywhere() -> None:
    rig = make_rig(("b0",))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    assert rig.gate.resolve_dispatch("never-seen", "probe") is None
    assert rig.gate.resolve_dispatch(None, "probe") is None
    assert isinstance(await rig.gate.can_use_tool(MCP_PROBE, {}, Ctx("never-seen", "A0")), PermissionResultDeny)
    out = await rig.gate.pre_tool_use(pre(READ, {}, agent_id="A0", tid=""), None, None)
    assert (decision(out), reason(out)) == ("deny", DENY_UNBOUND)


async def test_unbound_agent_is_denied() -> None:
    rig = make_rig(("b0",))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    out = await rig.gate.pre_tool_use(pre(READ, {}, agent_id="STRANGER", tid="T1"), "T1", None)
    assert (decision(out), reason(out)) == ("deny", DENY_UNBOUND)
    # A dispatched-but-not-started child (no TaskStarted yet) is unbound too.
    rig2 = make_rig(("b0",))
    await rig2.gate.pre_tool_use(pre("Agent", {"prompt": "BRIEF:b0"}, tid="P0"), "P0", None)
    out2 = await rig2.gate.pre_tool_use(pre(READ, {}, agent_id="A0", tid="T1"), "T1", None)
    assert decision(out2) == "deny"


async def test_finalized_and_forgotten_children_are_denied() -> None:
    rig = make_rig(("b0", "b1"))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    await dispatch_and_start(rig, "b1", call_id="P1", agent_id="A1")
    assert await rig.gate.pre_tool_use(pre(MCP_PROBE, {}, agent_id="A0", tid="T0"), "T0", None) == {}
    assert await rig.gate.pre_tool_use(pre(MCP_PROBE, {}, agent_id="A1", tid="T1"), "T1", None) == {}
    rig.bridge.finalize_child(child_sid("b0"), "completed", "completion")
    assert rig.gate.resolve_dispatch("T0", "probe") is None  # allowed before, refused once terminal
    assert decision(await rig.gate.pre_tool_use(pre(READ, {}, agent_id="A0", tid="T2"), "T2", None)) == "deny"
    rig.gate.forget(child_sid("b1"))
    assert rig.gate.resolve_dispatch("T1", "probe") is None
    assert rig.gate.bindings.agent_for("T1") is False
    assert decision(await rig.gate.pre_tool_use(pre(READ, {}, agent_id="A1", tid="T3"), "T3", None)) == "deny"


class _Boom:
    def cheap_decide(self, *_a, **_k):
        raise RuntimeError("gate exploded")

    def decide(self, *_a, **_k):
        raise RuntimeError("gate exploded")


class _Slow:
    def cheap_decide(self, *_a, **_k):
        time.sleep(1.0)
        raise AssertionError("should have been abandoned")


async def test_exceptions_and_overruns_deny() -> None:
    rig = make_rig(("b0", "b1"), tool_gates={"b0": _Boom(), "b1": _Slow()}, decide_budget_s=0.2)
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    await dispatch_and_start(rig, "b1", call_id="P1", agent_id="A1")
    boom = await rig.gate.pre_tool_use(pre(READ, {}, agent_id="A0", tid="T0"), "T0", None)
    assert (decision(boom), reason(boom)) == ("deny", DENY_GATE_ERROR)
    t0 = time.monotonic()
    slow = await rig.gate.pre_tool_use(pre(READ, {}, agent_id="A1", tid="T1"), "T1", None)
    assert (decision(slow), reason(slow)) == ("deny", DENY_GATE_ERROR) and time.monotonic() - t0 < 0.9
    # A malformed hook input and a failing child_entry also deny instead of raising.
    assert decision(await rig.gate.pre_tool_use({"tool_name": READ, "agent_id": 7}, "T5", None)) == "deny"
    rig.gate._child_entry = lambda _sid: (_ for _ in ()).throw(RuntimeError("db down"))  # noqa: SLF001
    assert decision(await rig.gate.pre_tool_use(pre(READ, {}, agent_id="A0", tid="T6"), "T6", None)) == "deny"
    assert isinstance(await rig.gate.can_use_tool(READ, {}, Ctx("T6", "A0")), PermissionResultDeny)


async def test_can_use_tool_rechecks_the_recorded_verdict() -> None:
    rig = make_rig(("b0", "b1"))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    await dispatch_and_start(rig, "b1", call_id="P1", agent_id="A1")
    assert await rig.gate.pre_tool_use(pre(WRITE, {"file_path": "a"}, agent_id="A0", tid="T0"), "T0", None) == {}
    # Wrong agent for T, wrong tool for T, or no PreToolUse at all → deny.
    assert isinstance(await rig.gate.can_use_tool(WRITE, {}, Ctx("T0", "A1")), PermissionResultDeny)
    assert isinstance(await rig.gate.can_use_tool(BASH, {}, Ctx("T0", "A0")), PermissionResultDeny)
    assert isinstance(await rig.gate.can_use_tool(WRITE, {}, Ctx("T9", "A0")), PermissionResultDeny)
    assert isinstance(await rig.gate.can_use_tool(WRITE, {"file_path": "a"}, Ctx("T0", "A0")), PermissionResultAllow)


async def test_can_use_tool_runs_decide_in_the_child_context() -> None:
    seen: list[str] = []

    class _Probe:
        def cheap_decide(self, *_a, **_k):
            seen.append(("cheap", CHILD_MARK.get()))
            from scigent.kernel.gates import GateDecision

            return GateDecision(True)

        def decide(self, *_a, **_k):
            seen.append(("full", CHILD_MARK.get()))
            from scigent.kernel.gates import GateDecision

            return GateDecision(False, "reviewer said no")

        def new_skill_batch(self):
            return None

    rig = make_rig(("b0",), tool_gates={"b0": _Probe()})
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    assert await rig.gate.pre_tool_use(pre(WRITE, {}, agent_id="A0", tid="T0"), "T0", None) == {}
    deny = await rig.gate.can_use_tool(WRITE, {}, Ctx("T0", "A0"))
    assert isinstance(deny, PermissionResultDeny) and deny.message == "reviewer said no"
    assert seen == [("cheap", child_sid("b0")), ("full", child_sid("b0"))]


# -- race: interleaved hooks for 8 children x 20 runs (§5.C acceptance) ---------------------------------------


async def test_interleaved_hooks_8_children_x_20_runs_bind_exactly() -> None:
    briefs = tuple(f"b{k}" for k in range(8))
    for run in range(20):
        rng = random.Random(run)
        rig = make_rig(briefs)
        await asyncio.gather(
            *(rig.gate.pre_tool_use(pre("Agent", {"prompt": f"BRIEF:{b}"}, tid=f"P{b}"), f"P{b}", None) for b in briefs)
        )
        order = list(briefs)
        rng.shuffle(order)
        for b in order:
            rig.bridge.handle_message(TaskStarted(f"A{b}", f"P{b}"))
        calls = [(b, n) for b in briefs for n in range(5)]
        rng.shuffle(calls)

        async def one(b: str, n: int) -> tuple[str, str, dict]:
            await asyncio.sleep(rng.random() * 0.002)
            tid = f"T{b}-{n}"
            tool = MCP_PROBE if n % 2 else READ
            return b, tid, await rig.gate.pre_tool_use(pre(tool, {"n": n}, agent_id=f"A{b}", tid=tid), tid, None)

        results = await asyncio.gather(*(one(b, n) for b, n in calls))
        assert all(out == {} for _b, _t, out in results), run
        for b, tid, _out in results:
            n = int(tid.rsplit("-", 1)[1])
            assert rig.gate.bindings.agent_for(tid) == f"A{b}"
            if n % 2:
                assert rig.gate.resolve_dispatch(tid, "probe").session_id == child_sid(b)
        assert rig.bridge.join_errors == []


# -- binding table + session tools ---------------------------------------------------------------------------


def test_binding_table_is_bounded_conflict_poisoning_and_tombstoned() -> None:
    t = ToolUseBindingTable(max_entries=3)
    for k in range(5):
        t.record(f"T{k}", "A")
    assert len(t) == 3 and t.agent_for("T0") is False and t.agent_for("T4") == "A"
    t.record("T4", "B")  # a tool_use id never changes owner
    assert t.agent_for("T4") is False
    t.record("M", None)
    assert t.agent_for("M") is None
    t.forget_agent("A")
    assert t.agent_for("T3") is False
    t.record("T9", "A")  # tombstoned agent
    assert t.agent_for("T9") is False


def test_hook_matchers_fail_closed_on_failure_and_timeout() -> None:
    rig = make_rig(("b0",))
    (matcher,) = rig.gate.hook_matchers()["PreToolUse"]
    assert matcher.on_failure == "block" and matcher.timeout == fg.PRE_TOOL_USE_HOOK_TIMEOUT_S
    assert matcher.hooks == [rig.gate.pre_tool_use]
    assert fg.PRE_TOOL_USE_DECIDE_BUDGET_S < fg.PRE_TOOL_USE_HOOK_TIMEOUT_S


async def test_subagent_assistant_rotates_the_childs_skill_batch_per_generation() -> None:
    rig = make_rig(("b0",))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    batches = rig.gate._batches  # noqa: SLF001 - the per-agent rotation seam itself is under test
    rotations: list[bool] = []
    original = batches.rotate
    batches.rotate = lambda key, gen=None: rotations.append(original(key, gen)) or rotations[-1]

    class Msg:
        def __init__(self, mid: str) -> None:
            self.parent_tool_use_id, self.message_id, self.uuid = "P0", mid, None

    for mid in ("m1", "m1", "m2"):
        rig.gate.on_subagent_assistant(Msg(mid))
    rig.gate.on_subagent_assistant(type("Top", (), {"parent_tool_use_id": None})())
    assert rotations == [True, False, True]


async def test_hook_that_overtakes_task_started_waits_for_the_join() -> None:
    """Control requests are served ahead of the message queue, so a child's first PreToolUse can
    arrive before the reader hands TaskStarted to the bridge: the gate waits (bounded) for the join."""
    rig = make_rig(("b0",), join_wait_s=2.0)
    await rig.gate.pre_tool_use(pre("Agent", {"prompt": "BRIEF:b0"}, tid="P0"), "P0", None)
    pending = asyncio.create_task(rig.gate.pre_tool_use(pre(READ, {}, agent_id="A0", tid="T0"), "T0", None))
    await asyncio.sleep(0.1)
    assert not pending.done()
    rig.bridge.handle_message(TaskStarted("A0", "P0"))
    assert await pending == {}
