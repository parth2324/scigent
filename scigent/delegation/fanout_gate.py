"""Per-call gate and S1 binding for Claude Code subagents (plan §3.2.3/§3.2.4, task 4.4, workstream C).

Pinned by ``scigent/delegation/WAVE2_INTERFACES.md`` (§5.C). Nothing here runs while
``SCIGENT_FANOUT_MODE=legacy`` and ``SCIGENT_FANOUT_SINGLE=0``: only process B
(``fanout.FanoutSession``) and a Q-11 host's agent router construct a :class:`FanoutGate`.

Spike verdicts this module implements (``scigent_spikes.md``):

* **S1c — PreToolUse is the authoritative gate.** ``can_use_tool`` is NOT called for auto-allowed
  tools (Read/Glob/Grep, read-only Bash, Agent); PreToolUse fires for every call of every thread.
  So :meth:`FanoutGate.pre_tool_use` makes every allow/deny decision (coordinator allowlist,
  per-child scope, per-child ``ToolGate`` cheap layers, fork-subagent opt-in, seatbelts) and
  :meth:`FanoutGate.can_use_tool` re-checks the same verdict as a second layer only.
* **S1 — binding.** PreToolUse records ``tool_use_id T → agent_id X`` (it always precedes the MCP
  call); the in-process MCP handler reads ``T`` from ``_meta["claudecode/toolUseId"]``
  (``scigent.bio_tools.dispatch_binding.current_tool_use_id()``) and calls
  :meth:`FanoutGate.resolve_dispatch` → the child's ``DispatchContext``. Unknown T / unbound X → None
  → the handler refuses (fail closed). Per-child inline SDK servers are impossible (S1).
* **S2 — joins.** ``agent_id == task_id``; the bridge binds on the FIRST ``TaskStarted`` per task.
* **S3b — dispatch is scigent's.** The PreToolUse(Agent) rewrite sets ``subagent_type``, ``prompt``
  (full brief), ``description`` and ``run_in_background`` EXPLICITLY (omitted = background).
* **S5 — deny model-initiated ``SendMessage`` / ``TaskStop``** on the main thread (a SendMessage to a
  completed child re-opens it and breaks exactly-once).
* **S10 — hook timeout / failure / concurrency (recorded 2026-12-21, CLI 2.1.337 + mock API,
  ``tests/fanout_gate/test_s10_hook_semantics.py`` pins it):**

  - a PreToolUse callback that outlives ``HookMatcher.timeout`` FAILS CLOSED: the CLI does not run
    the tool (the model sees "PreToolUse hook did not respond before its timeout … The tool call was
    not executed"), whatever ``on_failure`` says; the SDK cancels the callback at the timeout;
  - a callback that RAISES fails OPEN by default (the tool runs; ``can_use_tool`` is still asked for
    a non-auto-allowed tool) and fails CLOSED only with ``HookMatcher(on_failure="block")``;
  - PreToolUse callbacks of concurrent children run CONCURRENTLY on the SDK loop (4/4 overlapped).

  Hence: :meth:`FanoutGate.pre_tool_use` never raises (every fault → deny), bounds its own work by
  ``decide_budget_s`` (< the hook timeout, so the gate — not the CLI — words the deny), and is
  registered through :meth:`FanoutGate.hook_matchers` with ``on_failure="block"`` as a second net.
  All gate state is lock-guarded. PreToolUse never awaits the network: only the deterministic
  ``ToolGate.cheap_decide`` runs there; the LLM reviewer runs in ``can_use_tool`` only.

Two main-thread policies (``agent_id is None``):

* ``"coordinator"`` (process B): only ``Agent`` — and only with a known, undispatched ``BRIEF:<id>``
  within the slot cap. Everything else is denied with :data:`DENY_COORDINATOR`.
* ``"host"`` (Q-11, the host's own live process): main-thread non-``Agent`` calls are NOT judged here
  (they fall through to the host turn binding's gate); main-thread ``Agent`` must name a brief minted
  by a host-routed ``delegate_task`` of THIS session, else denied.

Every exception inside a callback → deny (logged). Nothing here imports the kernel at runtime.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import functools
import logging
import os
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from scigent.delegation.depth import _CAPACITY_HINT

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scigent.bio_tools.dispatch_binding import DispatchContext
    from scigent.delegation.fanout_bridge import FanoutBridge

__all__ = [
    "COORDINATOR_ALLOWED_TOOLS",
    "DENY_COORDINATOR",
    "DENY_DEPTH_LIMIT",
    "DENY_NO_CAPACITY",
    "DENY_FORK_NOT_OPTED_IN",
    "DENY_GATE_ERROR",
    "DENY_HOST_ONLY",
    "DENY_MAIN_THREAD_CONTROL",
    "DENY_OUT_OF_SCOPE",
    "DENY_UNBOUND",
    "MAIN_THREAD_DENIED_TOOLS",
    "JOIN_WAIT_S",
    "PRE_TOOL_USE_DECIDE_BUDGET_S",
    "PRE_TOOL_USE_HOOK_TIMEOUT_S",
    "SCIGENT_MCP_PREFIX",
    "BriefBook",
    "ChildGateEntry",
    "DispatchSpec",
    "FanoutGate",
    "ToolUseBindingTable",
    "flush_fence",
    "flush_reconcile",
    "session_tools_for_children",
]

#: S1c: the only tool the coordinator's main thread may call.
COORDINATOR_ALLOWED_TOOLS: frozenset[str] = frozenset({"Agent"})
#: S5: never callable by a model main thread in B or in a Q-11 host (scigent drives them itself).
MAIN_THREAD_DENIED_TOOLS: frozenset[str] = frozenset({"SendMessage", "TaskStop"})
#: The in-process scigent server's tool prefix (``mcp_server.SERVER_NAME`` = ``scigent_tools``).
SCIGENT_MCP_PREFIX = "mcp__scigent_tools__"

#: S10: the CLI-side PreToolUse timeout (a timed-out callback fails closed) and the gate's own budget,
#: kept well below it so the gate's deny (not the CLI's) reaches the model.
PRE_TOOL_USE_HOOK_TIMEOUT_S = 30.0
PRE_TOOL_USE_DECIDE_BUDGET_S = 10.0
#: How long a subagent's PreToolUse waits for the bridge's S2 join (``TaskStarted`` → agent_id) when
#: the hook overtakes the message reader (control requests are served ahead of the message queue).
JOIN_WAIT_S = 2.0

# Model-facing deny reasons: this module is their ONE home (structural test, workstream C).
DENY_COORDINATOR = "coordinator may only dispatch"
DENY_UNBOUND = "this tool call is not bound to a delegated child"
DENY_OUT_OF_SCOPE = "tool is outside this delegated child's scope"
DENY_HOST_ONLY = "tool is host-only; a delegated child cannot use it"
DENY_FORK_NOT_OPTED_IN = "the fork subagent type is not enabled for this brief"
DENY_MAIN_THREAD_CONTROL = "scigent manages delegated children itself; this tool is not available"
DENY_GATE_ERROR = "the scigent tool gate could not decide this call; it was not run"
DENY_AGENT_EXTRA_INPUT = "Agent may carry only subagent_type, prompt, description and run_in_background"
DENY_DEPTH_LIMIT = "delegation depth limit reached; this delegated child cannot delegate further"
# The capacity refusal wording has its one home with the depth counter (shared with delegate_*).
DENY_NO_CAPACITY = _CAPACITY_HINT

#: The ``Agent`` input keys a dispatch may carry. ``updatedInput`` rewrites exactly these; any other
#: key (``model``, isolation/permission-style keys of newer CLIs) is denied rather than trusted to be
#: replaced, because the CLI's replace-vs-merge semantics for ``updatedInput`` is not pinned.
AGENT_INPUT_KEYS = frozenset({"subagent_type", "prompt", "description", "run_in_background"})

# S10: PreToolUse's cheap layers and can_use_tool's full decide (the network Layer-2 reviewer) run on
# SEPARATE bounded pools, never the loop's default executor: with up to 20 children, slow reviewer
# calls must not queue every other child's PreToolUse past its budget (spurious denies).
_CHEAP_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_REVIEW_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _gate_pool(kind: Literal["cheap", "review"]) -> concurrent.futures.ThreadPoolExecutor:
    global _CHEAP_POOL, _REVIEW_POOL
    with _POOL_LOCK:
        if kind == "cheap":
            if _CHEAP_POOL is None:
                _CHEAP_POOL = concurrent.futures.ThreadPoolExecutor(
                    max_workers=8, thread_name_prefix="fanout-gate-cheap"
                )
            return _CHEAP_POOL
        if _REVIEW_POOL is None:
            _REVIEW_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="fanout-gate-review")
        return _REVIEW_POOL


_VERDICT_CAP = 8192  # bounded memory: verdicts are only needed until can_use_tool / tools/call

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DispatchSpec:
    """What PreToolUse(Agent) writes back through ``updatedInput`` for one brief (S2/S3b)."""

    brief_id: str
    subagent_type: str
    prompt: str  # the full child brief (the caller's task text), never the tag
    description: str
    run_in_background: bool  # explicit always: fresh/in-host → True; fork foreground → False


class BriefBook(Protocol):
    """The dispatch-side view of one fan-out (implemented by ``fanout.FanoutSession`` and by the
    Q-11 ``fanout.InHostDelegates``).

    Optional extension: ``release_dispatch(brief_id, tool_use_id) -> None`` — when present, the gate
    calls it if a claim it just won is then refused by the bridge join, so the brief can be re-asked.
    """

    def dispatch_spec(self, brief_id: str) -> DispatchSpec | None:
        """``None`` = unknown brief (deny)."""
        ...

    def claim_dispatch(self, brief_id: str, tool_use_id: str) -> tuple[bool, str]:
        """Atomically claim the brief for ``tool_use_id``: ``(False, reason)`` when already
        dispatched by another call, finished, over the slot cap, or past its deadline."""
        ...


@dataclass
class ChildGateEntry:
    """Everything the gate needs about ONE bound child (keyed by ``agent_id`` after the S2 join)."""

    child_session_id: str
    brief_id: str
    #: The child's own ``ToolGate`` (``gates.ToolGate``; one instance per child: its own skill batch,
    #: budget and Layer-0 write policy). Built by ``gates.build_child_tool_gate`` (workstream C).
    tool_gate: Any
    allowed_builtin_tools: frozenset[str]
    allowed_mcp_tools: frozenset[str]  # bare scigent tool names
    dispatch: DispatchContext
    allow_fork_subagent: bool = False  # brief opted into ``context:"inherit"``
    #: Seatbelt clock checks (``_child_deadline``, ``tree_deadline``, brief-pin staleness): returns a
    #: deny reason or None. A breach is denied AND reported to the supervisor (``on_breach``).
    seatbelt: Callable[[], str | None] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    #: X3: this child's delegation depth (host = 0, so a delegate is >= 1), stored at its creation.
    #: Its ``delegate_*`` calls are admitted only while ``depth < max_delegation_depth``.
    depth: int = 1
    #: The child's base directory (active dir, else scratchpad); its relative paths and path-less
    #: searches resolve there, never the CLI's cwd. ``None`` (or no answer) keeps the CLI's cwd.
    base_dir: Callable[[], str | None] | None = None


class ToolUseBindingTable:
    """``tool_use_id → agent_id`` (written by PreToolUse; read by the MCP binding). Thread-safe,
    bounded (entries dropped when the agent is finalized; oldest dropped past ``max_entries``).

    A forgotten agent is tombstoned: a later ``record`` for it is ignored, so its calls stay
    unknown (deny) even if the CLI keeps running it."""

    def __init__(self, max_entries: int = 16384) -> None:
        self._lock = threading.Lock()
        self._max = max_entries
        self._by_tid: OrderedDict[str, str | None] = OrderedDict()
        self._tids_by_agent: dict[str, set[str]] = {}
        self._dead: OrderedDict[str, None] = OrderedDict()

    def record(self, tool_use_id: str, agent_id: str | None) -> None:
        if not tool_use_id:
            return
        with self._lock:
            if agent_id is not None and agent_id in self._dead:
                return
            prior = self._by_tid.get(tool_use_id, False)
            if prior is not False and prior != agent_id:
                # A tool_use id never changes owner: a conflicting record poisons it (deny both).
                self._drop_locked(tool_use_id)
                self._dead_tid(tool_use_id)
                return
            self._by_tid[tool_use_id] = agent_id
            self._by_tid.move_to_end(tool_use_id)
            if agent_id is not None:
                self._tids_by_agent.setdefault(agent_id, set()).add(tool_use_id)
            while len(self._by_tid) > self._max:
                old, _ = self._by_tid.popitem(last=False)
                self._unindex_locked(old)

    def _dead_tid(self, tool_use_id: str) -> None:
        # A poisoned tool_use id maps to a sentinel agent that is never live.
        self._by_tid[tool_use_id] = _POISONED

    def _unindex_locked(self, tool_use_id: str) -> None:
        for tids in self._tids_by_agent.values():
            tids.discard(tool_use_id)

    def _drop_locked(self, tool_use_id: str) -> None:
        agent = self._by_tid.pop(tool_use_id, None)
        if agent is not None and agent in self._tids_by_agent:
            self._tids_by_agent[agent].discard(tool_use_id)

    def agent_for(self, tool_use_id: str) -> str | None | Literal[False]:
        """The agent id, ``None`` for a main-thread call, or ``False`` when unknown (deny)."""
        if not tool_use_id:
            return False
        with self._lock:
            agent = self._by_tid.get(tool_use_id, False)
        if agent is _POISONED:
            return False
        return agent

    def forget_agent(self, agent_id: str) -> None:
        with self._lock:
            for tid in self._tids_by_agent.pop(agent_id, set()):
                self._by_tid.pop(tid, None)
            self._dead[agent_id] = None
            while len(self._dead) > self._max:
                self._dead.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_tid)


_POISONED = "\x00poisoned"


def session_tools_for_children(child_builtin_scopes: Mapping[str, frozenset[str]]) -> list[str]:
    """S1c: B's session ``tools`` = ``["Agent"]`` ∪ union of the children's builtin scopes, sorted
    deterministically (it is part of B's options). ``SendMessage``/``TaskStop`` are never listed, and
    MCP names are dropped (MCP tools come from ``mcp_servers``, not the session builtin list)."""
    union: set[str] = set(COORDINATOR_ALLOWED_TOOLS)
    for scope in child_builtin_scopes.values():
        union.update(t for t in scope if t and not t.startswith("mcp__"))
    return sorted(union - MAIN_THREAD_DENIED_TOOLS)


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _deny_reason(output: Mapping[str, Any]) -> str | None:
    hso = output.get("hookSpecificOutput") if isinstance(output, Mapping) else None
    if isinstance(hso, Mapping) and hso.get("permissionDecision") == "deny":
        return str(hso.get("permissionDecisionReason") or DENY_GATE_ERROR)
    return None


def _with_autonomy_overlay(child_session_id: str, prompt: str) -> str:
    """The dispatched child brief led by the child's effective autonomy-mode unit (throttling plan §C:
    modes are inherited at any depth), placed like the kernel's wire-only overlays: unit, blank line,
    brief. Unchanged when no mode is configured on the child's delegation chain. Never raises."""
    from scigent.runtime import autonomy

    try:
        overlay = autonomy.turn_overlay(child_session_id)
    except Exception:  # noqa: BLE001 - a broken mode store must not deny a dispatch
        logger.warning("fan-out gate: autonomy overlay unavailable for %s", child_session_id, exc_info=True)
        return prompt
    return f"{overlay}\n\n{prompt}" if overlay else prompt


