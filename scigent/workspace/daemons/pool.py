"""Generic daemon pool: fair queue, worker tasks, ``scale_to`` (plan 03 3.2/3.3, build item DV2).

One :class:`Pool` serves one (group, kind). It lives on the devd event loop and is not thread-safe:
every method is called on that loop.

Queueing
    :class:`FairQueue` is a deficit round-robin over ``DaemonRequest.caller.fair_key`` (one lane per
    (session, agent)), so one agent flooding requests cannot starve a sibling. Each request has a
    ``cost`` (default 1); a lane earns ``quantum`` per visit and is served while its deficit covers
    the head request's cost. A per-caller in-flight cap (reader 8, bash 2, writer none: writes are
    keyed by file in the flush ledger) skips a lane that is at its cap without crediting it.

Workers
    Each worker is an asyncio task: ``job = next fair job; result = run handler``. A synchronous
    handler runs on the executor through ``ctx.run`` (the ``LoopThread.run_in_executor`` pattern);
    an async handler runs as a task on the loop with ``context=ctx``. ``ctx`` is a copy of the
    submitter's :mod:`contextvars` context, taken at submit time, so ContextVars set by the caller
    (active dir, dispatch binding) reach the handler and nothing the handler sets leaks back.

Scaling
    :meth:`Pool.scale_to` adds worker tasks at once, or marks the surplus to exit: an idle worker
    exits immediately, a busy one only after finishing its current request. Busy workers are never
    interrupted to scale down. The policy (when and how far to scale) is the autoscaler's
    (``daemons/autoscale.py``); this module only exposes the load it needs (:meth:`Pool.stats`, the
    ``on_arrival`` / ``on_start`` hooks) and executes the decision.

Deadlines
    ``DaemonRequest.deadline_s`` is a budget in seconds from submit. Expired while queued: the request
    never runs and resolves ``TIMEOUT``. Expired while running: the caller gets ``TIMEOUT`` at once;
    an async handler is cancelled, a sync one cannot be, so its worker (and its caller's in-flight
    slot) stays occupied until the thread returns and the late result is dropped.

Worker resources
    A pool may own one resource per worker (a persistent shell for bash). It is created lazily by
    ``resource_factory`` the first time a handler calls :func:`worker_resource`, closed by
    ``resource_close`` when the worker exits, and dropped early by :func:`discard_worker_resource`
    (e.g. a dead shell; the next call recreates it). :meth:`Pool.absorb` moves the absorbed pool's
    queued requests over and hands its workers' resources to this pool as spares, so absorbing a
    group keeps warm shells instead of spawning new ones.
"""

from __future__ import annotations

import asyncio
import bisect
import contextvars
import functools
import inspect
import logging
import math
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from scigent.workspace.errors import NOT_FOUND, TIMEOUT
from scigent.workspace.interfaces import DaemonHandler, DaemonKind, DaemonRequest, DaemonResult

__all__ = [
    "DEFAULT_PER_CALLER_CAP",
    "FairQueue",
    "Histogram",
    "Pool",
    "PoolClosed",
    "PoolStats",
    "discard_worker_resource",
    "worker_resource",
]

log = logging.getLogger(__name__)

DEFAULT_PER_CALLER_CAP: Mapping[DaemonKind, int | None] = {"reader": 8, "writer": None, "bash": 2}
"""Per-caller in-flight caps (plan 03 3.2). Writers are uncapped: the flush ledger keys them by file."""


class PoolClosed(RuntimeError):
    """Raised to submitters once the pool is closed (queued requests included)."""


# --------------------------------------------------------------------------------------------
# Histogram
# --------------------------------------------------------------------------------------------

_BUCKETS_MS: tuple[float, ...] = (
    0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000, 300000,
)  # fmt: skip


