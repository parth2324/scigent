"""Fan-out event bridge: Claude Code SDK subagent signals → scigent's delegation contract (plan §3.3).

Process B runs one coordinator CLI whose background
``Agent`` subagents ARE the delegate children. Nothing about a child is visible to scigent except
what the SDK streams back: ``Task*`` system messages, forwarded subagent ``AssistantMessage`` /
``UserMessage`` (``parent_tool_use_id``), and hook callbacks (``SubagentStart/Stop``,
``Pre/PostToolUse`` carrying ``agent_id``). This module turns those signals into the EXISTING
delegation surfaces — the child's ``sessions`` row (``delegate_runtime.fanout_state``, terminal
CAS), its ``messages`` / ``tool_audit`` / ``cost_ledger`` rows, live ``ActivityEvent`` beats, and
exactly one :class:`~scigent.delegation.child_events.ChildFinishedEvent` — so the Agents panel, the
child page, the CLI tree and the agent tools read a fan-out child exactly like a legacy one.

It is a standalone unit: it owns no loop, process or client. The fan-out supervisor (plan 4.1,
``delegation/fanout.py``) feeds it messages and hook inputs and acts on what it returns (hook
outputs, stop requests).

**Id join (deterministic, fail closed).** The anchor is the coordinator's ``Agent`` tool_use id P:

* ``brief_id ↔ P`` — the ``BRIEF:<id>`` tag in the ``Agent`` call's prompt, read from the main-thread
  PreToolUse hook (or the coordinator ``AssistantMessage`` carrying the same block). An unknown or
  already-dispatched brief is denied.
* ``P ↔ task_id`` — ``TaskStartedMessage.tool_use_id`` (also on progress/notification messages).
* ``agent_id ↔ P`` — ``agent_id == task_id`` (verified on CLI 2.1.337, see the recorded fixture),
  cross-checked against a forwarded subagent ``AssistantMessage`` whose tool_use ids T appear in a
  later ``can_use_tool(agent_id, T)`` / PreToolUse, and against ``SubagentStop`` transcript
  metadata (``agent-<id>.meta.json`` ``toolUseId``).
* There is **no** spawn-order fallback. An unbound ``agent_id`` is denied every tool and its
  messages are buffered until bound; one unbound past ``unbound_timeout_s`` is returned by
  :meth:`FanoutBridge.expired_unbound_agents` for the supervisor to ``stop_task``.

**Exactly-once terminal ownership (§3.3.1).** Every terminal source — ``TaskNotification``, a
terminal ``TaskUpdated`` (``killed`` ≡ ``stopped``), a non-blocked ``SubagentStop``, a supervisor
deadline, the B-exit :meth:`FanoutBridge.sweep` — calls :meth:`FanoutBridge.finalize_child`, which
goes through the existing ``finalize_deferred_delegate_outcome`` CAS. Only the CAS winner writes
cost rows and publishes the ``ChildFinishedEvent``; every loser is a no-op.

**Cost (§3.3.2).** A child is priced from its own transcript (per-message ``usage`` × ``model/cost.py``
pricing), written under the child as ``provider=<worker provider>, role='delegate'`` plus the unchanged
``provider='delegation', role='fanout'`` rollup under the host. The coordinator's own spend is
``max(0, Σ Δ total_cost_usd − Σ children's transcript-priced spend)`` (logged by increment) under the host as
``provider=<worker provider>, role='fanout_coordinator'`` (direct spend). After a B crash with no final
``ResultMessage`` :meth:`FanoutBridge.rebuild_coordinator_cost` prices B's own JSONL instead.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from scigent.delegation.query import (
    FANOUT_STOPPED_EXIT_REASONS,
    classify_exit,
)

logger = logging.getLogger(__name__)

#: ``delegate_runtime.backend`` for a fan-out child (plan §3.3 handler row).
FANOUT_BACKEND = "cc_subagent"

#: The brief tag the coordinator prompt puts in every ``Agent`` call (plan §3.2.4).
BRIEF_TAG_RE = re.compile(r"\bBRIEF:([A-Za-z0-9][A-Za-z0-9_.:-]*)")

#: Child state machine (plan §3.2.9), stored in ``delegate_runtime.fanout_state``.
STATE_MINTED = "minted"
STATE_QUEUED = "queued"
STATE_DISPATCHED = "dispatched"
STATE_STARTED = "started"
_STATE_ORDER = {STATE_MINTED: 0, STATE_QUEUED: 1, STATE_DISPATCHED: 2, STATE_STARTED: 3}

#: Plan §3.3 "Fallback: none": an agent with no join after this long is stopped by the supervisor.
UNBOUND_AGENT_TIMEOUT_S = 30.0

#: Terminal SDK task statuses → ``(durable status, exit_reason)``. ``killed`` is TaskUpdated's raw
#: spelling of TaskNotification's ``stopped`` (sdk/types.py ``TERMINAL_TASK_STATUSES``).
_TASK_TERMINAL: dict[str, tuple[str, str]] = {
    "completed": ("completed", "completion"),
    "failed": ("error", "error_subagent_failed"),
    "stopped": ("stopped", "fanout_stopped"),
    "killed": ("stopped", "fanout_stopped"),
}

#: S5: a ``completed`` task whose summary starts like this hit its ``maxTurns`` cap (spike S5, CLI
#: 2.1.337: "NOTE: this agent stopped at its 3-turn limit before finishing. ..."). It lands with the
#: legacy kernel's budget-exhaustion reason, never as a clean ``completion``.
_TURN_LIMIT_RE = re.compile(r"^\s*NOTE: this agent stopped at its\b.*?\bturn limit", re.IGNORECASE | re.DOTALL)
TURN_LIMIT_EXIT_REASON = "budget_exhausted"

#: The durable status a sweep/supervisor reason lands on when ``classify_exit`` alone would not
#: say it: a lost B is ``interrupted`` (recoverable, plan A9), a fan-out stop is ``stopped``.
_REASON_STATUS: dict[str, str] = {"fanout_process_lost": "interrupted"}

#: Cost-ledger identities (plan §3.3.2). The provider of a child / coordinator row is the worker
#: provider that ran process B (:func:`spend_provider`), never a hard-coded name (X1).
CHILD_COST_ROLE = "delegate"
COORDINATOR_COST_ROLE = "fanout_coordinator"
ROLLUP_COST_PROVIDER, ROLLUP_COST_ROLE = "delegation", "fanout"


def spend_provider() -> str:
    """The cost-ledger ``provider`` of fan-out spend: the configured worker provider's name."""
    from scigent.model.providers.registry import configured_worker_provider

    return configured_worker_provider(None)