def _default_nested_admission() -> str | None:
    """Capacity admission for a child's nested delegate (usage governor + RAM manager; never blocks)."""
    from scigent.delegation.depth import capacity_refusal

    return DENY_NO_CAPACITY if capacity_refusal() is not None else None


# Q10 (code-dev): the global flush fence for builtin file / shell tools of EVERY persona. The ledger
# owns the barrier, the fenced tool set and the refusal wording (``ledger.render_refusal``, its one
# home); these helpers only call it. Free when code-dev never ran in this process: the barrier can only
# be installed through the ledger module, so an unimported module means there is nothing to wait for.
_LEDGER_MODULE = "scigent.code_dev.devd.ledger"
#: Kept between the fence's own budget (``interfaces.BARRIER_TIMEOUT_HOOK_S``) plus the gate decision
#: and the CLI hook timeout, so a slow fence leaves the gate time to word its own deny.
_HOOK_MARGIN_S = 2.0
_MIN_DECIDE_S = 0.5


def _ledger() -> Any | None:
    ledger = sys.modules.get(_LEDGER_MODULE)
    return ledger if ledger is not None and ledger.get_barrier() is not None else None


async def flush_fence(hook_input: Any) -> dict[str, Any] | None:
    """``None`` to proceed, else the PreToolUse deny of a failed or timed-out flush fence. Never raises."""
    try:
        ledger = _ledger()
        if ledger is None or not isinstance(hook_input, Mapping):
            return None
        return await ledger.pre_tool_use_fence(hook_input)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the fence must never block every persona; fail open, loudly
        logger.exception("fan-out gate: flush fence failed; the call proceeds unfenced")
        return None


