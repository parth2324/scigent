"""Persistent Claude Code worker processes: one live ``ClaudeSDKClient`` per active session.

Plan items 1.1 and 1.7 (``SCIGENT_PERSISTENT_SESSIONS``). Standalone: the provider and gateway
wiring (1.2-1.6) is separate. This module sits in the provider layer and must not import the
kernel.

Shape:

* :class:`LoopThread` -- one asyncio loop on a daemon thread plus its own thread pool. The
  manager owns ``host-0..k`` (sessions sharded by a stable hash of ``session_key``) and a lazily
  created ``fanout`` loop.
* :class:`WorkerProcessManager` -- the registry of :class:`LiveSession` keyed by ``session_key``.
  ``acquire`` gets-or-spawns (respawning on an options-fingerprint mismatch), ``run_turn`` runs
  one turn from a sync caller thread, ``interrupt`` / ``reseed`` / ``release`` / ``sweep``.
  The sweep does idle liveness, idle eviction and recycling (turn count or private-memory creep).
* :class:`LiveSession` -- a connected client with ``state`` in :class:`SessionState`, a crash
  recovery path (``resume=sdk_sid``; mid-turn the prompt is NOT resent, one ``[runtime]``
  continue is sent instead) and a hung-turn watchdog (stall -> interrupt -> kill).
* :class:`TurnBinding` -- everything turn-scoped (gate, hooks, callbacks, ContextVar context,
  per-turn ``additional_context``). Each turn stamps a new generation; every ``tool_use_id`` seen
  in the stream is mapped to the generation that produced it, and the connect-time trampolines
  (``can_use_tool``, ``PreToolUse``/``PostToolUse``/``UserPromptSubmit`` hooks) resolve the
  binding BY ``tool_use_id``. An unknown id or a stale generation is denied (fail closed), so a
  late callback after an interrupt never runs under the next turn's binding.
* :class:`CapacitySemaphore` -- the weighted-MB admission protocol the capacity manager (Phase 2)
  plugs in; :class:`NullCapacity` is the no-op default.

Sync callbacks: anything the binding hands us as a plain function runs on the waiting caller
thread (drained between ``fut.result(0.05)`` polls) under the binding's captured context, so
ContextVars set by the kernel are visible and no SDK loop thread ever blocks on kernel code.

Wave 2 (workstream A, ``scigent/delegation/WAVE2_INTERFACES.md`` §5.A / §6.2):

* :data:`LIVE_SESSION_ELIGIBLE` -- the router adds ``session_key`` only while it is true; legacy
  delegated children run with it set to ``False`` so they stay one-shot.
* :class:`AgentRouter` + :meth:`LiveSession.attach_agent_router` -- the Q-11 seam: subagent calls
  (``agent_id`` set) and main-thread ``Agent`` go to the router, never to a turn binding; a
  background reader feeds it between turns. ``None`` (the default) is the wave-1 path.
* :meth:`WorkerProcessManager.add_release_listener` / :func:`release_live_session` -- lifecycle
  hooks (release -> ``fanout_stopped``; a dead/crashed process -> ``fanout_process_lost``).
* :class:`ProcessRecorder` / :func:`reconcile_orphaned_worker_processes` -- the ``worker_processes``
  bookkeeping (plan 1.8). Duck-typed against the state DB, so this module still never imports the
  kernel or the state layer.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import enum
import hashlib
import inspect
import json
import logging
import os
import queue
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

try:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeSDKClient,
        CLIConnectionError,
        HookMatcher,
        PermissionResultAllow,
        PermissionResultDeny,
        ProcessError,
        ResultMessage,
        SystemMessage,
        TextBlock,
        ToolUseBlock,
    )
except ImportError:  # pragma: no cover - the SDK is a hard dependency of the claude_code provider
    AssistantMessage = ClaudeSDKClient = CLIConnectionError = HookMatcher = None  # type: ignore[assignment,misc]
    PermissionResultAllow = PermissionResultDeny = ProcessError = None  # type: ignore[assignment,misc]
    ResultMessage = SystemMessage = TextBlock = ToolUseBlock = None  # type: ignore[assignment,misc]

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is added by plan item 0.7
    psutil = None  # type: ignore[assignment]

from scigent.model.providers import proc_tree
from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL

logger = logging.getLogger(__name__)

__all__ = [
    "HOLDS_CHILD_PERMIT",
    "LIVE_SESSION_ELIGIBLE",
    "PERSISTENT_SESSIONS_ENV",
    "RUNTIME_CONTINUE_PROMPT",
    "AgentRouter",
    "CapacitySemaphore",
    "ElasticPool",
    "LiveSession",
    "LoopThread",
    "NullCapacity",
    "ProcessRecorder",
    "SessionState",
    "StateDBProcessRecorder",
    "TurnBinding",
    "TurnResult",
    "WorkerCrashed",
    "WorkerProcessConfig",
    "WorkerProcessManager",
    "current_manager",
    "get_manager",
    "install_process_recorder",
    "managed_blocking",
    "offer_user_resume",
    "options_fingerprint",
    "persistent_sessions_enabled",
    "reconcile_orphaned_worker_processes",
    "release_live_session",
    "shutdown_manager",
    "take_user_resume",
    "worker_process_config_from",
]

#: Kill switch (plan §5.1). Off (the default) = the legacy per-send ``WorkerSession`` path.
PERSISTENT_SESSIONS_ENV = "SCIGENT_PERSISTENT_SESSIONS"

#: Whether a send on this thread may use a persistent live session (WAVE2 §5.A). The router reads
#: it; legacy delegated children (``spawn._run_one_brief``, workstream D) set it to ``False`` inside
#: the child thread so they keep the one-shot path (and the one-shot capacity permit is then the
#: child's own ``legacy_child`` permit, never a second one).
LIVE_SESSION_ELIGIBLE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "scigent_live_session_eligible", default=True
)

#: True while this thread runs inside a legacy delegated child that already holds its own
#: ``legacy_child`` capacity permit (``spawn._scoped_legacy_child``): a one-shot send in it must not
#: take a second ``E`` (2E per child could starve children queued for their second permit).
HOLDS_CHILD_PERMIT: contextvars.ContextVar[bool] = contextvars.ContextVar("scigent_holds_child_permit", default=False)

#: Sent once after a mid-turn crash + resume. The CLI already recorded the original prompt and a
#: synthetic "No response requested." (plan §3.1, [V Q4]), so the prompt itself is never resent.
RUNTIME_CONTINUE_PROMPT = (
    "[runtime] The worker process restarted in the middle of your previous turn. "
    "Continue that turn from where it stopped."
)


def persistent_sessions_enabled() -> bool:
    """True when ``SCIGENT_PERSISTENT_SESSIONS`` is on. Read per call (the provider asks per send)."""
    return os.environ.get(PERSISTENT_SESSIONS_ENV, "").strip().lower() in ("1", "true", "yes", "on")


class WorkerCrashed(RuntimeError):
    """The CLI died and recovery (resume + one continue) failed too."""


# --------------------------------------------------------------------------------------------
# Capacity protocol (Phase 2 plugs in here)
# --------------------------------------------------------------------------------------------


@runtime_checkable
class CapacitySemaphore(Protocol):
    """Weighted-MB process admission (plan §4.4). ``acquire`` blocks (it may raise on its own
    deadline, e.g. ``capacity_busy``); every successful ``acquire`` is paired with one
    ``release`` of the same weight when the process is gone. Called from caller threads only,
    never from an SDK loop."""

    def acquire(self, weight_mb: float) -> None: ...

    def release(self, weight_mb: float) -> None: ...


class NullCapacity:
    """No-op capacity: admits everything (the default until the capacity manager exists)."""

    def acquire(self, weight_mb: float) -> None:
        return None

    def release(self, weight_mb: float) -> None:
        return None


# --------------------------------------------------------------------------------------------
# Agent router seam (Q-11, WAVE2 §6.2) and process bookkeeping (plan 1.8)
# --------------------------------------------------------------------------------------------


@runtime_checkable
class AgentRouter(Protocol):
    """Routes the in-host background subagents of one live host (Q-11). All coroutines run on the
    host loop. Implemented by ``fanout.InHostDelegates`` (workstream B) over ``FanoutGate``."""

    async def pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]: ...

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any: ...

    async def hook(self, event: str, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]: ...

    def on_message(self, message: Any) -> None: ...

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any: ...

    def live_count(self) -> int: ...


@runtime_checkable
class ProcessRecorder(Protocol):
    """``worker_processes`` row bookkeeping. Called on the session's loop through its executor."""

    def on_spawn(self, live: LiveSession) -> None: ...

    def on_exit(self, live: LiveSession, state: str) -> None: ...


class StateDBProcessRecorder:
    """:class:`ProcessRecorder` over the state DB API workstream D adds (WAVE2 §3.3). Duck-typed:
    a DB without ``record_worker_process`` makes every call a no-op (bookkeeping never breaks a
    turn)."""

    def __init__(self, state_db: Any, *, owner_generation: str, kind: str = "host") -> None:
        self.state_db = state_db
        self.owner_generation = str(owner_generation)
        self.kind = kind

    def on_spawn(self, live: LiveSession) -> None:
        record = getattr(self.state_db, "record_worker_process", None)
        if record is None or live.pid is None:
            return
        create_time = 0.0
        if psutil is not None:
            with _suppress():
                create_time = float(psutil.Process(live.pid).create_time())
        live.process_row_id = record(
            kind=self.kind,
            session_id=live.session_key,
            sdk_session_id=live.sdk_sid,
            pid=int(live.pid),
            create_time=create_time,
            owner_generation=self.owner_generation,
        )

    def on_exit(self, live: LiveSession, state: str) -> None:
        update = getattr(self.state_db, "update_worker_process", None)
        row_id = getattr(live, "process_row_id", None)
        if update is None or row_id is None:
            return
        update(row_id, state=state, sdk_session_id=live.sdk_sid)
        live.process_row_id = None


def reconcile_orphaned_worker_processes(state_db: Any, *, owner_generation: str) -> int:
    """Boot reconcile (plan 1.8): kill CLI trees a dead server generation left behind.

    Only PIDs whose ``create_time`` still matches the recorded one are killed (a recycled PID is
    left alone). Nothing is resumed here: Q-8 allows a cross-restart ``--resume`` only when the user
    resumes a session. Returns how many processes were killed. A DB without the wave-2 API is 0.
    """
    live_rows = getattr(state_db, "live_worker_processes", None)
    if live_rows is None:
        return 0
    update = getattr(state_db, "update_worker_process", None)
    killed = 0
    for row in live_rows(exclude_generation=str(owner_generation)) or []:
        pid = row.get("pid")
        state = "gone"
        if pid and psutil is not None:
            try:
                proc = psutil.Process(int(pid))
                recorded = float(row.get("create_time") or 0.0)
                if recorded and abs(proc.create_time() - recorded) < 1.0:
                    _kill_tree(int(pid))
                    killed += 1
                    state = "reaped"
            except psutil.Error:
                pass
        if update is not None and row.get("id") is not None:
            with _suppress():
                update(int(row["id"]), state=state)
    return killed


# --------------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------------


@dataclass
class WorkerProcessConfig:
    """Lifecycle knobs. Defaults follow plan §3.1 / §4.2 (desktop profile)."""

    idle_ttl_s: float = 900.0
    recycle_turns: int = 150
    recycle_mb: float = 200.0
    turn_stall_s: float = 300.0
    interrupt_grace_s: float = 10.0
    #: Periodic sweep (liveness, eviction, recycle). ``None`` disables the background sweeper;
    #: ``WorkerProcessManager.sweep()`` still works on demand.
    sweep_interval_s: float | None = 5.0
    #: How long a trampoline waits for the stream reader to register an unknown ``tool_use_id``.
    tool_id_wait_s: float = 5.0
    host_loops: int = 1
    #: ``H_hw``: weight a live host holds in the capacity semaphore.
    host_weight_mb: float = 420.0
    executor_workers: int = 8


# --------------------------------------------------------------------------------------------
# LoopThread
# --------------------------------------------------------------------------------------------


_POOL_LOCAL = threading.local()
#: Most extra threads one pool may add for callers inside :func:`managed_blocking` (a backstop over
#: the depth cap x children-per-fan-out bound that already limits concurrent nested waits).
MAX_COMPENSATION_THREADS = 64


#: How long a worker above the pool's current bound stays idle before it exits.
ELASTIC_IDLE_S = 10.0