class Histogram:
    """Fixed-bucket latency histogram in milliseconds (queue wait and service time, for tuning)."""

    __slots__ = ("counts", "total", "sum_ms", "max_ms")

    def __init__(self) -> None:
        self.counts = [0] * (len(_BUCKETS_MS) + 1)  # last bucket = overflow
        self.total = 0
        self.sum_ms = 0.0
        self.max_ms = 0.0

    def record(self, ms: float) -> None:
        ms = max(0.0, ms)
        self.counts[bisect.bisect_left(_BUCKETS_MS, ms)] += 1
        self.total += 1
        self.sum_ms += ms
        self.max_ms = max(self.max_ms, ms)

    def quantile(self, q: float) -> float:
        """Upper bound of the bucket holding the ``q`` quantile (``max_ms`` for the overflow)."""
        if self.total == 0:
            return 0.0
        rank = max(1, math.ceil(q * self.total))
        seen = 0
        for i, c in enumerate(self.counts):
            seen += c
            if seen >= rank:
                return _BUCKETS_MS[i] if i < len(_BUCKETS_MS) else self.max_ms
        return self.max_ms  # pragma: no cover - counts sum to total

    def merge(self, other: Histogram) -> None:
        self.counts = [a + b for a, b in zip(self.counts, other.counts, strict=True)]
        self.total += other.total
        self.sum_ms += other.sum_ms
        self.max_ms = max(self.max_ms, other.max_ms)

    def snapshot(self) -> dict[str, float]:
        mean = self.sum_ms / self.total if self.total else 0.0
        return {
            "count": self.total,
            "mean_ms": mean,
            "p50_ms": self.quantile(0.5),
            "p95_ms": self.quantile(0.95),
            "max_ms": self.max_ms,
        }


# --------------------------------------------------------------------------------------------
# Fair queue (deficit round-robin over fair_key)
# --------------------------------------------------------------------------------------------


@dataclass(eq=False)
class _Job:
    req: DaemonRequest
    cost: float
    ctx: contextvars.Context
    future: asyncio.Future[DaemonResult]
    enqueued: float
    deadline: float | None  # absolute, time.monotonic()

    @property
    def key(self) -> str:
        return self.req.caller.fair_key


@dataclass(eq=False)
class _Lane:
    jobs: deque[_Job] = field(default_factory=deque)
    deficit: float = 0.0