#: Same fail-closed default the Anthropic provider uses for an unpriced Claude id.
_PRICING_FALLBACK_MODEL = "claude-opus-5"


# ------------------------------------------------------------------------------------------------
# Ports
# ------------------------------------------------------------------------------------------------


class FanoutStore(Protocol):
    """The :class:`~scigent.state.db.StateDB` methods the bridge calls (``get_state_db()`` satisfies it)."""

    def get_session(self, session_id: str) -> dict[str, Any] | None: ...

    def set_delegate_runtime(self, session_id: str, runtime: dict[str, Any]) -> None: ...

    def finalize_deferred_delegate_outcome(
        self,
        session_id: str,
        *,
        expected_status: Any,
        status: str,
        exit_reason: str,
        iterations_used: int | None,
        outbox: Mapping[str, Any] | None = None,
    ) -> bool: ...

    def log_cost(self, **kwargs: Any) -> None: ...

    def append_messages(self, session_id: str, messages: Iterable[Mapping[str, Any]], **kwargs: Any) -> list[int]: ...

    def log_tool_call(self, **kwargs: Any) -> None: ...


class FanoutSink:
    """Live (non-durable) effects. The default does nothing; wave-2 wiring forwards these to
    ``ChildStreams`` (``open`` / ``on_input_consumed`` / deltas / ``release``) and the stop
    registry. Every method is best-effort: a raising sink never breaks the bridge."""

    def child_started(self, child: ChildRecord) -> None:
        """Subagent started: open the child page stream, ack the brief row, register the stop Event."""

    def stream_text(self, child: ChildRecord, text: str) -> None:
        """A subagent text block (``output_text.delta``)."""

    def stream_thinking(self, child: ChildRecord, text: str) -> None:
        """A subagent thinking block."""

    def child_released(self, child: ChildRecord) -> None:
        """Terminal: close the child page stream."""

    def state_changed(self, child: ChildRecord) -> None:
        """``fanout_state`` moved forward (minted → queued → dispatched; ``started`` is
        :meth:`child_started`): push the child's derived panel status (wave 2, plan §3.3 / I4)."""

    def beat(self, child: ChildRecord, tool_name: str, status: str, call_id: str) -> None:
        """A child tool beat (``starting`` / ``done`` / ``error``), already muted when the fan-out is."""

    def message_relayed(self, child: ChildRecord) -> None:
        """A relayed message was written to the child's transcript as a user row."""


# ------------------------------------------------------------------------------------------------
# Records
# ------------------------------------------------------------------------------------------------


@dataclass
class ChildRecord:
    """Bridge-side state for one fan-out child (one brief, one ``sessions`` row)."""

    child_session_id: str
    brief_id: str
    persona: str
    background_task_id: str
    turn_id: int = 1
    user_id_int: int = 1
    brief_row_id: int | None = None
    state: str = STATE_MINTED
    call_id: str | None = None  # P: the coordinator's Agent tool_use id
    agent_id: str | None = None  # == task_id
    agent_type: str | None = None
    tool_use_ids: set[str] = field(default_factory=set)
    open_calls: dict[str, tuple[str, float]] = field(default_factory=dict)  # tool_use_id → (name, t0)
    iterations_used: int = 0
    last_text: str = ""
    transcript_path: str | None = None
    pending_stop_reason: str | None = None
    last_activity: float = 0.0
    finalized: bool = False
    won_terminal: bool = False
    exit_reason: str | None = None
    cost_usd: float = 0.0
    #: True while :meth:`FanoutBridge.finalize_child` is inside the terminal CAS (a concurrent sweep
    #: waits for it, and retries the child when that CAS raised).
    cas_in_flight: bool = False
    #: False for a foreground child: its terminal publishes no ``ChildFinishedEvent``.
    publish: bool = True


@dataclass(frozen=True)
class JoinVerdict:
    """The bridge's answer for a tool call: ``allow`` (with the owning child, None = coordinator)
    or a fail-closed ``deny`` with its reason."""

    allow: bool
    child: ChildRecord | None = None
    reason: str = ""


@dataclass(frozen=True)
class TranscriptCost:
    usd: float
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_create_tokens: int = 0
    model: str = "-"
    messages: int = 0