class _WorkItem:
    __slots__ = ("args", "fn", "future", "kwargs")

    def __init__(
        self,
        future: concurrent.futures.Future[Any],
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        self.future = future
        self.fn = fn
        self.args = args
        self.kwargs = kwargs

    def run(self) -> None:
        if not self.future.set_running_or_notify_cancel():
            return
        try:
            result = self.fn(*self.args, **self.kwargs)
        except BaseException as exc:  # noqa: BLE001 - delivered to the waiter, as the stdlib executor does
            self.future.set_exception(exc)
        else:
            self.future.set_result(result)


class ElasticPool(concurrent.futures.ThreadPoolExecutor):
    """A bounded executor whose worker may declare a long blocking wait (:func:`managed_blocking`).

    While a worker is inside such a wait the pool's bound is raised by one, so the work the waiter
    depends on (a nested child's MCP tool bodies, bridge message handling, finalization, all hopping
    onto this same pool) still gets a thread: N concurrent waiters can never starve the pool, whatever
    N is relative to ``max_workers``. Extra threads are capped by :data:`MAX_COMPENSATION_THREADS`;
    once the bound drops again, workers above it exit after ``idle_s`` without work.

    The pool is self-contained: it subclasses ``ThreadPoolExecutor`` only because
    ``loop.set_default_executor`` demands that type, never runs the base ``__init__`` and touches no
    private stdlib attribute. Workers are daemon threads, so an un-shut pool never blocks exit."""

    def __init__(self, max_workers: int, thread_name_prefix: str = "", *, idle_s: float = ELASTIC_IDLE_S) -> None:
        if int(max_workers) <= 0:
            raise ValueError("max_workers must be greater than 0")
        self._base_workers = int(max_workers)
        self._name_prefix = thread_name_prefix or f"ElasticPool-{id(self):x}"
        self._idle_s = float(idle_s)
        self._cond = threading.Condition()
        self._queue: collections.deque[_WorkItem] = collections.deque()
        self._workers: set[threading.Thread] = set()
        self._idle = 0
        self._compensation = 0
        self._closed = False
        self._spawned = 0

    # -- introspection ---------------------------------------------------------------------

    @property
    def compensation(self) -> int:
        return self._compensation

    @property
    def max_workers(self) -> int:
        """The current bound: core workers plus one per caller inside :func:`managed_blocking`."""
        return self._base_workers + self._compensation

    @property
    def worker_count(self) -> int:
        with self._cond:
            return len(self._workers)

    # -- executor API ----------------------------------------------------------------------

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> concurrent.futures.Future[Any]:
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        with self._cond:
            if self._closed:
                raise RuntimeError("cannot schedule new futures after shutdown")
            self._queue.append(_WorkItem(future, fn, args, kwargs))
            spawn = self._dispatch_locked()
        self._start(spawn)
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._cond:
            self._closed = True
            cancelled: list[_WorkItem] = []
            if cancel_futures:
                cancelled = list(self._queue)
                self._queue.clear()
            self._cond.notify_all()
        for item in cancelled:
            item.future.cancel()
        if wait:
            me = threading.current_thread()
            with self._cond:  # workers drain the queue, then leave the set (never self-wait)
                while any(t is not me for t in self._workers):
                    self._cond.wait()

    # -- internals -------------------------------------------------------------------------

    def _dispatch_locked(self) -> threading.Thread | None:
        """Hand queued work to an idle worker, or reserve a new worker while under the current
        bound; the caller starts the returned thread after releasing the lock (:meth:`_start`)."""
        if not self._queue:
            return None
        if self._idle > 0:
            self._cond.notify()
        if len(self._queue) > self._idle and len(self._workers) < self.max_workers:
            self._spawned += 1
            t = threading.Thread(target=self._worker, name=f"{self._name_prefix}_{self._spawned}", daemon=True)
            self._workers.add(t)
            return t
        return None

    def _start(self, t: threading.Thread | None) -> None:
        if t is None:
            return
        try:
            t.start()
        except BaseException:
            with self._cond:
                self._workers.discard(t)
                self._cond.notify_all()
            raise

    def _worker(self) -> None:
        _POOL_LOCAL.pool = self
        me = threading.current_thread()
        try:
            while True:
                with self._cond:
                    while not self._queue:
                        if self._closed:
                            return
                        surplus = len(self._workers) > self.max_workers
                        self._idle += 1
                        try:
                            woke = self._cond.wait(self._idle_s if surplus else None)
                        finally:
                            self._idle -= 1
                        if not woke and not self._queue and len(self._workers) > self.max_workers:
                            return  # shrink: idle past the timeout while above the bound
                    item = self._queue.popleft()
                item.run()
                del item
        finally:
            with self._cond:
                self._workers.discard(me)
                self._cond.notify_all()  # a waiting shutdown(wait=True) re-checks

    def _begin_blocking(self) -> bool:
        with self._cond:
            if self._compensation >= MAX_COMPENSATION_THREADS:
                logger.warning("worker_process: pool %s at its compensation ceiling", self._name_prefix)
                return False
            self._compensation += 1
            spawn = None if self._closed else self._dispatch_locked()  # queued work gets this slot now
        self._start(spawn)
        return True

    def _end_blocking(self) -> None:
        with self._cond:
            self._compensation = max(0, self._compensation - 1)
            self._cond.notify_all()  # idle workers re-check the bound and start their shrink timer


@contextlib.contextmanager
def managed_blocking() -> Iterator[None]:
    """Wrap a long blocking wait made on a :class:`LoopThread` executor thread (e.g. a nested
    delegator waiting for its children). A no-op on any other thread."""
    pool = getattr(_POOL_LOCAL, "pool", None)
    entered = isinstance(pool, ElasticPool) and pool._begin_blocking()
    try:
        yield
    finally:
        if entered:
            pool._end_blocking()


class LoopThread:
    """One asyncio loop on a dedicated daemon thread, with its own thread pool for executor hops."""

    def __init__(self, name: str = "sdk-loop", *, executor_workers: int = 8) -> None:
        self.name = name
        self.loop = asyncio.new_event_loop()
        self.pool = ElasticPool(max_workers=executor_workers, thread_name_prefix=f"{name}-x")
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.set_default_executor(self.pool)
        self.loop.run_forever()

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    def in_loop(self) -> bool:
        return threading.current_thread() is self._thread

    def submit(self, coro: Any) -> concurrent.futures.Future[Any]:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def call(self, coro: Any, timeout: float | None = None) -> Any:
        """Run ``coro`` on the loop and wait for it (never call from the loop thread itself)."""
        if self.in_loop():
            raise RuntimeError(f"LoopThread.call from its own loop thread ({self.name}) would deadlock")
        return self.submit(coro).result(timeout)

    async def run_in_executor(self, fn: Callable[..., Any], *args: Any, ctx: contextvars.Context | None = None) -> Any:
        """Executor hop that carries a ContextVar context (plan 1.3: ``ctx.run`` on every hop)."""
        if ctx is None:
            return await self.loop.run_in_executor(self.pool, fn, *args)
        return await self.loop.run_in_executor(self.pool, ctx.run, fn, *args)

    def stop(self, timeout: float = 5.0) -> None:
        if self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout)
        self.pool.shutdown(wait=False, cancel_futures=True)
        if not self._thread.is_alive():
            self.loop.close()


# --------------------------------------------------------------------------------------------
# Turn binding
# --------------------------------------------------------------------------------------------

#: A gate: ``(tool_name, input, context) -> PermissionResult``; async (runs on the loop) or sync
#: (runs on the waiting caller thread under the binding's context).
Gate = Callable[[str, dict[str, Any], Any], Any]


@dataclass
class TurnBinding:
    """Turn-scoped wiring, resolved by ``tool_use_id`` from the connect-time trampolines.

    The listed provider fields (``tool_events`` .. ``user_message_id``) are carried opaquely for
    the provider wiring; this module only uses ``gate``, ``hooks``, ``on_message``,
    ``additional_context``, ``deny_all_tools`` and ``ctx``.
    """

    gate: Gate | None = None
    #: ``{"PreToolUse"|"PostToolUse"|"UserPromptSubmit": fn(input, tool_use_id, context)}``.
    hooks: dict[str, Callable[..., Any]] = field(default_factory=dict)
    #: Called with every SDK message of this turn (sync: on the caller thread, in order).
    on_message: Callable[[Any], Any] | None = None
    #: Small per-turn state injected via UserPromptSubmit ``additionalContext`` (stays in history).
    additional_context: str | None = None
    deny_all_tools: bool = False
    tool_events: Any = None
    stream_callback: Any = None
    tool_progress: Any = None
    on_tool_exec: Any = None
    on_expand: Any = None
    cache_resolver: Any = None
    bypass: bool = False
    authoritative_session_id: str | None = None
    active_agent_id: str | None = None
    user_message_id: str | None = None
    ctx: contextvars.Context | None = None
    #: Provider-owned per-turn scratch (e.g. admitted MCP calls awaiting execution).
    scratch: dict[str, Any] = field(default_factory=dict)

    # -- stamped by LiveSession --------------------------------------------------------------
    gen: int = 0
    interrupted: bool = False
    closed: bool = False

    _calls: queue.SimpleQueue[tuple[Callable[..., Any], tuple[Any, ...], concurrent.futures.Future[Any]]] = field(
        default_factory=queue.SimpleQueue, repr=False
    )
    _drain_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _draining_thread: bool = field(default=False, repr=False)

    # -- caller-thread callback queue --------------------------------------------------------

    def _run_here(self, fn: Callable[..., Any], args: tuple[Any, ...]) -> Any:
        return self.ctx.run(fn, *args) if self.ctx is not None else fn(*args)

    def post(self, fn: Callable[..., Any], *args: Any) -> concurrent.futures.Future[Any] | None:
        """Queue ``fn(*args)`` for the waiting caller thread; returns its future, or ``None`` if no
        caller is draining (the caller then runs it elsewhere)."""
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        with self._drain_lock:
            if not self._draining_thread:
                return None
            self._calls.put((fn, args, fut))
        return fut

    def drain(self) -> int:
        """Run queued callbacks on this (caller) thread. Returns how many ran."""
        n = 0
        while True:
            try:
                fn, args, fut = self._calls.get_nowait()
            except queue.Empty:
                return n
            n += 1
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(self._run_here(fn, args))
            except BaseException as exc:  # noqa: BLE001 - delivered to the awaiting coroutine
                fut.set_exception(exc)

    def _start_draining(self) -> None:
        with self._drain_lock:
            self._draining_thread = True

    def _stop_draining(self) -> None:
        with self._drain_lock:
            self._draining_thread = False
        self.drain()


def _listed_uuids(m: Any) -> set[str]:
    """The prompt uuids a CLI message says it answers (``user_message_uuid`` + ``user_message_uuids``)."""
    found = {str(u) for u in (getattr(m, "user_message_uuids", None) or []) if u}
    umu = getattr(m, "user_message_uuid", None)
    if umu:
        found.add(str(umu))
    return found


def _uuid_set(uuids: str | Iterable[str] | None) -> set[str]:
    if not uuids:
        return set()
    if isinstance(uuids, str):
        return {uuids}
    return {str(u) for u in uuids if u}


def user_message_stream(message_uuid: str, text: str) -> Any:
    """One uuid-stamped user message for ``client.query`` (S11 matching; plan §5 steer)."""

    async def _one() -> Any:
        yield {
            "type": "user",
            "uuid": message_uuid,
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
        }

    return _one()


class SteerGate:
    """Hand-off between a thread waiting for a steer and the steer coroutine on the session's loop.

    The waiter may give up only while the write has NOT started (:meth:`abandon`); once the coroutine
    has begun writing (:meth:`begin_write`) the bytes may already be in the CLI's pipe, so the waiter
    must take the coroutine's own outcome instead of cancelling it. Cancelling mid-write used to drop
    the steer's uuid although the CLI had it, so its answer was read as the NEXT turn's (lag by one),
    and the caller's queue fallback delivered the same text a second time."""

    PENDING, WRITING, ABANDONED = "pending", "writing", "abandoned"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = self.PENDING

    def begin_write(self) -> bool:
        """On the loop, right before writing: False when the waiter already gave up (write nothing)."""
        with self._lock:
            if self.state == self.ABANDONED:
                return False
            self.state = self.WRITING
            return True

    def abandon(self) -> bool:
        """From the waiter: True when the write never started (it never will); False once writing."""
        with self._lock:
            if self.state == self.PENDING:
                self.state = self.ABANDONED
                return True
            return False