class FairQueue:
    """Deficit round-robin over ``fair_key`` with an optional per-caller in-flight cap.

    Not thread-safe; owned by one :class:`Pool`. :meth:`pop_ready` returns the next job to run or
    ``None`` when nothing is eligible (empty, or every waiting caller is at its cap); the pool calls
    :meth:`done` when a popped job stops occupying its caller's slot.
    """

    def __init__(self, *, quantum: float = 1.0, per_caller_cap: int | None = None) -> None:
        if quantum <= 0:
            raise ValueError("quantum must be > 0")
        if per_caller_cap is not None and per_caller_cap < 1:
            raise ValueError("per_caller_cap must be >= 1 or None")
        self.quantum = float(quantum)
        self.per_caller_cap = per_caller_cap
        self._lanes: dict[str, _Lane] = {}
        self._active: deque[str] = deque()  # lanes with jobs, in visiting order
        self._head_credited = False  # the head lane already earned its quantum this visit
        self.inflight: dict[str, int] = {}

    def __len__(self) -> int:
        return sum(1 for lane in self._lanes.values() for j in lane.jobs if not j.future.done())

    def put(self, job: _Job) -> None:
        lane = self._lanes.get(job.key)
        if lane is None:
            lane = self._lanes[job.key] = _Lane()
            self._active.append(job.key)
        lane.jobs.append(job)

    def _eligible(self, key: str) -> bool:
        return self.per_caller_cap is None or self.inflight.get(key, 0) < self.per_caller_cap

    def _advance(self) -> None:
        self._active.rotate(-1)
        self._head_credited = False

    def _drop_head_lane(self) -> None:
        del self._lanes[self._active.popleft()]
        self._head_credited = False

    def pop_ready(self) -> _Job | None:
        blocked = 0  # consecutive visits to capped lanes; a full circle of them means nothing runs
        while self._active:
            key = self._active[0]
            lane = self._lanes[key]
            while lane.jobs and lane.jobs[0].future.done():  # cancelled by the submitter
                lane.jobs.popleft()
            if not lane.jobs:
                self._drop_head_lane()
                continue
            if not self._eligible(key):
                blocked += 1
                if blocked >= len(self._active):
                    return None
                self._advance()
                continue
            blocked = 0
            if not self._head_credited:
                lane.deficit += self.quantum
                self._head_credited = True
            if lane.deficit >= lane.jobs[0].cost:
                job = lane.jobs.popleft()
                lane.deficit -= job.cost
                self.inflight[key] = self.inflight.get(key, 0) + 1
                if not lane.jobs:
                    self._drop_head_lane()  # an emptied lane forfeits its deficit (DRR)
                return job
            self._advance()
        return None

    def done(self, key: str) -> None:
        n = self.inflight.get(key, 0) - 1
        if n > 0:
            self.inflight[key] = n
        else:
            self.inflight.pop(key, None)

    def drain(self) -> list[_Job]:
        """Remove and return every live queued job, lane by lane in visiting order."""
        out = [j for key in self._active for j in self._lanes[key].jobs if not j.future.done()]
        self._lanes.clear()
        self._active.clear()
        self._head_credited = False
        return out

    def queued_by_caller(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for key, lane in self._lanes.items():
            n = sum(1 for j in lane.jobs if not j.future.done())
            if n:
                out[key] = n
        return out

    def oldest_enqueued(self) -> float | None:
        heads = [j.enqueued for lane in self._lanes.values() for j in lane.jobs if not j.future.done()]
        return min(heads) if heads else None


# --------------------------------------------------------------------------------------------
# Worker resources (one per worker, e.g. a persistent shell)
# --------------------------------------------------------------------------------------------


class _Worker:
    __slots__ = ("pool", "task", "busy", "resource", "has_resource")

    def __init__(self, pool: Pool) -> None:
        self.pool = pool
        self.task: asyncio.Task[None] | None = None
        self.busy = False
        self.resource: Any = None
        self.has_resource = False


_CURRENT_WORKER: contextvars.ContextVar[_Worker | None] = contextvars.ContextVar("devd_pool_worker", default=None)


def worker_resource() -> Any:
    """The calling handler's worker resource, created on first use (spare from an absorb first).

    Raises ``RuntimeError`` outside a pool handler or when the pool has no ``resource_factory``."""
    w = _CURRENT_WORKER.get()
    if w is None:
        raise RuntimeError("worker_resource() called outside a devd pool handler")
    if not w.has_resource:
        w.resource = w.pool._new_resource()
        w.has_resource = True
    return w.resource


def discard_worker_resource() -> None:
    """Close and forget the calling handler's worker resource; the next use recreates it lazily."""
    w = _CURRENT_WORKER.get()
    if w is None or not w.has_resource:
        return
    res, w.resource, w.has_resource = w.resource, None, False
    w.pool._close_resource(res)


# --------------------------------------------------------------------------------------------
# Pool
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PoolStats:
    """Load snapshot for the autoscaler and gauges."""

    kind: DaemonKind
    workers: int  # live worker tasks that will keep serving (excludes those marked to exit)
    busy: int
    idle: int
    retiring: int  # workers marked to exit (busy ones exit after their current request)
    queued: int
    oldest_wait_s: float  # age of the oldest queued request, 0 when none
    inflight_by_caller: Mapping[str, int]
    queued_by_caller: Mapping[str, int]
    completed: int
    timeouts: int
    queue_wait: Mapping[str, float]
    service: Mapping[str, float]


class _Default:
    """Sentinel type: use :data:`DEFAULT_PER_CALLER_CAP` for the pool's kind."""


_DEFAULT = _Default()


def _is_async(fn: Callable[..., Any]) -> bool:
    while isinstance(fn, functools.partial):
        fn = fn.func
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(getattr(fn, "__call__", None))


class Pool:
    """Worker pool for one (daemon group, kind). Use on one event loop only.

    ``handler_for(op)`` resolves the handler at execution time (the registry's
    ``register_handler`` table), so handlers registered after the pool exists are picked up.
    ``executor`` runs sync handlers (``None``: the loop's default executor; devd passes its bounded
    ``devd-io`` executor). ``on_arrival(now)`` fires on every submit, ``on_start(now, wait_s)`` when
    a request leaves the queue; the registry feeds them to the autoscaler's rate and wait windows.
    """

    def __init__(
        self,
        kind: DaemonKind,
        handler_for: Callable[[str], DaemonHandler | None],
        *,
        executor: Any = None,
        per_caller_cap: int | None | _Default = _DEFAULT,
        quantum: float = 1.0,
        resource_factory: Callable[[], Any] | None = None,
        resource_close: Callable[[Any], None] | None = None,
        on_arrival: Callable[[float], None] | None = None,
        on_start: Callable[[float, float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        cap = DEFAULT_PER_CALLER_CAP[kind] if isinstance(per_caller_cap, _Default) else per_caller_cap
        self.kind: DaemonKind = kind
        self._handler_for = handler_for
        self._executor = executor
        self._queue = FairQueue(quantum=quantum, per_caller_cap=cap)
        self._resource_factory = resource_factory
        self._resource_close = resource_close
        self._spares: list[Any] = []
        self._on_arrival = on_arrival
        self._on_start = on_start
        self._clock = clock
        self._workers: set[_Worker] = set()
        self._retire_pending = 0
        self._waiters: list[asyncio.Future[None]] = []
        self._closed = False
        self._handoff: Pool | None = None  # set by absorb: exiting workers give resources to it
        self.completed = 0
        self.timeouts = 0
        self.queue_wait_ms = Histogram()
        self.service_ms = Histogram()

    # -- submit ------------------------------------------------------------------------------

    async def submit(self, req: DaemonRequest, *, cost: float = 1.0, ctx: contextvars.Context | None = None) -> DaemonResult:
        """Queue ``req`` and await its result. ``ctx`` defaults to a copy of the caller's context
        (pass one when the request was carried from another thread). Handler exceptions propagate."""
        if self._closed:
            raise PoolClosed(f"{self.kind} pool is closed")
        if cost <= 0:
            raise ValueError("cost must be > 0")
        now = self._clock()
        loop = asyncio.get_running_loop()
        job = _Job(
            req=req,
            cost=float(cost),
            ctx=ctx.copy() if ctx is not None else contextvars.copy_context(),
            future=loop.create_future(),
            enqueued=now,
            deadline=None if req.deadline_s is None else now + req.deadline_s,
        )
        self._queue.put(job)
        if self._on_arrival is not None:
            self._on_arrival(now)
        self._wake()
        return await job.future  # cancelling the caller cancels the future; a queued job is skipped

    # -- scaling -----------------------------------------------------------------------------

    @property
    def workers(self) -> int:
        """Workers that will keep serving: live tasks minus those marked to exit."""
        return len(self._workers) - self._retire_pending

    def scale_to(self, n: int) -> None:
        """Grow to ``n`` worker tasks at once, or mark the surplus to exit when idle."""
        if self._closed:
            return
        n = max(0, int(n))
        current = self.workers
        if n > current:
            revive = min(self._retire_pending, n - current)
            self._retire_pending -= revive
            loop = asyncio.get_running_loop()
            for _ in range(n - current - revive):
                w = _Worker(self)
                self._workers.add(w)
                w.task = loop.create_task(self._run_worker(w), name=f"devd-{self.kind}-worker")
        elif n < current:
            self._retire_pending += current - n
            self._wake()

    # -- absorb ------------------------------------------------------------------------------

    def absorb(self, other: Pool) -> int:
        """Take over ``other`` (a group being absorbed into this one's).

        Its queued requests move here (lane order kept; per-caller in-flight counts stay with the
        workers that hold them), its spare and idle workers' resources become this pool's spares,
        its busy workers hand theirs over when they finish, and its histograms merge. Spawns
        nothing. Returns how many workers ``other`` had, so the caller may scale this pool."""
        if other is self:
            raise ValueError("a pool cannot absorb itself")
        had = other.workers
        for job in other._queue.drain():
            self._queue.put(job)
        self._spares.extend(other._spares)
        other._spares.clear()
        other._handoff = self
        other._retire_pending = len(other._workers)
        other._closed = True  # no new submits; its workers exit when idle and hand resources over
        other._wake()
        self.queue_wait_ms.merge(other.queue_wait_ms)
        self.service_ms.merge(other.service_ms)
        self.completed += other.completed
        self.timeouts += other.timeouts
        self._wake()
        return had

    # -- stats -------------------------------------------------------------------------------

    def stats(self) -> PoolStats:
        busy = sum(1 for w in self._workers if w.busy)
        oldest = self._queue.oldest_enqueued()
        live = len(self._workers)
        return PoolStats(
            kind=self.kind,
            workers=self.workers,
            busy=busy,
            idle=live - busy,
            retiring=self._retire_pending,
            queued=len(self._queue),
            oldest_wait_s=0.0 if oldest is None else max(0.0, self._clock() - oldest),
            inflight_by_caller=dict(self._queue.inflight),
            queued_by_caller=self._queue.queued_by_caller(),
            completed=self.completed,
            timeouts=self.timeouts,
            queue_wait=self.queue_wait_ms.snapshot(),
            service=self.service_ms.snapshot(),
        )

    # -- shutdown ----------------------------------------------------------------------------

    async def aclose(self, *, timeout_s: float = 10.0) -> None:
        """Refuse new submits, fail queued requests with :class:`PoolClosed`, let busy workers
        finish (up to ``timeout_s``, then cancel their tasks) and close every resource."""
        self._closed = True
        for job in self._queue.drain():
            if not job.future.done():
                job.future.set_exception(PoolClosed(f"{self.kind} pool closed"))
        self._retire_pending = len(self._workers)
        self._wake()
        tasks = [w.task for w in self._workers if w.task is not None]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=timeout_s)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for res in self._spares:
            self._close_resource(res)
        self._spares.clear()

    # -- internals ---------------------------------------------------------------------------

    def _wake(self) -> None:
        waiters, self._waiters = self._waiters, []
        for f in waiters:
            if not f.done():
                f.set_result(None)

    async def _next_job(self) -> _Job | None:
        while True:
            if self._retire_pending > 0:
                self._retire_pending -= 1
                return None
            if self._closed:
                return None
            job = self._queue.pop_ready()
            if job is not None:
                return job
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            await fut

    async def _run_worker(self, w: _Worker) -> None:
        try:
            while True:
                job = await self._next_job()
                if job is None:
                    return
                w.busy = True
                try:
                    await self._execute(w, job)
                finally:
                    w.busy = False
                    self._queue.done(job.key)
                    self._wake()  # the caller's cap slot may unblock its lane
        finally:
            self._workers.discard(w)
            if w.has_resource:
                res, w.resource, w.has_resource = w.resource, None, False
                target = self._handoff
                if target is not None and not target._closed:
                    target._spares.append(res)
                else:
                    self._close_resource(res)

    def _resolve(self, job: _Job, result: DaemonResult) -> None:
        if not job.future.done():
            job.future.set_result(result)

    async def _execute(self, w: _Worker, job: _Job) -> None:
        started = self._clock()
        wait_s = started - job.enqueued
        self.queue_wait_ms.record(wait_s * 1000.0)
        if self._on_start is not None:
            self._on_start(started, wait_s)
        if job.deadline is not None and started >= job.deadline:
            self.timeouts += 1
            self._resolve(job, DaemonResult(ok=False, code=TIMEOUT, detail={"stage": "queued", "waited_s": wait_s}))
            return
        handler = self._handler_for(job.req.op)
        if handler is None:
            self._resolve(job, DaemonResult(ok=False, code=NOT_FOUND, detail={"kind": self.kind, "op": job.req.op}))
            return
        job.ctx.run(_CURRENT_WORKER.set, w)
        loop = asyncio.get_running_loop()
        is_async = _is_async(handler)
        fut: asyncio.Future[Any]
        if is_async:
            fut = loop.create_task(handler(job.req), context=job.ctx)  # type: ignore[arg-type]
        else:
            fut = loop.run_in_executor(self._executor, job.ctx.run, handler, job.req)
        remaining = None if job.deadline is None else max(0.0, job.deadline - self._clock())
        try:
            done, _ = await asyncio.wait({fut}, timeout=remaining)
        except asyncio.CancelledError:  # pool shutdown cancelled this worker
            fut.cancel()
            raise
        if not done:
            self.timeouts += 1
            self._resolve(job, DaemonResult(ok=False, code=TIMEOUT, detail={"stage": "running"}))
            if is_async:
                fut.cancel()
            try:  # a sync handler keeps its thread: stay occupied until it returns
                await fut
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise  # the worker itself is being cancelled (pool shutdown)
            except Exception:  # late outcome of an abandoned request
                log.debug("devd %s handler %r failed after its deadline", self.kind, job.req.op, exc_info=True)
            self.service_ms.record((self._clock() - started) * 1000.0)
            return
        self.service_ms.record((self._clock() - started) * 1000.0)
        self.completed += 1
        exc = fut.exception()
        if exc is not None:
            if not job.future.done():
                job.future.set_exception(exc)
            return
        result = fut.result()
        self._resolve(job, result if isinstance(result, DaemonResult) else DaemonResult(ok=True, value=result))

    def _new_resource(self) -> Any:
        if self._spares:
            return self._spares.pop()
        if self._resource_factory is None:
            raise RuntimeError(f"{self.kind} pool has no resource_factory")
        return self._resource_factory()

    def _close_resource(self, res: Any) -> None:
        if self._resource_close is None:
            return
        try:
            self._resource_close(res)
        except Exception:  # noqa: BLE001 - closing is best effort
            log.warning("devd %s pool: closing a worker resource failed", self.kind, exc_info=True)