async def flush_reconcile(hook_input: Any) -> None:
    """After a builtin that may have changed disk: let the code-dev buffer re-stat (off the loop)."""
    try:
        ledger = _ledger()
        if ledger is None or not isinstance(hook_input, Mapping):
            return
        if str(hook_input.get("tool_name") or "") not in ledger.MUTATING_BUILTINS:
            return
        await asyncio.to_thread(ledger.post_tool_use_reconcile, hook_input)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("fan-out gate: post-tool reconcile failed")


@dataclass(frozen=True)
class _Verdict:
    """The PreToolUse verdict recorded for one tool_use id (re-checked by can_use_tool and MCP)."""

    agent_id: str | None
    tool_name: str
    allow: bool
    reason: str = ""
    child_session_id: str | None = None
    #: The base relative paths resolved against (the child's base dir, else the hook's ``cwd``), so the
    #: second layer resolves the same paths.
    cwd: str | None = None


#: Path-carrying argument of each builtin the child gate judges by location.
_PATH_ARGS = {"Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path", "Read": "file_path"}
_ROOT_ARGS = {"Glob": "path", "Grep": "path"}
#: Builtins the CLI runs without asking ``can_use_tool``: only PreToolUse can rewrite their input.
_AUTO_ALLOWED = frozenset({"Read", "Glob", "Grep"})