class SteerTurn:
    """The user messages written into ONE running turn, and which of them a result answered (plan §5).

    A steer is a uuid-stamped ``client.query()`` written while the turn runs. The CLI reads it at
    the next tool boundary and usually ends the turn with ONE result whose ``user_message_uuids``
    lists the prompt and the steer; when the steer lands after the model's last step the CLI answers
    it with a result of its own. The turn is over only when every written steer is answered, so the
    reader never returns early (the steer's answer would then be read as the NEXT turn's, and every
    later turn would lag by one) and never waits for a second result that will not come.

    ``closed`` flips (on the turn's loop, with no await between the decision and the flip) when the
    reader takes its final result; a steer arriving after that is refused, never half-delivered.
    All methods run on the turn's event loop, so no lock is needed.
    """

    def __init__(self, prompt_uuid: str | None = None) -> None:
        self.prompt_uuid = prompt_uuid
        self.steers: list[str] = []
        self.answered: set[str] = set()
        self.closed = False
        #: True once a message of this turn carried a prompt uuid (the CLI echoes them).
        self.echo = False
        self.final: Any = None

    @property
    def uuids(self) -> set[str]:
        """Every uuid this turn wrote (the prompt's, when known, plus each steer's)."""
        out = set(self.steers)
        if self.prompt_uuid:
            out.add(self.prompt_uuid)
        return out

    def note_echo(self, m: Any) -> None:
        if _listed_uuids(m):
            self.echo = True

    def add_steer(self, message_uuid: str) -> None:
        self.steers.append(message_uuid)

    def drop_steer(self, message_uuid: str) -> None:
        """Forget a steer whose write failed (nothing reached the CLI)."""
        if message_uuid in self.steers:
            self.steers.remove(message_uuid)

    def outstanding(self) -> list[str]:
        return [u for u in self.steers if u not in self.answered]

    def settle(self, result: Any, *, force: bool = False) -> bool:
        """Record what ``result`` (one of this turn's results) answers. True when it is the final one.

        A result that lists no uuid at all is the wave-1 reading (a CLI that does not echo): it is
        taken to answer everything written so far. ``force`` (a stopped turn) ends the turn at this
        result even with a steer unanswered: a Stop never waits for a steer's answer. Flips
        :attr:`closed` on the final result.
        """
        listed = _listed_uuids(result)
        if listed:
            self.answered |= listed
        else:
            self.answered |= self.uuids
        if self.outstanding() and not force:
            return False
        self.closed = True
        self.final = result
        return True


@dataclass
class TurnResult:
    text: str
    result: Any  # ResultMessage | None
    session_id: str | None
    pid: int | None
    gen: int
    messages: list[Any] = field(default_factory=list)
    interrupted: bool = False
    #: The CLI died during this turn and the turn was completed after a resume.
    recovered: bool = False
    #: The stall watchdog fired.
    stalled: bool = False
    #: Steers written into this turn (plan §5); the turn's answer covers every one of them.
    steers: int = 0


# --------------------------------------------------------------------------------------------
# Fingerprint
# --------------------------------------------------------------------------------------------

#: ``ClaudeAgentOptions`` fields that, when changed, require a new process. The model is excluded
#: (``set_model`` handles it); callables (gate, hooks) are per-turn bindings; ``resume`` /
#: ``session_id`` / fork fields are managed here.
_FINGERPRINT_FIELDS = (
    "tools",
    "allowed_tools",
    "disallowed_tools",
    "system_prompt",
    "cwd",
    "cli_path",
    "effort",
    "max_turns",
    "max_budget_usd",
    "permission_mode",
    "setting_sources",
    "strict_mcp_config",
    "add_dirs",
    "agents",
    "skills",
    "settings",
    "extra_args",
    "thinking",
    "max_thinking_tokens",
    "fallback_model",
    "betas",
    "sandbox",
    "plugins",
    "output_format",
    "include_partial_messages",
    "forward_subagent_text",
    "wait_for_background_agents",
)


