"""Fan-out process B: supervisor, per-fan-out session, Q-11 in-host delegates (plan §3.2, tasks 4.1/4.8/
4.10/4.12, workstream B).

Pinned by ``scigent/delegation/WAVE2_INTERFACES.md``. The module-level hook functions at the bottom are
called by ``gateway/runner.py`` (workstream A) and ``delegation/spawn.py`` (workstream D); until a
fan-out or in-host child exists they are cheap no-ops that never create the supervisor, a loop or a
process.

Shape
-----
* :class:`FanoutSupervisor` (process-wide singleton, :func:`get_fanout_supervisor`): admission
  against ``CapacityManager`` (``max_fanout_processes``, the weighted semaphore with
  ``fanout_weight_mb(n)``, the per-session/global FIFO queues), the registry of live
  :class:`FanoutSession` by ``fanout_id`` and by host, stop entry points, retention.
* :class:`FanoutSession`: one B (one ``ClaudeSDKClient``) per ``delegate_parallel`` call's B-routed
  part, run on ``WorkerProcessManager.fanout_loop``. Owns the bridge (``fanout_bridge.FanoutBridge``)
  and the gate (``fanout_gate.FanoutGate``), the always-on reader over ``receive_messages()``, the
  coordinator state machine, the child timers (§3.2.9) and the exit sweep. Implements
  ``fanout_gate.BriefBook``.
* :class:`InHostDelegates` (Q-11): the same bridge + gate + timers for
  background ``delegate_task`` children that run as Claude Code background subagents INSIDE the host's
  own live process. Attached to the host ``LiveSession`` through its agent router (workstream A).

Spike verdicts applied here (``scigent_spikes.md``)
--------------------------------------------------
* S1c: B's session ``tools`` = ``{Agent, SendMessage}`` (children have no native CLI tool, only scigent
  MCP tools);
  PreToolUse (the gate) is the authoritative verdict for every call of every thread; ``can_use_tool``
  is the second layer.
* S3b: dispatch is scigent's. :meth:`FanoutSession.dispatch_spec` always returns an explicit
  ``run_in_background`` (fresh: ``True``; fork: ``False`` = foreground, one coordinator wake), and
  ``CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS`` = this B's slot cap (the CLI's own cap is a hard 20).
* S5: ``TaskStop`` is never in B's tools and is denied on the main thread; ``SendMessage`` reaches only
  a running child of this B (:meth:`FanoutSession.relay` asks for it); a second
  ``TaskStarted`` for a task (a resume of a completed child) or a ``TaskStarted`` for a child that is
  already terminal is answered with ``stop_task`` (exactly-once guard). ``stop_task`` is the hard stop.

Creation modes (plan §3.0 'delegation' fork mode, §3.2.0, §3.2.2)
-----------------------------------------------------------------
* ``fresh``: no resume; system prompt = ``fanout_prompts.render_coordinator_system_prompt``.
* ``fork`` in-handler: ``sessions.fork.fork_cli_session("delegation", A_sdk_sid,
  up_to_message_id=<uuid of A's assistant entry holding the delegate tool_use P_A>,
  stub_overrides={P_A: fanout_prompts.render_delegation_stub(...)}, config_dir=...)`` then connect
  ``resume=<fork sid>`` (no ``fork_session`` flag: the offline fork already copied). The handler waits
  for B's ``system/init`` <= ``init_wait_s``.
* ``snapshot``: the same offline fork taken in the handler (the fork file IS the snapshot); the
  connect happens when a slot frees.
* ``deferred``: only if the in-handler fork is refused (``ForkError``): forked in
  :func:`run_turn_epilogue` under ``lock_for(A)``; rows carry ``launch_wait='host_turn'``.
No ``sessions`` row is created for B (fork policy ``delegation``); children are parented to A.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import dataclasses
import enum
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from scigent.agents.capability_policy import HOST_ONLY_TOOL_NAMES

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scigent.config import ScigentConfig
    from scigent.delegation.agent_defs import AgentDefinitionSpec
    from scigent.delegation.fanout_bridge import FanoutBridge, FanoutSink
    from scigent.delegation.fanout_gate import ChildGateEntry, DispatchSpec, FanoutGate
    from scigent.model.providers.worker_process import LiveSession, WorkerProcessManager
    from scigent.runtime.capacity import CapacityManager
    from scigent.sessions.fork import CliFork

logger = logging.getLogger(__name__)

__all__ = [
    "FANOUT_EXIT_REASONS",
    "RETENTION_INDEX_NAME",
    "CoordinatorState",
    "FanoutChildSpec",
    "FanoutCreation",
    "FanoutHandle",
    "FanoutRequest",
    "FanoutSession",
    "FanoutSupervisor",
    "FanoutTimers",
    "InHostDelegates",
    "apply_fanout_retention",
    "child_specs_by_brief",
    "current_fanout_supervisor",
    "get_fanout_supervisor",
    "on_host_interrupt",
    "on_host_released",
    "reset_fanout_supervisor",
    "run_turn_epilogue",
    "select_fanout_mode",
]

FanoutMode = Literal["fresh", "fork"]
#: How B is (or will be) created for the fork part.
FanoutCreation = Literal["fresh", "fork_in_handler", "fork_snapshot", "fork_deferred"]

#: Sweep / supervisor exit reasons (their status mapping lives in ``delegation/query.py``).
FANOUT_EXIT_REASONS: tuple[str, ...] = (
    "fanout_dispatch_failed",
    "fanout_capacity_timeout",
    "fanout_stalled",
    "fanout_process_lost",
    "fanout_stopped",
    "fanout_memory_pressure",
)

#: S3b: the CLI rejects (does not queue) subagents past 20 concurrent per process.
CLI_MAX_CONCURRENT_SUBAGENTS = 20
#: Coordinator ``max_turns`` per ``query()`` (plan §3.2.4).
COORDINATOR_MAX_TURNS = 4
#: The per-config-dir index of B CLI sessions this server created (Q-12 retention).
RETENTION_INDEX_NAME = "scigent_fanout_sessions.jsonl"
#: Child deadline exit reasons (``query.classify_exit`` buckets them as timeouts).
_CHILD_DEADLINE_REASON = "child_timeout"
_TREE_DEADLINE_REASON = "tree_timeout"
#: The per-child seatbelt (``ChildGateEntry.seatbelt``, built in ``spawn``) words a passed tree bound
#: ``tree_deadline``; the kernel and ``query.classify_exit`` know it as ``tree_timeout``.
_SEATBELT_EXIT_REASONS = {"tree_deadline": _TREE_DEADLINE_REASON}


def _exit_reason_for_breach(reason: str) -> str:
    return _SEATBELT_EXIT_REASONS.get(reason, reason)


def _seatbelt_breach(spec: FanoutChildSpec) -> str | None:
    """The child's own seatbelt clock (the same check PreToolUse runs), as an exit reason, or None.

    The timers poll it so a deadline preempts a child that is mid-generation and makes no tool call
    (PreToolUse alone would only see the breach at the child's next call)."""
    seatbelt = getattr(spec.gate_entry, "seatbelt", None)
    if seatbelt is None:
        return None
    try:
        breach = seatbelt()
    except Exception:  # noqa: BLE001 — a broken clock must not stop the timers
        logger.exception("fan-out child %s: seatbelt check failed", spec.child_session_id)
        return None
    return _exit_reason_for_breach(breach) if breach else None


# Handle warnings (model-facing: folded into the delegate_parallel result). This module is their home.
WARN_NO_FORK_SOURCE = "the host transcript could not be forked; inherit briefs run as fresh persona children"
WARN_WAITING_FOR_HOST_TURN = "waiting for the host turn to end before these delegates start"
WARN_QUEUED = "queued until a fan-out slot is free"
WARN_REFUSED = "refused: no fan-out capacity (fanout_capacity_timeout)"


class CoordinatorState(str, enum.Enum):
    """B's own lifecycle (children have theirs in ``delegate_runtime.fanout_state``)."""

    QUEUED = "queued"  # waiting for a fan-out process slot
    CONNECTING = "connecting"
    DISPATCHING = "dispatching"  # a coordinator query() is in flight
    WAITING = "waiting"  # children running; no coordinator query in flight
    DRAINING = "draining"  # all children terminal; sending DONE / disconnecting
    CLOSED = "closed"


@dataclass(frozen=True)
class FanoutTimers:
    """Plan §3.2.9 timers. Defaults are the plan's; ``from_config`` reads the config knobs."""

    mint_to_queue_s: float = 30.0
    dispatch_s: float = 60.0  # no matching Agent call → re-ask once → fanout_dispatch_failed
    stall_s: float = 900.0  # ScigentConfig.child_stall_s
    coordinator_stall_s: float = 300.0
    init_wait_s: float = 5.0  # in-handler fork: wait for B's system/init
    unbound_agent_s: float = 30.0  # fanout_bridge.UNBOUND_AGENT_TIMEOUT_S
    child_deadline_s: float = 3600.0
    tick_s: float = 1.0
    #: After every child is terminal: how long to wait for the coordinator's last ResultMessage (its
    #: cost) before disconnecting; past it the coordinator cost is rebuilt from B's JSONL.
    drain_s: float = 15.0
    #: After ``stop_task``: how long the CLI's terminal TaskUpdated may take before the supervisor
    #: finalizes the child itself (same reason).
    stop_confirm_s: float = 10.0

    @classmethod
    def from_config(cls, config: ScigentConfig) -> FanoutTimers:
        return cls(stall_s=float(config.child_stall_s), coordinator_stall_s=float(config.turn_stall_s))


@dataclass
class FanoutChildSpec:
    """One B-routed brief, fully resolved by the handler (workstream D, ``spawn.py``) BEFORE B exists.

    The child's ``sessions`` row already exists (pre-minted by ``spawn._mint_child``,
    ``fanout_state='minted'``) and is registered on the bridge by :class:`FanoutSession`.
    """

    child_session_id: str
    brief_id: str
    background_task_id: str
    persona: str  # "" = ad-hoc delegated_worker
    context: Literal["fresh", "inherit"]
    definition: AgentDefinitionSpec  # agent_defs.build_agent_definition(..., brief=...)
    dispatch: DispatchSpec  # what PreToolUse(Agent) writes via updatedInput
    gate_entry: ChildGateEntry  # per-child ToolGate, scope, DispatchContext, seatbelt
    brief_row_id: int | None = None
    turn_id: int = 1
    user_id_int: int = 1
    deadline_monotonic: float | None = None
    #: (additive, wave-2 B) The child's scoped scigent ``ToolSpec`` objects; B's one ``scigent_tools``
    #: server is built from the union over its children (served through ``dispatch_resolver``).
    tool_specs: tuple[Any, ...] = ()
    #: Same-process children only: moves this pre-minted row to a new fan-out process after
    #: :meth:`InHostDelegates.claim_fallback` won.
    fallback: Callable[[], Any] | None = None
    #: (additive, X3) The session that delegated this child (None = the request's host). A nested
    #: child's parent is itself a delegated child; the supervisor's cascade stop walks these edges.
    parent_session_id: str | None = None
    #: False for a foreground child: its caller reads the result inline, so no done-notice is published.
    publish_finished: bool = True


@dataclass
class FanoutRequest:
    """One ``delegate_parallel`` call's B part (built by workstream D in the handler thread)."""

    fanout_id: str
    host_session_id: str
    children: list[FanoutChildSpec]
    mode: FanoutMode
    cwd: str  # == A's cwd (required by resume)
    #: A's CLI session id and the delegate tool_use id P_A (``DispatchContext.tool_use_id``); required
    #: for ``mode="fork"``.
    host_sdk_session_id: str | None = None
    host_tool_use_id: str | None = None
    tree_deadline_monotonic: float | None = None
    claude_config_dir: str | None = None  # Phase 0.5 rule; None = CLI default
    model: str | None = None  # coordinator model (fresh); ignored in fork
    mute_children: bool = False
    #: Live (non-durable) effects sink for the bridge; default = workstream D's
    #: ``fanout_sink.SessionUpdatesFanoutSink`` (session-updates WS + child page streams).
    sink: FanoutSink | None = None
    #: (additive, X3) Depth of ``host_session_id`` on the one delegation counter (its children are
    #: ``parent_depth + 1``); sets B's ``CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH``.
    parent_depth: int = 0


@dataclass(frozen=True)
class FanoutHandle:
    """What the handler folds into the ``delegate_parallel`` result (one entry per B child)."""

    fanout_id: str
    creation: FanoutCreation
    tasks: tuple[dict[str, Any], ...]  # {brief_index, background_task_id, child_session_id, status}
    warnings: tuple[str, ...] = ()  # e.g. inherit downgraded in fresh mode, "waiting for host turn"


def select_fanout_mode(contexts: Sequence[str]) -> FanoutMode:
    """Plan §3.2.0 mode for the B part: fork iff any brief is ``inherit``, else fresh."""
    return "fork" if any(c == "inherit" for c in contexts) else "fresh"


def child_specs_by_brief(specs: Sequence[FanoutChildSpec]) -> Mapping[str, FanoutChildSpec]:
    """Index helper (dedups; raises on a duplicate brief id)."""
    out: dict[str, FanoutChildSpec] = {}
    seen_children: set[str] = set()
    for spec in specs:
        if spec.brief_id in out:
            raise ValueError(f"duplicate brief id {spec.brief_id!r} in one fan-out")
        if spec.child_session_id in seen_children:
            raise ValueError(f"duplicate child session {spec.child_session_id!r} in one fan-out")
        out[spec.brief_id] = spec
        seen_children.add(spec.child_session_id)
    return out


# ------------------------------------------------------------------------------------------------
# Shared helpers
# ------------------------------------------------------------------------------------------------


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _fanout_sink_module() -> Any:
    try:
        from scigent.delegation import fanout_sink  # workstream D
    except ImportError:
        return None
    return fanout_sink


def _default_sink(host_session_id: str) -> FanoutSink | None:
    mod = _fanout_sink_module()
    cls = getattr(mod, "SessionUpdatesFanoutSink", None) if mod is not None else None
    if cls is None:
        return None
    try:
        return cls(host_session_id=host_session_id)
    except Exception:  # noqa: BLE001 — no live UI is better than no fan-out
        logger.exception("fanout: SessionUpdatesFanoutSink construction failed")
        return None


def _default_activity_emitter() -> Callable[[Any], None] | None:
    mod = _fanout_sink_module()
    return getattr(mod, "emit_activity", None) if mod is not None else None


def _default_store() -> Any:
    from scigent.state.db import get_state_db

    return get_state_db()


def _owner_generation() -> str:
    from scigent.model.providers import worker_process

    gen = getattr(worker_process, "OWNER_GENERATION", None)
    return str(gen) if gen is not None else f"pid{os.getpid()}"


def _merge_runtime(store: Any, child_session_id: str, patch: Mapping[str, Any]) -> None:
    """Merge keys into a child's ``delegate_runtime`` JSON (best effort)."""
    try:
        merge = getattr(store, "merge_delegate_runtime", None)
        if merge is not None:
            merge(child_session_id, dict(patch))
            return
        row = store.get_session(child_session_id)
        if row is None:
            return
        raw = row.get("delegate_runtime")
        runtime = json.loads(raw) if isinstance(raw, str) and raw else dict(raw or {})
        runtime.update(patch)
        store.set_delegate_runtime(child_session_id, runtime)
    except Exception:  # noqa: BLE001
        logger.exception("fanout: delegate_runtime merge failed for %s", child_session_id)


def _find_cut_uuid(entries: Sequence[Mapping[str, Any]], tool_use_id: str) -> str | None:
    """The uuid of A's assistant entry that carries the delegate ``tool_use`` P_A."""
    for entry in entries:
        if entry.get("type") != "assistant":
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, Mapping) and block.get("type") == "tool_use" and block.get("id") == tool_use_id:
                uid = entry.get("uuid")
                return str(uid) if uid else None
    return None


