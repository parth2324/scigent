"""Global flush ledger and the epoch barrier (plan 03 3.3/3.6, build item DV3).

The buffer calls :meth:`Ledger.enqueue` as soon as an edit commits (flush-ASAP). The ledger:

- assigns a **global** monotonic ``seq`` under its lock (:class:`~scigent.code_dev.interfaces.FlushTicket`);
- keeps **one flush per file in flight**; enqueues that arrive meanwhile **coalesce** into a single
  follow-up flush carrying every absorbed seq, run at the newest content when it starts;
- hands each flush job to ``dispatch`` (the devd writer pool once DV5 wires it; a small private
  thread pool by default) and records its :class:`~scigent.code_dev.buffer.types.FlushOutcome`;
- tracks the **low watermark** :meth:`Ledger.resolved_through`: every seq ``<=`` it is resolved
  (flushed, coalesced into a flushed seq, skipped, or failed). Writers on different files finish out
  of order; the watermark only advances over the contiguous resolved prefix (a min-heap of
  unresolved seqs with lazy deletion).

Resolution rules
----------------
``ok`` / ``skipped``
    resolved; clears any sticky failure of that file.
``failed``
    resolved, and recorded as a **sticky failure** of the file (the region stays dirty in the
    buffer). Every later fence reports it (owner decision Q9: refuse, ``allow_stale`` is the escape
    hatch) and first re-enqueues the file once, so "fix the cause, then retry" works.
``conflict`` (the writer's CAS saw an external change; nothing was written)
    ``on_result`` runs first and the buffer reconciles (Q8: disk wins). If reconciliation enqueued a
    re-flush of the same file (a 3-way merge), the conflicted seqs are **carried into that
    follow-up**, so a fence that covered them waits for the merged bytes. Without a follow-up they
    resolve, cleanly when the buffer is clean again (disk won), and as a **sticky failure** when
    ``still_dirty(path)`` says the buffer still holds bytes that never reached disk (reconcile gave
    up, or could not apply the merge): fences refuse and re-enqueue it, like a ``failed`` flush.
a raising flush function or ``dispatch``
    becomes a ``failed`` outcome; the ledger never wedges.

The barrier (:class:`Barrier`)
------------------------------
``fence()`` snapshots ``target = last_seq()`` and waits until ``resolved_through() >= target``.
Flushes enqueued afterwards never extend the wait, so it cannot starve under continuous enqueue
(a coalesced follow-up resolves at most two flush durations after the snapshot). When nothing is
outstanding the fence is one integer compare. :meth:`Barrier.pre_tool_use_fence` is the hook form:
budget :data:`~scigent.code_dev.interfaces.BARRIER_TIMEOUT_HOOK_S` (25 s, below the 30 s hook
timeout), returns ``None`` to let the normal gate proceed or a PreToolUse deny, and **never
raises** (an internal error fails open with a loud log, so a ledger bug can never block every
persona). :meth:`Barrier.after_external_op` re-stats resident buffered files after an external op.

The module-level :func:`fence`, :func:`pre_tool_use_fence`, :func:`after_external_op` and
:func:`pause_flush` delegate to the barrier installed with :func:`install`; with none installed (code
-dev never used in this process) they are no-ops.

Model-facing wording of barrier refusals has exactly one authored home: :func:`render_refusal`. The
``bash`` tool and the PreToolUse hook both render through it.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, TypeAlias

from scigent.code_dev import events as _events
from scigent.code_dev.buffer.flush import path_key
from scigent.code_dev.buffer.types import FlushOutcome
from scigent.code_dev.interfaces import (
    BARRIER_TIMEOUT_HOOK_S,
    BARRIER_TIMEOUT_TOOL_S,
    CODE_DEV_TOOLS,
    NULL_METRICS,
    BarrierOutcome,
    DirKey,
    FlushFailure,
    FlushTicket,
    RuntimeMetricsSink,
    ShutdownReport,
    SnapshotFn,
)

__all__ = [
    "FENCED_BUILTINS",
    "MUTATING_BUILTINS",
    "SLOW_WAIT_S",
    "Barrier",
    "FlushFn",
    "Ledger",
    "after_external_op",
    "deny",
    "fence",
    "get_barrier",
    "install",
    "pause_flush",
    "post_tool_use_reconcile",
    "pre_tool_use_fence",
    "render_refusal",
    "reset",
]

logger = logging.getLogger(__name__)

FlushFn: TypeAlias = Callable[[str, "SnapshotFn | None"], FlushOutcome]
"""Execute one flush of ``path``. ``snapshot_fn`` is the newest one enqueued for the file; a flush
function backed by the buffer (``BufferFlushSide.flush_file``) may ignore it and render itself."""

ResultFn: TypeAlias = Callable[[str, int, FlushOutcome], None]
Dispatch: TypeAlias = Callable[[Callable[[], None]], object]

SLOW_WAIT_S = 1.0  # a wait longer than this triggers ``on_slow`` (UI "waiting on flushes")
NOTICE_WAIT_MS = 50  # waits below this are invisible to the agent and not reported
_MAX_PENDING_LISTED = 10
_SEQ_PATHS_KEPT = 4096  # recent seq -> path, so a per-write ack can name its own file after resolve
_MAX_PATHS_RENDERED = 5

# Builtin tools the PreToolUse fence covers (Q10): anything that reads or writes files or runs a
# shell. The code-dev persona's own tools are never hook-fenced: buffered ops never wait, and the
# ``bash`` tool fences inside its handler with its own budget.
FENCED_BUILTINS: frozenset[str] = frozenset(
    {"Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "NotebookRead", "Glob", "Grep", "LS"}
)
# Builtins that may change disk: after them the buffer re-stats (``file_path`` scope when known).
MUTATING_BUILTINS: frozenset[str] = frozenset({"Bash", "Write", "Edit", "MultiEdit", "NotebookEdit"})
_SHELL_BUILTINS: frozenset[str] = frozenset({"Bash"})


_SCIGENT_MCP_PREFIX = "mcp__scigent_tools__"


def _is_code_dev_tool(tool_name: str) -> bool:
    return tool_name.startswith(_SCIGENT_MCP_PREFIX) and tool_name[len(_SCIGENT_MCP_PREFIX) :] in CODE_DEV_TOOLS


# --------------------------------------------------------------------------------------------
# The ledger
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Job:
    key: str
    path: str
    snapshot_fn: SnapshotFn | None
    seqs: list[int] = field(default_factory=list)


@dataclass(slots=True)
class _Waiter:
    target: int
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[None]


def _wake(fut: asyncio.Future[None]) -> None:
    if not fut.done():
        fut.set_result(None)


class Ledger:
    """The process-wide :class:`~scigent.code_dev.interfaces.FlushLedger`. Thread-safe: ``enqueue``
    may be called from any thread; waits work from any event loop."""

    def __init__(
        self,
        flush: FlushFn,
        *,
        on_result: ResultFn | None = None,
        dispatch: Dispatch | None = None,
        metrics: RuntimeMetricsSink = NULL_METRICS,
        root_of: Callable[[str], str] = os.path.dirname,
        max_workers: int = 4,
        still_dirty: Callable[[str], bool] | None = None,
    ) -> None:
        self._flush = flush
        self._still_dirty = still_dirty
        self._on_result = on_result
        self._metrics = metrics
        self._root_of = root_of
        self._max_workers = max_workers
        self._executor: ThreadPoolExecutor | None = None
        self._dispatch = dispatch or self._default_dispatch
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._last = 0
        self._resolved_through = 0
        self._unresolved: dict[int, str] = {}  # seq -> path (as enqueued)
        self._seq_paths: dict[int, str] = {}  # recent seqs, resolved or not (bounded; path_of)
        self._heap: list[int] = []
        self._inflight: dict[str, _Job] = {}
        self._pending: dict[str, _Job] = {}  # coalesced follow-up per file
        self._failures: dict[str, FlushFailure] = {}  # sticky, per file key
        self._retry_fns: dict[str, tuple[str, SnapshotFn | None]] = {}
        self._waiters: list[_Waiter] = []
        self._counts = {"flushed": 0, "coalesced": 0, "failed": 0, "conflicts": 0, "skipped": 0, "carried": 0}

    # -- FlushLedger protocol --------------------------------------------------------------------

    def enqueue(self, path: str, snapshot_fn: SnapshotFn | None) -> FlushTicket:
        key = path_key(path)
        start: _Job | None = None
        with self._lock:
            self._last += 1
            seq = self._last
            self._unresolved[seq] = path
            self._seq_paths[seq] = path
            if len(self._seq_paths) > _SEQ_PATHS_KEPT:
                del self._seq_paths[next(iter(self._seq_paths))]
            heapq.heappush(self._heap, seq)
            if key in self._inflight:
                pend = self._pending.get(key)
                if pend is None:
                    self._pending[key] = _Job(key, path, snapshot_fn, [seq])
                else:
                    pend.seqs.append(seq)
                    pend.snapshot_fn = snapshot_fn
                    pend.path = path
                    self._counts["coalesced"] += 1
            else:
                start = _Job(key, path, snapshot_fn, [seq])
                self._inflight[key] = start
        if start is not None:
            self._start(start)
        return FlushTicket(seq)

    def last_seq(self) -> int:
        return self._last

    def resolved_through(self) -> int:
        return self._resolved_through

    def path_of(self, seq: int) -> str | None:
        """The path ``seq`` was enqueued for (recent seqs only), else ``None``."""
        with self._lock:
            return self._seq_paths.get(seq)

    async def wait_resolved(
        self,
        target: int,
        timeout_s: float,
        *,
        paths: Iterable[str] | None = None,
        on_slow: Callable[[tuple[str, ...]], object] | None = None,
        slow_after_s: float = SLOW_WAIT_S,
    ) -> BarrierOutcome:
        """Wait until every seq ``<= target`` is resolved, at most ``timeout_s``.

        ``paths`` scopes the reported sticky failures to those files (a per-write ack, Q7: another
        file's failure says nothing about this write); ``None`` reports every file's (a fence).
        ``on_slow(pending_paths)`` is called once if the wait passes ``slow_after_s``."""
        keys = None if paths is None else frozenset(path_key(p) for p in paths)
        t0 = time.monotonic()
        with self._lock:
            if self._resolved_through >= target:
                return BarrierOutcome(waited_ms=0, flushed=0, failed=self._failures_through(target, keys))
            waiting_on = sum(1 for s in self._unresolved if s <= target)
            loop = asyncio.get_running_loop()
            waiter = _Waiter(target, loop, loop.create_future())
            self._waiters.append(waiter)
        timed_out = False
        try:
            if on_slow is not None and timeout_s > slow_after_s:
                try:
                    await asyncio.wait_for(asyncio.shield(waiter.future), slow_after_s)
                except TimeoutError:
                    with contextlib.suppress(Exception):
                        on_slow(self.pending_paths(target))
            if not waiter.future.done():
                left = max(0.0, timeout_s - (time.monotonic() - t0))
                try:
                    await asyncio.wait_for(asyncio.shield(waiter.future), left)
                except TimeoutError:
                    timed_out = True
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
        waited_ms = int((time.monotonic() - t0) * 1000)
        with self._lock:
            still = [p for s, p in self._unresolved.items() if s <= target]
            failed = self._failures_through(target, keys)
        return BarrierOutcome(
            waited_ms=waited_ms,
            flushed=max(0, waiting_on - len(still) - len(failed)),
            failed=failed,
            timed_out=timed_out and bool(still),
            pending=_dedupe(still)[:_MAX_PENDING_LISTED] if timed_out else (),
        )

    # -- extras ----------------------------------------------------------------------------------

    def outstanding(self) -> int:
        """Unresolved seqs (0 means a fence is a single compare)."""
        return len(self._unresolved)

    def idle(self) -> bool:
        """Nothing outstanding and no sticky failure: a fence would return at once, ok."""
        return not self._unresolved and not self._failures

    def failures(self) -> tuple[FlushFailure, ...]:
        with self._lock:
            return tuple(self._failures.values())

    def clear_failure(self, path: str) -> bool:
        """Forget a sticky failure (the buffer dropped the file, or the user accepted the loss)."""
        key = path_key(path)
        with self._lock:
            self._retry_fns.pop(key, None)
            return self._failures.pop(key, None) is not None

    def retry_failed(self) -> int:
        """Re-enqueue each failed file not already queued; returns how many were re-enqueued."""
        with self._lock:
            todo = [
                self._retry_fns[k]
                for k in self._failures
                if k in self._retry_fns and k not in self._inflight and k not in self._pending
            ]
        for path, fn in todo:
            self.enqueue(path, fn)
        return len(todo)

    def pending_paths(self, target: int | None = None) -> tuple[str, ...]:
        with self._lock:
            paths = [p for s, p in self._unresolved.items() if target is None or s <= target]
        return _dedupe(paths)[:_MAX_PENDING_LISTED]

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "last_seq": self._last,
                "resolved_through": self._resolved_through,
                "outstanding": len(self._unresolved),
                "inflight": len(self._inflight),
                "pending_followups": len(self._pending),
                "sticky_failures": len(self._failures),
                **self._counts,
            }

    def drain(self, timeout_s: float) -> ShutdownReport:
        """Block (sync; shutdown path) until nothing is outstanding or ``timeout_s`` passes."""
        deadline = time.monotonic() + timeout_s
        with self._cv:
            while self._unresolved:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            abandoned = len(self._unresolved)
            failed = tuple(f.path for f in self._failures.values())
            flushed = self._counts["flushed"]
        if abandoned:
            logger.warning("devd.ledger: shutdown drain left %d unflushed seqs", abandoned)
        return ShutdownReport(flushed=flushed, failed=len(failed), abandoned=abandoned, failed_paths=failed)

    def close(self) -> None:
        """Stop the default executor (if one was created). Does not drain."""
        ex, self._executor = self._executor, None
        if ex is not None:
            ex.shutdown(wait=False, cancel_futures=False)

    # -- internals -------------------------------------------------------------------------------

    def _default_dispatch(self, fn: Callable[[], None]) -> object:
        ex = self._executor
        if ex is None:
            with self._lock:
                ex = self._executor
                if ex is None:
                    ex = self._executor = ThreadPoolExecutor(self._max_workers, thread_name_prefix="devd-flush")
        return ex.submit(fn)

    def _start(self, job: _Job) -> None:
        try:
            self._dispatch(lambda: self._run(job))
        except Exception as exc:  # noqa: BLE001 - a broken dispatcher fails the flush, never wedges
            logger.exception("devd.ledger: flush dispatch failed for %s", job.path)
            self._complete(job, FlushOutcome(job.path, "failed", 0, error=f"dispatch: {type(exc).__name__}: {exc}"))

    def _run(self, job: _Job) -> None:
        seq = job.seqs[-1]
        root = self._root_of(job.path)
        with contextlib.suppress(Exception):
            self._metrics.flush_start(root, job.path, seq)
        t0 = time.perf_counter()
        try:
            outcome = self._flush(job.path, job.snapshot_fn)
            if not isinstance(outcome, FlushOutcome):
                raise TypeError(f"flush returned {type(outcome).__name__}, not FlushOutcome")
        except Exception as exc:  # noqa: BLE001 - writer errors become FlushFailed (plan 03 3.8)
            logger.exception("devd.ledger: flush raised for %s", job.path)
            outcome = FlushOutcome(job.path, "failed", 0, error=f"{type(exc).__name__}: {exc}")
        with contextlib.suppress(Exception):
            self._metrics.flush_done(
                root, job.path, seq, outcome.status in ("ok", "skipped"), (time.perf_counter() - t0) * 1000
            )
        self._complete(job, outcome)

    def _unreconciled(self, job: _Job, outcome: FlushOutcome) -> FlushOutcome:
        """A ``conflict`` that left no follow-up while the buffer is still dirty: its bytes never
        reached disk and nothing will write them, so it resolves as a failure, not a success."""
        if outcome.status != "conflict" or self._still_dirty is None:
            return outcome
        with self._lock:
            if job.key in self._pending:
                return outcome  # reconcile enqueued the merged re-flush; the seqs carry into it
        try:
            dirty = self._still_dirty(job.path)
        except Exception:  # noqa: BLE001 - unknown state: keep the bytes owed, never claim success
            logger.exception("devd.ledger: still_dirty failed for %s", job.path)
            dirty = True
        if not dirty:
            return outcome
        return FlushOutcome(
            job.path,
            "failed",
            outcome.file_version,
            error=f"conflict: the file changed on disk and could not be reconciled ({outcome.error or 'unmerged'})",
        )

    def _complete(self, job: _Job, outcome: FlushOutcome) -> None:
        if self._on_result is not None:
            try:
                self._on_result(job.path, job.seqs[-1], outcome)  # may reconcile and re-enqueue
            except Exception:  # noqa: BLE001
                logger.exception("devd.ledger: on_result failed for %s", job.path)
        if outcome.status == "conflict":
            with self._lock:
                self._counts["conflicts"] += 1
        outcome = self._unreconciled(job, outcome)
        nxt: _Job | None = None
        with self._lock:
            if self._inflight.get(job.key) is job:
                del self._inflight[job.key]
            follow = self._pending.pop(job.key, None)
            status = outcome.status
            if status == "conflict" and follow is not None:
                follow.seqs[:0] = job.seqs  # wait for the reconciled re-flush, not stale bytes
                self._counts["carried"] += len(job.seqs)
            else:
                if status == "failed":
                    self._counts["failed"] += 1
                    self._failures[job.key] = FlushFailure(job.path, job.seqs[-1], outcome.error or "failed")
                    self._retry_fns[job.key] = (job.path, job.snapshot_fn)
                else:
                    if status in ("ok", "skipped"):
                        self._counts["flushed" if status == "ok" else "skipped"] += 1
                    self._failures.pop(job.key, None)
                    self._retry_fns.pop(job.key, None)
                for s in job.seqs:
                    self._unresolved.pop(s, None)
                self._advance()
            if follow is not None:
                self._inflight[job.key] = nxt = follow
        if nxt is not None:
            self._start(nxt)

    def _advance(self) -> None:
        """Under the lock: move the watermark over the resolved prefix and wake waiters."""
        heap = self._heap
        while heap and heap[0] not in self._unresolved:
            heapq.heappop(heap)
        new = heap[0] - 1 if heap else self._last
        if new <= self._resolved_through:
            return
        self._resolved_through = new
        self._cv.notify_all()
        keep: list[_Waiter] = []
        for w in self._waiters:
            if w.target <= new:
                try:
                    w.loop.call_soon_threadsafe(_wake, w.future)
                except RuntimeError:  # the waiter's loop is closed; nothing to wake
                    pass
            else:
                keep.append(w)
        self._waiters = keep

    def _failures_through(self, target: int, keys: frozenset[str] | None = None) -> tuple[FlushFailure, ...]:
        """Sticky failures a wait through ``target`` reports. Scoped to ``keys``, every failure of
        those files counts whatever its seq: once the write's seq resolved, a failure still standing
        on its file came from a flush that carried it (a coalesced follow-up has a later seq)."""
        if keys is not None:
            return tuple(f for k, f in self._failures.items() if k in keys)
        return tuple(f for f in self._failures.values() if f.seq <= target)


def _dedupe(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(paths))


# --------------------------------------------------------------------------------------------
# Model-facing refusal text (the one authored home; ``bash`` and the hook both render here)
# --------------------------------------------------------------------------------------------


def _paths_text(paths: Iterable[str]) -> str:
    ps = list(paths)
    shown = ", ".join(ps[:_MAX_PATHS_RENDERED])
    return f"{shown} and {len(ps) - _MAX_PATHS_RENDERED} more" if len(ps) > _MAX_PATHS_RENDERED else shown


def render_refusal(outcome: BarrierOutcome, *, tool_name: str, allow_stale: bool, timeout_s: float) -> str | None:
    """The refusal an agent sees when a fence did not resolve cleanly, else ``None``.

    ``allow_stale`` says whether the refused tool offers the ``allow_stale=true`` escape hatch (only
    the ``bash`` tool does); builtins are told to fix the cause and retry instead."""
    not_run = "no command was run" if tool_name in (_SHELL_BUILTINS | {"bash"}) else f"the {tool_name} call was not run"
    if outcome.timed_out:
        n = len(outcome.pending)
        return (
            f"error: barrier_timeout \u2014 waited {timeout_s:g} s for {n} pending flush{'es' if n != 1 else ''} "
            f"({_paths_text(outcome.pending)}); {not_run}. Retry, or check the writer status."
        )
    if outcome.failed:
        cause = outcome.failed[0].error
        hint = (
            "Fix the cause (e.g. the file is locked), or pass allow_stale=true to run against disk as it is."
            if allow_stale
            else "Fix the cause (e.g. the file is locked), then retry."
        )
        return (
            f"error: flush_failed \u2014 buffered edits to {_paths_text(f.path for f in outcome.failed)} are NOT on "
            f"disk ({cause}); {not_run}. {hint}"
        )
    return None


def deny(reason: str) -> dict[str, Any]:
    """A PreToolUse deny in the shape the CLI hook protocol expects."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


# --------------------------------------------------------------------------------------------
# The barrier
# --------------------------------------------------------------------------------------------


ReconcileFn: TypeAlias = Callable[["str | None"], object]
PauseFn: TypeAlias = Callable[[str], AbstractContextManager[None]]


def _registry_reconcile(scope: str | None) -> object:
    from scigent.code_dev.buffer.types import get_registry

    try:
        reg = get_registry()
    except LookupError:
        return None
    return reg.sweep_external(scope)


def _registry_pause(scope: str) -> AbstractContextManager[None]:
    from scigent.code_dev.buffer.types import get_registry

    try:
        reg = get_registry()
    except LookupError:
        return contextlib.nullcontext()
    return reg.pause_flush(scope)


class Barrier:
    """Implements :class:`~scigent.code_dev.interfaces.BarrierPort` over a :class:`Ledger`."""

    def __init__(
        self,
        ledger: Ledger,
        *,
        reconcile: ReconcileFn | None = None,
        pause: PauseFn | None = None,
        hook_timeout_s: float = BARRIER_TIMEOUT_HOOK_S,
        fenced: Callable[[str], bool] | None = None,
        metrics: RuntimeMetricsSink = NULL_METRICS,
    ) -> None:
        self.ledger = ledger
        self._reconcile = reconcile or _registry_reconcile
        self._pause = pause or _registry_pause
        self.hook_timeout_s = hook_timeout_s
        self._fenced = fenced or (lambda name: name in FENCED_BUILTINS)
        self._metrics = metrics
        self.degraded = False  # set by the registry when devd is down for good: fence becomes a no-op

    async def fence(
        self,
        tool_name: str,
        *,
        timeout_s: float = BARRIER_TIMEOUT_TOOL_S,
        session_id: str = "",
        on_slow: Callable[[tuple[str, ...]], object] | None = None,
        retry_failed: bool = True,
    ) -> BarrierOutcome:
        """Global epoch fence: wait for every flush enqueued before this call."""
        led = self.ledger
        if self.degraded:
            logger.error("devd.ledger: barrier degraded (devd unavailable); %s runs unfenced", tool_name)
            return BarrierOutcome(waited_ms=0, flushed=0)
        if led.idle():
            return BarrierOutcome(waited_ms=0, flushed=0)
        if retry_failed:
            led.retry_failed()
        out = await led.wait_resolved(led.last_seq(), timeout_s, on_slow=on_slow)
        if out.waited_ms >= NOTICE_WAIT_MS or not out.ok:
            _events.emit_barrier_wait(session_id=session_id, root="*", waited_ms=out.waited_ms, ok=out.ok)
            with contextlib.suppress(Exception):
                self._metrics.barrier_wait(session_id, float(out.waited_ms), out.ok)
        return out

    async def pre_tool_use_fence(self, hook_input: Mapping[str, Any]) -> dict[str, Any] | None:
        """PreToolUse form: ``None`` to proceed, a deny dict on failure/timeout. Never raises."""
        budget = self.hook_timeout_s
        try:
            if not isinstance(hook_input, Mapping):
                return None
            tool_name = str(hook_input.get("tool_name") or "")
            if not tool_name or _is_code_dev_tool(tool_name) or not self._fenced(tool_name):
                return None
            if self.ledger.idle() and not self.degraded:
                return None
            session_id = str(hook_input.get("session_id") or "")
            try:
                out = await asyncio.wait_for(
                    self.fence(tool_name, timeout_s=budget, session_id=session_id), budget + 0.5
                )
            except TimeoutError:  # belt and braces: the fence itself overran its budget
                out = BarrierOutcome(
                    waited_ms=int(budget * 1000), flushed=0, timed_out=True, pending=self.ledger.pending_paths()
                )
            reason = render_refusal(out, tool_name=tool_name, allow_stale=False, timeout_s=budget)
            return None if reason is None else deny(reason)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the hook must never raise; fail open, loudly
            logger.exception("devd.ledger: pre_tool_use_fence internal error; tool proceeds unfenced")
            return None

    def after_external_op(self, scope_hint: str | None) -> None:
        """Re-stat resident buffered files (``None``: unknown scope, check all). Never raises."""
        try:
            self._reconcile(scope_hint)
        except Exception:  # noqa: BLE001
            logger.exception("devd.ledger: after_external_op reconcile failed (scope=%r)", scope_hint)

    def post_tool_use_reconcile(self, hook_input: Mapping[str, Any]) -> None:
        """After a builtin ran: reconcile for the mutating ones (``file_path`` scope, Bash all)."""
        try:
            if not isinstance(hook_input, Mapping):
                return
            tool_name = str(hook_input.get("tool_name") or "")
            if tool_name not in MUTATING_BUILTINS:
                return
            scope: str | None = None
            if tool_name not in _SHELL_BUILTINS:
                ti = hook_input.get("tool_input")
                fp = ti.get("file_path") or ti.get("notebook_path") if isinstance(ti, Mapping) else None
                scope = str(fp) if fp else None
            self.after_external_op(scope)
        except Exception:  # noqa: BLE001
            logger.exception("devd.ledger: post_tool_use_reconcile failed")

    def pause_flush(self, scope: DirKey) -> AbstractContextManager[None]:
        """Hold flushes under ``scope`` (bash ``exclusive``); commits still proceed in memory.

        Fence *before* pausing: a fence inside a pause waits on the paused files."""
        try:
            return self._pause(scope)
        except Exception:  # noqa: BLE001
            logger.exception("devd.ledger: pause_flush failed for %s", scope)
            return contextlib.nullcontext()


# --------------------------------------------------------------------------------------------
# Process slot and module-level delegates
# --------------------------------------------------------------------------------------------

_slot_lock = threading.Lock()
_barrier: Barrier | None = None


def install(barrier: Barrier | None) -> Barrier | None:
    """Install (or clear) the process barrier; returns the previous one."""
    global _barrier
    with _slot_lock:
        prev, _barrier = _barrier, barrier
    return prev


def get_barrier() -> Barrier | None:
    return _barrier


def reset() -> None:
    install(None)


async def fence(tool_name: str, *, timeout_s: float = BARRIER_TIMEOUT_TOOL_S, **kw: Any) -> BarrierOutcome:
    b = _barrier
    if b is None:
        return BarrierOutcome(waited_ms=0, flushed=0)
    return await b.fence(tool_name, timeout_s=timeout_s, **kw)


async def pre_tool_use_fence(hook_input: Mapping[str, Any]) -> dict[str, Any] | None:
    b = _barrier
    return None if b is None else await b.pre_tool_use_fence(hook_input)


def after_external_op(scope_hint: str | None) -> None:
    b = _barrier
    if b is not None:
        b.after_external_op(scope_hint)


def post_tool_use_reconcile(hook_input: Mapping[str, Any]) -> None:
    b = _barrier
    if b is not None:
        b.post_tool_use_reconcile(hook_input)


@contextlib.contextmanager
def pause_flush(scope: DirKey) -> Iterator[None]:
    b = _barrier
    with b.pause_flush(scope) if b is not None else contextlib.nullcontext():
        yield