def _canon(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _canon(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): _canon(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_canon(v) for v in value]
        return sorted(items, key=repr) if isinstance(value, (set, frozenset)) else items
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if callable(value):
        return f"<callable {getattr(value, '__qualname__', type(value).__name__)}>"
    return repr(value)


#: Agent-definition fields that shape the process (WAVE2 §6.3). The prompt and description are
#: excluded on purpose: persona prompts embed memory/findings that change every turn, and
#: including them would recycle the host constantly (the snapshot at spawn is documented staleness).
_AGENT_STRUCTURAL_FIELDS = (
    "tools",
    "disallowedTools",
    "model",
    "effort",
    "maxTurns",
    "background",
    "permissionMode",
    "mcpServers",
    "skills",
)


def _agents_structural_digest(agents: Any) -> Any:
    """The ``agents`` fingerprint entry: the sorted structural digests, never the prompt bodies."""
    if not isinstance(agents, dict):
        return _canon(agents)
    out: list[Any] = []
    for name, definition in agents.items():
        digest = getattr(definition, "structural_digest", None)
        if isinstance(digest, str) and digest:
            out.append([str(name), digest])
            continue

        def field_of(key: str, d: Any = definition) -> Any:
            return d.get(key) if isinstance(d, dict) else getattr(d, key, None)

        out.append([str(name), {k: _canon(field_of(k)) for k in _AGENT_STRUCTURAL_FIELDS}])
    return sorted(out, key=lambda item: item[0])


def options_fingerprint(options: Any, extra: Iterable[str] = ()) -> str:
    """``sha256`` over the process-shaping options (plan §3.1): tools, allow/deny lists, MCP server
    names, cwd, effort, max_turns, static system-prompt bytes and an env hash (values hashed, so
    token rotation recycles without the token ever being logged). ``extra`` carries what the
    options cannot show, e.g. advertised MCP tool names or the system-prompt file's bytes.
    ``agents`` contributes only each definition's structural digest (WAVE2 §6.3)."""
    doc: dict[str, Any] = {name: _canon(getattr(options, name, None)) for name in _FINGERPRINT_FIELDS}
    doc["agents"] = _agents_structural_digest(getattr(options, "agents", None))
    mcp = getattr(options, "mcp_servers", None)
    doc["mcp_servers"] = sorted(mcp) if isinstance(mcp, dict) else _canon(mcp)
    env = getattr(options, "env", None) or {}
    doc["env"] = {k: hashlib.sha256(str(v).encode()).hexdigest()[:16] for k, v in sorted(env.items())}
    doc["extra"] = list(extra)
    blob = json.dumps(doc, sort_keys=True, default=repr).encode()
    return hashlib.sha256(blob).hexdigest()


# --------------------------------------------------------------------------------------------
# Process helpers
# --------------------------------------------------------------------------------------------


def _client_process(client: Any) -> Any:
    return getattr(getattr(client, "_transport", None), "_process", None)


def _client_pid(client: Any) -> int | None:
    return getattr(_client_process(client), "pid", None)


def _pid_alive(pid: int | None, client: Any = None) -> bool:
    if pid is None:
        return False
    proc = _client_process(client) if client is not None else None
    if proc is not None and getattr(proc, "returncode", None) is not None:
        return False
    if psutil is None:
        return proc is not None
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _kill_tree(pid: int | None) -> None:
    """Targeted kill of the CLI and its descendants (Bash shells, stdio MCP servers).
    Fallback psutil sweep for a session with no :class:`proc_tree.TrackedTree` (plan 0.6)."""
    if pid is None or psutil is None:
        return
    try:
        root = psutil.Process(pid)
        procs = [*root.children(recursive=True), root]
    except psutil.Error:
        return
    for p in procs:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(procs, timeout=5)


def _reap_after_exit(tree: Any) -> None:
    """After a graceful disconnect: on Windows terminate the nested job, reaping descendants that
    outlived the CLI (background Bash shells, stdio MCP servers, in-host children's tools); the job
    was created without KILL_ON_JOB_CLOSE, so closing the handle alone left them running until the
    server exited. A no-op for the CLI itself (already gone). Elsewhere: release the tracker only
    (a POSIX group kill could fall back to a reused root pid)."""
    if proc_tree.IS_WINDOWS and getattr(tree, "job", None) is not None:
        tree.kill(timeout_s=2.0)
    else:
        tree.close()


#: Bound on :attr:`LiveSession._router_tool_ids`.
_ROUTER_TOOL_IDS_MAX = 8192


def _tree_private_mb(pid: int | None) -> float | None:
    if pid is None or psutil is None:
        return None
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.Error:
        return None
    total = 0
    for p in procs:
        try:
            mi = p.memory_info()
            total += getattr(mi, "private", None) or mi.rss
        except psutil.Error:
            continue
    return total / 2**20


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


# --------------------------------------------------------------------------------------------
# LiveSession
# --------------------------------------------------------------------------------------------


class SessionState(str, enum.Enum):
    NEW = "new"
    CONNECTING = "connecting"
    IDLE = "idle"
    BUSY = "busy"
    DRAINING = "draining"
    RECYCLING = "recycling"
    #: Process gone, ``sdk_sid`` kept: the next turn resumes.
    EVICTED = "evicted"
    DEAD = "dead"
    CLOSED = "closed"


_SENTINEL = object()
_CRASH_ERRORS: tuple[type[BaseException], ...] = tuple(
    e for e in (CLIConnectionError, ProcessError, OSError, EOFError) if isinstance(e, type)
)


class LiveSession:
    """One persistent CLI process for one scigent session. All coroutines run on ``lt``."""

    def __init__(
        self,
        session_key: str,
        options: Any,
        fingerprint: str,
        lt: LoopThread,
        config: WorkerProcessConfig,
    ) -> None:
        self.session_key = session_key
        self.lt = lt
        self.config = config
        self.options = options
        self.fingerprint = fingerprint
        self.model: str | None = getattr(options, "model", None)
        # A caller-supplied ``resume`` (user-initiated resume, Q-8) seeds the CLI session id.
        self.sdk_sid: str | None = getattr(options, "resume", None) or getattr(options, "session_id", None)
        #: True once the CLI may have recorded a transcript for ``sdk_sid`` (resume, not fresh).
        self.started = bool(getattr(options, "resume", None))
        self.client: Any = None
        self.pid: int | None = None
        #: Nested-job / process-group tracker for a targeted tree kill (plan 0.6, §3.1).
        self.tree: proc_tree.TrackedTree | None = None
        self.state = SessionState.NEW
        self.last_used = time.monotonic()
        self.turns = 0
        self.turns_since_spawn = 0
        self.spawns = 0
        self.recycles = 0
        self.recoveries = 0
        self.priv_mb_baseline: float | None = None
        self.binding: TurnBinding | None = None
        self.binding_gen = 0
        self.holds_weight = False
        self.pinned = 0
        self._tool_gen: dict[str, int] = {}
        self._tool_cond: asyncio.Condition | None = None
        self._op_lock: asyncio.Lock | None = None
        self._last_activity = time.monotonic()
        self._interrupt_at: float | None = None
        # -- wave 2 ------------------------------------------------------------------------------
        #: Q-11 router (``None`` = the wave-1 routing; see :meth:`attach_agent_router`).
        self.agent_router: AgentRouter | None = None
        #: When Q-11 widened the session ``tools`` (``Agent`` + persona builtins), the HOST's own
        #: builtin set: a main-thread builtin outside it is denied by the PreToolUse trampoline.
        self.host_builtins: frozenset[str] | None = None
        #: Q-11: ``mcp__scigent_tools__*`` names served only to in-host children (``None`` = none).
        self.host_denied_mcp: frozenset[str] | None = None
        #: ``fn(session_key, reason)`` fired (fire-and-forget, off the loop) when the process is
        #: found dead or crashes with ``reason="fanout_process_lost"``. Set by the manager.
        self.on_lost: Callable[[str, str], Any] | None = None
        #: Called with an unsolicited CLI-initiated main-thread ``ResultMessage`` (S11 / §6.4).
        self.on_unsolicited_result: Callable[[Any], Any] | None = None
        self.recorder: ProcessRecorder | None = None
        self.process_row_id: int | None = None
        self._bg_task: asyncio.Task[Any] | None = None
        self._bg_busy = False
        self._bg_stop = False
        self.unsolicited_turns = 0
        #: ``uuid`` of the last prompt written (S11: results are matched to it).
        self.prompt_uuid: str | None = None
        #: True once this CLI echoed a prompt uuid (``user_message_uuid``); until then every
        #: main-thread segment is taken as the prompt's own (the wave-1 reading).
        self.uuid_echo = False
        #: The caller's binding while :meth:`_read` runs a CLI-injected segment under a deny binding.
        self._turn_binding: TurnBinding | None = None
        #: Plan §5: the user messages written into the running turn (``None`` between turns).
        self._steer_turn: SteerTurn | None = None
        #: Steers accepted over this process's life (diagnostics).
        self.steers = 0
        #: Turns waiting in :meth:`turn` (op_lock, bg-reader stop, spawn) before their binding is
        #: installed, and a Stop that arrived in that window (applied before the prompt is written).
        self._turns_waiting = 0
        self._pending_interrupt = False
        #: Q-11: tool_use ids of in-host subagent calls (seen in a routed hook or forwarded message).
        #: They belong to the router; the host turn binding never answers for them (fail closed).
        self._router_tool_ids: collections.OrderedDict[str, None] = collections.OrderedDict()
        #: Q-11: transcript-priced USD of finished in-host children not yet taken off a host turn's
        #: cumulative-cost delta (the CLI's ``total_cost_usd`` already includes their spend).
        self._in_host_spend = 0.0
        self._spend_lock = threading.Lock()
        #: Called (off the loop) when the between-turn reader finds the process gone: the manager
        #: releases this session's ``H_hw`` permit.
        self.on_gone: Callable[[], Any] | None = None

    # -- loop-bound primitives (created lazily on the owning loop) -------------------------------

    @property
    def op_lock(self) -> asyncio.Lock:
        if self._op_lock is None:
            self._op_lock = asyncio.Lock()
        return self._op_lock

    @property
    def tool_cond(self) -> asyncio.Condition:
        if self._tool_cond is None:
            self._tool_cond = asyncio.Condition()
        return self._tool_cond

    @property
    def connected(self) -> bool:
        return self.client is not None

    def alive(self) -> bool:
        return self.client is not None and _pid_alive(self.pid, self.client)

    # -- spawn / teardown --------------------------------------------------------------------------

    def _build_options(self) -> Any:
        hooks = {k: list(v) for k, v in (getattr(self.options, "hooks", None) or {}).items()}
        hooks.setdefault("UserPromptSubmit", []).append(HookMatcher(hooks=[self._hook_user_prompt_submit]))
        # Q-11 (S1c/S10): with subagents in this process the PreToolUse trampoline is the authoritative
        # per-child gate; on every host it also carries the code-dev flush fence (Q10), which may wait
        # up to its hook budget. So a raising or timed-out callback must fail CLOSED on every host.
        from scigent.delegation.fanout_gate import PRE_TOOL_USE_HOOK_TIMEOUT_S

        hooks.setdefault("PreToolUse", []).append(
            HookMatcher(hooks=[self._hook_pre_tool_use], timeout=PRE_TOOL_USE_HOOK_TIMEOUT_S, on_failure="block")
        )
        hooks.setdefault("PostToolUse", []).append(HookMatcher(hooks=[self._hook_post_tool_use]))
        if getattr(self.options, "agents", None):
            # Q-11 (WAVE2 §6.2): registered at connect only when the host carries agent
            # definitions, so a wave-1 host's initialize request is unchanged.
            for event in ("SubagentStart", "SubagentStop", "PostToolUseFailure"):
                hooks.setdefault(event, []).append(HookMatcher(hooks=[self._router_hook_for(event)]))
        if self.sdk_sid is None:
            self.sdk_sid = str(uuid.uuid4())
        changes: dict[str, Any] = {"hooks": hooks, "model": self.model}
        if getattr(self.options, "permission_mode", None) != "bypassPermissions":
            # Under bypass the CLI never consults can_use_tool; the PreToolUse trampoline still
            # denies stale-generation calls there.
            changes["can_use_tool"] = self._can_use_tool
        if self.started:
            changes.update(resume=self.sdk_sid, session_id=None, fork_session=False, resume_session_at=None)
        else:
            changes.update(resume=None, session_id=self.sdk_sid, fork_session=False, resume_session_at=None)
        if getattr(self.options, "fork_session", False) and self.spawns == 0:
            # Caller asked to fork on first spawn: the CLI assigns the new id (read from init).
            changes.update(resume=getattr(self.options, "resume", None), session_id=None, fork_session=True)
            changes["resume_session_at"] = getattr(self.options, "resume_session_at", None)
        return dataclasses.replace(self.options, **changes)

    async def spawn(self) -> None:
        """Connect a new CLI process (resuming ``sdk_sid`` when a transcript may exist)."""
        self.state = SessionState.CONNECTING
        opts = self._build_options()
        client = ClaudeSDKClient(opts)
        try:
            await client.connect()
        except BaseException:
            self.state = SessionState.DEAD
            with _suppress():
                await client.disconnect()
            raise
        self.client = client
        self.pid = _client_pid(client)
        self.tree = proc_tree.track(self.pid) if self.pid is not None else None
        self.spawns += 1
        self.turns_since_spawn = 0
        self.priv_mb_baseline = None
        self._tool_gen.clear()
        self.state = SessionState.IDLE
        self._last_activity = self.last_used = time.monotonic()
        logger.debug(
            "worker_process: spawned %s pid=%s sid=%s resume=%s", self.session_key, self.pid, self.sdk_sid, self.started
        )
        await self._record("spawn")

    async def _record(self, what: str, state: str = "") -> None:
        """``worker_processes`` bookkeeping off the loop; a failure is logged, never raised."""
        recorder = self.recorder
        if recorder is None:
            return
        fn = recorder.on_spawn if what == "spawn" else (lambda live: recorder.on_exit(live, state))
        try:
            await self.lt.run_in_executor(fn, self)
        except Exception:  # noqa: BLE001 - bookkeeping must never break a turn
            logger.warning("worker_process: %s bookkeeping failed for %s", what, self.session_key, exc_info=True)

    def _notify_lost(self) -> None:
        """Fire ``on_lost(session_key, "fanout_process_lost")`` off the loop (fire-and-forget)."""
        cb = self.on_lost
        if cb is None:
            return
        fut = self.lt.loop.run_in_executor(self.lt.pool, cb, self.session_key, "fanout_process_lost")

        def _done(f: asyncio.Future[Any]) -> None:
            if not f.cancelled() and f.exception() is not None:
                logger.warning("worker_process: lost-listener failed for %s: %r", self.session_key, f.exception())

        fut.add_done_callback(_done)

    async def teardown(self, *, kill: bool = False, state: SessionState = SessionState.EVICTED) -> None:
        """Disconnect (killing first if asked or if the process is wedged); keep ``sdk_sid``."""
        await self._cancel_bg_reader()
        if self.client is not None:
            await self._record("exit", state.value)
        client, pid, tree = self.client, self.pid, self.tree
        self.client = None
        self.pid = None
        self.tree = None
        self.state = state
        if client is None:
            if tree is not None:
                tree.close()
            return

        def kill_tree() -> None:
            if tree is not None:
                tree.kill()
            else:
                _kill_tree(pid)

        if kill:
            await self.lt.loop.run_in_executor(self.lt.pool, kill_tree)
        try:
            await asyncio.wait_for(client.disconnect(), 15)
        except BaseException as exc:  # noqa: BLE001 - a dead client may raise anything here
            logger.debug("worker_process: disconnect of %s raised %r; killing", self.session_key, exc)
            await self.lt.loop.run_in_executor(self.lt.pool, kill_tree)
        else:
            if tree is not None:
                await self.lt.loop.run_in_executor(self.lt.pool, _reap_after_exit, tree)

    async def respawn(self) -> None:
        await self.teardown(kill=not self.alive(), state=SessionState.RECYCLING)
        await self.spawn()

    # -- generation registry -----------------------------------------------------------------------

    def _install(self, binding: TurnBinding) -> None:
        self.binding_gen += 1
        binding.gen = self.binding_gen
        binding.interrupted = False
        binding.closed = False
        self.binding = binding

    def note_router_tool_use(self, tool_use_id: str | None) -> None:
        """Q-11: ``tool_use_id`` is an in-host subagent call (bounded record)."""
        if not tool_use_id:
            return
        ids = self._router_tool_ids
        ids[tool_use_id] = None
        ids.move_to_end(tool_use_id)
        while len(ids) > _ROUTER_TOOL_IDS_MAX:
            ids.popitem(last=False)

    def is_router_tool_use(self, tool_use_id: str | None) -> bool:
        """True when ``tool_use_id`` was an in-host subagent's call: the host turn binding must never
        answer for it, even after the router forgot the child (fail closed, WAVE2 I2)."""
        return bool(tool_use_id) and tool_use_id in self._router_tool_ids

    def add_in_host_spend(self, usd: float) -> None:
        """Q-11: a finished in-host child's transcript-priced spend, already inside the host CLI's
        cumulative ``total_cost_usd``; taken off the next host turn / wake delta (no double count)."""
        if usd > 0:
            with self._spend_lock:
                self._in_host_spend += float(usd)

    def consume_in_host_spend(self, delta_usd: float) -> float:
        """Take up to ``delta_usd`` of the pending in-host offset (the rest waits for a later delta).
        Returns the amount to subtract from this delta."""
        with self._spend_lock:
            take = max(0.0, min(self._in_host_spend, float(delta_usd)))
            self._in_host_spend -= take
            return take

    async def _register_tool_ids(self, message: Any) -> None:
        if getattr(message, "parent_tool_use_id", None) and self.agent_router is not None:
            # Q-11: an in-host subagent's calls are the router's. Registering them under the host
            # turn's generation would let a failed router resolve fall through to the host binding.
            for b in getattr(message, "content", None) or []:
                if isinstance(b, ToolUseBlock):
                    self.note_router_tool_use(b.id)
            return
        ids = [b.id for b in getattr(message, "content", None) or [] if isinstance(b, ToolUseBlock)]
        if not ids or self.binding is None:
            return
        async with self.tool_cond:
            for tid in ids:
                self._tool_gen.setdefault(tid, self.binding.gen)
            self.tool_cond.notify_all()

    async def resolve_binding(self, tool_use_id: str | None, *, agent_id: str | None = None) -> TurnBinding | None:
        """The binding that owns ``tool_use_id``, or ``None`` (deny) when it is unknown or stale.

        An id the reader has not registered yet is waited for (``tool_id_wait_s``): the CLI's
        control request can overtake the stream message that carries the ``tool_use`` block.
        """
        self._last_activity = time.monotonic()
        current = self.binding
        if current is None or not tool_use_id:
            return None
        if tool_use_id not in self._tool_gen:
            try:
                async with self.tool_cond:
                    await asyncio.wait_for(
                        self.tool_cond.wait_for(lambda: tool_use_id in self._tool_gen), self.config.tool_id_wait_s
                    )
            except TimeoutError:
                pass
        gen = self._tool_gen.get(tool_use_id)
        current = self.binding
        if current is None:
            return None
        if gen is None:
            # Subagent tool calls may not surface in the stream; attribute them to the live turn
            # only, never to a finished or interrupted one.
            if agent_id and not current.closed and not current.interrupted:
                return current
            return None
        if gen != current.gen or current.interrupted or current.closed:
            # A late callback after the turn's result (binding closed, not yet replaced) is refused.
            return None
        return current

    # -- trampolines (connect-time; resolve the turn binding per call) ----------------------------

    async def _call_bound(self, binding: TurnBinding, fn: Callable[..., Any], *args: Any) -> Any:
        # A Context cannot be entered by two threads at once, so every hop off the caller
        # thread runs in a copy of the binding's context.
        ctx = binding.ctx.copy() if binding.ctx is not None else None
        if inspect.iscoroutinefunction(fn):
            return await asyncio.get_running_loop().create_task(fn(*args), context=ctx)
        fut = binding.post(fn, *args)
        if fut is not None:
            return await asyncio.wrap_future(fut)
        return await _maybe_await(await self.lt.run_in_executor(fn, *args, ctx=ctx))

    # -- Q-11 agent router (WAVE2 §6.2) -----------------------------------------------------------

    def attach_agent_router(self, router: AgentRouter) -> None:
        """Route subagent calls and main-thread ``Agent`` to ``router`` (call on the owning loop, or
        from any thread before the next turn). Starts the between-turn reader when children are live."""
        self.agent_router = router
        if self.lt.in_loop():
            self._maybe_start_bg_reader()
        else:
            self.lt.loop.call_soon_threadsafe(self._maybe_start_bg_reader)

    def detach_agent_router(self, router: AgentRouter | None = None) -> AgentRouter | None:
        """Detach the router. With ``router`` given (additive), detach only if it is still the
        attached one: a swept router never detaches its successor."""
        if router is not None and self.agent_router is not router:
            return None
        current, self.agent_router = self.agent_router, None
        return current

    def router_live_count(self) -> int:
        router = self.agent_router
        if router is None:
            return 0
        try:
            return int(router.live_count())
        except Exception:  # noqa: BLE001 - an unknown count keeps the process (fail safe)
            logger.warning("worker_process: live_count() raised for %s", self.session_key, exc_info=True)
            return 1

    def _routed(self, agent_id: str | None, tool_name: str | None = None) -> AgentRouter | None:
        """The router owns subagent calls and main-thread ``Agent``; everything else is the turn's."""
        router = self.agent_router
        if router is None:
            return None
        if agent_id or tool_name == "Agent":
            return router
        return None

    @staticmethod
    def _pre_deny(reason: str) -> dict[str, Any]:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    def _router_hook_for(self, event: str) -> Callable[..., Any]:
        async def _hook(hook_input: Any, tool_use_id: str | None, context: Any) -> Any:
            router = self.agent_router
            if router is None:
                return {}
            try:
                return await router.hook(event, hook_input, tool_use_id, context) or {}
            except Exception:  # noqa: BLE001 - observation hooks never break the CLI
                logger.warning("worker_process: router %s hook raised for %s", event, self.session_key, exc_info=True)
                return {}

        return _hook

    def _host_builtin_denied(self, tool_name: str | None, agent_id: str | None = None) -> bool:
        """Calls no router owns that must still be refused (fail closed, WAVE2 I2):

        * main-thread ``Agent`` with no router attached -- in-host dispatch is only ever the
          router's (``Agent`` is in ``disallowed_tools`` on a wave-1 host, so this never fires there);
        * Q-11 widened ``tools``: a subagent call with no router, or a main-thread builtin outside
          the host's own set (this also covers S5 ``SendMessage``/``TaskStop``). MCP tools stay
          with the turn's gate.

        The CLI's ``StructuredOutput`` tool (ledger v2: the reply envelope of a schema turn) is never
        refused on the main thread: it is how the turn returns its reply, not a capability.
        """
        if tool_name == STRUCTURED_OUTPUT_TOOL and agent_id is None:
            return False
        if tool_name == "Agent" and agent_id is None:
            return True
        denied_mcp = self.host_denied_mcp
        if denied_mcp and agent_id is None and tool_name in denied_mcp:
            return True
        allowed = self.host_builtins
        if allowed is None:
            return False
        if agent_id:
            return True
        if not tool_name or tool_name.startswith("mcp__"):
            return False
        return tool_name not in allowed

    # -- trampolines (connect-time; resolve the turn binding per call) ----------------------------

    async def _can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        agent_id = getattr(context, "agent_id", None)
        router = self._routed(agent_id, tool_name)
        if router is not None:
            if agent_id:
                self.note_router_tool_use(getattr(context, "tool_use_id", None))
            try:
                return await router.can_use_tool(tool_name, tool_input, context)
            except Exception:  # noqa: BLE001 - fail closed (WAVE2 I2)
                logger.warning("worker_process: router can_use_tool raised for %s", tool_name, exc_info=True)
                return PermissionResultDeny(message=f"{tool_name}: the delegation gate failed.")
        if self._host_builtin_denied(tool_name, agent_id):
            return PermissionResultDeny(message=f"{tool_name}: not available to this session.")
        binding = await self.resolve_binding(getattr(context, "tool_use_id", None), agent_id=agent_id)
        if binding is None:
            return PermissionResultDeny(message=f"{tool_name}: this tool call belongs to a turn that has ended.")
        if binding.deny_all_tools or binding.gate is None:
            return PermissionResultDeny(message=f"{tool_name}: tools are not available in this turn.")
        return await self._call_bound(binding, binding.gate, tool_name, tool_input, context)

    async def _hook_pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> Any:
        agent_id = hook_input.get("agent_id") if isinstance(hook_input, dict) else None
        tool_name = hook_input.get("tool_name") if isinstance(hook_input, dict) else None
        router = self._routed(agent_id, tool_name)
        if router is not None:
            self._last_activity = time.monotonic()
            if agent_id:
                self.note_router_tool_use(tool_use_id or hook_input.get("tool_use_id"))
            try:
                return await router.pre_tool_use(hook_input, tool_use_id, context) or {}
            except Exception:  # noqa: BLE001 - fail closed (WAVE2 I2)
                logger.warning("worker_process: router pre_tool_use raised for %s", tool_name, exc_info=True)
                return self._pre_deny("the delegation gate failed")
        if self._host_builtin_denied(tool_name, agent_id):
            return self._pre_deny(f"{tool_name} is not available to this session")
        if tool_name == STRUCTURED_OUTPUT_TOOL and not agent_id:
            # Ledger v2: the reply envelope is how a main-thread turn ends, not a capability (no side
            # effect). Refusing it, even in a tools-off CLI-initiated segment, only makes the CLI nudge
            # and retry its schema enforcement. No opinion: ``allowed_tools`` then admits it.
            return {}
        binding = await self.resolve_binding(tool_use_id, agent_id=agent_id)
        if binding is None or binding.deny_all_tools:
            reason = "this tool call belongs to a turn that has ended" if binding is None else "tools are off"
            return self._pre_deny(reason)
        # Q10: wait for outstanding code-dev flushes before a builtin file / shell tool runs (a no-op
        # when code-dev never ran here). Routed calls are fenced by the router's gate.
        from scigent.delegation.fanout_gate import flush_fence

        fenced = await flush_fence(hook_input)
        if fenced is not None:
            return fenced
        fn = binding.hooks.get("PreToolUse")
        return (await self._call_bound(binding, fn, hook_input, tool_use_id, context)) or {} if fn else {}

    async def _hook_post_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> Any:
        agent_id = hook_input.get("agent_id") if isinstance(hook_input, dict) else None
        from scigent.delegation.fanout_gate import flush_reconcile

        await flush_reconcile(hook_input)  # a builtin that changed disk: the code-dev buffer re-stats
        if self.agent_router is not None and agent_id:
            return await self._router_hook_for("PostToolUse")(hook_input, tool_use_id, context)
        binding = await self.resolve_binding(tool_use_id, agent_id=agent_id)
        fn = binding.hooks.get("PostToolUse") if binding is not None else None
        return (await self._call_bound(binding, fn, hook_input, tool_use_id, context)) or {} if fn else {}

    async def _hook_user_prompt_submit(self, hook_input: Any, tool_use_id: str | None, context: Any) -> Any:
        binding = self.binding
        if binding is None or binding.closed:
            return {}
        out: dict[str, Any] = {}
        fn = binding.hooks.get("UserPromptSubmit")
        if fn is not None:
            out = dict(await self._call_bound(binding, fn, hook_input, tool_use_id, context) or {})
        if binding.additional_context:
            hso = dict(out.get("hookSpecificOutput") or {"hookEventName": "UserPromptSubmit"})
            prior = hso.get("additionalContext")
            hso["additionalContext"] = f"{prior}\n{binding.additional_context}" if prior else binding.additional_context
            out["hookSpecificOutput"] = hso
        return out

    # -- turn ----------------------------------------------------------------------------------------

    async def ensure_ready(self, options: Any | None = None, fingerprint: str | None = None) -> None:
        """Connected, alive and on the requested fingerprint (respawn with resume on mismatch)."""
        if options is not None and fingerprint is not None and fingerprint != self.fingerprint:
            if self.client is not None and self.alive() and self.router_live_count() > 0:
                # WAVE2 §6.1 step 8: in-host children share this process; the recycle waits
                # until they are terminal (the next turn after that picks the new options up).
                logger.info(
                    "worker_process: fingerprint changed for %s with in-host children live; recycle deferred",
                    self.session_key,
                )
            else:
                logger.info("worker_process: options fingerprint changed for %s; respawning", self.session_key)
                self.options, self.fingerprint = options, fingerprint
                if self.client is not None:
                    self.recycles += 1
                    await self.teardown(kill=not self.alive(), state=SessionState.RECYCLING)
        if self.client is not None and not self.alive():
            logger.info("worker_process: %s pid=%s found dead; resuming", self.session_key, self.pid)
            self.recoveries += 1
            await self.teardown(kill=True, state=SessionState.DEAD)
            self._notify_lost()
        if self.client is None:
            await self.spawn()

    async def turn(
        self,
        prompt: str,
        binding: TurnBinding,
        *,
        options: Any | None = None,
        fingerprint: str | None = None,
        model: str | None = None,
    ) -> TurnResult:
        self._turns_waiting += 1
        waiting = True
        try:
            async with self.op_lock:
                await self._stop_bg_reader()
                await self.ensure_ready(options, fingerprint)
                if model and model != self.model:
                    # Only on change: each call sends a billed validation request, and set_model(None)
                    # reverts to the CLI default [V Q8].
                    await self.client.set_model(model)
                    self.model = model
                self._turns_waiting -= 1
                waiting = False
                if self._pending_interrupt:
                    # A Stop arrived while this turn waited (op_lock, the bg reader, a spawn): it is
                    # this turn's, so nothing is written and the turn returns interrupted.
                    self._pending_interrupt = False
                    binding.interrupted = True
                    binding.closed = True
                    self.last_used = time.monotonic()
                    self._maybe_start_bg_reader()
                    return self._result(binding, {"messages": [], "text": [], "result": None}, interrupted=True)
                self._install(binding)
                self.state = SessionState.BUSY
                self._interrupt_at = None
                try:
                    return await self._turn_locked(prompt, binding)
                finally:
                    binding.closed = True
                    if self.state in (SessionState.BUSY, SessionState.DRAINING):
                        self.state = SessionState.IDLE
                    self.last_used = time.monotonic()
                    self._maybe_start_bg_reader()
        finally:
            if waiting:
                self._turns_waiting -= 1
            if self._turns_waiting == 0:
                self._pending_interrupt = False

    async def _write(self, prompt: str) -> None:
        """Send ``prompt`` stamped with a fresh ``uuid`` (S11): the CLI echoes it on the result
        that answers it, so :meth:`_read` can tell this prompt's turn from a CLI-injected one."""
        if not self.alive():
            raise CLIConnectionError("worker process is not running")
        prompt_uuid = str(uuid.uuid4())
        await self.client.query(user_message_stream(prompt_uuid, prompt))
        self.prompt_uuid = prompt_uuid
        self.started = True

    async def steer(self, text: str, *, gate: SteerGate | None = None) -> bool:
        """Plan §5: write ``text`` into the RUNNING turn as a uuid-stamped user message.

        The CLI reads it at the next tool boundary ("The user sent a new message while you were
        working") and the turn's reader keeps reading until a result answers it, so the answer is
        this turn's, never the next one's. Refused (False, nothing written) when no turn is reading,
        the turn is closing, stopping or running a CLI-injected segment, or this process has not
        echoed a prompt uuid yet (without the echo the reader cannot tell when the steer is answered).
        ``gate`` (from :meth:`WorkerProcessManager.steer`) lets a waiter that gave up stop the write
        before it starts; a write that started is never abandoned.
        """
        rs = self._steer_turn
        binding = self._turn_binding
        if rs is None or rs.closed or binding is None or binding.closed or binding.interrupted:
            return False
        if self.state is not SessionState.BUSY or self.binding is not binding:
            return False
        if not (self.uuid_echo or rs.echo) or not text.strip() or not self.alive():
            return False
        if gate is not None and not gate.begin_write():
            return False  # the waiter gave up before anything was written
        steer_uuid = str(uuid.uuid4())
        rs.add_steer(steer_uuid)
        try:
            await self.client.query(user_message_stream(steer_uuid, text))
        except asyncio.CancelledError:
            # The bytes may already be in the CLI's pipe: keep the uuid so the reader waits for its
            # answer (a stop force-settles the turn), and never report a refusal that would make the
            # caller deliver the same text again.
            raise
        except Exception as exc:  # noqa: BLE001 - a failed write falls back to the caller's queue
            rs.drop_steer(steer_uuid)
            logger.debug("worker_process: steer write to %s failed (%r)", self.session_key, exc)
            return False
        self.steers += 1
        self._last_activity = time.monotonic()
        return True

    async def _turn_locked(self, prompt: str, binding: TurnBinding) -> TurnResult:
        try:
            await self._write(prompt)
        except _CRASH_ERRORS as exc:
            # Nothing reached the CLI: a fresh process can take the original prompt.
            logger.info("worker_process: %s write failed (%r); respawning before the turn", self.session_key, exc)
            self.recoveries += 1
            await self.teardown(kill=True, state=SessionState.DEAD)
            await self.spawn()
            self.state = SessionState.BUSY
            await self._write(prompt)
        out = await self._read(binding)
        if out.get("crashed"):
            self.recoveries += 1
            await self.teardown(kill=True, state=SessionState.DEAD)
            self._notify_lost()
            if binding.interrupted:
                # A Stop / release: return interrupted at once; the next turn's ensure_ready spawns.
                return self._result(binding, out, interrupted=True)
            await self.spawn()
            # The CLI recorded the prompt (+ a synthetic "No response requested."): do not resend it.
            self.state = SessionState.BUSY
            try:
                await self._write(RUNTIME_CONTINUE_PROMPT)
                again = await self._read(binding)
            except _CRASH_ERRORS as exc:
                again = {"crashed": True, "error": exc}
            if again.get("crashed"):
                await self.teardown(kill=True, state=SessionState.DEAD)
                raise WorkerCrashed(f"worker for {self.session_key} crashed twice: {again.get('error')!r}")
            again["messages"] = out["messages"] + again["messages"]
            again["text"] = [*out["text"], *again["text"]]
            return self._result(binding, again, recovered=True)
        return self._result(binding, out, interrupted=binding.interrupted)

    def _result(
        self, binding: TurnBinding, out: dict[str, Any], *, interrupted: bool = False, recovered: bool = False
    ) -> TurnResult:
        res = out.get("result")
        if res is not None:
            self.turns += 1
            self.turns_since_spawn += 1
            if self.priv_mb_baseline is None:
                self.priv_mb_baseline = _tree_private_mb(self.pid)
        return TurnResult(
            text=" ".join(t for t in out["text"] if t),
            result=res,
            session_id=self.sdk_sid,
            pid=self.pid,
            gen=binding.gen,
            messages=out["messages"],
            interrupted=interrupted,
            recovered=recovered,
            stalled=bool(out.get("stalled")),
            steers=int(out.get("steers") or 0),
        )

    async def _read(self, binding: TurnBinding) -> dict[str, Any]:
        """Read one response. Watchdog: no activity for ``turn_stall_s`` -> interrupt; no
        ``ResultMessage`` within ``interrupt_grace_s`` of an interrupt -> crash path."""
        client = self.client
        q: asyncio.Queue[Any] = asyncio.Queue()
        rs = SteerTurn(self.prompt_uuid)
        self._steer_turn = rs

        async def pump() -> None:
            # Like ``receive_response()``, but it ends at the result that answers THIS prompt: a
            # CLI-injected turn (S11: a background task's notification) has its own result first.
            # Plan §5: a result answering the prompt while a steer is still unanswered is not the
            # end; the CLI answers that steer with a result of its own, which then ends the turn.
            try:
                async for m in client.receive_messages():
                    rs.note_echo(m)
                    if (
                        isinstance(m, ResultMessage)
                        and self._answers_prompt(m, rs.uuids)
                        and rs.settle(m, force=binding.interrupted)
                    ):
                        await q.put(m)
                        break
                    await q.put(m)
            except Exception as exc:  # noqa: BLE001 - forwarded to the reader
                await q.put(exc)
            else:
                await q.put(_SENTINEL)

        task = asyncio.create_task(pump(), name=f"worker-reader-{self.session_key}")
        out: dict[str, Any] = {"messages": [], "text": [], "result": None}
        seg: dict[str, Any] = {"msgs": 0, "text": 0, "seen_main": False, "foreign": None}
        self._turn_binding = binding
        self._last_activity = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if self._interrupt_at is not None:
                    left = self._interrupt_at + self.config.interrupt_grace_s - now
                    if left <= 0:
                        logger.warning("worker_process: %s ignored interrupt; killing", self.session_key)
                        out.update(crashed=True, error=TimeoutError("interrupt grace expired"))
                        return out
                else:
                    left = self._last_activity + self.config.turn_stall_s - now
                    if left <= 0:
                        logger.warning(
                            "worker_process: %s stalled %.0fs; interrupting", self.session_key, self.config.turn_stall_s
                        )
                        out["stalled"] = True
                        await self.interrupt()
                        continue
                try:
                    item = await asyncio.wait_for(q.get(), min(left, 1.0))
                except TimeoutError:
                    continue
                if item is _SENTINEL:
                    out.update(crashed=True, error=EOFError("stream ended without a ResultMessage"))
                    return out
                if isinstance(item, BaseException):
                    out.update(crashed=True, error=item)
                    return out
                self._last_activity = time.monotonic()
                if seg["foreign"] is None and self._starts_foreign_segment(item, rs.uuids, seg):
                    # S11 / WAVE2 §6.4: the CLI started a main-thread turn of its own. Its tools are
                    # refused, its text and messages are dropped from this turn's answer.
                    del out["messages"][seg["msgs"] :]
                    del out["text"][seg["text"] :]
                    seg["foreign"] = TurnBinding(deny_all_tools=True)
                    self._install(seg["foreign"])
                    self.unsolicited_turns += 1
                    logger.info(
                        "worker_process: %s CLI-initiated main-thread turn during a turn (S11)", self.session_key
                    )
                if seg["foreign"] is not None:
                    if self._feed_router(item):
                        if isinstance(item, AssistantMessage):
                            await self._register_tool_ids(item)
                    elif isinstance(item, AssistantMessage):
                        await self._register_tool_ids(item)
                    elif isinstance(item, ResultMessage):
                        await self._end_foreign_segment(seg["foreign"], binding, item)
                        seg.update(msgs=len(out["messages"]), text=len(out["text"]), seen_main=False, foreign=None)
                        await self._reinterrupt_after_foreign(binding)
                    continue
                if not _is_stream_event(item):
                    # Ledger v2: partial-message StreamEvents (thousands per long reply) are dispatched
                    # to the binding below but never retained in the turn's messages.
                    out["messages"].append(item)
                await self._on_message(binding, item, out)
                if isinstance(item, ResultMessage):
                    if not self._answers_prompt(item, rs.uuids):
                        # An injected turn that was not recognised by its first message (no
                        # top-level assistant text): still not this prompt's answer.
                        del out["messages"][seg["msgs"] :]
                        del out["text"][seg["text"] :]
                        self.unsolicited_turns += 1
                        await self._unsolicited_result(item)
                        seg.update(msgs=len(out["messages"]), text=len(out["text"]), seen_main=False)
                        await self._reinterrupt_after_foreign(binding)
                        continue
                    if item is not rs.final:
                        # Plan §5: this result answers the prompt but a steer is still unanswered.
                        # Its text and messages stay in this turn; the steer's segment follows.
                        seg.update(msgs=len(out["messages"]), text=len(out["text"]), seen_main=False)
                        continue
                    out["result"] = item
                    out["steers"] = len(rs.steers)
                    return out
        finally:
            rs.closed = True
            if self._steer_turn is rs:
                self._steer_turn = None
            self._turn_binding = None
            if seg["foreign"] is not None:
                seg["foreign"].closed = True
                if self.binding is seg["foreign"]:
                    self.binding = binding
            if not task.done():
                task.cancel()
                with _suppress():
                    await task

    # -- S11: matching results to prompts -----------------------------------------------------------

    def _answers_prompt(self, m: Any, prompt_uuid: str | Iterable[str] | None) -> bool:
        """Does ``m`` (a ResultMessage) answer the prompt sent with ``prompt_uuid``?

        ``prompt_uuid`` may be a set: the prompt's uuid plus the uuids of steers written into the
        same turn (plan §5); a result listing any of them is this turn's. Yes when the CLI lists one. A result carrying no uuids and no non-human ``origin`` is
        taken as the prompt's own (the wave-1 reading; never stall a turn on a missing echo).
        Anything else is a CLI-injected turn's result (``origin.kind == "task-notification"`` and
        the like; observed on CLI 2.1.337, S11)."""
        umu = getattr(m, "user_message_uuid", None)
        umus = list(getattr(m, "user_message_uuids", None) or [])
        if _listed_uuids(m) & _uuid_set(prompt_uuid):
            self.uuid_echo = True
            return True
        if umu is None and not umus:
            origin = getattr(m, "origin", None)
            kind = origin.get("kind") if isinstance(origin, dict) else None
            return kind in (None, "human")
        return False

    def _starts_foreign_segment(self, m: Any, prompt_uuid: str | Iterable[str] | None, seg: dict[str, Any]) -> bool:
        """The first top-level assistant message of a segment decides whose turn it is: the CLI
        stamps ``user_message_uuid`` there for a prompt's turn and leaves it unset on an injected one.
        Only decided once this process has echoed a uuid (fail open to the wave-1 reading)."""
        if not isinstance(m, AssistantMessage) or getattr(m, "parent_tool_use_id", None):
            return False
        if seg["seen_main"]:
            return False
        seg["seen_main"] = True
        umu = getattr(m, "user_message_uuid", None)
        umus = list(getattr(m, "user_message_uuids", None) or [])
        if _listed_uuids(m) & _uuid_set(prompt_uuid):
            self.uuid_echo = True
            return False
        if umu is None and not umus:
            return self.uuid_echo
        return True

    async def _reinterrupt_after_foreign(self, binding: TurnBinding) -> None:
        """A Stop issued while a CLI-injected (S11) segment was running interrupted THAT segment. The
        user's queued prompt runs next: interrupt it too and restart the grace window, so the grace
        expiry never takes the kill path (which would sweep sibling in-host children)."""
        if not binding.interrupted or self._interrupt_at is None:
            return
        self._interrupt_at = time.monotonic()
        try:
            await self.client.interrupt()
        except BaseException as exc:  # noqa: BLE001 - a dead client: the reader takes the crash path
            logger.debug("worker_process: re-interrupt of %s raised %r", self.session_key, exc)

    async def _end_foreign_segment(self, foreign: TurnBinding, binding: TurnBinding, result: Any) -> None:
        foreign.closed = True
        if self.binding is foreign:
            self.binding = binding  # restore without a new generation: the turn's ids stay valid
        await self._unsolicited_result(result)

    async def _unsolicited_result(self, m: Any) -> None:
        self.sdk_sid = getattr(m, "session_id", None) or self.sdk_sid
        cb = self.on_unsolicited_result
        if cb is not None:
            with _suppress():
                await self.lt.run_in_executor(cb, m)

    def _feed_router(self, m: Any) -> bool:
        """Hand a subagent / Task* message to the router. True when it was the router's."""
        router = self.agent_router
        if router is None or not _is_delegate_message(m):
            return False
        if _is_stream_event(m):
            return True  # a subagent's partial-message event: consumed, nothing reads it
        try:
            router.on_message(m)
        except Exception:  # noqa: BLE001 - the bridge must never break the host reader
            logger.warning("worker_process: router on_message raised for %s", self.session_key, exc_info=True)
        return True

    async def _on_message(self, binding: TurnBinding, m: Any, out: dict[str, Any]) -> None:
        if self._feed_router(m):
            # Q-11: in-host child traffic never reaches the host turn's accumulator; its tool ids
            # are still registered (the router, not a binding, answers for them).
            if isinstance(m, AssistantMessage):
                await self._register_tool_ids(m)
            return
        if isinstance(m, SystemMessage) and m.subtype == "init":
            self.sdk_sid = m.data.get("session_id") or self.sdk_sid
        elif isinstance(m, AssistantMessage):
            await self._register_tool_ids(m)
            if m.parent_tool_use_id is None:
                out["text"] += [b.text for b in m.content if isinstance(b, TextBlock)]
        elif isinstance(m, ResultMessage):
            self.sdk_sid = m.session_id or self.sdk_sid
        fn = binding.on_message
        if fn is not None and (inspect.iscoroutinefunction(fn) or binding.post(fn, m) is None):
            await self._call_bound(binding, fn, m)

    async def interrupt(self) -> bool:
        """Interrupt the running turn; the turn drains until its ``ResultMessage``."""
        binding = self._turn_binding or self.binding
        if self.state is not SessionState.BUSY or binding is None or binding.closed:
            if self._turns_waiting > 0:
                # A turn is queued (op_lock, the between-turn reader, a spawn) but not installed
                # yet: latch the Stop; :meth:`turn` applies it before writing the prompt.
                self._pending_interrupt = True
                return True
            return False
        binding.interrupted = True
        self.state = SessionState.DRAINING
        self._interrupt_at = time.monotonic()
        try:
            await self.client.interrupt()
        except BaseException as exc:  # noqa: BLE001 - a dead client: the reader takes the crash path
            logger.debug("worker_process: interrupt of %s raised %r", self.session_key, exc)
        return True

    # -- between-turn reader (Q-11, WAVE2 §6.2 / §6.4) ----------------------------------------------

    def _maybe_start_bg_reader(self) -> None:
        """Start the between-turn reader when a router has live children and no turn is reading."""
        if self.agent_router is None or self.client is None or self.state is not SessionState.IDLE:
            return
        if self._bg_task is not None and not self._bg_task.done():
            return
        if self.router_live_count() <= 0:
            return
        self._bg_stop = False
        self._bg_task = self.lt.loop.create_task(self._bg_read(), name=f"worker-bg-{self.session_key}")

    async def _bg_read(self) -> None:
        """Feed in-host child traffic to the router while the host is idle. A main-thread exchange
        here is CLI-initiated (S11): it runs under a ``deny_all_tools`` binding, its text goes
        nowhere, and its ``ResultMessage`` is handed to ``on_unsolicited_result`` (cost). A stream
        that ends or breaks while children are live takes the lost path at once
        (:meth:`_lost_while_idle`), never waiting for the next turn or the sweep."""
        client = self.client
        unsolicited: TurnBinding | None = None
        ended = False
        try:
            async for m in client.receive_messages():
                self._last_activity = time.monotonic()
                if self._feed_router(m):
                    if isinstance(m, AssistantMessage):
                        await self._register_tool_ids(m)
                elif isinstance(m, (AssistantMessage, ResultMessage)):
                    if unsolicited is None:
                        unsolicited = TurnBinding(deny_all_tools=True)
                        self._install(unsolicited)
                        self._bg_busy = True
                        self.unsolicited_turns += 1
                        logger.info("worker_process: %s CLI-initiated main-thread turn (S11)", self.session_key)
                    if isinstance(m, AssistantMessage):
                        await self._register_tool_ids(m)
                    else:
                        unsolicited.closed = True
                        unsolicited = None
                        self._bg_busy = False
                        await self._unsolicited_result(m)
                # A wake turn the CLI starts after the last child ended is left for the next
                # turn's reader, which recognises it by its uuid-less result (S11) and drops it.
                if unsolicited is None and (self._bg_stop or self.router_live_count() <= 0):
                    return
            ended = True  # EOF: the CLI's stdout closed
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a torn stream: the process is gone or going
            logger.info("worker_process: background reader of %s ended", self.session_key, exc_info=True)
            ended = True
        finally:
            if unsolicited is not None:
                unsolicited.closed = True
            self._bg_busy = False
        if ended and not self._bg_stop and self.client is client:
            self.lt.loop.create_task(self._lost_while_idle(client), name=f"worker-lost-{self.session_key}")

    async def _lost_while_idle(self, client: Any) -> None:
        """The between-turn reader lost the CLI with in-host children live: tear down, fire
        ``fanout_process_lost`` (the children are swept now) and release ``H_hw``."""
        async with self.op_lock:
            if self.client is not client or self.state is not SessionState.IDLE:
                return  # a turn already noticed it (or replaced the process)
            logger.warning(
                "worker_process: %s pid=%s lost while idle with in-host children", self.session_key, self.pid
            )
            self.recoveries += 1
            await self.teardown(kill=True, state=SessionState.DEAD)
            self._notify_lost()
        cb = self.on_gone
        if cb is not None:
            with _suppress():
                await self.lt.loop.run_in_executor(self.lt.pool, cb)

    async def _stop_bg_reader(self) -> None:
        """Before a turn writes: let an unsolicited exchange reach its result, then stop reading."""
        task = self._bg_task
        if task is None or task.done():
            self._bg_task = None
            return
        self._bg_stop = True
        deadline = time.monotonic() + self.config.turn_stall_s
        # Let a CLI-initiated exchange reach its result (it runs under deny_all_tools, so it is
        # short), but a Stop for the waiting turn ends the wait at once.
        while self._bg_busy and not task.done() and not self._pending_interrupt and time.monotonic() < deadline:
            with _suppress():
                await asyncio.wait_for(asyncio.shield(task), 0.1)
        await self._cancel_bg_reader()

    async def _cancel_bg_reader(self) -> None:
        task, self._bg_task = self._bg_task, None
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        with _suppress():
            await task


def _is_stream_event(m: Any) -> bool:
    """An SDK partial-message ``StreamEvent`` (``include_partial_messages``; ledger v2 reply stream)."""
    return type(m).__name__ == "StreamEvent"


def _is_delegate_message(m: Any) -> bool:
    """A subagent's own message (``parent_tool_use_id`` set) or a ``Task*`` system message."""
    if getattr(m, "parent_tool_use_id", None):
        return True
    if SystemMessage is not None and isinstance(m, SystemMessage):
        subtype = str(getattr(m, "subtype", "") or "")
        return subtype.startswith("task_") or type(m).__name__.startswith("Task")
    return False


class _suppress:
    """``contextlib.suppress(BaseException)`` minus the import, for teardown paths."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


# --------------------------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------------------------


class WorkerProcessManager:
    """Registry of live sessions. Thread-safe; sync methods are for kernel/gateway threads."""

    def __init__(self, config: WorkerProcessConfig | None = None, capacity: CapacitySemaphore | None = None) -> None:
        self.config = config or WorkerProcessConfig()
        self.capacity: CapacitySemaphore = capacity or NullCapacity()
        self._lock = threading.Lock()
        self._sessions: dict[str, LiveSession] = {}
        self._hosts = [
            LoopThread(f"host-{i}", executor_workers=self.config.executor_workers)
            for i in range(max(1, self.config.host_loops))
        ]
        self._fanout: LoopThread | None = None
        #: The sweeper tasks, created ON their loops (never an un-started coroutine to leak at close).
        self._sweepers: list[asyncio.Task[Any]] = []
        self._closed = False
        # -- wave 2 ------------------------------------------------------------------------------
        self._release_listeners: list[Callable[[str, str], Any]] = []
        #: ``worker_processes`` bookkeeping (plan 1.8); set by the gateway when a flag is on.
        self.process_recorder: ProcessRecorder | None = None
        #: Live-host target (plan 2.4): at or above it, an LRU idle host is evicted before a new
        #: host is admitted. ``None`` = no target (the semaphore alone admits).
        self.max_live: Callable[[], int] | None = None
        #: ``fn(session_key, ResultMessage)`` for a CLI-initiated main-thread turn (S11, §6.4).
        self.on_unsolicited_result: Callable[[str, Any], Any] | None = None
        if self.config.sweep_interval_s:
            for lt in self._hosts:
                lt.loop.call_soon_threadsafe(self._start_sweeper, lt)

    def _start_sweeper(self, lt: LoopThread) -> None:
        """On ``lt``'s loop: create its sweeper task (unless the manager closed first)."""
        if not self._closed:
            self._sweepers.append(lt.loop.create_task(self._sweeper(lt), name=f"worker-sweeper-{lt.name}"))

    # -- loops ---------------------------------------------------------------------------------------

    def loop_for(self, session_key: str) -> LoopThread:
        return self._hosts[zlib.crc32(session_key.encode()) % len(self._hosts)]

    @property
    def fanout_loop(self) -> LoopThread:
        with self._lock:
            if self._fanout is None:
                self._fanout = LoopThread("fanout", executor_workers=self.config.executor_workers)
            return self._fanout

    # -- registry ------------------------------------------------------------------------------------

    def get(self, session_key: str) -> LiveSession | None:
        with self._lock:
            return self._sessions.get(session_key)

    def sessions(self) -> list[LiveSession]:
        with self._lock:
            return list(self._sessions.values())

    def _get_or_create(self, session_key: str, options: Any, fingerprint: str) -> LiveSession:
        with self._lock:
            if self._closed:
                raise RuntimeError("WorkerProcessManager is closed")
            live = self._sessions.get(session_key)
            if live is None:
                live = LiveSession(session_key, options, fingerprint, self.loop_for(session_key), self.config)
                live.on_lost = self._fire_release
                live.on_gone = lambda _live=live: self._unadmit(_live, only_if_gone=True)
                live.recorder = self.process_recorder
                if self.on_unsolicited_result is not None:
                    cb = self.on_unsolicited_result
                    live.on_unsolicited_result = lambda m, _k=session_key, _cb=cb: _cb(_k, m)
                self._sessions[session_key] = live
            return live

    # -- release listeners (WAVE2 §5.A item 3) --------------------------------------------------------

    def add_release_listener(self, fn: Callable[[str, str], Any]) -> None:
        """``fn(session_key, reason)`` on release (``fanout_stopped``) and on a dead or crashed
        process (``fanout_process_lost``). Runs off the session loop; exceptions are logged.
        Workstream B registers ``fanout.on_host_released``."""
        with self._lock:
            if fn not in self._release_listeners:
                self._release_listeners.append(fn)

    def _fire_release(self, session_key: str, reason: str) -> None:
        with self._lock:
            listeners = list(self._release_listeners)
        for fn in listeners:
            try:
                fn(session_key, reason)
            except Exception:  # noqa: BLE001 - one listener must not stop the others
                logger.warning("worker_process: release listener failed for %s", session_key, exc_info=True)

    def connected_count(self) -> int:
        return sum(1 for s in self.sessions() if s.connected)

    def _admit(self, live: LiveSession) -> None:
        """Hold ``H_hw`` while a process exists. Acquired here, on the caller thread.

        Plan 2.4: at the live-host target, evict the LRU idle host first (never a busy or draining
        one, never one with in-host children). Under red pressure the target is 0 and the
        semaphore is paused, so the turn queues there (never rerouted to a one-shot)."""
        with self._lock:
            if live.holds_weight:
                return
        if self.max_live is not None and not live.connected:
            try:
                target = int(self.max_live())
            except Exception:  # noqa: BLE001 - a broken target never blocks admission
                target = -1
            if target >= 0 and self.connected_count() >= target:
                self.evict_lru_idle()
        self.capacity.acquire(self.config.host_weight_mb)
        with self._lock:
            duplicate = live.holds_weight  # a concurrent admit won the test-and-set
            live.holds_weight = True
        if duplicate:
            self.capacity.release(self.config.host_weight_mb)

    def _unadmit(self, live: LiveSession, *, only_if_gone: bool = False) -> None:
        """Release ``H_hw`` (test-and-set under the manager lock). ``only_if_gone``: only while the
        session has no process and no caller pinned it (a turn about to spawn keeps its permit)."""
        with self._lock:
            if not live.holds_weight:
                return
            if only_if_gone and (live.connected or live.pinned > 0):
                return
            live.holds_weight = False
        self.capacity.release(self.config.host_weight_mb)

    def acquire(self, session_key: str, options: Any, *, fingerprint_extra: Iterable[str] = ()) -> LiveSession:
        """Get-or-spawn the live session; respawn (with resume) when the fingerprint changed."""
        fp = options_fingerprint(options, fingerprint_extra)
        live = self._get_or_create(session_key, options, fp)
        with self._lock:
            live.pinned += 1
        try:
            self._admit(live)
            live.lt.call(self._locked(live, live.ensure_ready(options, fp)))
        except BaseException:
            if not live.connected:
                self._unadmit(live)
            raise
        finally:
            with self._lock:
                live.pinned -= 1
        return live

    @staticmethod
    async def _locked(live: LiveSession, coro: Any) -> Any:
        async with live.op_lock:
            return await coro

    def run_turn(
        self,
        session_key: str,
        options: Any,
        prompt: str,
        *,
        binding: TurnBinding | None = None,
        model: str | None = None,
        fingerprint_extra: Iterable[str] = (),
        configure: Callable[[LiveSession], None] | None = None,
    ) -> TurnResult:
        """Run one turn on the session's live process from a sync caller thread.

        Captures the caller's ContextVar context into the binding, then waits on the turn while
        running queued sync callbacks here. The hung-turn watchdog lives in the turn itself.
        ``configure(live)`` runs on this thread once the session object exists, before the turn
        (the provider sets per-session attributes such as ``host_builtins``).
        """
        binding = binding or TurnBinding()
        if binding.ctx is None:
            binding.ctx = contextvars.copy_context()
        fp = options_fingerprint(options, fingerprint_extra)
        live = self._get_or_create(session_key, options, fp)
        if configure is not None:
            configure(live)
        with self._lock:
            live.pinned += 1
        binding._start_draining()
        try:
            self._admit(live)
            fut = live.lt.submit(live.turn(prompt, binding, options=options, fingerprint=fp, model=model))
            while True:
                binding.drain()
                try:
                    return fut.result(0.05)
                except concurrent.futures.TimeoutError:
                    continue
        except BaseException:
            if not live.connected:
                self._unadmit(live)
            raise
        finally:
            binding._stop_draining()
            with self._lock:
                live.pinned -= 1

    def steer(self, session_key: str, text: str, timeout: float = 2.0, *, write_grace_s: float = 30.0) -> bool:
        """Plan §5: write ``text`` into the session's running turn (any thread but the session's loop).

        True only when the live turn accepted it (its answer will cover the message). False when no
        turn is running, the write was refused or failed, or it had not STARTED within ``timeout``.
        A write already under way is never cancelled (:class:`SteerGate`): its outcome is awaited for
        up to ``write_grace_s`` more; past that the coroutine is left to finish on its own (keeping the
        steer's uuid if the bytes land) and False is returned."""
        live = self.get(session_key)
        if live is None or live.lt.in_loop():
            return False
        gate = SteerGate()
        fut = live.lt.submit(live.steer(text, gate=gate))
        try:
            return bool(fut.result(timeout))
        except concurrent.futures.TimeoutError:
            if gate.abandon():
                return False  # nothing was written; the coroutine will see the gate and return
        except Exception:  # noqa: BLE001 - a failed steer is a refused steer
            return False
        try:
            return bool(fut.result(write_grace_s))
        except Exception:  # noqa: BLE001 - never cancel a started write (see SteerGate)
            logger.warning("worker_process: steer write to %s still pending after %.0fs", session_key, write_grace_s)
            return False

    def interrupt(self, session_key: str, timeout: float = 5.0) -> bool:
        """Interrupt the session's running turn (any thread). False if nothing was running."""
        live = self.get(session_key)
        if live is None:
            return False
        return bool(live.lt.call(live.interrupt(), timeout))

    def reseed(self, session_key: str, *, resume_sid: str | None = None) -> None:
        """Compression reseed: drop the process and the CLI session; next connect is fresh.

        ``resume_sid`` rebinds instead: the next connect resumes that CLI session (the kernel holds
        a different session id than this process, e.g. after a one-shot text-only send)."""
        live = self.get(session_key)
        if live is None:
            return
        lost = live.router_live_count() > 0

        async def _reseed() -> None:
            await live.teardown(state=SessionState.EVICTED)
            live.sdk_sid = resume_sid
            live.started = bool(resume_sid)

        live.lt.call(self._locked(live, _reseed()))
        self._unadmit(live)
        if lost:
            # In-host children lived in the old CLI session (WAVE2 §6.1 step 8).
            self._fire_release(session_key, "fanout_process_lost")

    def release(self, session_key: str, *, if_idle_only: bool = False) -> bool:
        """Close and forget the session (gateway lifecycle hooks). Its fan-outs are untouched;
        in-host (Q-11) children go with it: listeners get ``fanout_stopped``.

        ``if_idle_only`` (cache-pressure callers such as the gateway's LRU eviction): refuse while
        in-host children are live; the session stays registered and the sweeper reclaims the
        process (idle eviction) once they are terminal. Returns False when refused or absent."""
        with self._lock:
            live = self._sessions.get(session_key)
            if live is None:
                return False
            if if_idle_only and live.router_live_count() > 0:
                return False
            self._sessions.pop(session_key, None)
        try:
            if live.state in (SessionState.BUSY, SessionState.DRAINING):
                with _suppress():
                    live.lt.call(live.interrupt(), 5)
            live.lt.call(self._locked(live, live.teardown(state=SessionState.CLOSED)), 30)
        finally:
            self._unadmit(live)
            self._fire_release(session_key, "fanout_stopped")
            live.detach_agent_router()
        return True

    def evict_lru_idle(self) -> str | None:
        """Evict the least-recently-used idle session (for capacity pressure). Returns its key."""
        candidates = sorted((s for s in self.sessions() if self._evictable(s)), key=lambda s: s.last_used)
        for live in candidates:
            if live.lt.call(self._evict(live), 30):
                self._unadmit(live)
                return live.session_key
        return None

    # -- sweep: liveness, idle eviction, recycle ----------------------------------------------------

    def _evictable(self, live: LiveSession) -> bool:
        # WAVE2 §5.A item 6: never evict or recycle a host whose in-host children are live.
        return (
            live.connected
            and live.pinned == 0
            and live.state is SessionState.IDLE
            and (live.agent_router is None or live.router_live_count() == 0)
        )

    async def _evict(self, live: LiveSession) -> bool:
        if live.op_lock.locked() or not self._evictable(live):
            return False
        async with live.op_lock:
            if not self._evictable(live):
                return False
            await live.teardown(kill=not live.alive(), state=SessionState.EVICTED)
            return True

    @staticmethod
    def _quiet(live: LiveSession) -> bool:
        """Connected, unpinned and idle: the sweeper may inspect it (in-host children allowed)."""
        return live.connected and live.pinned == 0 and live.state is SessionState.IDLE

    async def _sweep_one(self, live: LiveSession) -> str | None:
        """One session's maintenance step. Returns what happened (for tests/telemetry).

        The liveness check runs for every quiet session, INCLUDING one whose in-host children keep
        it from being evicted: a host CLI that died idle is found here and its children swept
        (``fanout_process_lost``) within one sweep interval."""
        if live.op_lock.locked() or not self._quiet(live):
            return None
        async with live.op_lock:
            if not self._quiet(live):
                return None
            if not live.alive():
                await live.teardown(kill=True, state=SessionState.DEAD)
                live._notify_lost()
                return "dead"
            if not self._evictable(live):
                return None
            if time.monotonic() - live.last_used >= self.config.idle_ttl_s:
                await live.teardown(state=SessionState.EVICTED)
                return "evicted"
            creep = None
            if live.priv_mb_baseline is not None:
                now_mb = await live.lt.loop.run_in_executor(live.lt.pool, _tree_private_mb, live.pid)
                creep = None if now_mb is None else now_mb - live.priv_mb_baseline
            if live.turns_since_spawn >= self.config.recycle_turns or (
                creep is not None and creep >= self.config.recycle_mb
            ):
                live.recycles += 1
                live.state = SessionState.RECYCLING
                await live.teardown(state=SessionState.RECYCLING)
                await live.spawn()
                return "recycled"
        return None

    async def _sweep_loop(self, lt: LoopThread) -> dict[str, str]:
        done: dict[str, str] = {}
        for live in [s for s in self.sessions() if s.lt is lt]:
            try:
                what = await self._sweep_one(live)
            except Exception:  # noqa: BLE001 - one session's failure must not stop the sweep
                logger.exception("worker_process: sweep of %s failed", live.session_key)
                what = "error"
            if what:
                done[live.session_key] = what
        return done

    def sweep(self, timeout: float = 60.0) -> dict[str, str]:
        """Run one maintenance pass now on every host loop; release capacity for gone processes."""
        done: dict[str, str] = {}
        for lt in self._hosts:
            done.update(lt.call(self._sweep_loop(lt), timeout))
        self._settle_capacity(done)
        return done

    def _settle_capacity(self, done: dict[str, str]) -> None:
        for key, what in done.items():
            if what in ("dead", "evicted"):
                live = self.get(key)
                if live is not None:
                    # Re-checked under the lock: a turn that pinned the session meanwhile keeps H_hw.
                    self._unadmit(live, only_if_gone=True)

    async def _sweeper(self, lt: LoopThread) -> None:
        while True:
            await asyncio.sleep(self.config.sweep_interval_s or 5.0)
            done = await self._sweep_loop(lt)
            if done:
                # Capacity release may block on a lock in the capacity manager: off the loop.
                await lt.loop.run_in_executor(lt.pool, self._settle_capacity, done)

    # -- shutdown ------------------------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._closed = True
            keys = list(self._sessions)
        for key in keys:
            try:
                self.release(key)
            except Exception:  # noqa: BLE001
                logger.exception("worker_process: release of %s failed during close", key)
        for task in list(self._sweepers):
            with _suppress():
                task.get_loop().call_soon_threadsafe(task.cancel)
        for lt in [*self._hosts, *([self._fanout] if self._fanout else [])]:
            lt.stop()


_MANAGER: WorkerProcessManager | None = None
_MANAGER_LOCK = threading.Lock()
_PROCESS_RECORDER: ProcessRecorder | None = None


def current_manager() -> WorkerProcessManager | None:
    """The manager if it was ever created, else ``None`` (never creates one)."""
    return _MANAGER


def get_manager(
    config: WorkerProcessConfig | None = None, capacity: CapacitySemaphore | None = None
) -> WorkerProcessManager:
    """The process-wide manager (created on first use; later arguments are ignored)."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            cap_manager = None
            if capacity is None:
                config, capacity, cap_manager = _capacity_policy_wiring(config)
            mgr = WorkerProcessManager(config, capacity)
            mgr.process_recorder = _PROCESS_RECORDER
            if cap_manager is not None:
                _wire_capacity_policies(mgr, cap_manager)
            _MANAGER = mgr
        return _MANAGER


def install_process_recorder(recorder: ProcessRecorder | None) -> None:
    """Install the ``worker_processes`` recorder (gateway boot, a flag on). Applies to a manager
    created later and to every session of one that already exists."""
    global _PROCESS_RECORDER
    with _MANAGER_LOCK:
        _PROCESS_RECORDER = recorder
        mgr = _MANAGER
    if mgr is not None:
        mgr.process_recorder = recorder
        for live in mgr.sessions():
            live.recorder = recorder


_USER_RESUMES: dict[str, str] = {}


def offer_user_resume(session_key: str, sdk_session_id: str) -> None:
    """Q-8 (plan §7.1): the user resumed ``session_key`` after a server restart; its next live
    connect may ``--resume`` ``sdk_session_id`` (the provider runs the integrity check and reseeds
    on a mismatch). Only the gateway's user-turn path calls this; nothing resumes at boot."""
    if session_key and sdk_session_id:
        with _MANAGER_LOCK:
            _USER_RESUMES[session_key] = sdk_session_id


def take_user_resume(session_key: str) -> str | None:
    """Consume a pending :func:`offer_user_resume` (one-shot)."""
    with _MANAGER_LOCK:
        return _USER_RESUMES.pop(session_key, None)


def release_live_session(session_key: str, *, if_idle_only: bool = False) -> bool:
    """Gateway lifecycle hook (``_on_evict`` / ``close_session`` / ``stop_session`` / ``close_all``):
    close the session's live process. A no-op when no manager exists (flags off), so it never
    creates one. ``if_idle_only`` (the cache-eviction caller): keep a host whose in-host (Q-11)
    children are live — evicting an idle agent from the gateway cache must not kill them."""
    mgr = _MANAGER
    if mgr is None or not session_key:
        return False
    try:
        return mgr.release(session_key, if_idle_only=if_idle_only)
    except Exception:  # noqa: BLE001 - a teardown hook must never raise into the gateway
        logger.warning("worker_process: release of %s failed", session_key, exc_info=True)
        return False


def worker_process_config_from(
    cfg: Any, *, idle_ttl_s: float | None = None, host_weight_mb: float | None = None
) -> WorkerProcessConfig:
    """Lifecycle knobs from ``ScigentConfig`` (plan §4.5); unset fields keep the defaults."""
    base = WorkerProcessConfig()
    ttl = idle_ttl_s if idle_ttl_s is not None else getattr(cfg, "session_idle_ttl_s", None)
    return WorkerProcessConfig(
        idle_ttl_s=float(ttl) if ttl else base.idle_ttl_s,
        recycle_turns=int(getattr(cfg, "session_recycle_turns", base.recycle_turns)),
        recycle_mb=float(getattr(cfg, "session_recycle_mb", base.recycle_mb)),
        turn_stall_s=float(getattr(cfg, "turn_stall_s", base.turn_stall_s)),
        host_loops=max(1, int(getattr(cfg, "host_loop_shards", base.host_loops))),
        host_weight_mb=float(host_weight_mb) if host_weight_mb is not None else base.host_weight_mb,
    )


def _capacity_wiring(config: WorkerProcessConfig | None) -> tuple[WorkerProcessConfig | None, CapacitySemaphore | None]:
    """Plan item 2.3: live hosts hold ``H_hw`` in the global semaphore when the capacity manager
    is on (``SCIGENT_CAPACITY_MANAGER``). Off: ``(config, None)``, i.e. :class:`NullCapacity`."""
    config, sem, _cap = _capacity_policy_wiring(config, derive_off=False)
    return config, sem


def _capacity_policy_wiring(
    config: WorkerProcessConfig | None, *, derive_off: bool = True
) -> tuple[WorkerProcessConfig | None, CapacitySemaphore | None, Any]:
    """:func:`_capacity_wiring` plus the capacity manager (for the 2.4 policies). With no config
    passed, the lifecycle knobs come from ``ScigentConfig`` (``derive_off``: also when off)."""
    from scigent.config import ScigentConfig
    from scigent.runtime.capacity import get_capacity_manager

    cfg = ScigentConfig.from_env()
    if not cfg.capacity_manager:
        if config is None and derive_off:
            config = worker_process_config_from(cfg)
        return config, None, None
    cap = get_capacity_manager(cfg)
    if config is None:
        config = worker_process_config_from(
            cfg, idle_ttl_s=float(cap.caps.session_idle_ttl_s), host_weight_mb=cap.host_weight_mb()
        )
    return config, cap.weight_semaphore("host"), cap


def _wire_capacity_policies(mgr: WorkerProcessManager, cap: Any) -> None:
    """Plan 2.4: the live-host target and the pressure listener (yellow: evict idle hosts down to
    the halved target; red: evict every idle host). Busy, draining and child-bearing hosts are
    never evicted (:meth:`WorkerProcessManager._evictable`)."""
    mgr.max_live = cap.live_session_target

    def _on_pressure(old: str, new: str) -> None:
        if new not in ("yellow", "red"):
            return
        target = 0 if new == "red" else max(0, int(cap.live_session_target()))
        while mgr.connected_count() > target:
            if mgr.evict_lru_idle() is None:
                break

    cap.add_pressure_listener(_on_pressure)
    add_source = getattr(cap, "add_process_source", None)
    if add_source is not None:  # RAM governor: live hosts' measured memory feeds the host EWMA
        from scigent.runtime.ram_governor import KIND_HOST, ProcessRecord

        add_source(
            lambda: [ProcessRecord(s.session_key, s.pid, KIND_HOST) for s in mgr.sessions() if s.pid is not None]
        )


def shutdown_manager() -> None:
    global _MANAGER
    with _MANAGER_LOCK:
        mgr, _MANAGER = _MANAGER, None
    if mgr is not None:
        mgr.close()