# ------------------------------------------------------------------------------------------------
# Retention (Q-12)
# ------------------------------------------------------------------------------------------------


def _record_retention(config_dir: Path, *, sdk_session_id: str, fanout_id: str, kind: str) -> None:
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"sid": sdk_session_id, "fanout_id": fanout_id, "kind": kind, "t": time.time()})
        with (config_dir / RETENTION_INDEX_NAME).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        logger.exception("fanout: retention index write failed under %s", config_dir)


def _session_artifacts(config_dir: Path, sid: str) -> list[Path]:
    paths: list[Path] = []
    projects = config_dir / "projects"
    if projects.is_dir():
        paths += list(projects.glob(f"*/{sid}.jsonl"))
        paths += [p for p in projects.glob(f"*/{sid}") if p.is_dir()]
    tmp_claude = Path(tempfile.gettempdir()) / "claude"
    if tmp_claude.is_dir():
        paths += [p for p in tmp_claude.glob(f"*/{sid}") if p.is_dir()]
    return paths


def _remove(path: Path) -> int:
    try:
        if path.is_dir():
            n = sum(1 for p in path.rglob("*") if p.is_file())
            shutil.rmtree(path, ignore_errors=True)
            return n
        path.unlink(missing_ok=True)
        return 1
    except OSError:
        logger.exception("fanout: retention could not remove %s", path)
        return 0


def apply_fanout_retention(
    config_dir: Path, *, now: float | None = None, days: float = 7.0, live_session_ids: frozenset[str] = frozenset()
) -> int:
    """Delete the transcripts (``<sid>.jsonl``, ``<sid>/subagents``) and CLI ``tasks`` dirs of every
    B session in ``config_dir``'s retention index older than ``days``, never a live one. Returns the
    number of files removed; the index keeps the entries not yet expired."""
    index = Path(config_dir) / RETENTION_INDEX_NAME
    try:
        lines = index.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    now = time.time() if now is None else now
    cutoff = now - days * 86400.0
    keep: list[str] = []
    removed = 0
    for line in lines:
        try:
            entry = json.loads(line)
            sid, t = str(entry["sid"]), float(entry["t"])
        except (ValueError, KeyError, TypeError):
            continue
        if sid in live_session_ids or t > cutoff:
            keep.append(line)
            continue
        for path in _session_artifacts(Path(config_dir), sid):
            removed += _remove(path)
    tmp = index.with_suffix(".tmp")
    tmp.write_text("".join(f"{line}\n" for line in keep), encoding="utf-8")
    os.replace(tmp, index)
    return removed


# ------------------------------------------------------------------------------------------------
# FanoutSession
# ------------------------------------------------------------------------------------------------


