"""Shared helpers for the fan-out gate tests: a BriefBook stand-in and a wired gate factory.

The bridge is the real ``FanoutBridge`` over the in-memory ``FakeStore`` (the StateDB contract
stand-in from ``tests/fanout_bridge``), so every join decision the gate depends on is the real one.
"""

from __future__ import annotations

import contextvars
import threading
from dataclasses import dataclass, field
from typing import Any

from fanout_bridge.bridge_support import FakeStore

from scigent.bio_tools.dispatch_binding import DispatchContext
from scigent.delegation.fanout_bridge import FanoutBridge
from scigent.delegation.fanout_gate import ChildGateEntry, DispatchSpec, FanoutGate
from scigent.kernel.gates import ToolGate

#: A ContextVar the tests publish per child, to prove handlers / gate hops run in the child's Context.
CHILD_MARK: contextvars.ContextVar[str] = contextvars.ContextVar("fanout_gate_test_child_mark", default="")


@dataclass
class FakeBriefBook:
    """``fanout_gate.BriefBook`` with the slot cap and exactly-once claim the real one has."""

    specs: dict[str, DispatchSpec] = field(default_factory=dict)
    slots: int = 99
    claims: dict[str, str] = field(default_factory=dict)
    released: list[tuple[str, str]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def dispatch_spec(self, brief_id: str) -> DispatchSpec | None:
        return self.specs.get(brief_id)

    def claim_dispatch(self, brief_id: str, tool_use_id: str) -> tuple[bool, str]:
        with self._lock:
            holder = self.claims.get(brief_id)
            if holder is not None:
                return (holder == tool_use_id, "" if holder == tool_use_id else f"brief {brief_id} already dispatched")
            if len(self.claims) >= self.slots:
                return False, "no free child slot; wait for a running child to finish"
            self.claims[brief_id] = tool_use_id
            return True, ""

    def release_dispatch(self, brief_id: str, tool_use_id: str) -> None:
        with self._lock:
            if self.claims.get(brief_id) == tool_use_id:
                del self.claims[brief_id]
                self.released.append((brief_id, tool_use_id))


@dataclass
class Rig:
    gate: FanoutGate
    bridge: FanoutBridge
    store: FakeStore
    book: FakeBriefBook
    entries: dict[str, ChildGateEntry]
    audits: list[dict[str, Any]]
    breaches: list[tuple[str, str]]
    events: dict[str, list[dict[str, Any]]]


def child_sid(brief: str) -> str:
    return f"child-{brief}"


def make_rig(
    briefs: tuple[str, ...] = ("b0", "b1"),
    *,
    policy: str = "coordinator",
    builtins: frozenset[str] = frozenset({"Read", "Write", "Bash"}),
    mcp: frozenset[str] = frozenset({"probe"}),
    host_only: frozenset[str] = frozenset({"host_only_probe"}),
    consequential: frozenset[str] = frozenset({"probe"}),
    run_in_background: bool = True,
    seatbelts: dict[str, Any] | None = None,
    tool_gates: dict[str, Any] | None = None,
    decide_budget_s: float = 10.0,
    join_wait_s: float = 0.05,
    slots: int = 99,
) -> Rig:
    store = FakeStore()
    bridge = FanoutBridge(fanout_id="fo-test", parent_session_id="host", store=store, publish=lambda e: True)
    book = FakeBriefBook(slots=slots)
    audits: list[dict[str, Any]] = []
    breaches: list[tuple[str, str]] = []
    entries: dict[str, ChildGateEntry] = {}
    events: dict[str, list[dict[str, Any]]] = {}
    for b in briefs:
        sid = child_sid(b)
        store.mint(sid)
        bridge.register_child(child_session_id=sid, brief_id=b, persona="data_specialist")
        book.specs[b] = DispatchSpec(
            brief_id=b,
            subagent_type="scigent-data_specialist",
            prompt=f"FULL BRIEF for {b}",
            description=f"task {b}",
            run_in_background=run_in_background,
        )
        ctx = contextvars.copy_context()
        ctx.run(CHILD_MARK.set, sid)
        events[sid] = []
        gate_for_child = (tool_gates or {}).get(b) or ToolGate(
            consequential=set(consequential),
            audit=lambda _sid=sid, **kw: audits.append({"child": _sid, **kw}),
            reviewer=None,
        )
        entries[sid] = ChildGateEntry(
            child_session_id=sid,
            brief_id=b,
            tool_gate=gate_for_child,
            allowed_builtin_tools=builtins,
            allowed_mcp_tools=mcp,
            dispatch=DispatchContext(
                session_id=sid,
                active_agent_id="data_specialist",
                tool_use_id=None,
                allowed_tools=mcp,
                tool_cache_resolver=None,
                tool_events=events[sid],
                ctx=ctx,
            ),
            seatbelt=(seatbelts or {}).get(b),
        )
    gate = FanoutGate(
        bridge=bridge,
        briefs=book,
        child_entry=entries.get,
        main_thread_policy=policy,  # type: ignore[arg-type]
        host_only_tools=host_only,
        on_breach=lambda sid, why: breaches.append((sid, why)),
        decide_budget_s=decide_budget_s,
        join_wait_s=join_wait_s,
    )
    return Rig(gate, bridge, store, book, entries, audits, breaches, events)


def pre(
    tool: str, tool_input: dict[str, Any] | None = None, *, agent_id: str | None = None, tid: str = ""
) -> dict[str, Any]:
    inp: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input or {},
        "tool_use_id": tid,
    }
    if agent_id is not None:
        inp["agent_id"] = agent_id
    return inp


def decision(out: dict[str, Any]) -> str | None:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision")


def reason(out: dict[str, Any]) -> str | None:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecisionReason")


class TaskStarted:
    """A ``TaskStartedMessage`` stand-in (the bridge dispatches on the type name)."""

    def __init__(self, task_id: str, tool_use_id: str) -> None:
        self.task_id = task_id
        self.tool_use_id = tool_use_id
        self.description = ""
        self.subtype = "task_started"


TaskStarted.__name__ = "TaskStartedMessage"


class Ctx:
    """A ``ToolPermissionContext`` stand-in."""

    def __init__(self, tool_use_id: str | None, agent_id: str | None) -> None:
        self.tool_use_id = tool_use_id
        self.agent_id = agent_id


async def dispatch_and_start(rig: Rig, brief: str, *, call_id: str, agent_id: str) -> dict[str, Any]:
    """Coordinator ``Agent(BRIEF:<brief>)`` through the gate, then the CLI's TaskStarted join."""
    out = await rig.gate.pre_tool_use(
        pre("Agent", {"prompt": f"BRIEF:{brief}", "description": "x"}, tid=call_id), call_id, None
    )
    rig.bridge.handle_message(TaskStarted(agent_id, call_id))
    return out