def _resolve_against_cwd(tool: str, tool_input: Mapping[str, Any], cwd: Any) -> dict[str, Any]:
    """``tool_input`` (copied) with its relative path, or a search's omitted root, made absolute against ``cwd``.

    ``cwd`` is the child's base dir (the call is rewritten to match), else the CLI's own cwd from the
    hook input, so the gate judges the path the tool will actually touch."""
    args = dict(tool_input)
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return args
    key = _PATH_ARGS.get(tool) or _ROOT_ARGS.get(tool)
    if key is None:
        return args
    raw = args.get(key)
    if raw is None or raw == "":
        if tool in _ROOT_ARGS:
            args[key] = cwd  # an omitted search root is the CLI's cwd
        return args
    if isinstance(raw, str) and not raw.startswith("~") and not os.path.isabs(raw):
        args[key] = os.path.join(cwd, raw)
    return args


def _child_base(entry: ChildGateEntry) -> str | None:
    """The child's absolute base dir, or ``None`` (unwired, unset or unreadable)."""
    if entry.base_dir is None:
        return None
    try:
        base = entry.base_dir()
    except Exception:  # noqa: BLE001 — an unreadable base keeps the CLI's cwd
        logger.warning("fan-out gate: base dir of %s unreadable", entry.child_session_id, exc_info=True)
        return None
    return base if isinstance(base, str) and os.path.isabs(base) else None