class FanoutSession:
    """One B process. Runs entirely on the fanout loop; sync entry points hop onto it."""

    def __init__(
        self,
        request: FanoutRequest,
        *,
        manager: WorkerProcessManager,
        capacity: CapacityManager | None,
        timers: FanoutTimers,
        bridge_factory: Callable[[FanoutRequest], FanoutBridge] | None = None,
        gate_factory: Callable[[FanoutSession], FanoutGate] | None = None,
        options_hook: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        store: Any = None,
    ) -> None:
        """``gate_factory`` / ``options_hook`` / ``store`` are additive (wave-2 B): the gate defaults to
        ``FanoutGate(main_thread_policy="coordinator")``; ``options_hook`` may rewrite the
        ``ClaudeAgentOptions`` kwargs (CLI path, env base) before B's mandatory env is enforced."""
        if not request.children:
            raise ValueError("a fan-out needs at least one child")
        self.request = request
        self.fanout_id = request.fanout_id
        self.manager = manager
        self.capacity = capacity
        self.timers = timers
        self.lt = manager.fanout_loop
        self._specs: dict[str, FanoutChildSpec] = dict(child_specs_by_brief(request.children))
        self._order: list[str] = [s.brief_id for s in request.children]
        self._by_child: dict[str, FanoutChildSpec] = {s.child_session_id: s for s in request.children}
        self._store = store
        self.bridge: FanoutBridge = bridge_factory(request) if bridge_factory else self._default_bridge()
        for spec in request.children:
            if self.bridge.child_by_brief(spec.brief_id) is None:
                self.bridge.register_child(
                    child_session_id=spec.child_session_id,
                    brief_id=spec.brief_id,
                    persona=spec.persona,
                    background_task_id=spec.background_task_id,
                    brief_row_id=spec.brief_row_id,
                    turn_id=spec.turn_id,
                    user_id_int=spec.user_id_int,
                    publish=spec.publish_finished,
                )
        self.gate: FanoutGate = gate_factory(self) if gate_factory else self._default_gate()
        self._options_hook = options_hook
        self._lock = threading.RLock()
        self._state = CoordinatorState.QUEUED
        self.creation: FanoutCreation = "fresh" if request.mode == "fresh" else "fork_in_handler"
        self.fork: CliFork | None = None
        self.client: Any = None
        self.pid: int | None = None
        self.tree: Any = None
        self.permit: Any = None
        self.sdk_session_id: str | None = None
        self.config_dir: Path | None = Path(request.claude_config_dir) if request.claude_config_dir else None
        # dispatch bookkeeping (BriefBook)
        self._offered: dict[str, float] = {}
        self._reasked: set[str] = set()
        self._claims: dict[str, str] = {}  # brief → Agent tool_use id P
        self._claimed_at: dict[str, float] = {}
        self._cancelled: set[str] = set()
        self._slot_cap_at_start: int | None = None
        # reader / S5 guard
        self._started_tasks: set[str] = set()
        self._stopped_agents: set[str] = set()
        self._stop_requested_at: dict[str, tuple[float, str]] = {}
        self._pending_uuids: set[str] = set()
        self._last_b_message = time.monotonic()
        self._connect_started: float | None = None
        self._final_result_seen = False
        # loop objects (created in start)
        self._init_event: asyncio.Event | None = None
        self._done_event: asyncio.Event | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._finishing = False
        self._swept = False
        self._swept_ids: list[str] = []
        # The in-flight sweep, so a concurrent caller on the same loop waits for its result.
        self._sweep_done: asyncio.Future[None] | None = None
        self.exit_reason: str | None = None
        self._worker_row_id: int | None = None
        self._fork_system_prompt_path: Path | None = None
        self.closed = threading.Event()
        self.created_at = time.monotonic()

    # -- defaults ---------------------------------------------------------------------------------

    def _store_ref(self) -> Any:
        if self._store is None:
            # ``bridge`` does not exist yet while ``_default_bridge`` is building it (production: no
            # injected store), so look it up defensively.
            self._store = getattr(getattr(self, "bridge", None), "_store", None) or _default_store()
        return self._store

    def _default_bridge(self) -> FanoutBridge:
        from scigent.delegation.fanout_bridge import FanoutBridge

        req = self.request
        return FanoutBridge(
            fanout_id=req.fanout_id,
            parent_session_id=req.host_session_id,
            store=self._store_ref(),
            sink=req.sink or _default_sink(req.host_session_id),
            emit_activity=_default_activity_emitter(),
            unbound_timeout_s=self.timers.unbound_agent_s,
            mode=req.mode,
            mute_children=req.mute_children,
        )

    def _default_gate(self) -> FanoutGate:
        from scigent.delegation.fanout_gate import FanoutGate

        return FanoutGate(
            bridge=self.bridge,
            briefs=self,
            child_entry=self._child_entry,
            main_thread_policy="coordinator",
            host_only_tools=HOST_ONLY_TOOL_NAMES,
            on_breach=self._on_breach,
        )

    def _child_entry(self, child_session_id: str) -> ChildGateEntry | None:
        spec = self._by_child.get(child_session_id)
        return spec.gate_entry if spec is not None else None

    def _on_breach(self, child_session_id: str, reason: str) -> None:
        """Gate seatbelt tripped: ``stop_task`` the child (callable from any thread)."""
        asyncio.run_coroutine_threadsafe(
            self.stop_child(child_session_id, _exit_reason_for_breach(reason)), self.lt.loop
        )

    # -- BriefBook (fanout_gate) ------------------------------------------------------------------

    @property
    def run_in_background(self) -> bool:
        """S3b: fork mode dispatches foreground (one coordinator wake); fresh mode background."""
        return self.request.mode != "fork"

    def dispatch_spec(self, brief_id: str) -> DispatchSpec | None:
        spec = self._specs.get(brief_id)
        if spec is None:
            return None
        return dataclasses.replace(spec.dispatch, run_in_background=self.run_in_background)

    def claim_dispatch(self, brief_id: str, tool_use_id: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            spec = self._specs.get(brief_id)
            if spec is None:
                return False, f"unknown brief {brief_id!r}"
            owner = self._claims.get(brief_id)
            if owner is not None:
                return (True, "") if owner == tool_use_id else (False, f"brief {brief_id!r} was already dispatched")
            if brief_id in self._cancelled or self._is_finalized(brief_id):
                return False, f"brief {brief_id!r} is already finished"
            if brief_id not in self._offered:
                return False, f"brief {brief_id!r} is not released yet; wait for a free slot"
            if self._deadline_passed(spec, now):
                return False, f"brief {brief_id!r} is past its deadline"
            if self._live_claims() >= self._slot_cap():
                return False, "the concurrent delegate cap is reached; wait for a free slot"
            self._claims[brief_id] = tool_use_id
            self._claimed_at[brief_id] = now
            return True, ""

    def release_dispatch(self, brief_id: str, tool_use_id: str) -> None:
        """BriefBook extension (``fanout_gate``): the gate won the claim for ``tool_use_id`` but the
        bridge join then refused the call. Undo that claim only (never another call's), so the
        dispatch timer can re-ask the brief."""
        with self._lock:
            if self._claims.get(brief_id) == tool_use_id:
                del self._claims[brief_id]
                self._claimed_at.pop(brief_id, None)

    # -- slot bookkeeping --------------------------------------------------------------------------

    def _is_finalized(self, brief_id: str) -> bool:
        child = self.bridge.child_by_brief(brief_id)
        return child is None or child.finalized

    def _deadline_passed(self, spec: FanoutChildSpec, now: float) -> bool:
        tree = self.request.tree_deadline_monotonic
        return (spec.deadline_monotonic is not None and now >= spec.deadline_monotonic) or (
            tree is not None and now >= tree
        )

    def _live_claims(self) -> int:
        return sum(1 for b in self._claims if not self._is_finalized(b))

    def _slot_cap(self) -> int:
        cap = len(self._order)
        if self.capacity is not None:
            try:
                cap = min(cap, int(self.capacity.effective_children_per_fanout()))
            except Exception:  # noqa: BLE001
                logger.exception("fanout %s: effective_children_per_fanout failed", self.fanout_id)
        return max(1, min(cap, CLI_MAX_CONCURRENT_SUBAGENTS))

    def _next_wave(self) -> list[str]:
        with self._lock:
            occupied = sum(1 for b in self._offered if b not in self._cancelled and not self._is_finalized(b))
            room = self._slot_cap() - occupied
            if room <= 0:
                return []
            pending = [
                b
                for b in self._order
                if b not in self._offered and b not in self._cancelled and not self._is_finalized(b)
            ]
            return pending[:room]

    def _rows(self, briefs: Sequence[str]) -> list[Any]:
        from scigent.delegation.fanout_prompts import CoordinatorBriefRow

        return [
            CoordinatorBriefRow(
                brief_id=b,
                subagent_type=self._specs[b].dispatch.subagent_type,
                description=self._specs[b].dispatch.description,
            )
            for b in briefs
        ]

    def _offer(self, briefs: Sequence[str]) -> None:
        now = time.monotonic()
        with self._lock:
            for b in briefs:
                self._offered[b] = now

    # -- lifecycle (coroutines on the fanout loop) --------------------------------------------------

    def prepare_fork(self) -> CliFork:
        """Offline fork of A's transcript cut at P_A with the coordinator stub (sync; the handler
        thread or an executor). Polls up to ``init_wait_s`` for A's assistant entry holding P_A to
        reach disk. Raises ``ForkError`` / ``FileNotFoundError`` when A cannot be forked."""
        from scigent.delegation.fanout_prompts import render_delegation_stub
        from scigent.sessions.fork import ForkError, fork_cli_session, locate_session_file, read_chain_entries

        if self.fork is not None:
            return self.fork
        req = self.request
        if not req.host_sdk_session_id or not req.host_tool_use_id:
            raise ForkError("fork mode needs the host CLI session id and the delegate tool_use id")
        deadline = time.monotonic() + self.timers.init_wait_s
        cut: str | None = None
        while True:
            try:
                path = locate_session_file(req.host_sdk_session_id, directory=req.cwd, config_dir=req.claude_config_dir)
                cut = _find_cut_uuid(read_chain_entries(path), req.host_tool_use_id)
            except FileNotFoundError:
                cut = None
            if cut is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if cut is None:
            raise ForkError(f"host transcript has no assistant entry carrying {req.host_tool_use_id}")
        stub = render_delegation_stub(
            host_session_id=req.host_session_id, fanout_id=self.fanout_id, brief_ids=self._order
        )
        self.fork = fork_cli_session(
            "delegation",
            req.host_sdk_session_id,
            directory=req.cwd,
            up_to_message_id=cut,
            config_dir=req.claude_config_dir,
            parent_label=req.host_session_id,
            stub_overrides={req.host_tool_use_id: stub},
        )
        if self.config_dir is None:
            self.config_dir = self.fork.path.parent.parent.parent
        _record_retention(self.config_dir, sdk_session_id=self.fork.session_id, fanout_id=self.fanout_id, kind="fork")
        # §3.3.2: the fork file is A's already-billed history plus the stub; a crash rebuild of B's
        # coordinator cost prices only what B appends after it.
        try:
            with self.fork.path.open("rb") as fh:
                prefix_lines = sum(1 for _ in fh)
            self.bridge.set_coordinator_prefix(self.fork.path, prefix_lines)
        except (OSError, AttributeError):
            logger.warning("fanout %s: could not measure the fork prefix", self.fanout_id, exc_info=True)
        self._snapshot_host_system_prompt()
        return self.fork

    def _snapshot_host_system_prompt(self) -> None:
        """Fork mode: B resumes A's history, so it runs under A's EXACT system prompt (the static
        layers the forked conversation was written under; without one the SDK would pass an empty
        ``--system-prompt``). A's worker writes it to ``<cwd>/.scigent_system_prompt.md``
        (``claude_code._system_prompt_as_file``); B takes a private copy at fork time."""
        src = Path(self.request.cwd) / ".scigent_system_prompt.md"
        try:
            data = src.read_bytes()
        except OSError:
            logger.warning("fanout %s: no host system prompt at %s; B keeps the CLI default", self.fanout_id, src)
            return
        fd, tmp = tempfile.mkstemp(prefix=f"scigent_fanout_{self.fanout_id}_", suffix=".md")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        self._fork_system_prompt_path = Path(tmp)

    async def start(self) -> None:
        """Acquire the process permit, build options (``agents`` from the specs' definitions, tools
        ``{Agent}``, hooks/can_use_tool → the gate, env incl.
        ``CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS`` = cap, 1 h cache TTLs, never
        ``CLAUDE_CODE_FORK_SUBAGENT``), connect, start the reader and the timer task, dispatch the first
        wave. Fork mode: offline fork + stub first (see module doc). A failure finalizes every child
        through the exit sweep and returns (it never raises past the sweep, except cancellation)."""
        loop = asyncio.get_running_loop()
        self._init_event = asyncio.Event()
        self._done_event = asyncio.Event()
        if self._swept:
            return
        self._state = CoordinatorState.CONNECTING
        self._connect_started = time.monotonic()
        self._tasks.append(loop.create_task(self._timer_loop(), name=f"fanout-timers-{self.fanout_id}"))
        try:
            await self._acquire_permit()
            if self.request.mode == "fork" and self.fork is None:
                await self.lt.run_in_executor(self.prepare_fork)
            first = self._next_wave()
            for b in self._order:
                if b not in first:
                    await self.lt.run_in_executor(self.bridge.mark_queued, b)
            options = self._build_options(first)
            await self._connect(options)
            self._tasks.append(loop.create_task(self._reader(), name=f"fanout-reader-{self.fanout_id}"))
            self._tasks.append(loop.create_task(self._watch(), name=f"fanout-watch-{self.fanout_id}"))
            self._offer(first)
            if self.request.mode == "fork":
                from scigent.delegation.fanout_prompts import render_coordinator_system_prompt

                await self._query(render_coordinator_system_prompt(self._rows(first), mode="fork"))
            else:
                from scigent.delegation.fanout_prompts import render_coordinator_start_query

                await self._query(render_coordinator_start_query())
        except asyncio.CancelledError:
            await self._finish("fanout_stopped", kill=True)
            raise
        except Exception as exc:  # noqa: BLE001 — every failure ends in the sweep
            from scigent.runtime.capacity import CapacityTimeout

            reason = "fanout_capacity_timeout" if isinstance(exc, CapacityTimeout) else "fanout_dispatch_failed"
            logger.exception("fanout %s: start failed (%s)", self.fanout_id, reason)
            await self._finish(reason, kill=True)

    async def _acquire_permit(self) -> None:
        if self.capacity is None or self.permit is not None:
            return
        n = len(self._order)
        weight = self.capacity.fanout_weight_mb(n)
        self.permit = await self.capacity.semaphore.acquire_async(weight, kind="fanout", label=self.fanout_id)

    def _env(self, base: Mapping[str, str] | None) -> dict[str, str]:
        """B's env: the given base (default: the hermetic worker env) + B's mandatory keys."""
        if base is None:
            from scigent.model.providers.worker_env import build_claude_worker_env

            base = build_claude_worker_env(overrides={"OTEL_SERVICE_NAME": "scigent-fanout-coordinator"})
        env = dict(base)
        if self.request.claude_config_dir:
            env["CLAUDE_CONFIG_DIR"] = str(self.request.claude_config_dir)
        cap = self._slot_cap_at_start or self._slot_cap()
        env.update(
            {
                "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h",
                "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h",
                "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": str(cap),
                # Never: it removes run_in_background from the Agent schema (plan §3.2.2). '' shadows an
                # inherited value under the SDK's env merge.
                "CLAUDE_CODE_FORK_SUBAGENT": "",
            }
        )
        # X3: the CLI's own subagent nesting cap follows the one depth counter (the gate stays
        # authoritative for every nested call).
        from scigent.config import ScigentConfig
        from scigent.delegation.depth import cli_spawn_depth_env

        env.update(cli_spawn_depth_env(ScigentConfig.from_env(), self.request.parent_depth))
        return env

    # -- X3: adopting a nested child into this running B ------------------------------------------------

    def can_adopt(self, spec: FanoutChildSpec) -> bool:
        """True when this running B can serve ``spec`` without a new process: it is connected and not
        draining, the child's dispatch names an agent definition B registered at connect and its scigent
        tools are served by B's MCP server."""
        with self._lock:
            if self._finishing or self.client is None or spec.brief_id in self._specs:
                return False
            if self._state not in (CoordinatorState.DISPATCHING, CoordinatorState.WAITING):
                return False
            agents = getattr(self, "_agent_names", None) or frozenset()
            served = getattr(self, "_served_tool_names", None) or frozenset()
        if spec.dispatch.subagent_type not in agents:
            return False
        return {getattr(t, "name", None) for t in spec.tool_specs} <= set(served)

    def adopt(self, spec: FanoutChildSpec) -> bool:
        """Register a nested child on this B (bridge row, brief book, gate entry); the next tick
        offers it to the coordinator like any follow-up wave. False when :meth:`can_adopt` is not."""
        if not self.can_adopt(spec):
            return False
        with self._lock:
            self._specs[spec.brief_id] = spec
            self._order.append(spec.brief_id)
            self._by_child[spec.child_session_id] = spec
            self.request.children.append(spec)
        if self.bridge.child_by_brief(spec.brief_id) is None:
            self.bridge.register_child(
                child_session_id=spec.child_session_id,
                brief_id=spec.brief_id,
                persona=spec.persona,
                background_task_id=spec.background_task_id,
                brief_row_id=spec.brief_row_id,
                turn_id=spec.turn_id,
                user_id_int=spec.user_id_int,
                publish=spec.publish_finished,
            )
        return True

    def session_tools(self) -> list[str]:
        """S1c: ``{Agent}`` plus the ``SendMessage`` relay, never TaskStop (S5)."""
        from scigent.delegation import fanout_gate

        return sorted(fanout_gate.COORDINATOR_ALLOWED_TOOLS | {fanout_gate.RELAY_TOOL})

    def _mcp_servers(self) -> dict[str, Any]:
        """B's one ``scigent_tools`` server: the union of the children's scoped ToolSpecs plus every
        internal tool a child definition names (``expand_tool_result``; the ``find_tools`` /
        ``request_tool`` meta pair), all resolved per call through the S1 binding (an unbound call or
        a child whose ``DispatchContext`` lacks the handle is refused)."""
        from scigent.tools.mcp_server import SERVER_NAME, _make_expand_tool, build_mcp_server, make_meta_tools
        from scigent.tool_cache import TOOL_NAME as EXPAND_TOOL_NAME

        specs: dict[str, Any] = {}
        named: set[str] = set()
        prefix = f"mcp__{SERVER_NAME}__"
        for child in self.request.children:
            for spec in child.tool_specs:
                specs.setdefault(getattr(spec, "name", repr(spec)), spec)
            named.update(t[len(prefix) :] for t in getattr(child.definition, "tools", ()) or () if t.startswith(prefix))
        extra: list[Any] = []
        if EXPAND_TOOL_NAME in named and EXPAND_TOOL_NAME not in specs:
            extra.append(_make_expand_tool(None, dispatch_resolver=self._resolve_dispatch))
        if {"find_tools", "request_tool"} & named and not {"find_tools", "request_tool"} & set(specs):
            extra.extend(make_meta_tools(None, None, dispatch_resolver=self._resolve_dispatch))
        if not specs and not extra:
            return {}
        return {
            SERVER_NAME: build_mcp_server(
                list(specs.values()), extra_tools=extra or None, dispatch_resolver=self._resolve_dispatch
            )
        }

    async def _resolve_dispatch(self, tool_use_id: str | None, tool_name: str) -> Any:
        """``DispatchResolver`` for B's ``scigent_tools`` server (S1): T → X → child, fail closed."""
        try:
            return self.gate.resolve_dispatch(tool_use_id, tool_name)
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: resolve_dispatch(%s, %s) failed", self.fanout_id, tool_use_id, tool_name)
            return None

    def _build_options(self, first_wave: Sequence[str]) -> Any:
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

        from scigent.config import resolve_claude_cli_path
        from scigent.delegation.fanout_gate import PRE_TOOL_USE_HOOK_TIMEOUT_S

        self._slot_cap_at_start = self._slot_cap()
        agents: dict[str, Any] = {}
        for spec in self.request.children:
            agents.setdefault(spec.definition.name, spec.definition.to_sdk())
        bridge_hook = [HookMatcher(hooks=[self._hook_bridge])]
        kw: dict[str, Any] = {
            "cli_path": resolve_claude_cli_path(),
            "cwd": self.request.cwd,
            "tools": self.session_tools(),
            "agents": agents,
            "mcp_servers": self._mcp_servers(),
            "hooks": {
                # S10: a raising / timed-out PreToolUse callback must fail CLOSED (default is open).
                "PreToolUse": [
                    HookMatcher(
                        hooks=[self._hook_pre_tool_use], timeout=PRE_TOOL_USE_HOOK_TIMEOUT_S, on_failure="block"
                    )
                ],
                "PostToolUse": bridge_hook,
                "PostToolUseFailure": bridge_hook,
                "SubagentStart": bridge_hook,
                "SubagentStop": bridge_hook,
            },
            "can_use_tool": self._can_use_tool,
            "permission_mode": "default",
            "forward_subagent_text": True,
            "max_turns": COORDINATOR_MAX_TURNS,
            "env": None,
            "setting_sources": [],
            "plugins": [],
            "strict_mcp_config": True,
            "extra_args": {"disable-slash-commands": None},
        }
        if self.request.mode == "fork":
            assert self.fork is not None
            kw["resume"] = self.fork.session_id
            if self._fork_system_prompt_path is not None:
                kw["system_prompt"] = {"type": "file", "path": str(self._fork_system_prompt_path.resolve())}
        else:
            from scigent.delegation.fanout_prompts import render_coordinator_system_prompt

            kw["system_prompt"] = render_coordinator_system_prompt(self._rows(first_wave), mode="fresh")
            if self.request.model:
                kw["model"] = self.request.model
        if self._options_hook is not None:
            kw = self._options_hook(dict(kw)) or kw
        kw["env"] = self._env(kw.get("env"))
        # S1c/S5 are not negotiable by a hook.
        kw["tools"] = self.session_tools()
        kw.pop("fork_session", None)
        if self.config_dir is None and kw["env"].get("CLAUDE_CONFIG_DIR"):
            self.config_dir = Path(kw["env"]["CLAUDE_CONFIG_DIR"])
        # X3 adoption bookkeeping: what this B can serve once connected (see :meth:`can_adopt`).
        self._agent_names = frozenset(agents)
        self._served_tool_names = frozenset(
            getattr(t, "name", None) for spec in self.request.children for t in spec.tool_specs
        )
        return ClaudeAgentOptions(**kw)

    async def _connect(self, options: Any) -> None:
        from claude_agent_sdk import ClaudeSDKClient

        from scigent.model.providers import model_catalog, proc_tree
        from scigent.model.providers.worker_process import _client_pid

        client = ClaudeSDKClient(options)
        try:
            await client.connect()
        except BaseException:
            with contextlib.suppress(BaseException):
                await client.disconnect()
            raise
        self.client = client
        await model_catalog.capture_from_client(client)
        self.pid = _client_pid(client)
        self.tree = proc_tree.track(self.pid) if self.pid is not None else None
        self._last_b_message = time.monotonic()
        await self.lt.run_in_executor(self._record_worker_row)

    def _record_worker_row(self) -> None:
        record = getattr(self._store_ref(), "record_worker_process", None)
        if record is None or self.pid is None:
            return
        try:
            import psutil

            create_time = psutil.Process(self.pid).create_time()
        except Exception:  # noqa: BLE001
            create_time = 0.0
        try:
            self._worker_row_id = record(
                kind="fanout",
                session_id=self.request.host_session_id,
                sdk_session_id=self.fork.session_id if self.fork else None,
                pid=self.pid,
                create_time=create_time,
                owner_generation=_owner_generation(),
            )
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: worker_processes row insert failed", self.fanout_id)

    def _update_worker_row(self, state: str) -> None:
        update = getattr(self._store_ref(), "update_worker_process", None)
        if update is None or self._worker_row_id is None:
            return
        try:
            update(self._worker_row_id, state=state, sdk_session_id=self.sdk_session_id)
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: worker_processes row update failed", self.fanout_id)

    async def _query(self, text: str) -> str:
        """One coordinator ``query()`` stamped with a uuid (matched via ``ResultMessage.user_message_uuid(s)``)."""
        uid = str(uuid.uuid4())
        with self._lock:
            self._pending_uuids.add(uid)
        self._state = CoordinatorState.DISPATCHING
        self._last_b_message = time.monotonic()

        async def one() -> Any:
            yield {
                "type": "user",
                "uuid": uid,
                "message": {"role": "user", "content": text},
                "parent_tool_use_id": None,
            }

        await self.client.query(one())
        return uid

    async def wait_init(self, timeout_s: float) -> bool:
        """True once B's ``system/init`` arrived (in-handler fork waits on this)."""
        deadline = time.monotonic() + timeout_s
        while self._init_event is None:
            if self._swept or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.02)
        try:
            await asyncio.wait_for(self._init_event.wait(), max(0.0, deadline - time.monotonic()))
        except (asyncio.TimeoutError, TimeoutError):
            return False
        return True

    async def wait_closed(self) -> None:
        while not self.closed.is_set():
            await asyncio.sleep(0.05)

    # -- reader ---------------------------------------------------------------------------------------

    async def _reader(self) -> None:
        client = self.client
        try:
            async for msg in client.receive_messages():
                self._last_b_message = time.monotonic()
                await self._on_message(msg)
                if self._finishing:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — ProcessError / CLIConnectionError / a torn stream
            logger.info("fanout %s: B stream ended with %r", self.fanout_id, exc)
        if not self._finishing:
            reason = "fanout_stopped" if self._all_terminal() else "fanout_process_lost"
            logger.info("fanout %s: B exited (%s)", self.fanout_id, reason)
            await self._finish(reason, kill=True)

    async def _on_message(self, msg: Any) -> None:
        name = type(msg).__name__
        if getattr(msg, "subtype", None) == "init" and name == "SystemMessage":
            sid = (getattr(msg, "data", None) or {}).get("session_id")
            if isinstance(sid, str) and sid and self.sdk_session_id is None:
                self.sdk_session_id = sid
                if self.fork is None and self.config_dir is not None:
                    _record_retention(self.config_dir, sdk_session_id=sid, fanout_id=self.fanout_id, kind="fresh")
            if self._init_event is not None:
                self._init_event.set()
        if name == "TaskStartedMessage":
            await self._s5_guard(msg)
        if name == "RateLimitEvent":
            # O3: B is a model process on the same subscription; its sample feeds the usage governor.
            from scigent.runtime import plan_usage

            plan_usage.record_event(msg)
        try:
            await self.lt.run_in_executor(self.bridge.handle_message, msg)
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: bridge.handle_message failed", self.fanout_id)
        if name == "AssistantMessage" and getattr(msg, "parent_tool_use_id", None):
            try:
                self.gate.on_subagent_assistant(msg)
            except Exception:  # noqa: BLE001
                logger.exception("fanout %s: gate.on_subagent_assistant failed", self.fanout_id)
        if name == "ResultMessage":
            self._on_result(msg)
        self._check_done()

    async def _s5_guard(self, msg: Any) -> None:
        """S5: a SendMessage to a completed child RESUMES it (a second TaskStarted for the same task).
        Bind only the first TaskStarted; stop a resumed task or one whose child is already terminal."""
        task_id = getattr(msg, "task_id", None)
        call_id = getattr(msg, "tool_use_id", None)
        if not isinstance(task_id, str):
            return
        resumed = task_id in self._started_tasks
        self._started_tasks.add(task_id)
        brief = next((b for b, p in self._claims.items() if p == call_id), None)
        terminal_child = brief is not None and (brief in self._cancelled or self._is_finalized(brief))
        if resumed or terminal_child:
            logger.warning(
                "fanout %s: task %s started again (resumed=%s, terminal child=%s); stopping it",
                self.fanout_id, task_id, resumed, terminal_child,
            )  # fmt: skip
            await self._stop_task(task_id)

    def _on_result(self, msg: Any) -> None:
        uuids = set(getattr(msg, "user_message_uuids", None) or [])
        one = getattr(msg, "user_message_uuid", None)
        if one:
            uuids.add(one)
        with self._lock:
            self._pending_uuids -= uuids
            pending = bool(self._pending_uuids)
        if not pending and self._state is CoordinatorState.DISPATCHING:
            self._state = CoordinatorState.WAITING
        if self._all_terminal():
            self._final_result_seen = True
        status = getattr(msg, "api_error_status", None)
        if status in (429, 529) and self.capacity is not None:
            with contextlib.suppress(Exception):
                self.capacity.record_api_overload()

    def _all_terminal(self) -> bool:
        return all(c.finalized for c in self.bridge.children())

    def _check_done(self) -> None:
        if self._done_event is not None and self._all_terminal():
            self._done_event.set()

    async def _watch(self) -> None:
        """All children terminal → drain (wait for the coordinator's last result) → normal exit."""
        assert self._done_event is not None
        await self._done_event.wait()
        self._state = CoordinatorState.DRAINING
        deadline = time.monotonic() + self.timers.drain_s
        while time.monotonic() < deadline:
            quiet = time.monotonic() - self._last_b_message >= 0.5
            if self._final_result_seen and not self._pending_uuids and quiet:
                break
            await asyncio.sleep(0.1)
        await self._finish("fanout_stopped", kill=False)

    # -- hooks ----------------------------------------------------------------------------------------

    async def _hook_pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        from scigent.delegation.fanout_gate import DENY_COORDINATOR, MAIN_THREAD_DENIED_TOOLS

        self._last_b_message = time.monotonic()
        if hook_input.get("agent_id") is None and hook_input.get("tool_name") in MAIN_THREAD_DENIED_TOOLS:
            return _deny(DENY_COORDINATOR)  # S5 belt-and-braces (the gate denies it too)
        try:
            out = await self.gate.pre_tool_use(hook_input, tool_use_id, context)
        except Exception:  # noqa: BLE001 — I2: an exception is a deny
            logger.exception("fanout %s: gate.pre_tool_use failed", self.fanout_id)
            return _deny("scigent fan-out gate error")
        return out if isinstance(out, dict) else _deny("scigent fan-out gate error")

    async def _hook_bridge(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        self._last_b_message = time.monotonic()
        try:
            await self.lt.run_in_executor(self.bridge.handle_hook, dict(hook_input), tool_use_id)
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: bridge hook failed", self.fanout_id)
        self._check_done()
        return {}

    async def _can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        try:
            return await self.gate.can_use_tool(tool_name, tool_input, context)
        except Exception:  # noqa: BLE001
            from claude_agent_sdk import PermissionResultDeny

            logger.exception("fanout %s: gate.can_use_tool failed", self.fanout_id)
            return PermissionResultDeny(message="scigent fan-out gate error")

    # -- timers ---------------------------------------------------------------------------------------

    async def _timer_loop(self) -> None:
        while not self._finishing:
            await asyncio.sleep(self.timers.tick_s)
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — one bad tick must not stop the timers
                logger.exception("fanout %s: timer tick failed", self.fanout_id)

    async def _tick(self) -> None:
        now = time.monotonic()
        t = self.timers
        if self._finishing:
            return
        if self.client is None:
            if self._connect_started is not None and now - self._connect_started >= t.mint_to_queue_s:
                logger.warning("fanout %s: B did not connect within %.0fs", self.fanout_id, t.mint_to_queue_s)
                await self._finish("fanout_dispatch_failed", kill=True)
            return
        # Children with no progress (§3.2.9 started → stall_s).
        for child in self.bridge.idle_children(t.stall_s):
            if child.child_session_id not in self._stop_requested_at:
                await self.stop_child(child.child_session_id, "fanout_stalled")
        # Unbound agents (no join): stop them; there is no row to finalize.
        for agent_id in self.bridge.expired_unbound_agents():
            if agent_id not in self._stopped_agents:
                await self._stop_task(agent_id)
        # Deadlines.
        for spec in self._specs.values():
            child = self.bridge.child_by_brief(spec.brief_id)
            if child is None or child.finalized or spec.child_session_id in self._stop_requested_at:
                continue
            tree = self.request.tree_deadline_monotonic
            if tree is not None and now >= tree:
                await self.stop_child(spec.child_session_id, _TREE_DEADLINE_REASON)
            elif spec.deadline_monotonic is not None and now >= spec.deadline_monotonic:
                await self.stop_child(spec.child_session_id, _CHILD_DEADLINE_REASON)
            elif (breach := _seatbelt_breach(spec)) is not None:
                await self.stop_child(spec.child_session_id, breach)
        # stop_task with no terminal from the CLI → finalize it ourselves.
        for csid, (t0, reason) in list(self._stop_requested_at.items()):
            spec = self._by_child[csid]
            if self._is_finalized(spec.brief_id):
                self._stop_requested_at.pop(csid, None)
            elif now - t0 >= t.stop_confirm_s:
                self._stop_requested_at.pop(csid, None)
                await self.lt.run_in_executor(self.bridge.finalize_child, csid, None, reason)
        # Dispatch timer: offered but no Agent call → re-ask once → fanout_dispatch_failed.
        with self._lock:
            missing = [
                b
                for b, t0 in self._offered.items()
                if b not in self._claims and b not in self._cancelled and now - t0 >= t.dispatch_s
            ]
            missing = [b for b in missing if not self._is_finalized(b)]
            failed = [b for b in missing if b in self._reasked]
            reask = [b for b in missing if b not in self._reasked]
            # Claimed but never started (e.g. the CLI rejected it over its cap).
            unstarted = [
                b
                for b, t0 in self._claimed_at.items()
                if now - t0 >= t.dispatch_s
                and b not in self._cancelled
                and not self._is_finalized(b)
                and getattr(self.bridge.child_by_brief(b), "agent_id", None) is None
            ]
            for b in failed + unstarted:
                self._cancelled.add(b)
            for b in reask:
                self._reasked.add(b)
                self._offered[b] = now
        for b in failed + unstarted:
            await self.lt.run_in_executor(
                self.bridge.finalize_child, self._specs[b].child_session_id, None, "fanout_dispatch_failed"
            )
        if reask:
            from scigent.delegation.fanout_prompts import render_reask_query

            await self._query(render_reask_query(self._rows(reask)))
        # Coordinator stall: a query in flight and nothing from B for coordinator_stall_s.
        if self._pending_uuids and now - self._last_b_message >= t.coordinator_stall_s:
            logger.warning("fanout %s: coordinator stalled for %.0fs", self.fanout_id, t.coordinator_stall_s)
            await self.kill("fanout_stalled")
            return
        await self._maybe_dispatch_next()
        self._check_done()

    async def _maybe_dispatch_next(self) -> None:
        """Follow-up wave (plan §3.2.5) once the coordinator is idle and slots are free."""
        if self._pending_uuids or self.client is None or self._finishing:
            return
        if self.capacity is not None:
            try:
                if not self.capacity.child_dispatch_allowed():
                    return
            except Exception:  # noqa: BLE001
                logger.exception("fanout %s: child_dispatch_allowed failed", self.fanout_id)
        wave = self._next_wave()
        if not wave:
            return
        from scigent.delegation.fanout_prompts import render_dispatch_query

        self._offer(wave)
        await self._query(render_dispatch_query(self._rows(wave)))

    # -- stop / kill / sweep ----------------------------------------------------------------------------

    async def _stop_task(self, task_id: str) -> None:
        self._stopped_agents.add(task_id)
        client = self.client
        if client is None:
            return
        try:
            await client.stop_task(task_id)
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: stop_task(%s) failed", self.fanout_id, task_id)

    async def stop_child(self, child_session_id: str, reason: str = "fanout_stopped") -> bool:
        """``bridge.note_stop_requested`` then ``client.stop_task(task_id)``; a not-yet-started child is
        finalized directly. The CLI's terminal ``TaskUpdated{killed}`` lands via the bridge."""
        spec = self._by_child.get(child_session_id)
        if spec is None:
            return False
        child = self.bridge.child_by_brief(spec.brief_id)
        if child is None or child.finalized:
            return False
        with self._lock:
            self._cancelled.add(spec.brief_id)
        await self.lt.run_in_executor(self.bridge.note_stop_requested, child_session_id, reason)
        if child.agent_id and self.client is not None:
            self._stop_requested_at[child_session_id] = (time.monotonic(), reason)
            await self._stop_task(child.agent_id)
        else:
            await self.lt.run_in_executor(self.bridge.finalize_child, child_session_id, None, reason)
            self._check_done()
        return True

    async def relay(self, child_session_id: str, text: str) -> bool:
        """Ask the coordinator to pass ``text`` to a running child with SendMessage; False when it is not running."""
        from scigent.delegation.fanout_prompts import render_relay_request

        spec = self._by_child.get(child_session_id)
        child = self.bridge.child_by_brief(spec.brief_id) if spec is not None else None
        if child is None or child.finalized or not child.agent_id or self.client is None or self._finishing:
            return False
        await self._query(render_relay_request(agent_id=child.agent_id, message=text))
        return True

    async def kill(self, reason: str = "fanout_stopped") -> int:
        """Kill B's process tree and run :meth:`sweep`. Returns the number of children finalized."""
        await self._finish(reason, kill=True)
        return len(self._swept_ids)

    async def _finish(self, reason: str, *, kill: bool) -> None:
        """The one exit path: stop the tasks, close/kill B, sweep. Idempotent."""
        if self._finishing:
            return
        self._finishing = True
        self.exit_reason = reason
        self._state = CoordinatorState.DRAINING
        current = asyncio.current_task()
        try:
            for task in self._tasks:
                if task is not current and not task.done():
                    task.cancel()
            await self._close_client(kill=kill)
        finally:
            await self.sweep(reason)

    async def _close_client(self, *, kill: bool) -> None:
        client, tree = self.client, self.tree
        self.client = None
        self.tree = None
        if client is None:
            if tree is not None:
                tree.close()
            return

        def kill_tree() -> None:
            if tree is not None:
                tree.kill()

        if kill:
            await self.lt.run_in_executor(kill_tree)
        try:
            await asyncio.wait_for(client.disconnect(), 10)
        except BaseException as exc:  # noqa: BLE001 — a dead client may raise anything here
            logger.debug("fanout %s: disconnect raised %r; killing", self.fanout_id, exc)
            await self.lt.run_in_executor(kill_tree)
        if tree is not None:
            from scigent.model.providers.worker_process import _pid_alive

            if _pid_alive(self.pid):
                await self.lt.run_in_executor(kill_tree)
            tree.close()

    async def sweep(self, reason: str) -> list[str]:
        """Every exit path (DONE, kill, ProcessError, pressure, disconnect, supervisor exception in a
        ``finally``): ``bridge.sweep(reason)``, release the permit, retention bookkeeping.

        Runs once: a later call returns the first sweep's ids, and a call that overlaps the first one
        on the same loop waits for it instead of returning the not-yet-filled list."""
        if self._swept:
            pending = self._sweep_done
            if pending is not None and not pending.done() and pending.get_loop() is asyncio.get_running_loop():
                await asyncio.shield(pending)
            return list(self._swept_ids)
        self._swept = True
        self._sweep_done = asyncio.get_running_loop().create_future()
        self._finishing = True
        if self.exit_reason is None:
            self.exit_reason = reason
        loop_ok = self.lt.in_loop()

        async def hop(fn: Callable[..., Any], *args: Any) -> Any:
            return await self.lt.run_in_executor(fn, *args) if loop_ok else fn(*args)

        try:
            try:
                self._swept_ids = list(await hop(self.bridge.sweep, reason))
            except Exception:  # noqa: BLE001
                logger.exception("fanout %s: bridge sweep failed", self.fanout_id)
            for child in self.bridge.children():
                with contextlib.suppress(Exception):
                    self.gate.forget(child.child_session_id)
            if self.client is None and self._connect_started is not None and not self._final_result_seen:
                with contextlib.suppress(Exception):
                    await hop(self.bridge.rebuild_coordinator_cost)
        finally:
            if self.permit is not None:
                with contextlib.suppress(Exception):
                    self.permit.release()
            await hop(self._update_worker_row, "ended")
            if self._fork_system_prompt_path is not None:
                with contextlib.suppress(OSError):
                    self._fork_system_prompt_path.unlink(missing_ok=True)
            self._state = CoordinatorState.CLOSED
            self.closed.set()
            if not self._sweep_done.done():
                self._sweep_done.set_result(None)
        return list(self._swept_ids)

    @property
    def state(self) -> CoordinatorState:
        return self._state

    def live_child_ids(self) -> list[str]:
        return [c.child_session_id for c in self.bridge.children() if not c.finalized]

    def owns(self, child_session_id: str) -> bool:
        return child_session_id in self._by_child

    def session_ids(self) -> frozenset[str]:
        """B's CLI session ids (fork file and/or the init session) — never deleted by retention."""
        ids = {self.sdk_session_id, self.fork.session_id if self.fork else None}
        return frozenset(i for i in ids if i)


# ------------------------------------------------------------------------------------------------
# Q-11: in-host delegates
# ------------------------------------------------------------------------------------------------


class InHostDelegates:
    """Q-11: background ``delegate_task`` children as Claude Code background subagents inside the host's
    OWN live process. One per host ``LiveSession`` (created lazily on the first host-routed brief).

    Bridge ``fanout_id = f"host:{host_session_id}"``, ``mode="in_host"``, parent = the host. The gate
    runs with ``main_thread_policy="host"``. Registered with the host ``LiveSession`` as its agent
    router + background sink (workstream A's ``LiveSession.attach_agent_router``)."""

    def __init__(
        self,
        host_session_id: str,
        live: LiveSession,
        *,
        timers: FanoutTimers,
        bridge_factory: Callable[[InHostDelegates], FanoutBridge] | None = None,
        gate_factory: Callable[[InHostDelegates], FanoutGate] | None = None,
        store: Any = None,
        capacity: CapacityManager | None = None,
    ) -> None:
        """``bridge_factory`` / ``gate_factory`` / ``store`` / ``capacity`` are additive (tests and
        wiring). With a ``capacity`` manager each minted child holds a ``single_delegate`` permit (its
        measured charge) until it is terminal or handed to a new process."""
        self.host_session_id = host_session_id
        self.live = live
        self.timers = timers
        self.fanout_id = f"host:{host_session_id}"
        self._store = store
        self._capacity = capacity
        self._permits: dict[str, Any] = {}
        self._stopped_agents: set[str] = set()
        #: Bridge work (DB writes, transcript pricing) runs here, in arrival order, never on the
        #: shared host loop (created lazily; only when a message arrives on that loop).
        self._serial: concurrent.futures.ThreadPoolExecutor | None = None
        if bridge_factory is not None:
            self.bridge = bridge_factory(self)
        else:
            from scigent.delegation.fanout_bridge import FanoutBridge

            self.bridge = FanoutBridge(
                fanout_id=self.fanout_id,
                parent_session_id=host_session_id,
                store=store if store is not None else _default_store(),
                sink=_default_sink(host_session_id),
                emit_activity=_default_activity_emitter(),
                unbound_timeout_s=timers.unbound_agent_s,
                mode="in_host",
                on_child_cost=self._note_child_cost,
            )
        self._lock = threading.RLock()
        self._specs: dict[str, FanoutChildSpec] = {}
        self._by_child: dict[str, FanoutChildSpec] = {}
        self._claims: dict[str, str] = {}
        self._fallback: set[str] = set()
        self._minted_at: dict[str, float] = {}
        self._started_tasks: set[str] = set()
        self._stop_requested_at: dict[str, tuple[float, str]] = {}
        self._swept = False
        self._timer_future: Any = None
        if gate_factory is not None:
            self._gate = gate_factory(self)
        else:
            from scigent.delegation.fanout_gate import FanoutGate

            self._gate = FanoutGate(
                bridge=self.bridge,
                briefs=self,
                child_entry=lambda csid: self._by_child[csid].gate_entry if csid in self._by_child else None,
                main_thread_policy="host",
                host_only_tools=HOST_ONLY_TOOL_NAMES,
                on_breach=lambda csid, reason: self.stop_child(csid, _exit_reason_for_breach(reason)),
            )
        attach = getattr(live, "attach_agent_router", None)
        if attach is not None:
            attach(self)

    # -- registration / BriefBook --------------------------------------------------------------------

    def mint(self, spec: FanoutChildSpec) -> None:
        """Register a host-routed brief (row already minted by D, ``fanout_state='minted'``)."""
        with self._lock:
            if self._swept:
                raise RuntimeError(f"in-host delegates of {self.host_session_id} were swept")
            if spec.brief_id in self._specs:
                raise ValueError(f"brief {spec.brief_id!r} already minted on {self.fanout_id}")
        permit = None
        if self._capacity is not None:
            # Raises CapacityTimeout past the admission wait: the caller runs the row in a new process.
            permit = self._capacity.semaphore.acquire(
                self._capacity.in_host_subagent_weight_mb(), kind="single_delegate", label=spec.brief_id
            )
        with self._lock:
            if self._swept:
                if permit is not None:
                    permit.release()
                raise RuntimeError(f"in-host delegates of {self.host_session_id} were swept")
            self._permits[spec.child_session_id] = permit
            self._specs[spec.brief_id] = spec
            self._by_child[spec.child_session_id] = spec
            self._minted_at[spec.brief_id] = time.monotonic()
        self.bridge.register_child(
            child_session_id=spec.child_session_id,
            brief_id=spec.brief_id,
            persona=spec.persona,
            background_task_id=spec.background_task_id,
            brief_row_id=spec.brief_row_id,
            turn_id=spec.turn_id,
            user_id_int=spec.user_id_int,
            publish=spec.publish_finished,
        )
        self._ensure_timers()

    def dispatch_spec(self, brief_id: str) -> DispatchSpec | None:
        spec = self._specs.get(brief_id)
        if spec is None or brief_id in self._fallback:
            return None
        return dataclasses.replace(spec.dispatch, run_in_background=True)

    def claim_dispatch(self, brief_id: str, tool_use_id: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            spec = self._specs.get(brief_id)
            if spec is None:
                return False, f"unknown brief {brief_id!r}"
            if brief_id in self._fallback:
                return False, f"brief {brief_id!r} already runs in a new process"
            owner = self._claims.get(brief_id)
            if owner is not None:
                return (True, "") if owner == tool_use_id else (False, f"brief {brief_id!r} was already dispatched")
            child = self.bridge.child_by_brief(brief_id)
            if child is None or child.finalized:
                return False, f"brief {brief_id!r} is already finished"
            if spec.deadline_monotonic is not None and now >= spec.deadline_monotonic:
                return False, f"brief {brief_id!r} is past its deadline"
            self._claims[brief_id] = tool_use_id
            return True, ""

    def release_dispatch(self, brief_id: str, tool_use_id: str) -> None:
        """BriefBook extension: undo a claim the bridge join refused (the brief stays unclaimed, so
        the host model may retry or the new-process fallback takes it)."""
        with self._lock:
            if self._claims.get(brief_id) == tool_use_id:
                del self._claims[brief_id]

    def claim_fallback(self, brief_id: str) -> bool:
        """The host turn ended (or ``dispatch_s`` elapsed) without the host model calling ``Agent`` for
        this brief: atomically take it back for a new process. Exactly one of
        :meth:`claim_dispatch` / this method wins per brief."""
        with self._lock:
            if brief_id not in self._specs or brief_id in self._claims or brief_id in self._fallback:
                return False
            child = self.bridge.child_by_brief(brief_id)
            if child is None or child.finalized:
                return False
            self._fallback.add(brief_id)
            # The new process owns this row's terminal now: the in-process flag keeps this bridge's
            # sweep and joins away from it (no CAS is written here).
            child.finalized = True
        self._release_permit(self._specs[brief_id].child_session_id)  # the new process holds its own
        with contextlib.suppress(Exception):
            self._gate.forget(self._specs[brief_id].child_session_id)
        return True

    def unclaimed_briefs(self) -> list[str]:
        with self._lock:
            out = []
            for b in self._specs:
                if b in self._claims or b in self._fallback:
                    continue
                child = self.bridge.child_by_brief(b)
                if child is None or not child.finalized:  # None: mint() is still registering it
                    out.append(b)
            return out

    def fallback_unclaimed(self) -> list[str]:
        """End of the host turn / ``dispatch_s``: hand every unclaimed brief to a new process."""
        moved = []
        for brief_id in self.unclaimed_briefs():
            if self.claim_fallback(brief_id) and self._run_fallback(brief_id):
                moved.append(brief_id)
        return moved

    def _run_fallback(self, brief_id: str) -> bool:
        """Run a brief whose :meth:`claim_fallback` won in a new process. A raise, or a
        refusal (``{"ok": False, ...}``, e.g. ``background_capacity_full``: nothing was started),
        takes the row back and finalizes it ``fanout_dispatch_failed`` through the bridge (one
        terminal, one wake), exactly once."""
        spec = self._specs[brief_id]
        failure: str | None = None
        try:
            if spec.fallback is None:
                raise RuntimeError("no fallback wired for this brief")
            result = spec.fallback()
            if not result or (isinstance(result, Mapping) and result.get("ok") is False):
                failure = (
                    str((result or {}).get("error") or "no result") if isinstance(result, Mapping) else "no result"
                )
        except Exception as exc:  # noqa: BLE001 — fall back to a terminal failure, exactly once
            logger.exception("in-host %s: fallback of %s failed", self.fanout_id, brief_id)
            failure = repr(exc)[:200]
        if failure is None:
            return True
        logger.warning("in-host %s: fallback of %s refused (%s)", self.fanout_id, brief_id, failure)
        child = self.bridge.child_by_brief(brief_id)
        with self._lock:
            self._fallback.discard(brief_id)
            self._claims.setdefault(brief_id, "")  # no later Agent claim / fallback
            if child is not None:
                child.finalized = False
        self.bridge.finalize_child(spec.child_session_id, None, "fanout_dispatch_failed", error=failure)
        return False

    def gate(self) -> FanoutGate:
        return self._gate

    # -- AgentRouter (worker_process, workstream A) ----------------------------------------------------

    async def pre_tool_use(
        self, hook_input: Mapping[str, Any], tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            out = await self._gate.pre_tool_use(hook_input, tool_use_id, context)
        except Exception:  # noqa: BLE001
            logger.exception("in-host %s: gate.pre_tool_use failed", self.fanout_id)
            return _deny("scigent fan-out gate error")
        return out if isinstance(out, dict) else _deny("scigent fan-out gate error")

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        try:
            return await self._gate.can_use_tool(tool_name, tool_input, context)
        except Exception:  # noqa: BLE001
            from claude_agent_sdk import PermissionResultDeny

            logger.exception("in-host %s: gate.can_use_tool failed", self.fanout_id)
            return PermissionResultDeny(message="scigent fan-out gate error")

    async def hook(
        self, event: str, hook_input: Mapping[str, Any], tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        payload = {**hook_input, "hook_event_name": hook_input.get("hook_event_name", event)}
        try:
            serial = self._serial_executor()
            if serial is not None:
                # Off the shared host loop (DB writes, a CAS, transcript pricing), in arrival order.
                await asyncio.wrap_future(serial.submit(self.bridge.handle_hook, payload, tool_use_id))
            else:
                self.bridge.handle_hook(payload, tool_use_id)
        except Exception:  # noqa: BLE001
            logger.exception("in-host %s: bridge hook %s failed", self.fanout_id, event)
        return {}

    def on_message(self, message: Any) -> None:
        """Every SDK message the host reader sees that belongs to a subagent or is a Task* message
        (during a turn and between turns) — fed to the bridge."""
        name = type(message).__name__
        if name == "TaskStartedMessage":
            task_id = getattr(message, "task_id", None)
            if isinstance(task_id, str):
                call_id = getattr(message, "tool_use_id", None)
                resumed = task_id in self._started_tasks
                self._started_tasks.add(task_id)
                brief = next((b for b, p in self._claims.items() if p == call_id), None)
                child = self.bridge.child_by_brief(brief) if brief is not None else None
                known_terminal = child is not None and child.finalized
                if resumed or known_terminal:
                    self._stop_task(task_id)
        serial = self._serial_executor()
        if serial is not None:
            # Called on the shared host loop: bridge work goes to this router's serial worker.
            try:
                serial.submit(self._handle_message, message)
            except RuntimeError:  # shut down by a sweep: nothing left to record
                return
        else:
            self._handle_message(message)

    def _handle_message(self, message: Any) -> None:
        try:
            self.bridge.handle_message(message)
        except Exception:  # noqa: BLE001
            logger.exception("in-host %s: bridge.handle_message failed", self.fanout_id)
        if type(message).__name__ == "AssistantMessage" and getattr(message, "parent_tool_use_id", None):
            with contextlib.suppress(Exception):
                self._gate.on_subagent_assistant(message)

    def _serial_executor(self) -> concurrent.futures.ThreadPoolExecutor | None:
        """The per-router serial worker, only when called on the host loop (tests and other threads
        run the bridge inline)."""
        lt = getattr(self.live, "lt", None)
        in_loop = getattr(lt, "in_loop", None)
        if lt is None or not callable(in_loop) or not in_loop():
            return None
        with self._lock:
            if self._serial is None and not self._swept:
                self._serial = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix=f"inhost-{self.host_session_id[:8]}"
                )
            return self._serial

    def owns_tool_use(self, tool_use_id: str | None) -> bool:
        """(additive) True when ``tool_use_id`` was a subagent call recorded by this router's gate
        (the host's MCP resolver then never falls through to the host turn binding)."""
        if not tool_use_id:
            return False
        with contextlib.suppress(Exception):
            return isinstance(self._gate.bindings.agent_for(tool_use_id), str)
        return False

    def _note_child_cost(self, usd: float) -> None:
        """The host CLI's cumulative cost already includes this in-process child's spend: offset
        the host's next turn (or wake) delta by it (§3.3.2; no double count)."""
        add = getattr(self.live, "add_in_host_spend", None)
        if callable(add):
            add(usd)

    def _release_permit(self, child_session_id: str) -> None:
        with self._lock:
            permit = self._permits.pop(child_session_id, None)
        if permit is not None:
            with contextlib.suppress(Exception):
                permit.release()

    def _release_finished_permits(self) -> None:
        with self._lock:
            done = [csid for csid, p in self._permits.items() if p is not None and self._child_done(csid)]
        for csid in done:
            self._release_permit(csid)

    def _child_done(self, child_session_id: str) -> bool:
        spec = self._by_child.get(child_session_id)
        child = self.bridge.child_by_brief(spec.brief_id) if spec is not None else None
        return child is not None and child.finalized

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any:
        """S1 binding for an in-host child's MCP call. ``tool_name`` (the bare scigent name, when the
        caller has it) lets the gate also check it equals the tool PreToolUse recorded for T."""
        try:
            return self._gate.resolve_dispatch(tool_use_id, tool_name)
        except Exception:  # noqa: BLE001
            logger.exception("in-host %s: resolve_dispatch failed", self.fanout_id)
            return None

    def live_count(self) -> int:
        """Non-terminal children: the host ``LiveSession`` must not be evicted/recycled while > 0."""
        return sum(1 for c in self.bridge.children() if not c.finalized)

    def live_child_ids(self) -> list[str]:
        return [c.child_session_id for c in self.bridge.children() if not c.finalized]

    def owns(self, child_session_id: str) -> bool:
        return child_session_id in self._by_child

    # -- stop / sweep -----------------------------------------------------------------------------------

    def _stop_task(self, task_id: str) -> None:
        self._stopped_agents.add(task_id)
        client = getattr(self.live, "client", None)
        lt = getattr(self.live, "lt", None)
        if client is None or lt is None:
            return
        try:
            lt.submit(client.stop_task(task_id))
        except Exception:  # noqa: BLE001
            logger.exception("in-host %s: stop_task(%s) failed", self.fanout_id, task_id)

    def stop_child(self, child_session_id: str, reason: str = "fanout_stopped") -> bool:
        """(additive) ``stop_task`` one in-host child; a not-yet-started child is finalized directly."""
        spec = self._by_child.get(child_session_id)
        if spec is None:
            return False
        child = self.bridge.child_by_brief(spec.brief_id)
        if child is None or child.finalized:
            return False
        self.bridge.note_stop_requested(child_session_id, reason)
        if child.agent_id and getattr(self.live, "client", None) is not None:
            self._stop_requested_at[child_session_id] = (time.monotonic(), reason)
            self._stop_task(child.agent_id)
        else:
            with self._lock:
                self._fallback.discard(spec.brief_id)
                self._claims.setdefault(spec.brief_id, "")  # no later Agent claim / fallback
            self.bridge.finalize_child(child_session_id, None, reason)
        return True

    def relay_agent_id(self, child_session_id: str) -> str | None:
        """The CLI agent id a relay to this running child addresses, or None when it is not running."""
        spec = self._by_child.get(child_session_id)
        child = self.bridge.child_by_brief(spec.brief_id) if spec is not None else None
        if child is None or child.finalized or not child.agent_id:
            return None
        return child.agent_id

    def stop_all(self, reason: str = "fanout_stopped") -> int:
        return sum(1 for csid in self.live_child_ids() if self.stop_child(csid, reason))

    def sweep(self, reason: str) -> list[str]:
        """Host process lost / released / recycled with children live."""
        with self._lock:
            self._swept = True
            serial, self._serial = self._serial, None
        if serial is not None:
            serial.shutdown(wait=False)
        won = self.bridge.sweep(reason)
        for child in self.bridge.children():
            with contextlib.suppress(Exception):
                self._gate.forget(child.child_session_id)
        for csid in list(self._permits):
            self._release_permit(csid)
        detach = getattr(self.live, "detach_agent_router", None)
        if detach is not None:
            with contextlib.suppress(Exception):
                detach(self)
        if self._timer_future is not None:
            self._timer_future.cancel()
        return won

    # -- timers ----------------------------------------------------------------------------------------

    def _ensure_timers(self) -> None:
        lt = getattr(self.live, "lt", None)
        if lt is None:
            return
        with self._lock:
            if self._timer_future is not None or self._swept:
                return
            self._timer_future = lt.submit(self._timer_loop())

    def _idle(self) -> bool:
        """Nothing for the timers to watch: no live child, no unclaimed brief, no pending stop."""
        return self.live_count() == 0 and not self.unclaimed_briefs() and not self._stop_requested_at

    async def _timer_loop(self) -> None:
        """1 s ticks while there is something to watch; exits when idle (``mint`` restarts it)."""
        while not self._swept:
            await asyncio.sleep(self.timers.tick_s)
            try:
                await asyncio.get_running_loop().run_in_executor(None, self.tick)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("in-host %s: timer tick failed", self.fanout_id)
            with self._lock:
                if self._idle():
                    self._timer_future = None
                    return

    def tick(self, now: float | None = None) -> None:
        """One timer pass (sync; also driven directly by tests)."""
        now = time.monotonic() if now is None else now
        t = self.timers
        stale = [b for b in self.unclaimed_briefs() if now - self._minted_at.get(b, now) >= t.dispatch_s]
        if stale:
            with self._lock:
                stale = [b for b in stale if b not in self._claims]
            for b in stale:
                if self.claim_fallback(b):
                    self._run_fallback(b)
        for child in self.bridge.idle_children(t.stall_s):
            if child.child_session_id not in self._stop_requested_at:
                self.stop_child(child.child_session_id, "fanout_stalled")
        for spec in list(self._specs.values()):
            child = self.bridge.child_by_brief(spec.brief_id)
            if child is None or child.finalized or spec.child_session_id in self._stop_requested_at:
                continue
            if spec.deadline_monotonic is not None and now >= spec.deadline_monotonic:
                self.stop_child(spec.child_session_id, _CHILD_DEADLINE_REASON)
            elif (breach := _seatbelt_breach(spec)) is not None:
                # The tree bound (and any other seatbelt clock) preempts too, not only at PreToolUse.
                self.stop_child(spec.child_session_id, breach)
        for csid, (t0, reason) in list(self._stop_requested_at.items()):
            if self._child_done(csid):
                self._stop_requested_at.pop(csid, None)
            elif now - t0 >= t.stop_confirm_s:
                self._stop_requested_at.pop(csid, None)
                self.bridge.finalize_child(csid, None, reason)
        for agent_id in self.bridge.expired_unbound_agents():
            if agent_id not in self._stopped_agents:
                self._stop_task(agent_id)
        self._release_finished_permits()


# ------------------------------------------------------------------------------------------------
# FanoutSupervisor
# ------------------------------------------------------------------------------------------------


class FanoutSupervisor:
    """Process-wide registry and admission for B processes."""

    def __init__(
        self,
        *,
        config: ScigentConfig,
        manager: WorkerProcessManager,
        capacity: CapacityManager | None,
        timers: FanoutTimers | None = None,
        session_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """``session_kwargs`` (additive) are passed to every :class:`FanoutSession` (bridge/gate
        factories, ``options_hook``, ``store``)."""
        self.config = config
        self.manager = manager
        self.capacity = capacity
        self.timers = timers or FanoutTimers.from_config(config)
        self._session_kwargs = dict(session_kwargs or {})
        self._lock = threading.RLock()
        self._live: dict[str, FanoutSession] = {}
        self._queued: collections.deque[FanoutSession] = collections.deque()
        self._deferred: dict[str, list[FanoutSession]] = {}
        self._by_child: dict[str, FanoutSession] = {}
        self._in_host: dict[str, InHostDelegates] = {}
        #: X3: child session -> the session that delegated it (cascade stop walks these edges).
        self._parent_of: dict[str, str] = {}
        self._config_dirs: set[Path] = set()
        self._closed = False

    @property
    def lt(self) -> Any:
        return self.manager.fanout_loop

    # -- admission ---------------------------------------------------------------------------------------

    def _max_processes(self) -> int:
        if self.capacity is not None:
            try:
                return max(1, int(self.capacity.caps.max_fanout_processes))
            except Exception:  # noqa: BLE001
                logger.exception("fanout: capacity caps unavailable")
        return max(1, int(self.config.max_fanout_processes or 2))

    def _can_start_locked(self) -> bool:
        if len(self._live) >= self._max_processes():
            return False
        # Usage governor (throttling plan B.2): at soft/hard plan usage new fan-outs queue, never start.
        from scigent.runtime import usage_governor

        if not usage_governor.admits_new_work():
            return False
        if self.capacity is not None:
            with contextlib.suppress(Exception):
                return bool(self.capacity.admits_new_fanouts())
        return True

    def _queue_has_room_locked(self, host_session_id: str) -> bool:
        per_host = sum(1 for s in self._queued if s.request.host_session_id == host_session_id)
        return per_host < self.config.fanout_queue_per_session and len(self._queued) < self.config.fanout_queue_global

    def _handle(self, session: FanoutSession, status: str, warnings: Sequence[str]) -> FanoutHandle:
        tasks = tuple(
            {
                "brief_index": k,
                "background_task_id": spec.background_task_id,
                "child_session_id": spec.child_session_id,
                "status": status,
            }
            for k, spec in enumerate(session.request.children)
        )
        return FanoutHandle(
            fanout_id=session.fanout_id, creation=session.creation, tasks=tasks, warnings=tuple(warnings)
        )

    def submit(self, request: FanoutRequest) -> FanoutHandle:
        """Sync; called on the host's MCP handler thread (under ``lock_for(A)``). Never blocks longer
        than ``init_wait_s`` (fork in-handler) or the admission queue push. Over the queue bounds →
        children finalized ``fanout_capacity_timeout`` and reported as refusals by the caller."""
        from scigent.sessions.fork import ForkError

        if self._closed:
            raise RuntimeError("fan-out supervisor is shut down")
        child_specs_by_brief(request.children)
        warnings: list[str] = []
        if request.mode == "fork" and not (request.host_sdk_session_id and request.host_tool_use_id):
            request = dataclasses.replace(request, mode="fresh")
            warnings.append(WARN_NO_FORK_SOURCE)
        session = FanoutSession(
            request, manager=self.manager, capacity=self.capacity, timers=self.timers, **self._session_kwargs
        )
        with self._lock:
            for spec in request.children:
                self._by_child[spec.child_session_id] = session
                self._parent_of[spec.child_session_id] = spec.parent_session_id or request.host_session_id
        if request.claude_config_dir:
            self._config_dirs.add(Path(request.claude_config_dir))
        if request.mode == "fork":
            try:
                session.prepare_fork()
            except (ForkError, FileNotFoundError, ValueError) as exc:
                logger.warning(
                    "fanout %s: in-handler fork refused (%s); deferring to the host turn end", session.fanout_id, exc
                )
                session.creation = "fork_deferred"
                with self._lock:
                    self._deferred.setdefault(request.host_session_id, []).append(session)
                store = session._store_ref()
                for spec in request.children:
                    _merge_runtime(store, spec.child_session_id, {"launch_wait": "host_turn"})
                    session.bridge.mark_queued(spec.brief_id)
                return self._handle(session, "launching", [*warnings, WARN_WAITING_FOR_HOST_TURN])
        return self._admit(session, warnings)

    def _admit(self, session: FanoutSession, warnings: list[str]) -> FanoutHandle:
        request = session.request
        with self._lock:
            if self._can_start_locked():
                self._live[session.fanout_id] = session
                outcome = "start"
            elif self._queue_has_room_locked(request.host_session_id):
                self._queued.append(session)
                outcome = "queued"
                if request.mode == "fork":
                    session.creation = "fork_snapshot"
            else:
                outcome = "refused"
        if outcome == "refused":
            # One contract (spawn ``FANOUT_REFUSED_TASK_STATUSES``): a synchronous refusal the model
            # reads in this tool result, rows stamped terminal through the CAS, and NO
            # ChildFinishedEvent (it would be a second, contradictory report).
            for child in session.bridge.children():
                with contextlib.suppress(Exception):
                    session.bridge.finalize_child(
                        child.child_session_id, None, "fanout_capacity_timeout", publish=False
                    )
            self._sweep_unstarted(session, "fanout_capacity_timeout")
            return self._handle(session, "fanout_capacity_timeout", [*warnings, WARN_REFUSED])
        if outcome == "queued":
            for spec in request.children:
                session.bridge.mark_queued(spec.brief_id)
            wait_s = float(self.config.capacity_admission_wait_s)
            if request.tree_deadline_monotonic is not None:
                wait_s = min(wait_s, max(0.0, request.tree_deadline_monotonic - time.monotonic()))
            self.lt.submit(self._expire_queued(session, wait_s))
            return self._handle(session, "queued", [*warnings, WARN_QUEUED])
        self._launch(session)
        if request.mode == "fork":
            try:
                self.lt.call(session.wait_init(self.timers.init_wait_s), self.timers.init_wait_s + 2.0)
            except Exception:  # noqa: BLE001 — B keeps starting; the handler must return
                logger.warning("fanout %s: init wait failed", session.fanout_id)
        return self._handle(session, "launching", warnings)

    def _sweep_unstarted(self, session: FanoutSession, reason: str) -> None:
        if self.lt.in_loop():
            asyncio.ensure_future(session.sweep(reason))
        else:
            self.lt.call(session.sweep(reason), 60)

    def _launch(self, session: FanoutSession) -> None:
        self.lt.submit(self._run(session))

    async def _run(self, session: FanoutSession) -> None:
        try:
            await session.start()
            await session.wait_closed()
        except Exception:  # noqa: BLE001
            logger.exception("fanout %s: session crashed", session.fanout_id)
            with contextlib.suppress(Exception):
                await session.sweep("fanout_process_lost")
        finally:
            self._on_session_closed(session)

    def _on_session_closed(self, session: FanoutSession) -> None:
        with self._lock:
            self._live.pop(session.fanout_id, None)
            if session.config_dir is not None:
                self._config_dirs.add(session.config_dir)
            starts = []
            while self._queued and not self._closed and self._can_start_locked():
                nxt = self._queued.popleft()
                self._live[nxt.fanout_id] = nxt
                starts.append(nxt)
        for nxt in starts:
            self._launch(nxt)

    async def _expire_queued(self, session: FanoutSession, wait_s: float) -> None:
        await asyncio.sleep(wait_s)
        with self._lock:
            if session not in self._queued:
                return
            self._queued.remove(session)
        await session.sweep("fanout_capacity_timeout")

    # -- stop ------------------------------------------------------------------------------------------

    def _unstarted(self, fanout_id: str) -> FanoutSession | None:
        with self._lock:
            for s in self._queued:
                if s.fanout_id == fanout_id:
                    self._queued.remove(s)
                    return s
            for host, sessions in self._deferred.items():
                for s in sessions:
                    if s.fanout_id == fanout_id:
                        sessions.remove(s)
                        return s
        return None

    def submit_nested(self, request: FanoutRequest) -> FanoutHandle:
        """X3 placement for a delegated child's own delegates: the delegator's B adopts them when it
        can serve every one (no new process), else they get a new B through :meth:`submit`."""
        with self._lock:
            owning = self._by_child.get(request.host_session_id)
            live = owning is not None and owning.fanout_id in self._live
        if live and all(owning.can_adopt(spec) for spec in request.children):
            adopted: list[FanoutChildSpec] = []
            for spec in request.children:
                if not owning.adopt(spec):
                    break
                adopted.append(spec)
            if len(adopted) == len(request.children):
                with self._lock:
                    for spec in adopted:
                        self._by_child[spec.child_session_id] = owning
                        self._parent_of[spec.child_session_id] = spec.parent_session_id or request.host_session_id
                return FanoutHandle(
                    fanout_id=owning.fanout_id,
                    creation=owning.creation,
                    tasks=tuple(
                        {
                            "brief_index": k,
                            "background_task_id": spec.background_task_id,
                            "child_session_id": spec.child_session_id,
                            "status": "launching",
                        }
                        for k, spec in enumerate(request.children)
                    ),
                )
            # A partial adoption (B began draining mid-way): the adopted rows stay on B; the rest
            # cannot be split across processes safely, so they are refused like a capacity miss.
            rest = [s for s in request.children if s not in adopted]
            for spec in rest:
                with contextlib.suppress(Exception):
                    owning.bridge.finalize_child(spec.child_session_id, None, "fanout_capacity_timeout", publish=False)
            return FanoutHandle(
                fanout_id=owning.fanout_id,
                creation=owning.creation,
                tasks=tuple(
                    {
                        "brief_index": k,
                        "background_task_id": spec.background_task_id,
                        "child_session_id": spec.child_session_id,
                        "status": "launching" if spec in adopted else "fanout_capacity_timeout",
                    }
                    for k, spec in enumerate(request.children)
                ),
            )
        return self.submit(request)

    def descendants(self, session_id: str) -> list[str]:
        """Every known nested descendant of ``session_id``, deepest first (bottom-up), each once."""
        with self._lock:
            kids: dict[str, list[str]] = {}
            for child, parent in self._parent_of.items():
                kids.setdefault(parent, []).append(child)
        order: list[str] = []
        seen: set[str] = {session_id}

        def visit(sid: str) -> None:
            for kid in kids.get(sid, ()):
                if kid in seen:
                    continue
                seen.add(kid)
                visit(kid)
                order.append(kid)

        visit(session_id)
        return order

    def stop_child(self, child_session_id: str, reason: str = "fanout_stopped") -> bool:
        """Stop one child and, first, every nested descendant of it, bottom-up (X3 cascade stop)."""
        for sid in self.descendants(child_session_id):
            with contextlib.suppress(Exception):
                self._stop_one(sid, reason)
        return self._stop_one(child_session_id, reason)

    def _stop_one(self, child_session_id: str, reason: str) -> bool:
        with self._lock:
            session = self._by_child.get(child_session_id)
            in_host = next((ih for ih in self._in_host.values() if ih.owns(child_session_id)), None)
        if session is not None:
            return bool(self.lt.call(session.stop_child(child_session_id, reason), 60))
        if in_host is not None:
            return in_host.stop_child(child_session_id, reason)
        return False

    def relay(self, child_session_id: str, text: str, send_to_host: Callable[[str, str], bool]) -> bool:
        """Pass ``text`` to a running child through B's coordinator or, in-host, through ``send_to_host(host, request)``."""
        from scigent.delegation.fanout_prompts import render_relay_request

        with self._lock:
            session = self._by_child.get(child_session_id)
            in_host = next((ih for ih in self._in_host.values() if ih.owns(child_session_id)), None)
        if session is not None:
            return bool(self.lt.call(session.relay(child_session_id, text), 60))
        agent_id = in_host.relay_agent_id(child_session_id) if in_host is not None else None
        if agent_id is None:
            return False
        return bool(send_to_host(in_host.host_session_id, render_relay_request(agent_id=agent_id, message=text)))

    def stop_fanout(self, fanout_id: str, reason: str = "fanout_stopped") -> int:
        unstarted = self._unstarted(fanout_id)
        if unstarted is not None:
            self._sweep_unstarted(unstarted, reason)
            return len(unstarted._swept_ids)
        with self._lock:
            session = self._live.get(fanout_id)
        if session is None:
            return 0
        return int(self.lt.call(session.kill(reason), 60))

    def stop_host(self, host_session_id: str, reason: str = "fanout_stopped") -> int:
        """Host Stop / ``gateway.interrupt``: ``stop_task`` every live child of every B of this host
        (and of its :class:`InHostDelegates`)."""
        with self._lock:
            live = [s for s in self._live.values() if s.request.host_session_id == host_session_id]
            unstarted = [s for s in self._queued if s.request.host_session_id == host_session_id]
            unstarted += self._deferred.pop(host_session_id, [])
            for s in unstarted:
                with contextlib.suppress(ValueError):
                    self._queued.remove(s)
            in_host = self._in_host.get(host_session_id)
        count = 0
        # X3: nested descendants (children of this host's children, in this or other B's) first.
        direct = {spec.child_session_id for s in live for spec in s.request.children}
        for sid in self.descendants(host_session_id):
            if sid not in direct:
                with contextlib.suppress(Exception):
                    if self._stop_one(sid, reason):
                        count += 1
        for s in unstarted:
            count += len(s.live_child_ids())
            self._sweep_unstarted(s, reason)
        for s in live:
            for csid in s.live_child_ids():
                if self.lt.call(s.stop_child(csid, reason), 60):
                    count += 1
        if in_host is not None:
            count += in_host.stop_all(reason)
        return count

    def owns_child(self, child_session_id: str) -> bool:
        """True when the child is a live fan-out / in-host child (stop routing in ``spawn.py``)."""
        with self._lock:
            session = self._by_child.get(child_session_id)
            in_hosts = list(self._in_host.values())
        if session is not None and child_session_id in session.live_child_ids():
            return True
        return any(ih.owns(child_session_id) and child_session_id in ih.live_child_ids() for ih in in_hosts)

    # -- Q-11 / deferred ---------------------------------------------------------------------------------

    def in_host(self, host_session_id: str, *, create: bool = False) -> InHostDelegates | None:
        with self._lock:
            ih = self._in_host.get(host_session_id)
            if not create:
                return ih
            live = self.manager.get(host_session_id)
            if ih is not None:
                if ih.live is live or ih.live_count() > 0:
                    return ih
                # The host LiveSession it was attached to is gone (released without a listener
                # firing): its children are all terminal, so a fresh one takes over this host.
                with contextlib.suppress(Exception):
                    ih.sweep("fanout_stopped")
                self._in_host.pop(host_session_id, None)
            if live is None:
                return None
            ih = InHostDelegates(
                host_session_id,
                live,
                timers=self.timers,
                store=self._session_kwargs.get("store"),
                capacity=self.capacity,
            )
            self._in_host[host_session_id] = ih
            return ih

    def pop_in_host(self, host_session_id: str) -> InHostDelegates | None:
        with self._lock:
            return self._in_host.pop(host_session_id, None)

    def deferred_pending(self, host_session_id: str) -> bool:
        with self._lock:
            return bool(self._deferred.get(host_session_id))

    def run_deferred(self, host_session_id: str) -> None:
        """Deferred fork creation at the end of A's turn (still under ``lock_for(A)``)."""
        from scigent.sessions.fork import ForkError

        with self._lock:
            pending = self._deferred.pop(host_session_id, [])
        for session in pending:
            try:
                session.prepare_fork()
            except (ForkError, FileNotFoundError, ValueError):
                logger.exception("fanout %s: deferred fork failed", session.fanout_id)
                self._sweep_unstarted(session, "fanout_dispatch_failed")
                continue
            self._admit(session, [])

    def on_memory_pressure(self, state: str) -> None:
        """Capacity sustained-red listener: kill the newest B with ``fanout_memory_pressure``."""
        if self._closed or state != "red":
            return
        with self._lock:
            live = sorted(self._live.values(), key=lambda s: s.created_at)
        if live:
            newest = live[-1]
            logger.warning("fanout: sustained red memory pressure; killing fan-out %s", newest.fanout_id)
            self.lt.submit(newest.kill("fanout_memory_pressure"))

    def apply_retention(self, *, now: float | None = None, days: float = 7.0, config_dir: Path | None = None) -> int:
        """Q-12: delete forked B JSONLs, snapshot copies and ``tasks`` dirs older than ``days`` (never
        a live B's). Returns files removed."""
        with self._lock:
            dirs = [Path(config_dir)] if config_dir is not None else sorted(self._config_dirs)
            live_ids = frozenset().union(*(s.session_ids() for s in [*self._live.values(), *self._queued]))
        return sum(apply_fanout_retention(d, now=now, days=days, live_session_ids=live_ids) for d in dirs)

    def sessions(self) -> list[FanoutSession]:
        with self._lock:
            return [*self._live.values(), *self._queued, *(s for v in self._deferred.values() for s in v)]

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            live = list(self._live.values())
            unstarted = [*self._queued, *(s for v in self._deferred.values() for s in v)]
            self._queued.clear()
            self._deferred.clear()
            in_hosts = list(self._in_host.values())
            self._in_host.clear()
        # A server shutdown is not a user stop: the children land ``interrupted`` /
        # ``fanout_process_lost`` (recoverable, plan A9), never the non-resumable ``fanout_stopped``.
        for s in unstarted:
            with contextlib.suppress(Exception):
                self._sweep_unstarted(s, "fanout_process_lost")
        for s in live:
            try:
                self.lt.call(s.kill("fanout_process_lost"), 60)
            except Exception:  # noqa: BLE001
                logger.exception("fanout %s: kill at shutdown failed", s.fanout_id)
        for ih in in_hosts:
            with contextlib.suppress(Exception):
                ih.sweep("fanout_process_lost")


_SUPERVISOR: FanoutSupervisor | None = None
_SUPERVISOR_LOCK = threading.Lock()


def current_fanout_supervisor() -> FanoutSupervisor | None:
    """The singleton if it was ever created, else None (never creates it)."""
    return _SUPERVISOR


def get_fanout_supervisor() -> FanoutSupervisor:
    """The process-wide supervisor (created on first use)."""
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        if _SUPERVISOR is None:
            from scigent.config import ScigentConfig
            from scigent.model.providers.worker_process import get_manager
            from scigent.runtime.capacity import get_capacity_manager

            cfg = ScigentConfig.from_env()
            manager = get_manager()
            capacity = get_capacity_manager(cfg)
            sup = FanoutSupervisor(config=cfg, manager=manager, capacity=capacity)
            # This kill is only the hard fallback (capacity parks first).
            capacity.add_sustained_red_listener(lambda: sup.on_memory_pressure("red"))
            from scigent.runtime.ram_governor import KIND_FANOUT, ProcessRecord

            capacity.add_process_source(
                lambda: [
                    ProcessRecord(s.fanout_id, s.pid, KIND_FANOUT, len(s.live_child_ids()))
                    for s in sup.sessions()
                    if getattr(s, "pid", None) is not None
                ]
            )
            add_release = getattr(manager, "add_release_listener", None)
            if add_release is not None:
                add_release(lambda key, reason: on_host_released(key, reason=reason))
            _SUPERVISOR = sup
        return _SUPERVISOR


def reset_fanout_supervisor() -> None:
    """Shut down and forget the singleton (tests, server shutdown)."""
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        sup, _SUPERVISOR = _SUPERVISOR, None
    if sup is not None:
        sup.shutdown()


# ------------------------------------------------------------------------------------------------
# Hooks called from other workstreams' files. Flags off → no-op without touching the supervisor.
# ------------------------------------------------------------------------------------------------


def on_host_interrupt(host_session_id: str) -> int:
    """Stop the fan-out and in-host children of ``host_session_id``, or the session itself when it is
    one, and return how many were asked to stop."""
    sup = _SUPERVISOR
    if sup is None:
        return 0
    try:
        stopped = sup.stop_host(host_session_id, "fanout_stopped")
        if sup.owns_child(host_session_id) and sup.stop_child(host_session_id, "fanout_stopped"):
            stopped += 1
        return stopped
    except Exception:  # noqa: BLE001 — the host interrupt must still proceed
        logger.exception("fanout: on_host_interrupt(%s) failed", host_session_id)
        return 0


def stop_child(child_session_id: str) -> bool:
    """Stop one live child of either placement and its nested descendants; False when no process holds it."""
    sup = _SUPERVISOR
    if sup is None or not sup.owns_child(child_session_id):
        return False
    stopped = sup.stop_child(child_session_id, "fanout_stopped")
    try:
        from scigent.permissions.broker import broker

        broker().release_session(child_session_id, event="stopped")
    except Exception:  # noqa: BLE001
        logger.warning("fanout: permission release failed for stopped child %s", child_session_id, exc_info=True)
    return stopped


def relay_to_child(child_session_id: str, text: str, send_to_host: Callable[[str, str], bool]) -> bool:
    """Pass the user's ``text`` to a running child through the process that runs it; False when none does."""
    sup = _SUPERVISOR
    if sup is None or not sup.owns_child(child_session_id):
        return False
    return sup.relay(child_session_id, text, send_to_host)


def run_turn_epilogue(host_session_id: str) -> None:
    """End of ``run_turn`` under ``lock_for(A)`` (runner.py epilogue, workstream A): run deferred fork
    creation, then fall back any unclaimed Q-11 brief to a new process. No-op when nothing pending."""
    sup = _SUPERVISOR
    if sup is None:
        return None
    try:
        if sup.deferred_pending(host_session_id):
            sup.run_deferred(host_session_id)
        ih = sup.in_host(host_session_id)
        if ih is not None:
            ih.fallback_unclaimed()
    except Exception:  # noqa: BLE001 — never break the host turn's epilogue
        logger.exception("fanout: run_turn_epilogue(%s) failed", host_session_id)
    return None


def on_host_released(host_session_id: str, *, reason: str = "fanout_process_lost") -> int:
    """The host ``LiveSession`` is released / lost (worker_process release hook, workstream A): sweep
    its :class:`InHostDelegates`. B processes are NOT touched (plan §3.1 lifecycle row)."""
    sup = _SUPERVISOR
    if sup is None:
        return 0
    ih = sup.pop_in_host(host_session_id)
    if ih is None:
        return 0
    try:
        return len(ih.sweep(reason))
    except Exception:  # noqa: BLE001
        logger.exception("fanout: on_host_released(%s) failed", host_session_id)
        return 0