def _deny_hook(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


# ------------------------------------------------------------------------------------------------
# Transcript pricing (plan §3.3.2 / task 4.11)
# ------------------------------------------------------------------------------------------------


def _pricing_for(model: str) -> dict[str, float]:
    """Per-1M rates for a CLI model id. ``get_model_pricing`` resolves the CLI's bare ids
    (``claude-haiku-4-5``) to their unique dated snapshot; anything else falls back to the
    Anthropic provider's fail-closed fallback (never zero)."""
    from scigent.model.cost import get_model_pricing

    return get_model_pricing(model.split("[", 1)[0], fallback=_PRICING_FALLBACK_MODEL)


def _usage_cost(model: str, usage: Mapping[str, Any]) -> tuple[float, dict[str, int]]:
    from scigent.model.cost import usage_to_usd
    from scigent.model.providers.base import ProviderUsage

    def n(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0

    creation = usage.get("cache_creation")
    one_h = int(creation.get("ephemeral_1h_input_tokens") or 0) if isinstance(creation, Mapping) else 0
    counts = {
        "input_tokens": n("input_tokens"),
        "output_tokens": n("output_tokens"),
        "cache_read_tokens": n("cache_read_input_tokens"),
        "cache_create_tokens": n("cache_creation_input_tokens"),
    }
    provider_usage = ProviderUsage(**counts, cache_create_1h_tokens=one_h)
    return usage_to_usd(provider_usage, _pricing_for(model)), counts


def price_transcript(path: str | Path, *, sidechain: bool | None = None, skip_lines: int = 0) -> TranscriptCost:
    """Price a CLI JSONL transcript from its per-message ``usage``.

    The CLI writes one ``assistant`` record per content block, all repeating the API message's
    ``usage``, so records are de-duplicated by ``message.id`` (last wins). ``<synthetic>`` messages
    (CLI-made, e.g. an API-error notice) carry no billed usage and are skipped. ``sidechain`` filters
    on ``isSidechain`` (B's own JSONL: ``False`` = the coordinator's main thread). A missing or
    unreadable file prices to zero — the caller decides whether that is an error. ``skip_lines``
    ignores that many leading lines (a fork-mode B's copied prefix of A's history, §3.3.2).
    """
    by_message: dict[str, tuple[str, Mapping[str, Any]]] = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return TranscriptCost(usd=0.0)
    for k, line in enumerate(lines):
        if k < skip_lines:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue  # a torn final line from a killed process
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        if sidechain is not None and bool(record.get("isSidechain")) != sidechain:
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        model = str(message.get("model") or "")
        usage = message.get("usage")
        if not model or model.startswith("<") or not isinstance(usage, Mapping):
            continue
        by_message[str(message.get("id") or f"line{k}")] = (model, usage)
    total = TranscriptCost(usd=0.0)
    for model, usage in by_message.values():
        usd, counts = _usage_cost(model, usage)
        total = TranscriptCost(
            usd=total.usd + usd,
            input_tokens=total.input_tokens + counts["input_tokens"],
            output_tokens=total.output_tokens + counts["output_tokens"],
            cache_read_tokens=total.cache_read_tokens + counts["cache_read_tokens"],
            cache_create_tokens=total.cache_create_tokens + counts["cache_create_tokens"],
            model=model if total.model in ("-", model) else "mixed",
            messages=total.messages + 1,
        )
    return total


def subagent_transcript_path(main_transcript_path: str, agent_id: str) -> str:
    """``<B session>.jsonl`` → ``<B session>/subagents/agent-<agent_id>.jsonl`` (CLI 2.1.337 layout).

    Used when no ``SubagentStop`` delivered ``agent_transcript_path`` (failed / killed children)."""
    main = Path(main_transcript_path)
    return str(main.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl")


def _transcript_tool_use_id(agent_transcript_path: str) -> str | None:
    """``toolUseId`` from the subagent's ``.meta.json`` sidecar (None when absent/unreadable)."""
    meta = Path(agent_transcript_path).with_suffix(".meta.json")
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("toolUseId") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


# ------------------------------------------------------------------------------------------------
# SDK block → transcript row helpers
# ------------------------------------------------------------------------------------------------


def _block_dict(block: Any) -> dict[str, Any] | None:
    """An SDK content block as the Anthropic block dict ``messages.content`` persists."""
    name = type(block).__name__
    if name == "TextBlock":
        return {"type": "text", "text": block.text}
    if name == "ToolUseBlock":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    if name == "ToolResultBlock":
        out: dict[str, Any] = {"type": "tool_result", "tool_use_id": block.tool_use_id, "content": block.content}
        if block.is_error:
            out["is_error"] = True
        return out
    if isinstance(block, dict) and block.get("type"):
        return dict(block)
    return None


def _brief_ids_in(tool_input: Mapping[str, Any]) -> list[str]:
    prompt = tool_input.get("prompt")
    return BRIEF_TAG_RE.findall(prompt) if isinstance(prompt, str) else []


def _summary_line(text: str, limit: int = 160) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


# ------------------------------------------------------------------------------------------------
# The bridge
# ------------------------------------------------------------------------------------------------


class FanoutBridge:
    """One fan-out (one process B) under host session ``parent_session_id``. Thread-safe."""

    def __init__(
        self,
        *,
        fanout_id: str,
        parent_session_id: str,
        store: FanoutStore,
        sink: FanoutSink | None = None,
        emit_activity: Callable[[Any], None] | None = None,
        publish: Callable[[Any], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        unbound_timeout_s: float = UNBOUND_AGENT_TIMEOUT_S,
        mode: str = "fresh",
        mute_children: bool = False,
        on_child_cost: Callable[[float], None] | None = None,
    ) -> None:
        """``on_child_cost`` (additive, Q-11): called with every CAS-winning child's transcript-priced
        USD. The in-host delegates pass the host ``LiveSession``'s spend offset, because the host CLI's
        cumulative ``total_cost_usd`` already includes its in-process subagents' spend."""
        self.fanout_id = fanout_id
        self.parent_session_id = parent_session_id
        self.mode = mode
        self._store = store
        self._sink = sink or FanoutSink()
        self._emit_activity = None if mute_children else emit_activity
        self._muted = mute_children
        self._publish = publish
        self._clock = clock
        self._unbound_timeout_s = unbound_timeout_s
        self._on_child_cost = on_child_cost
        self._lock = threading.RLock()
        self._by_brief: dict[str, ChildRecord] = {}
        self._by_call: dict[str, ChildRecord] = {}
        self._by_agent: dict[str, ChildRecord] = {}
        self._call_by_tool_use: dict[str, str] = {}  # subagent tool_use id T → P
        self._unbound_agents: dict[str, float] = {}  # agent_id → first seen
        self._agent_types: dict[str, str] = {}
        self._buffered: dict[str, list[Any]] = {}  # P → messages awaiting the join
        self._main_transcript_path: str | None = None
        # Coordinator cost (§3.3.2): B's cumulative ``total_cost_usd`` per CLI session id, its sum
        # over sids, and what has been logged under the host so far (ledger rows only ever add).
        self._last_total_cost: dict[str, float] = {}
        self._b_total_usd = 0.0
        self._coordinator_logged_usd = 0.0
        #: Fork mode (§3.3.2): B's JSONL starts with the offline copy of A's history (A already paid
        #: for it). ``(file name, lines)`` of that prefix, skipped by :meth:`rebuild_coordinator_cost`.
        self._coordinator_prefix: tuple[str, int] | None = None
        self._outbox_supported: bool | None = None
        self.join_errors: list[str] = []

    # -- registration (the delegate_parallel handler mints the rows, plan task 4.6) --------------

    def register_child(
        self,
        *,
        child_session_id: str,
        brief_id: str,
        persona: str,
        background_task_id: str | None = None,
        brief_row_id: int | None = None,
        turn_id: int = 1,
        user_id_int: int = 1,
        write_state: bool = True,
        publish: bool = True,
    ) -> ChildRecord:
        """Bind a pre-minted child row to its brief id and stamp ``fanout_state='minted'``."""
        with self._lock:
            if brief_id in self._by_brief:
                raise ValueError(f"brief {brief_id!r} already registered on fan-out {self.fanout_id}")
            child = ChildRecord(
                child_session_id=child_session_id,
                brief_id=brief_id,
                persona=persona,
                background_task_id=background_task_id or child_session_id,
                brief_row_id=brief_row_id,
                turn_id=turn_id,
                user_id_int=user_id_int,
                last_activity=self._clock(),
                publish=publish,
            )
            self._by_brief[brief_id] = child
        if write_state:
            self._write_runtime(
                child,
                {"fanout_id": self.fanout_id, "brief_id": brief_id, "backend": FANOUT_BACKEND, "mode": self.mode},
            )
        self._sink_call("state_changed", child)
        return child

    def mark_queued(self, brief_id: str) -> None:
        """The brief waits for a fan-out / child slot (§3.2.9 ``queued``)."""
        child = self._by_brief.get(brief_id)
        if child is not None:
            self._advance(child, STATE_QUEUED)

    def child_by_brief(self, brief_id: str) -> ChildRecord | None:
        return self._by_brief.get(brief_id)

    def children(self) -> list[ChildRecord]:
        with self._lock:
            return list(self._by_brief.values())

    # -- join --------------------------------------------------------------------------------------

    def _bind_dispatch(self, call_id: str, tool_input: Mapping[str, Any]) -> JoinVerdict:
        """``brief_id ↔ P`` from one coordinator ``Agent`` call. Idempotent for the same (P, brief)."""
        briefs = _brief_ids_in(tool_input)
        if len(briefs) != 1:
            return JoinVerdict(False, reason=f"Agent call must name exactly one BRIEF id (found {len(briefs)})")
        with self._lock:
            child = self._by_brief.get(briefs[0])
            if child is None:
                return JoinVerdict(False, reason=f"unknown brief {briefs[0]!r}")
            if child.finalized:
                return JoinVerdict(False, reason=f"brief {briefs[0]!r} is already finished")
            if child.call_id is not None and child.call_id != call_id:
                return JoinVerdict(False, reason=f"brief {briefs[0]!r} was already dispatched")
            other = self._by_call.get(call_id)
            if other is not None and other is not child:
                return JoinVerdict(False, reason=f"tool_use {call_id} is bound to another brief")
            child.call_id = call_id
            self._by_call[call_id] = child
        self._advance(child, STATE_DISPATCHED)
        return JoinVerdict(True, child)

    def _bind_agent(self, agent_id: str, call_id: str, *, source: str) -> ChildRecord | None:
        """``agent_id ↔ P``. A conflicting rebinding is a join error and fails closed (None)."""
        with self._lock:
            child = self._by_call.get(call_id)
            if child is None:
                self.join_errors.append(f"{source}: agent {agent_id} → unknown Agent call {call_id}")
                return None
            if child.agent_id not in (None, agent_id):
                self.join_errors.append(f"{source}: call {call_id} already bound to agent {child.agent_id}, not {agent_id}")
                return None
            bound = self._by_agent.get(agent_id)
            if bound is not None and bound is not child:
                self.join_errors.append(f"{source}: agent {agent_id} already bound to call {bound.call_id}")
                return None
            child.agent_id = agent_id
            child.agent_type = child.agent_type or self._agent_types.get(agent_id)
            self._by_agent[agent_id] = child
            self._unbound_agents.pop(agent_id, None)
            buffered = self._buffered.pop(call_id, [])
        for msg in buffered:
            self.handle_message(msg)
        return child

    def resolve_agent(self, agent_id: str, tool_use_id: str | None = None) -> ChildRecord | None:
        """The child that owns ``agent_id`` — or None (fail closed). A tool_use id seen in a forwarded
        subagent message (``parent_tool_use_id`` = P) binds a not-yet-bound agent deterministically;
        for an already-bound agent it must agree with the binding."""
        with self._lock:
            child = self._by_agent.get(agent_id)
            via = self._call_by_tool_use.get(tool_use_id) if tool_use_id else None
        if child is not None:
            if via is not None and via != child.call_id:
                self.join_errors.append(f"tool_use {tool_use_id} of agent {agent_id} belongs to call {via}")
                return None
            return child
        if via is not None:
            return self._bind_agent(agent_id, via, source="tool_use")
        with self._lock:
            self._unbound_agents.setdefault(agent_id, self._clock())
        return None

    def live_child_for_agent(self, agent_id: str) -> ChildRecord | None:
        """The running child already joined to ``agent_id``, or None."""
        with self._lock:
            child = self._by_agent.get(agent_id)
        return child if child is not None and not child.finalized else None

    def record_relay(self, child: ChildRecord, text: str) -> None:
        """Write a message relayed to ``child`` as a user row of its transcript and tell the sink."""
        row = {"role": "user", "turn_id": child.turn_id, "content": text}
        written = self._best_effort("append_messages", self._store.append_messages, child.child_session_id, [row])
        self._touch(child)
        if written:
            self._sink_call("message_relayed", child)

    def check_tool_call(self, agent_id: str | None, tool_use_id: str | None) -> JoinVerdict:
        """Join gate for ``can_use_tool`` / PreToolUse. ``agent_id=None`` is the coordinator (its own
        allowlist lives in the coordinator gate, plan 4.3); any subagent must resolve to a live child."""
        if agent_id is None:
            return JoinVerdict(True, None)
        child = self.resolve_agent(agent_id, tool_use_id)
        if child is None:
            return JoinVerdict(False, reason=f"unknown agent {agent_id}: not joined to any brief")
        if child.finalized:
            return JoinVerdict(False, child, reason="child already finished")
        return JoinVerdict(True, child)

    def expired_unbound_agents(self) -> list[str]:
        """Agent ids unbound for longer than the timeout — the supervisor ``stop_task``s them (they
        are never finalized here: with no join there is no child row to finalize)."""
        now = self._clock()
        with self._lock:
            return [a for a, t0 in self._unbound_agents.items() if now - t0 >= self._unbound_timeout_s]

    # -- hooks ---------------------------------------------------------------------------------------

    def handle_hook(self, hook_input: Mapping[str, Any], tool_use_id: str | None = None) -> dict[str, Any]:
        """Dispatch one hook callback input; returns the hook output (``{}`` = no opinion)."""
        event = hook_input.get("hook_event_name")
        transcript = hook_input.get("transcript_path")
        if isinstance(transcript, str) and transcript:
            self._main_transcript_path = transcript
        try:
            if event == "PreToolUse":
                return self._on_pre_tool_use(hook_input, tool_use_id or hook_input.get("tool_use_id"))
            if event in ("PostToolUse", "PostToolUseFailure"):
                self._on_post_tool_use(hook_input, tool_use_id or hook_input.get("tool_use_id"))
            elif event == "SubagentStart":
                self._on_subagent_start(hook_input)
            elif event == "SubagentStop":
                self._on_subagent_stop(hook_input)
        except Exception:  # noqa: BLE001 — a bridge fault must deny, never crash the CLI's control channel
            logger.exception("fanout bridge hook %s failed (fan-out %s)", event, self.fanout_id)
            if event == "PreToolUse":
                return _deny_hook("scigent fan-out bridge error")
        return {}

    def _on_pre_tool_use(self, hook_input: Mapping[str, Any], tool_use_id: str | None) -> dict[str, Any]:
        agent_id = hook_input.get("agent_id")
        tool_name = str(hook_input.get("tool_name") or "")
        tool_input = hook_input.get("tool_input") or {}
        if agent_id is None:
            if tool_name != "Agent" or not tool_use_id:
                return {}
            verdict = self._bind_dispatch(tool_use_id, tool_input)
            return {} if verdict.allow else _deny_hook(verdict.reason)
        verdict = self.check_tool_call(agent_id, tool_use_id)
        if not verdict.allow or verdict.child is None:
            return _deny_hook(verdict.reason)
        child = verdict.child
        child.open_calls[str(tool_use_id)] = (tool_name, self._clock())
        self._touch(child)
        self._beat(child, tool_name, "starting", call_id=str(tool_use_id), args=tool_input)
        return {}

    def _on_post_tool_use(self, hook_input: Mapping[str, Any], tool_use_id: str | None) -> None:
        agent_id = hook_input.get("agent_id")
        if agent_id is None:
            return  # the coordinator's Agent launch acknowledgement
        child = self.resolve_agent(agent_id, tool_use_id)
        if child is None:
            return
        tool_name = str(hook_input.get("tool_name") or "")
        failed = hook_input.get("hook_event_name") == "PostToolUseFailure"
        response = hook_input.get("error") if failed else hook_input.get("tool_response")
        _, t0 = child.open_calls.pop(str(tool_use_id), (tool_name, self._clock()))
        latency = hook_input.get("duration_ms")
        latency_ms = int(latency) if isinstance(latency, int | float) else int((self._clock() - t0) * 1000)
        summary = response if isinstance(response, str) else json.dumps(response, default=str)
        self._touch(child)
        self._beat(child, tool_name, "error" if failed else "done", call_id=str(tool_use_id), result=summary)
        self._best_effort(
            "tool_audit",
            self._store.log_tool_call,
            session_id=child.child_session_id,
            turn_id=child.turn_id,
            user_id_int=child.user_id_int,
            tool_name=tool_name,
            args=hook_input.get("tool_input") or None,
            result_summary=summary[:500],
            success=not failed,
            latency_ms=latency_ms,
            error=summary[:500] if failed else None,
        )

    def _on_subagent_start(self, hook_input: Mapping[str, Any]) -> None:
        # Carries no tool_use id (sdk/types.py SubagentStartHookInput): it records the type only.
        agent_id, agent_type = hook_input.get("agent_id"), hook_input.get("agent_type")
        if not isinstance(agent_id, str):
            return
        with self._lock:
            if isinstance(agent_type, str):
                self._agent_types[agent_id] = agent_type
            child = self._by_agent.get(agent_id)
            if child is None:
                self._unbound_agents.setdefault(agent_id, self._clock())
            elif isinstance(agent_type, str):
                child.agent_type = agent_type

    def _on_subagent_stop(self, hook_input: Mapping[str, Any]) -> None:
        agent_id = hook_input.get("agent_id")
        child = self._by_agent.get(agent_id) if isinstance(agent_id, str) else None
        if child is None:
            self.join_errors.append(f"SubagentStop for unbound agent {agent_id}")
            return
        path = hook_input.get("agent_transcript_path")
        if isinstance(path, str) and path:
            child.transcript_path = path
            meta_call = _transcript_tool_use_id(path)
            if meta_call is not None and meta_call != child.call_id:
                # The transcript metadata contradicts the join: never finalize on a broken join.
                self.join_errors.append(f"SubagentStop {agent_id}: meta toolUseId {meta_call} != {child.call_id}")
                return
        last = hook_input.get("last_assistant_message")
        if isinstance(last, str) and last:
            child.last_text = last
        if hook_input.get("stop_hook_active"):
            return  # a re-driven stop (review, plan §3.4): not the final one
        self.finalize_child(child.child_session_id, "completed", "completion")

    # -- messages -----------------------------------------------------------------------------------

    def handle_message(self, msg: Any) -> None:
        """Consume one parsed SDK message from B's always-on reader."""
        name = type(msg).__name__
        try:
            if name == "TaskStartedMessage":
                self._on_task_started(msg)
            elif name == "TaskProgressMessage":
                self._on_task_progress(msg)
            elif name in ("TaskNotificationMessage", "TaskUpdatedMessage"):
                self._on_task_terminal(msg)
            elif name == "AssistantMessage":
                self._on_assistant(msg)
            elif name == "UserMessage":
                self._on_user(msg)
            elif name == "ResultMessage":
                self._on_result(msg)
        except Exception:  # noqa: BLE001 — one bad message must not stop B's reader
            logger.exception("fanout bridge failed on %s (fan-out %s)", name, self.fanout_id)

    def _on_task_started(self, msg: Any) -> None:
        call_id, task_id = msg.tool_use_id, msg.task_id
        if not call_id or call_id not in self._by_call:
            with self._lock:
                if task_id in self._by_agent:
                    # S5: a SendMessage resume of an already-bound task reports the SendMessage id as
                    # its tool_use_id. The task is already joined; the supervisor's S5 guard stops it.
                    self.join_errors.append(f"TaskStarted again for bound task {task_id} (call {call_id})")
                    return
                self._unbound_agents.setdefault(task_id, self._clock())
            self.join_errors.append(f"TaskStarted {task_id} for unknown Agent call {call_id}")
            return
        child = self._bind_agent(task_id, call_id, source="TaskStarted")  # agent_id == task_id
        if child is None:
            return
        self._touch(child)
        if self._advance(child, STATE_STARTED):
            self._sink_call("child_started", child)

    def _on_task_progress(self, msg: Any) -> None:
        child = self._child_for_task(msg.task_id, getattr(msg, "tool_use_id", None))
        if child is None:
            return
        usage = msg.usage or {}
        tool_uses = usage.get("tool_uses") if isinstance(usage, Mapping) else None
        if isinstance(tool_uses, int):
            child.iterations_used = max(child.iterations_used, tool_uses)
        self._touch(child)

    def _on_task_terminal(self, msg: Any) -> None:
        status = getattr(msg, "status", None)
        if type(msg).__name__ == "TaskUpdatedMessage":
            patch = msg.patch if isinstance(msg.patch, Mapping) else {}
            status = status or patch.get("status")
        if status not in _TASK_TERMINAL:
            return  # pending / running / paused
        child = self._child_for_task(msg.task_id, getattr(msg, "tool_use_id", None))
        if child is None:
            self.join_errors.append(f"terminal {status} for unknown task {msg.task_id}")
            return
        durable, reason = _TASK_TERMINAL[status]
        summary = getattr(msg, "summary", None)
        if not isinstance(summary, str) and type(msg).__name__ == "TaskUpdatedMessage" and isinstance(msg.patch, Mapping):
            summary = msg.patch.get("summary")
        if status == "completed" and isinstance(summary, str) and _TURN_LIMIT_RE.match(summary):
            # S5: the CLI reports a maxTurns cap as ``completed``; it is the legacy iteration-cap exit.
            reason = TURN_LIMIT_EXIT_REASON
            child.last_text = summary.strip()
        if reason in FANOUT_STOPPED_EXIT_REASONS and child.pending_stop_reason:
            reason = child.pending_stop_reason  # a supervisor stop names why (stalled, deadline, …)
            durable = self._status_for_reason(reason)
        error = None
        if type(msg).__name__ == "TaskUpdatedMessage" and isinstance(msg.patch, Mapping):
            error = msg.patch.get("error")
        self.finalize_child(child.child_session_id, durable, reason, error=error if isinstance(error, str) else None)

    def _on_assistant(self, msg: Any) -> None:
        call_id = msg.parent_tool_use_id
        if call_id is None:
            self._on_coordinator_assistant(msg)
            return
        with self._lock:
            child = self._by_call.get(call_id)
            if child is None or child.agent_id is None:
                # Not joined yet: buffer (never persist or stream to an unknown child).
                self._buffered.setdefault(call_id, []).append(msg)
                return
        if child.finalized:
            return  # S5: a resumed run after the terminal never reaches the finished child's row
        blocks: list[dict[str, Any]] = []
        thinking: list[str] = []
        for block in msg.content:
            kind = type(block).__name__
            if kind == "ThinkingBlock":
                thinking.append(block.thinking)
                self._sink_call("stream_thinking", child, block.thinking)
                continue
            data = _block_dict(block)
            if data is None:
                continue
            blocks.append(data)
            if data["type"] == "text":
                child.last_text = data["text"]
                self._sink_call("stream_text", child, data["text"])
            elif data["type"] == "tool_use":
                with self._lock:
                    self._call_by_tool_use[data["id"]] = call_id
                    child.tool_use_ids.add(data["id"])
        self._touch(child)
        if blocks or thinking:
            row: dict[str, Any] = {"role": "assistant", "turn_id": child.turn_id, "content": blocks}
            if thinking:
                row["thinking"] = "\n\n".join(thinking)
            self._best_effort("append_messages", self._store.append_messages, child.child_session_id, [row])

    def _on_coordinator_assistant(self, msg: Any) -> None:
        # The same Agent blocks the PreToolUse hook sees; binding here too keeps the join working if
        # the hook is late, and is idempotent when it already ran (a conflict denies nothing here —
        # the hook decides — but is recorded).
        for block in msg.content:
            if type(block).__name__ == "ToolUseBlock" and block.name == "Agent":
                verdict = self._bind_dispatch(block.id, block.input or {})
                if not verdict.allow:
                    self.join_errors.append(f"coordinator Agent {block.id}: {verdict.reason}")

    def _on_user(self, msg: Any) -> None:
        call_id = msg.parent_tool_use_id
        if call_id is None or not isinstance(msg.content, list):
            return
        with self._lock:
            child = self._by_call.get(call_id)
            if child is None or child.agent_id is None:
                self._buffered.setdefault(call_id, []).append(msg)
                return
        if child.finalized:
            return
        blocks = [d for d in (_block_dict(b) for b in msg.content) if d and d.get("type") == "tool_result"]
        if blocks:
            self._touch(child)
            row = {"role": "user", "turn_id": child.turn_id, "content": blocks}
            self._best_effort("append_messages", self._store.append_messages, child.child_session_id, [row])

    def _on_result(self, msg: Any) -> None:
        """Coordinator spend = B's cumulative cost (Δ ``total_cost_usd`` per sid, summed) minus every
        child's transcript-priced spend so far; the increment over what is already logged is written
        under the host as direct spend. Children still running are priced from their live transcript,
        so their in-flight spend is never booked to the coordinator first (ledger rows cannot be
        taken back). Spend no transcript records (a killed child's partial stream, CLI side calls)
        stays with the coordinator."""
        total = msg.total_cost_usd
        if total is None:
            return
        sid = msg.session_id
        with self._lock:
            prev = self._last_total_cost.get(sid, 0.0)  # a new (e.g. forked) sid starts at 0 (S3)
            self._last_total_cost[sid] = max(prev, float(total))
            self._b_total_usd += max(0.0, float(total) - prev)
            b_total = self._b_total_usd
        increment = self._raise_coordinator_to(b_total - self._children_spend_so_far())
        if increment > 0:
            self._log_coordinator_cost(increment, model=self._result_model(msg))

    def _children_spend_so_far(self) -> float:
        spend = 0.0
        for child in self.children():
            if child.won_terminal:
                spend += child.cost_usd
            elif not child.finalized:
                path = self._child_transcript(child)
                spend += price_transcript(path).usd if path else 0.0
        return spend

    def _raise_coordinator_to(self, target: float) -> float:
        with self._lock:
            increment = max(0.0, target - self._coordinator_logged_usd)
            self._coordinator_logged_usd += increment
        return increment

    @staticmethod
    def _result_model(msg: Any) -> str:
        usage = getattr(msg, "model_usage", None)
        return next(iter(usage)) if isinstance(usage, Mapping) and usage else "-"

    def _log_coordinator_cost(self, usd: float, *, model: str) -> None:
        self._best_effort(
            "coordinator cost",
            self._store.log_cost,
            session_id=self.parent_session_id,
            turn_id=None,
            provider=spend_provider(),
            role=COORDINATOR_COST_ROLE,
            model=model,
            usd=usd,
        )

    def set_coordinator_prefix(self, transcript_path: str | Path, lines: int) -> None:
        """Fork mode (§3.3.2): B's JSONL begins with ``lines`` lines copied from A's transcript (the
        offline fork). They are A's own, already-billed history; :meth:`rebuild_coordinator_cost`
        never prices them."""
        self._coordinator_prefix = (Path(transcript_path).name, max(0, int(lines)))

    def rebuild_coordinator_cost(self, b_transcript_path: str | None = None) -> float:
        """B died with no final ``ResultMessage`` (§3.3.2): price B's own main-thread JSONL and log
        what the delta path has not already logged. Children are priced at their own finalize. A
        fork-mode B skips the copied prefix of A's history (:meth:`set_coordinator_prefix`)."""
        path = b_transcript_path or self._main_transcript_path
        if not path:
            return 0.0
        skip = 0
        prefix = self._coordinator_prefix
        if prefix is not None and Path(path).name == prefix[0]:
            skip = prefix[1]
        cost = price_transcript(path, sidechain=False, skip_lines=skip)
        missing = self._raise_coordinator_to(cost.usd)
        if missing > 0:
            self._log_coordinator_cost(missing, model=cost.model)
        return missing

    # -- terminal ------------------------------------------------------------------------------------

    def note_stop_requested(self, child_session_id: str, reason: str = "fanout_stopped") -> None:
        """Record WHY the supervisor is about to ``stop_task`` a child, so the CLI's ``stopped``
        terminal lands with that reason (e.g. ``fanout_stalled``) instead of a plain stop."""
        child = self._child_by_session(child_session_id)
        if child is not None:
            child.pending_stop_reason = reason

    def finalize_child(
        self,
        child_session_id: str,
        status: str | None,
        exit_reason: str,
        *,
        error: str | None = None,
        publish: bool = True,
    ) -> bool:
        """The ONE terminal path (§3.3.1). Returns True iff this call won the CAS (and so wrote the
        cost rows and published the event); every other caller — a later terminal signal, a racing
        sweep — gets False and does nothing.

        Exactly-once wake: the child's ``ChildFinishedEvent`` is built BEFORE the CAS and its outbox
        row (``terminal_key = child``) is written in the SAME transaction as the winning CAS, so a
        crash between the CAS and the in-RAM publish still leaves the durable wake. The published
        event carries that row's id (``event_id``), so the gateway subscriber never writes a second.

        ``publish=False`` (additive): a child the caller reports as a SYNCHRONOUS refusal (nothing was
        started) — the row is stamped through the same CAS, with no outbox row and no event."""
        child = self._child_by_session(child_session_id)
        if child is None:
            raise KeyError(f"unknown fan-out child {child_session_id!r}")
        durable = status or self._status_for_reason(exit_reason)
        publish = publish and child.publish
        with self._lock:
            if child.finalized:
                return False
            child.finalized = True  # in-process fast path; the CAS below is the authority
            child.cas_in_flight = True
        try:
            try:
                cost = self._price_child(child)
                event = self._finished_event(child, exit_reason, error=error, cost_usd=cost.usd)
                outbox = self._outbox_for(event) if publish else None
                won = self._terminal_cas(child, durable, exit_reason, outbox)
            except Exception:
                with self._lock:
                    child.finalized = False  # nothing was written: a later source (or the sweep) may retry
                logger.exception("fan-out child %s terminal CAS failed", child_session_id)
                return False
        finally:
            with self._lock:
                child.cas_in_flight = False
        if not won:
            logger.debug("fan-out child %s terminal %s/%s lost the CAS", child_session_id, durable, exit_reason)
            return False
        child.won_terminal = True
        child.exit_reason = exit_reason
        child.cost_usd = cost.usd
        self._record_child_cost(child, cost)
        if outbox is not None:
            event = event.model_copy(update={"event_id": outbox["id"]})
        self._sink_call("child_released", child)
        if publish:
            self._publish_finished(child, event)
        return True

    def sweep(self, reason: str, *, cas_wait_s: float = 5.0) -> list[str]:
        """B exited (any path): finalize every non-terminal child with ``reason`` (plan §3.2.9).
        Returns the child ids this sweep finalized (CAS winners). A child whose terminal CAS is in
        flight on another thread is waited for (``cas_wait_s``) and retried if that CAS raised."""
        won = []
        for child in self.children():
            if not child.finalized and self.finalize_child(child.child_session_id, None, reason):
                won.append(child.child_session_id)
        deadline = time.monotonic() + cas_wait_s
        for child in self.children():
            while child.cas_in_flight and time.monotonic() < deadline:
                time.sleep(0.02)
            if not child.finalized and self.finalize_child(child.child_session_id, None, reason):
                won.append(child.child_session_id)
        return won

    @staticmethod
    def _status_for_reason(exit_reason: str) -> str:
        if exit_reason in _REASON_STATUS:
            return _REASON_STATUS[exit_reason]
        return classify_exit(exit_reason).status

    def _store_takes_outbox(self) -> bool:
        if self._outbox_supported is None:
            try:
                params = inspect.signature(self._store.finalize_deferred_delegate_outcome).parameters
                self._outbox_supported = "outbox" in params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except (TypeError, ValueError):
                self._outbox_supported = False
        return self._outbox_supported

    def _outbox_for(self, event: Any) -> dict[str, Any] | None:
        """The ``child_finished_events`` row written inside the terminal CAS (None when the store has
        no outbox support, e.g. an older test double: the gateway subscriber then writes it)."""
        if not self._store_takes_outbox() or not event.parent_session_id:
            return None
        from scigent.delegation.child_events import persistable_child_event_json

        return {
            "id": uuid.uuid4().hex,
            "parent_session_id": event.parent_session_id,
            "background_task_id": event.background_task_id,
            "event_json": persistable_child_event_json(event),
        }

    def _terminal_cas(
        self, child: ChildRecord, durable: str, exit_reason: str, outbox: Mapping[str, Any] | None = None
    ) -> bool:
        finalize = self._store.finalize_deferred_delegate_outcome
        extra: dict[str, Any] = {"outbox": outbox} if outbox is not None else {}
        try:
            return finalize(
                child.child_session_id,
                expected_status="active",
                status=durable,
                exit_reason=exit_reason,
                iterations_used=child.iterations_used or None,
                **extra,
            )
        except ValueError:
            if durable != "interrupted":
                raise
            # Until the CAS accepts ``interrupted`` (requested from the state-layer owner), a lost B
            # lands as ``error`` with the same reason — still a failure in every presenter.
            logger.warning("terminal CAS rejected 'interrupted'; finalizing %s as error", child.child_session_id)
            return finalize(
                child.child_session_id,
                expected_status="active",
                status="error",
                exit_reason=exit_reason,
                iterations_used=child.iterations_used or None,
                **extra,
            )

    def _child_transcript(self, child: ChildRecord) -> str | None:
        if child.transcript_path:
            return child.transcript_path
        if child.agent_id and self._main_transcript_path:
            return subagent_transcript_path(self._main_transcript_path, child.agent_id)
        return None

    def _price_child(self, child: ChildRecord) -> TranscriptCost:
        path = self._child_transcript(child)
        return price_transcript(path) if path else TranscriptCost(usd=0.0)

    def _record_child_cost(self, child: ChildRecord, cost: TranscriptCost) -> None:
        if cost.messages:
            self._best_effort(
                "child cost",
                self._store.log_cost,
                session_id=child.child_session_id,
                turn_id=child.turn_id,
                provider=spend_provider(),
                role=CHILD_COST_ROLE,
                model=cost.model,
                input_tokens=cost.input_tokens,
                output_tokens=cost.output_tokens,
                cache_read_tokens=cost.cache_read_tokens,
                cache_create_tokens=cost.cache_create_tokens,
                usd=cost.usd,
            )
        if cost.usd > 0:
            # Unchanged parent rollup (spawn.py ``_log_child_cost_rollup`` shape): excluded from
            # ``session_cost_usd_direct``, visible to the governor's inclusive total.
            self._best_effort(
                "cost rollup",
                self._store.log_cost,
                session_id=self.parent_session_id,
                turn_id=None,
                provider=ROLLUP_COST_PROVIDER,
                role=ROLLUP_COST_ROLE,
                model="-",
                usd=cost.usd,
            )
            if self._on_child_cost is not None:
                self._best_effort("child cost offset", self._on_child_cost, cost.usd)

    def _finished_event(self, child: ChildRecord, exit_reason: str, *, error: str | None, cost_usd: float) -> Any:
        from scigent.delegation.child_events import ChildFinishedEvent

        verdict = classify_exit(exit_reason)
        ok = verdict.delivered_ok
        outcome = "succeeded" if ok else f"FAILED — {exit_reason}"
        # Q-11: an in-host child's result already reached the host model through the CLI's own
        # task notification; scigent's wake carries the status line only (one narrated delivery).
        native = self.mode == "in_host"
        gist = _summary_line(child.last_text) if ok and child.last_text and not native else ""
        event = ChildFinishedEvent(
            background_task_id=child.background_task_id,
            parent_session_id=self.parent_session_id,
            child_session_id=child.child_session_id,
            persona=child.persona,
            ok=ok,
            summary=f"background task {outcome}" + (f" — {gist}" if gist else ""),
            result_text=child.last_text if ok and not native else "",
            exit_reason=exit_reason,
            cost_usd=cost_usd,
            error=None if ok else (error or exit_reason),
        )
        return event

    def _publish_finished(self, child: ChildRecord, event: Any) -> None:
        from scigent.delegation.child_events import CHILD_FINISHED

        publish = self._publish or CHILD_FINISHED.publish_with_adoption_receipt
        try:
            adopted = publish(event)
        except Exception:  # noqa: BLE001 — the row is terminal; the outbox row / boot reconcile is the backstop
            logger.exception("fan-out child %s finished-event publish failed", child.child_session_id)
            return
        if adopted is False:
            logger.warning(
                "fan-out child %s finished event had no live subscriber; %s",
                child.child_session_id,
                "its outbox row wakes the host" if event.event_id else "no durable wake was written",
            )

    # -- internals -------------------------------------------------------------------------------------

    def _child_for_task(self, task_id: str, call_id: str | None) -> ChildRecord | None:
        with self._lock:
            child = self._by_agent.get(task_id)
            if child is None and call_id:
                child = self._by_call.get(call_id)
        if child is not None and child.agent_id is None and call_id == child.call_id:
            return self._bind_agent(task_id, call_id, source="task message")
        if child is not None and child.agent_id != task_id:
            self.join_errors.append(f"task {task_id} disagrees with agent {child.agent_id} for call {call_id}")
            return None
        return child

    def _child_by_session(self, child_session_id: str) -> ChildRecord | None:
        with self._lock:
            return next((c for c in self._by_brief.values() if c.child_session_id == child_session_id), None)

    def _touch(self, child: ChildRecord) -> None:
        child.last_activity = self._clock()

    def idle_children(self, stall_s: float) -> list[ChildRecord]:
        """Started, non-terminal children with no progress, message or hook for ``stall_s`` (§3.2.9)."""
        now = self._clock()
        return [
            c
            for c in self.children()
            if not c.finalized and c.state == STATE_STARTED and now - c.last_activity >= stall_s
        ]

    def _advance(self, child: ChildRecord, state: str) -> bool:
        """Move the child FORWARD in the §3.2.9 state machine and persist it; never backwards."""
        with self._lock:
            if child.finalized or _STATE_ORDER[state] <= _STATE_ORDER[child.state]:
                return False
            child.state = state
        self._write_runtime(child, {})
        if state != STATE_STARTED:  # ``started`` is announced by ``child_started`` (its caller)
            self._sink_call("state_changed", child)
        return True

    def _write_runtime(self, child: ChildRecord, extra: Mapping[str, Any]) -> None:
        """Merge ``fanout_state`` (+ ``extra``) into the row's ``delegate_runtime`` JSON, keeping every
        key the spawn path wrote (tool_grant, brief, …)."""

        def write() -> None:
            merge = getattr(self._store, "merge_delegate_runtime", None)
            if merge is not None:  # StateDB: one locked read-merge-write
                merge(child.child_session_id, {**extra, "fanout_state": child.state})
                return
            row = self._store.get_session(child.child_session_id)
            if row is None:
                return
            raw = row.get("delegate_runtime")
            try:
                runtime = json.loads(raw) if isinstance(raw, str) and raw else dict(raw or {})
            except ValueError:
                runtime = {}
            if not isinstance(runtime, dict):
                runtime = {}
            runtime.update(extra)
            runtime["fanout_state"] = child.state
            self._store.set_delegate_runtime(child.child_session_id, runtime)

        self._best_effort("fanout_state", write)

    def _beat(self, child: ChildRecord, tool_name: str, status: str, *, call_id: str, args: Any = None, result: Any = None) -> None:
        if self._muted:
            return
        self._sink_call("beat", child, tool_name, status, call_id)
        if self._emit_activity is None:
            return
        from scigent.kernel.activity import ActivityEvent, bounded_args_json, truncate_beat_body

        event = ActivityEvent(
            session_id=child.child_session_id,
            agent_id=child.persona,
            tool_name=tool_name,
            status=status,
            parent_session_id=self.parent_session_id,
            args=bounded_args_json(args) if isinstance(args, dict) else None,
            result=None if result is None else truncate_beat_body(str(result)),
            call_id=call_id,
            turn_id=child.turn_id,
        )
        self._best_effort("activity", self._emit_activity, event)

    def _sink_call(self, method: str, *args: Any) -> None:
        self._best_effort(f"sink.{method}", getattr(self._sink, method), *args)

    def _best_effort(self, what: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 — side effects never break the bridge's join/terminal path
            logger.exception("fanout bridge %s failed (fan-out %s)", what, self.fanout_id)
            return None