class FanoutGate:
    """The connect-time PreToolUse / can_use_tool / MCP-binding authority for one CLI process's
    subagents (one per B; one per Q-11 host LiveSession)."""

    def __init__(
        self,
        *,
        bridge: FanoutBridge,
        briefs: BriefBook,
        child_entry: Callable[[str], ChildGateEntry | None],
        main_thread_policy: Literal["coordinator", "host"],
        host_only_tools: frozenset[str],
        on_breach: Callable[[str, str], None] | None = None,
        bindings: ToolUseBindingTable | None = None,
        decide_budget_s: float = PRE_TOOL_USE_DECIDE_BUDGET_S,
        max_depth: int | None = None,
        nested_admission: Callable[[], str | None] | None = None,
        join_wait_s: float = JOIN_WAIT_S,
    ) -> None:
        """``child_entry(child_session_id)`` returns the gate entry for a joined child (the bridge's
        ``resolve_agent`` gives the child). ``on_breach(child_session_id, reason)`` lets the supervisor
        ``stop_task`` a child whose seatbelt tripped. ``decide_budget_s`` bounds one PreToolUse
        decision (S10); past it the call is denied. ``join_wait_s`` bounds the wait for a not-yet-joined
        agent (never an ordering fallback: the join itself stays the bridge's deterministic one)."""
        if main_thread_policy not in ("coordinator", "host"):
            raise ValueError(f"unknown main_thread_policy {main_thread_policy!r}")
        from scigent.kernel.gates import AgentSkillBatches

        self._bridge = bridge
        self._briefs = briefs
        self._child_entry = child_entry
        self._policy = main_thread_policy
        self._host_only = frozenset(host_only_tools)
        self._on_breach = on_breach
        self.bindings = bindings if bindings is not None else ToolUseBindingTable()
        self._budget_s = decide_budget_s
        self._join_wait_s = join_wait_s
        self._lock = threading.Lock()
        self._verdicts: OrderedDict[str, _Verdict] = OrderedDict()
        self._forgotten: set[str] = set()
        self._batches = AgentSkillBatches()
        # X3: one depth counter; a child's delegate_* call passes the depth check and then the
        # capacity admission (``nested_admission() -> deny reason | None``; default: the throttling
        # layers' non-blocking verdict, ``depth.capacity_refusal``).
        if max_depth is None:
            from scigent.config import ScigentConfig
            from scigent.delegation.depth import max_depth as _cfg_max_depth

            max_depth = _cfg_max_depth(ScigentConfig.from_env())
        self._max_depth = int(max_depth)
        self._nested_admission = nested_admission if nested_admission is not None else _default_nested_admission

    # -- registration helper (B / A pass these into the CLI options) ---------------------------------

    def hook_matchers(self, *, timeout_s: float = PRE_TOOL_USE_HOOK_TIMEOUT_S) -> dict[str, list[Any]]:
        """``{"PreToolUse": [HookMatcher(...)]}`` for this gate: S10 ``on_failure="block"`` (a raising
        callback fails closed) and an explicit timeout (a timed-out callback fails closed)."""
        from claude_agent_sdk import HookMatcher

        return {"PreToolUse": [HookMatcher(hooks=[self.pre_tool_use], timeout=timeout_s, on_failure="block")]}

    async def dispatch_resolver(self, tool_use_id: str | None, tool_name: str) -> DispatchContext | None:
        """``dispatch_binding.DispatchResolver`` for the in-process scigent server (pass it as
        ``build_bio_mcp_server(..., dispatch_resolver=gate.dispatch_resolver)``)."""
        return self.resolve_dispatch(tool_use_id, tool_name)

    # -- verdict bookkeeping -----------------------------------------------------------------------------

    def _record(self, tool_use_id: str | None, verdict: _Verdict) -> None:
        if not tool_use_id:
            return
        with self._lock:
            self._verdicts[tool_use_id] = verdict
            self._verdicts.move_to_end(tool_use_id)
            while len(self._verdicts) > _VERDICT_CAP:
                self._verdicts.popitem(last=False)

    def _verdict(self, tool_use_id: str | None) -> _Verdict | None:
        if not tool_use_id:
            return None
        with self._lock:
            return self._verdicts.get(tool_use_id)

    def _denied(
        self, tool_use_id: str | None, agent_id: str | None, tool: str, reason: str, child: str | None = None
    ) -> dict[str, Any]:
        self._record(tool_use_id, _Verdict(agent_id, tool, False, reason, child))
        return _deny(reason)

    # -- PreToolUse (authoritative) ----------------------------------------------------------------------

    async def pre_tool_use(
        self, hook_input: Mapping[str, Any], tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        """Authoritative verdict (S1c). Order: record T→X; main thread → policy (coordinator allowlist
        / host Agent check, brief claim, ``bridge.handle_hook`` for the ``BRIEF`` join + dedup, then
        ``updatedInput`` from :class:`DispatchSpec`); subagent → bridge join (unbound → deny), host-only
        / ``Agent`` / ``delegate_*`` deny, scope check, seatbelt, ``tool_gate`` cheap layers (Layer 0
        write policy, soul check), then ``bridge.handle_hook`` for the activity beat.
        Returns a PreToolUse hook output (``hookSpecificOutput`` deny / allow+updatedInput / ``{}``).
        Never raises; exceeding ``decide_budget_s`` denies."""
        tid = tool_use_id or (hook_input.get("tool_use_id") if isinstance(hook_input, Mapping) else None)
        agent_id = hook_input.get("agent_id") if isinstance(hook_input, Mapping) else None
        tool = str(hook_input.get("tool_name") or "") if isinstance(hook_input, Mapping) else ""
        # Q10: the flush fence runs first (bounded by its own hook budget); the decision then gets
        # what is left of the CLI hook timeout, so the gate (not the CLI) still words any deny.
        loop = asyncio.get_running_loop()
        started = loop.time()
        fenced = await flush_fence(hook_input)
        if fenced is not None:
            return self._denied(tid, agent_id, tool, _deny_reason(fenced) or DENY_GATE_ERROR)
        left = PRE_TOOL_USE_HOOK_TIMEOUT_S - _HOOK_MARGIN_S - (loop.time() - started)
        budget = min(self._budget_s, max(_MIN_DECIDE_S, left))
        try:
            return await asyncio.wait_for(self._pre_tool_use(hook_input, tid, agent_id, tool), budget)
        except TimeoutError:
            logger.warning(
                "fan-out gate: PreToolUse for %s (%s, agent %s) exceeded %.1fs; denied",
                tool,
                tid,
                agent_id,
                self._budget_s,
            )
            return self._denied(tid, agent_id, tool, DENY_GATE_ERROR)
        except Exception:  # noqa: BLE001 — S10: a raising hook fails OPEN by default; never raise
            logger.exception("fan-out gate: PreToolUse for %s (%s, agent %s) failed; denied", tool, tid, agent_id)
            return self._denied(tid, agent_id, tool, DENY_GATE_ERROR)

    async def _pre_tool_use(
        self, hook_input: Mapping[str, Any], tid: str | None, agent_id: Any, tool: str
    ) -> dict[str, Any]:
        if agent_id is not None and not isinstance(agent_id, str):
            return self._denied(tid, None, tool, DENY_UNBOUND)
        if not tid:
            return self._denied(tid, agent_id, tool, DENY_UNBOUND)  # no T → nothing can be bound
        self.bindings.record(tid, agent_id)
        if self.bindings.agent_for(tid) != agent_id:
            return self._denied(tid, agent_id, tool, DENY_UNBOUND)  # tombstoned / poisoned
        tool_input = hook_input.get("tool_input")
        tool_input = tool_input if isinstance(tool_input, Mapping) else {}
        if agent_id is None:
            return self._main_thread(hook_input, tid, tool, tool_input)
        return await self._subagent(hook_input, tid, agent_id, tool, tool_input)

    def _main_thread(
        self, hook_input: Mapping[str, Any], tid: str, tool: str, tool_input: Mapping[str, Any]
    ) -> dict[str, Any]:
        if tool in MAIN_THREAD_DENIED_TOOLS:
            return self._denied(tid, None, tool, DENY_MAIN_THREAD_CONTROL)
        if tool not in COORDINATOR_ALLOWED_TOOLS:
            if self._policy == "host":
                # Q-11: the host turn binding's own gate judges the host's main-thread tools.
                self._record(tid, _Verdict(None, tool, True))
                return {}
            return self._denied(tid, None, tool, DENY_COORDINATOR)
        return self._dispatch_agent(hook_input, tid, tool_input)

    def _dispatch_agent(self, hook_input: Mapping[str, Any], tid: str, tool_input: Mapping[str, Any]) -> dict[str, Any]:
        from scigent.delegation.fanout_bridge import BRIEF_TAG_RE

        prompt = tool_input.get("prompt")
        briefs = BRIEF_TAG_RE.findall(prompt) if isinstance(prompt, str) else []
        deny_reason = DENY_COORDINATOR if self._policy == "coordinator" else DENY_UNBOUND
        if set(tool_input) - AGENT_INPUT_KEYS:
            return self._denied(tid, None, "Agent", DENY_AGENT_EXTRA_INPUT)
        if len(briefs) != 1:
            return self._denied(tid, None, "Agent", deny_reason)
        brief_id = briefs[0]
        spec = self._briefs.dispatch_spec(brief_id)
        if spec is None:
            return self._denied(tid, None, "Agent", deny_reason)
        child = self._bridge.child_by_brief(brief_id)
        if child is None or child.child_session_id in self._forgotten:
            return self._denied(tid, None, "Agent", deny_reason)
        if tool_input.get("subagent_type") == "fork" and spec.subagent_type != "fork":
            entry = self._child_entry(child.child_session_id)
            if entry is None or not entry.allow_fork_subagent:
                return self._denied(tid, None, "Agent", DENY_FORK_NOT_OPTED_IN, child.child_session_id)
        ok, why = self._briefs.claim_dispatch(brief_id, tid)
        if not ok:
            logger.info("fan-out gate: brief %s not dispatched by %s: %s", brief_id, tid, why)
            return self._denied(tid, None, "Agent", why or deny_reason, child.child_session_id)
        joined = self._bridge.handle_hook(hook_input, tid)
        refused = _deny_reason(joined)
        if refused is not None:
            release = getattr(self._briefs, "release_dispatch", None)
            if callable(release):
                try:
                    release(brief_id, tid)
                except Exception:  # noqa: BLE001 — best effort; the deny stands
                    logger.exception("fan-out gate: release_dispatch(%s, %s) failed", brief_id, tid)
            return self._denied(tid, None, "Agent", refused, child.child_session_id)
        self._record(tid, _Verdict(None, "Agent", True, child_session_id=child.child_session_id))
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {
                    "subagent_type": spec.subagent_type,
                    "prompt": _with_autonomy_overlay(child.child_session_id, spec.prompt),
                    "description": spec.description,
                    "run_in_background": bool(spec.run_in_background),
                },
            }
        }

    async def _subagent(
        self, hook_input: Mapping[str, Any], tid: str, agent_id: str, tool: str, tool_input: Mapping[str, Any]
    ) -> dict[str, Any]:
        verdict = await self._await_join(agent_id, tid)
        if not verdict.allow or verdict.child is None:
            return self._denied(tid, agent_id, tool, DENY_UNBOUND)
        sid = verdict.child.child_session_id
        if sid in self._forgotten:
            return self._denied(tid, agent_id, tool, DENY_UNBOUND, sid)
        entry = self._child_entry(sid)
        if entry is None or entry.child_session_id != sid:
            return self._denied(tid, agent_id, tool, DENY_UNBOUND, sid)
        scope_reason = self._scope_reason(entry, tool)
        if scope_reason is not None:
            return self._denied(tid, agent_id, tool, scope_reason, sid)
        if entry.seatbelt is not None:
            breach = entry.seatbelt()
            if breach:
                self._report_breach(sid, breach)
                return self._denied(tid, agent_id, tool, breach, sid)
        if entry.tool_gate is None or not callable(getattr(entry.tool_gate, "cheap_decide", None)):
            return self._denied(tid, agent_id, tool, DENY_GATE_ERROR, sid)
        cwd = hook_input.get("cwd")
        base = _child_base(entry)
        cwd = base or (cwd if isinstance(cwd, str) else None)
        gate_args = _resolve_against_cwd(tool, tool_input, cwd)
        decision = await self._run_in_child(entry, entry.tool_gate.cheap_decide, tool, gate_args, _pool="cheap")
        if not getattr(decision, "allow", False):
            return self._denied(tid, agent_id, tool, getattr(decision, "message", "") or DENY_GATE_ERROR, sid)
        beat = self._bridge.handle_hook(hook_input, tid)
        refused = _deny_reason(beat)
        if refused is not None:
            return self._denied(tid, agent_id, tool, refused, sid)
        self._record(tid, _Verdict(agent_id, tool, True, child_session_id=sid, cwd=cwd))
        if base and tool in _AUTO_ALLOWED and gate_args != dict(tool_input):
            # An auto-allowed read never reaches can_use_tool, so the hook alone points it at the child's base.
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "updatedInput": gate_args,
                }
            }
        return {}  # no opinion: the CLI's own permission flow (can_use_tool for non-auto tools) follows

    async def _await_join(self, agent_id: str, tid: str) -> Any:
        """``bridge.check_tool_call``, re-polled for up to ``join_wait_s`` while the agent is merely
        not joined YET (no child at all). A known-but-finished child is final at once."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._join_wait_s
        while True:
            verdict = self._bridge.check_tool_call(agent_id, tid)
            if verdict.allow or verdict.child is not None or loop.time() >= deadline:
                return verdict
            await asyncio.sleep(0.02)

    def _scope_reason(self, entry: ChildGateEntry, tool: str) -> str | None:
        if tool == "Agent" or tool in MAIN_THREAD_DENIED_TOOLS:
            # Children never dispatch or steer CLI subagents directly: a nested delegate is minted by
            # the scigent delegate_* tools (row, depth, gate entry), which this gate admits below.
            return DENY_HOST_ONLY
        if tool.startswith("mcp__"):
            if not tool.startswith(SCIGENT_MCP_PREFIX):
                return DENY_OUT_OF_SCOPE
            bare = tool[len(SCIGENT_MCP_PREFIX) :]
            if bare in self._host_only:
                return DENY_HOST_ONLY
            if bare.startswith("delegate_"):
                return self._delegation_reason(entry, bare)
            return None if bare in entry.allowed_mcp_tools else DENY_OUT_OF_SCOPE
        if tool in self._host_only:
            return DENY_HOST_ONLY
        return None if tool in entry.allowed_builtin_tools else DENY_OUT_OF_SCOPE

    def _delegation_reason(self, entry: ChildGateEntry, bare: str) -> str | None:
        """X3 (replaces the one-level deny): granted to this child, then depth < max, then capacity."""
        if bare not in entry.allowed_mcp_tools:
            return DENY_OUT_OF_SCOPE
        depth = entry.depth if isinstance(entry.depth, int) and not isinstance(entry.depth, bool) else None
        if depth is None or depth < 1:
            return DENY_DEPTH_LIMIT
        from scigent.delegation.depth import depth_allows_child

        if not depth_allows_child(depth, {"max_delegation_depth": self._max_depth}):
            return DENY_DEPTH_LIMIT
        policy_reason = self._may_delegate_reason(entry.child_session_id, depth)
        if policy_reason is not None:
            return policy_reason
        try:
            refused = self._nested_admission()
        except Exception:  # noqa: BLE001 - a broken probe must not deny a legitimate delegation
            logger.warning("fan-out gate: nested admission probe failed; admitting", exc_info=True)
            refused = None
        return refused or None

    def _may_delegate_reason(self, child_session_id: str, depth: int) -> str | None:
        """The one delegation rule (``code_dev.workspace.depth.may_delegate``): the child's effective
        autonomy mode first (mode 0 never delegates, Q5), then the depth cap. The depth is the gate
        entry's (stored at creation, ``delegation.depth``); the mode is ``runtime.autonomy``'s. A
        broken mode store admits (the depth check above and the spawn entry still apply)."""
        from scigent.runtime import autonomy

        try:
            from scigent.code_dev.interfaces import STEP_MODE_NO_CHILDREN
            from scigent.code_dev.workspace.depth import may_delegate

            res = autonomy.resolve(child_session_id)
            mode = res.mode if res.configured else None
            refusal = may_delegate(None, {"max_delegation_depth": self._max_depth}, mode, observed_depth=depth)
        except Exception:  # noqa: BLE001
            logger.warning("fan-out gate: delegation policy failed for %s; admitting", child_session_id, exc_info=True)
            return None
        if refusal is None:
            return None
        if refusal.code == STEP_MODE_NO_CHILDREN:
            return autonomy.unit_section("spawn-refused")  # Q5 wording: its one home (autonomy unit)
        return DENY_DEPTH_LIMIT

    def _report_breach(self, child_session_id: str, reason: str) -> None:
        if self._on_breach is None:
            return
        try:
            self._on_breach(child_session_id, reason)
        except Exception:  # noqa: BLE001 — the deny stands even if the report fails
            logger.exception("fan-out gate: on_breach(%s) failed", child_session_id)

    @staticmethod
    async def _run_in_child(
        entry: ChildGateEntry,
        fn: Callable[..., Any],
        *args: Any,
        _pool: Literal["cheap", "review"] = "review",
        **kwargs: Any,
    ) -> Any:
        """Blocking gate work off the loop, in a copy of the child's Context (its ContextVars), on the
        gate's own bounded pool (``cheap``: PreToolUse layers; ``review``: the full decide)."""
        ctx = entry.dispatch.ctx.copy() if entry.dispatch is not None and entry.dispatch.ctx is not None else None
        loop = asyncio.get_running_loop()
        pool = _gate_pool(_pool)
        if ctx is None:
            return await loop.run_in_executor(pool, lambda: fn(*args, **kwargs))
        return await loop.run_in_executor(pool, lambda: ctx.run(fn, *args, **kwargs))

    # -- can_use_tool (second layer) ---------------------------------------------------------------------

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        """Second layer (only reached for non-auto-allowed tools): re-applies the PreToolUse verdict
        for ``context.tool_use_id`` and runs the child's full ``ToolGate.decide`` (incl. the Layer-2
        reviewer) on the executor in the child's Context. Unknown ``agent_id`` → deny."""
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        tid = getattr(context, "tool_use_id", None)
        agent_id = getattr(context, "agent_id", None)
        try:
            recorded = self._verdict(tid)
            if recorded is None or recorded.agent_id != agent_id or recorded.tool_name != tool_name:
                return PermissionResultDeny(message=DENY_UNBOUND)
            if not recorded.allow:
                return PermissionResultDeny(message=recorded.reason or DENY_UNBOUND)
            if agent_id is None:
                # Main thread: only a recorded Agent dispatch (or, for a host, a host-judged tool that
                # A's router should never send here) — deny anything else.
                if tool_name in COORDINATOR_ALLOWED_TOOLS:
                    return PermissionResultAllow()
                return PermissionResultDeny(message=DENY_COORDINATOR if self._policy == "coordinator" else DENY_UNBOUND)
            verdict = self._bridge.check_tool_call(agent_id, tid)
            if (
                not verdict.allow
                or verdict.child is None
                or verdict.child.child_session_id != recorded.child_session_id
            ):
                return PermissionResultDeny(message=DENY_UNBOUND)
            sid = verdict.child.child_session_id
            entry = self._child_entry(sid) if sid not in self._forgotten else None
            if entry is None or entry.tool_gate is None:
                return PermissionResultDeny(message=DENY_UNBOUND)
            batch = self._batches.batch_for(sid, entry.tool_gate)
            gate_args = _resolve_against_cwd(tool_name, tool_input or {}, recorded.cwd)
            decision = await self._run_in_child(entry, entry.tool_gate.decide, tool_name, gate_args, _skill_batch=batch)
            if not getattr(decision, "allow", False):
                return PermissionResultDeny(message=getattr(decision, "message", "") or DENY_GATE_ERROR)
            if gate_args != dict(tool_input or {}):
                return PermissionResultAllow(updated_input=gate_args)  # the path the gate judged
            return PermissionResultAllow()
        except Exception:  # noqa: BLE001 — fail closed
            logger.exception(
                "fan-out gate: can_use_tool for %s (%s, agent %s) failed; denied", tool_name, tid, agent_id
            )
            return PermissionResultDeny(message=DENY_GATE_ERROR)

    # -- S1 MCP binding -----------------------------------------------------------------------------------

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> DispatchContext | None:
        """S1 MCP binding: ``T → X → child → DispatchContext``; None = refuse. The call must carry the
        allow verdict PreToolUse recorded for that exact T, and the tool must be in the child's
        ``allowed_mcp_tools`` (``tool_name`` = the bare scigent name, when given, must also match
        the recorded call). Main-thread calls resolve to None (coordinator: never allowed; host: A's
        turn binding serves them)."""
        try:
            if not tool_use_id:
                return None
            agent_id = self.bindings.agent_for(tool_use_id)
            if agent_id is False or agent_id is None:
                return None
            recorded = self._verdict(tool_use_id)
            if recorded is None or not recorded.allow or recorded.agent_id != agent_id:
                return None
            if not recorded.tool_name.startswith(SCIGENT_MCP_PREFIX):
                return None
            bare = recorded.tool_name[len(SCIGENT_MCP_PREFIX) :]
            if tool_name is not None and tool_name != bare:
                return None
            verdict = self._bridge.check_tool_call(agent_id, tool_use_id)
            if not verdict.allow or verdict.child is None:
                return None
            sid = verdict.child.child_session_id
            if sid in self._forgotten or sid != recorded.child_session_id:
                return None
            entry = self._child_entry(sid)
            if entry is None or entry.dispatch is None or bare not in entry.allowed_mcp_tools:
                return None
            return dataclasses.replace(
                entry.dispatch,
                tool_use_id=tool_use_id,
                decide_tool=functools.partial(self.decide_subcall, entry),
            )
        except Exception:  # noqa: BLE001 — fail closed
            logger.exception("fan-out gate: resolve_dispatch(%s) failed; refused", tool_use_id)
            return None

    async def decide_subcall(
        self, entry: ChildGateEntry, tool_name: str, tool_input: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any]]:
        """``DispatchContext.decide_tool`` of a child: the decision a DIRECT call of scigent tool
        ``tool_name`` by this child gets from this gate, for a call with no PreToolUse / can_use_tool
        of its own (``batch``). Same layers: the child is still live, scope (host-only, delegation
        depth/capacity, ``allowed_mcp_tools``), the seatbelt, then the child's full ``ToolGate.decide``
        (its cheap layers included) on the review pool in the child's Context, tagged ``on_behalf``.
        Returns ``(deny_reason_or_None, args)``; fails closed."""
        args = dict(tool_input or {})
        full = tool_name if tool_name.startswith(SCIGENT_MCP_PREFIX) else f"{SCIGENT_MCP_PREFIX}{tool_name}"
        try:
            sid = entry.child_session_id
            current = self._child_entry(sid) if sid not in self._forgotten else None
            if current is None or current.child_session_id != sid:
                return DENY_UNBOUND, args
            scope_reason = self._scope_reason(entry, full)
            if scope_reason is not None:
                return scope_reason, args
            if entry.seatbelt is not None:
                breach = entry.seatbelt()
                if breach:
                    self._report_breach(sid, breach)
                    return breach, args
            if entry.tool_gate is None:
                return DENY_GATE_ERROR, args
            batch = self._batches.batch_for(sid, entry.tool_gate)
            decision = await self._run_in_child(
                entry, entry.tool_gate.decide, full, args, on_behalf=True, _skill_batch=batch
            )
            if not getattr(decision, "allow", False):
                return getattr(decision, "message", "") or DENY_GATE_ERROR, args
            return None, args
        except Exception:  # noqa: BLE001 — fail closed
            logger.exception("fan-out gate: decide_subcall for %s failed; denied", tool_name)
            return DENY_GATE_ERROR, args

    # -- batches / lifecycle -------------------------------------------------------------------------------

    def on_subagent_assistant(self, message: Any) -> None:
        """Per-agent batch rotation: a forwarded subagent ``AssistantMessage`` (``parent_tool_use_id``
        = P) starts a new tool batch for that child's ``ToolGate`` (gates.py:1893-1906 semantics).
        Content blocks of one generation (same ``message_id``) share one batch."""
        try:
            call_id = getattr(message, "parent_tool_use_id", None)
            if not call_id:
                return
            child = next((c for c in self._bridge.children() if c.call_id == call_id), None)
            if child is None:
                return
            generation = getattr(message, "message_id", None) or getattr(message, "uuid", None)
            self._batches.rotate(child.child_session_id, generation)
        except Exception:  # noqa: BLE001 — rotation is bookkeeping; never break the reader
            logger.exception("fan-out gate: batch rotation failed")

    def forget(self, child_session_id: str) -> None:
        """The child is terminal: drop its bindings; later calls from its agent id are denied."""
        with self._lock:
            self._forgotten.add(child_session_id)
            for tid in [t for t, v in self._verdicts.items() if v.child_session_id == child_session_id]:
                del self._verdicts[tid]
        self._batches.forget(child_session_id)
        for child in self._bridge.children():
            if child.child_session_id == child_session_id and child.agent_id:
                self.bindings.forget_agent(child.agent_id)
