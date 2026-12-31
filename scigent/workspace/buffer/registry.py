"""The process buffer registry: store + flush + reconcile + ledger + events (plan 02 3.7-3.13, BUF8).

:class:`Registry` implements :class:`~scigent.workspace.buffer.types.BufferRegistry` by wiring:

- the store (BUF6, :class:`~scigent.workspace.buffer.store.BufferStore`): buffers, ops, leases;
- the flush side (BUF7, :class:`~scigent.workspace.buffer.reconcile.FlushSide` over a
  :class:`~scigent.workspace.buffer.flush.Flusher` and a
  :class:`~scigent.workspace.buffer.reconcile.Reconciler`);
- the global flush ledger (DV3, :class:`~scigent.workspace.ledger.Ledger`): every committed
  file version is enqueued at once (flush-ASAP) and the ``WriteResult`` carries its ticket. The
  ledger's ``dispatch`` is the devd writer pool's ``flush_dispatch`` when the runtime passes one, else
  the ledger's own small thread pool. The registry never owns a second flusher pool (plan 3.0
  "Who flushes");
- the change-event dispatcher (:mod:`scigent.workspace.buffer.events`): the store posts under the
  file mutex, subscribers run on the dispatcher thread.

Beyond plain delegation the registry adds:

**Ack after flush (owner decision Q7).** :meth:`Registry.wait_flushed` blocks until a file's
``flushed_version`` reaches a committed version (or the flush fails, or the file is dropped), and
:meth:`Registry.apply_acked` / :meth:`Registry.write_batch_acked` are "commit, then wait".

**On-read external detection.** ``open`` / ``snapshot`` / ``resolve`` of a resident file run the
reconciler's throttled stat compare first (02 3.9 detection point 2); ``notify_external`` forces
and runs it for the named resident paths.

**LRU eviction (02 3.8).** Only **clean, unleased** files are ever evicted (the store's
``discard_if_idle`` re-checks dirty / new / leased under the file mutex). A pass runs after every load
(a file entering the buffer) and at most once per ``evict_check_s`` on other accesses, and never
evicts the file(s) the triggering call just used: first
files idle longer than ``idle_evict_s``, then least-recently-used ones while over ``max_files`` or
``max_text_bytes`` (encoded bytes of resident files). Eviction emits no change event: the content
did not change, it is simply read from disk again on next use.

**Flush retry timer.** A failed flush stays a sticky ledger failure (every fence reports it, Q9);
the registry also re-enqueues failed files every ``flush_retry_s`` until they flush or close().

The process singleton lives in the ``types`` slot: :func:`get_registry` installs a default
:class:`Registry` lazily; :func:`install` and :func:`reset_for_tests` manage it. Installing the
devd barrier (:meth:`Registry.make_barrier`) is the runtime's step (RT2), not this module's.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass

from scigent.workspace.buffer.events import EventDispatcher
from scigent.workspace.buffer.flush import DEFAULT_RETRY, Flusher, RetryPolicy, path_key
from scigent.workspace.buffer.reconcile import FlushSide, Reconciler
from scigent.workspace.buffer.store import BufferStore, FileBuffer, op_path
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    BufferLimits,
    ChangeEvent,
    DiskFingerprint,
    FileSnapshot,
    FlushOutcome,
    LeaseMode,
    LeaseResult,
    ReconcileReport,
    RegionId,
    RegionView,
    Unbufferable,
    Unsubscribe,
    WriteOp,
    WriteResult,
    parse_region_id,
    set_registry,
)
from scigent.workspace.buffer.types import get_registry as _slot_get
from scigent.workspace.interfaces import NULL_METRICS, FlushTicket, Owner, RuntimeMetricsSink
from scigent.workspace.ledger import Barrier, Dispatch, Ledger

__all__ = [
    "FlushWait",
    "Registry",
    "get_registry",
    "install",
    "reset_for_tests",
]

logger = logging.getLogger(__name__)

DEFAULT_ACK_TIMEOUT_S = 30.0  # inside-tool barrier budget (plan 3.0)


@dataclass(frozen=True, slots=True)
class FlushWait:
    """Outcome of :meth:`Registry.wait_flushed`. ``code`` is ``OK``, ``FLUSH_FAILED``,
    ``FILE_GONE`` or ``TIMEOUT``; ``error`` carries the flush error text when failed."""

    ok: bool
    code: BufferErrorCode
    path: str
    file_version: int
    flushed_version: int
    waited_ms: float
    error: str | None = None


class Registry:
    """The process-wide :class:`~scigent.workspace.buffer.types.BufferRegistry`. Thread-safe."""

    def __init__(
        self,
        limits: BufferLimits | None = None,
        *,
        dispatch: Dispatch | None = None,
        metrics: RuntimeMetricsSink = NULL_METRICS,
        retry: RetryPolicy = DEFAULT_RETRY,
        root_of: Callable[[str], str] = os.path.dirname,
        flush_workers: int = 4,
        evict_check_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limits = limits or BufferLimits()
        self.metrics = metrics
        self._root_of = root_of
        self._evict_check_s = evict_check_s
        self._clock = clock
        self.events = EventDispatcher()
        self.store = BufferStore(self.limits, on_commit=self._on_commit, on_event=self.events.post)
        self.flusher = Flusher(self.store.get, limits=self.limits, retry=retry, root_of=root_of)
        self.reconciler = Reconciler(self.store.get, self.store.resident, limits=self.limits)
        self.flush_side = FlushSide(self.flusher, self.reconciler)
        self.ledger = Ledger(
            lambda path, _snap: self.flush_side.flush_file(path),
            on_result=self.on_flush_result,
            dispatch=dispatch,
            metrics=metrics,
            root_of=root_of,
            max_workers=flush_workers,
            still_dirty=self._still_dirty,
        )
        self._cv = threading.Condition(threading.Lock())  # wakes wait_flushed on any flush result
        self._failed: dict[str, tuple[int, str]] = {}  # path key -> (file_version, error)
        self._retry_timer: threading.Timer | None = None
        self._last_evict = clock()
        self._closed = False
        self.evicted = 0

    # ---- BufferRegistry: reads ----------------------------------------------------------------

    def open(self, path: str) -> FileBuffer | Unbufferable:
        known = self._check_external(path)
        got = self.store.open(path)
        self._after_access(grew=not known, keep=(path,))
        return got

    def snapshot(self, path: str) -> FileSnapshot:
        known = self._check_external(path)
        snap = self.store.snapshot(path)
        self._after_access(grew=not known, keep=(path,))
        return snap

    def resolve(self, ref: str) -> RegionView:
        with contextlib.suppress(ValueError):
            self._check_external(parse_region_id(ref).path)
        view = self.store.resolve(ref)
        self._after_access(grew=False, keep=())
        return view

    def resident(self) -> list[str]:
        return self.store.resident()

    # ---- BufferRegistry: writes ---------------------------------------------------------------

    def apply(self, op: WriteOp, owner: Owner) -> WriteResult:
        return self.write_batch([op], owner)

    def write_batch(self, ops: Sequence[WriteOp], owner: Owner) -> WriteResult:
        grew = False
        paths: list[str] = []
        for op in ops:
            with contextlib.suppress(ValueError):
                paths.append(op_path(op))
                grew = grew or self.store.get(paths[-1]) is None
        res = self.store.write_batch(ops, owner)
        self._after_access(grew=grew, keep=paths)
        return res

    def apply_acked(self, op: WriteOp, owner: Owner, *, timeout_s: float = DEFAULT_ACK_TIMEOUT_S) -> WriteResult:
        return self.write_batch_acked([op], owner, timeout_s=timeout_s)

    def write_batch_acked(
        self, ops: Sequence[WriteOp], owner: Owner, *, timeout_s: float = DEFAULT_ACK_TIMEOUT_S
    ) -> WriteResult:
        """Commit, then wait until every written file is flushed at its committed version (Q7).

        The commit stands either way (it is visible to every agent); a flush that fails or times
        out turns the result into ``FLUSH_FAILED`` / ``TIMEOUT`` with the commit's details kept
        under ``detail["committed"]`` so the caller can tell the agent its edit is in the buffer."""
        t0 = time.perf_counter()
        res = self.write_batch(ops, owner)
        if not res.ok:
            return res
        files = dict(res.detail.get("files") or {})
        deadline = time.monotonic() + timeout_s
        for path, version in files.items():
            w = self.wait_flushed(path, version, timeout_s=max(0.0, deadline - time.monotonic()))
            if not w.ok:
                committed = {"changed": res.changed, "file_version": res.file_version, "files": files}
                if w.code is BufferErrorCode.TIMEOUT:
                    return WriteResult.fail(w.code, paths=[path], committed=committed)
                if w.code is BufferErrorCode.FILE_GONE:
                    return WriteResult.fail(w.code, path=path, committed=committed)
                return WriteResult.fail(
                    BufferErrorCode.FLUSH_FAILED, path=path, error=w.error or "flush failed", committed=committed
                )
        with contextlib.suppress(Exception):
            first = next(iter(files), "")
            self.metrics.ack(
                self._root_of(first) if first else "",
                type(ops[0]).__name__ if ops else "",
                (time.perf_counter() - t0) * 1000,
            )
        return res

    def wait_flushed(self, path: str, file_version: int, *, timeout_s: float = DEFAULT_ACK_TIMEOUT_S) -> FlushWait:
        """Block until ``path`` is flushed at ``file_version`` or later. Never raises."""
        t0 = time.monotonic()
        deadline = t0 + timeout_s
        key = path_key(path)
        with self._cv:
            while True:
                buf = self.store.get(path)
                if buf is None:  # dropped (deleted / unbufferable); a dirty buffer is never evicted
                    return self._wait_result(BufferErrorCode.FILE_GONE, path, file_version, 0, t0)
                fv = buf.flushed_version
                if fv >= file_version:
                    return self._wait_result(BufferErrorCode.OK, path, file_version, fv, t0)
                failed = self._failed.get(key)
                if failed is not None and failed[0] >= file_version:
                    return self._wait_result(BufferErrorCode.FLUSH_FAILED, path, file_version, fv, t0, failed[1])
                left = deadline - time.monotonic()
                if left <= 0:
                    return self._wait_result(BufferErrorCode.TIMEOUT, path, file_version, fv, t0)
                # The flush result notifies; the short cap also covers a reconcile that marks the
                # file flushed without a ledger result (a clean external reload).
                self._cv.wait(min(left, 0.05))

    @staticmethod
    def _wait_result(
        code: BufferErrorCode, path: str, fv: int, flushed: int, t0: float, error: str | None = None
    ) -> FlushWait:
        return FlushWait(
            ok=code is BufferErrorCode.OK, code=code, path=path, file_version=fv, flushed_version=flushed,
            waited_ms=(time.monotonic() - t0) * 1000.0, error=error,
        )  # fmt: skip

    # ---- BufferRegistry: leases ---------------------------------------------------------------

    def claim(
        self, ids: Iterable[RegionId], owner: Owner, mode: LeaseMode = "X", ttl_s: float | None = None
    ) -> LeaseResult:
        return self.store.claim(ids, owner, mode, ttl_s)

    def hold(self, ids: Iterable[RegionId], owner: Owner, mode: LeaseMode = "X") -> LeaseResult:
        return self.store.hold(ids, owner, mode)

    def holds(self, rid: RegionId, owner: Owner) -> bool:
        return self.store.holds(rid, owner)

    def release(self, ids: Iterable[RegionId], owner: Owner) -> None:
        self.store.release(ids, owner)

    def release_owner(self, owner: Owner) -> None:
        self.store.release_owner(owner)

    # ---- BufferRegistry: external changes and pause -------------------------------------------

    def notify_external(self, paths: Iterable[str]) -> None:
        """A precise hint (e.g. builtin ``Write`` PostToolUse): reconcile those resident files now."""
        todo = [p for p in paths if p]
        if not todo:
            return
        self.reconciler.notify(todo)
        for p in todo:
            self._check_external(p)

    def sweep_external(self, scope: str | None) -> list[ReconcileReport]:
        return self.reconciler.sweep(scope)

    def pause_flush(self, scope: str) -> AbstractContextManager[None]:
        return self.flush_side.pause_flush(scope)

    def subscribe(self, cb: Callable[[ChangeEvent], None]) -> Unsubscribe:
        return self.events.subscribe(cb)

    # ---- BufferFlushSide ----------------------------------------------------------------------

    def flush_file(self, path: str) -> FlushOutcome:
        return self.flush_side.flush_file(path)

    def disk_fingerprint(self, path: str) -> DiskFingerprint | None:
        return self.flush_side.disk_fingerprint(path)

    def on_flush_result(self, path: str, seq: int, outcome: FlushOutcome) -> None:
        """The ledger's ``on_result``: record, reconcile a conflict, wake ackers, arm retries."""
        try:
            self.flush_side.on_flush_result(path, seq, outcome)
        finally:
            key = path_key(path)
            with self._cv:
                if outcome.status == "failed":
                    fv = outcome.file_version
                    if not fv:  # a raising flush reports version 0: it failed at the current content
                        buf = self.store.get(path)
                        fv = buf.file_version if buf is not None else 0
                    self._failed[key] = (fv, outcome.error or "failed")
                elif outcome.status in ("ok", "skipped"):
                    self._failed.pop(key, None)
                self._cv.notify_all()
            if outcome.status == "failed" or (outcome.status == "conflict" and self._still_dirty(path)):
                # A conflict reconcile could not settle becomes a sticky failure in the ledger
                # (unless a merged re-flush was queued); the retry re-enqueues it.
                self._arm_retry()

    def reconcile_external(self, paths: Iterable[str] | None) -> list[ReconcileReport]:
        return self.flush_side.reconcile_external(paths)

    def _still_dirty(self, path: str) -> bool:
        """The ledger's check after a ``conflict``: does the buffer still owe disk bytes?"""
        buf = self.store.get(path)
        return buf is not None and buf.dirty

    # ---- the ledger seam ----------------------------------------------------------------------

    def _on_commit(self, path: str, file_version: int) -> FlushTicket | None:
        if self._closed:
            logger.warning("workspace.buffer: commit after registry close; %s not flushed", path)
            return None
        return self.ledger.enqueue(path, None)

    def make_barrier(self, **kw: object) -> Barrier:
        """A devd :class:`~scigent.workspace.ledger.Barrier` over this registry's ledger, with
        reconcile and pause bound to this registry. Installing it is the runtime's step."""
        return Barrier(self.ledger, reconcile=self.sweep_external, pause=self.pause_flush, **kw)  # type: ignore[arg-type]

    def _arm_retry(self) -> None:
        with self._cv:
            if self._closed or self._retry_timer is not None:
                return
            t = threading.Timer(self.limits.flush_retry_s, self._retry_failed)
            t.daemon = True
            t.name = "workspace-buffer-flush-retry"
            self._retry_timer = t
        t.start()

    def _retry_failed(self) -> None:
        with self._cv:
            self._retry_timer = None
            if self._closed:
                return
        try:
            n = self.ledger.retry_failed()
            if n:
                logger.info("workspace.buffer: retrying %d failed flush(es)", n)
        except Exception:  # noqa: BLE001 - the timer never dies loudly
            logger.exception("workspace.buffer: flush retry failed")

    # ---- external check on read ---------------------------------------------------------------

    def _check_external(self, path: str) -> bool:
        """Throttled stat compare of a resident file; returns whether ``path`` was resident."""
        if not path or self.store.get(path) is None:
            return False
        try:
            self.reconciler.check(path)
        except Exception:  # noqa: BLE001 - a read never fails because a stat compare did
            logger.exception("workspace.buffer: on-read external check failed for %s", path)
        return True

    # ---- LRU eviction -------------------------------------------------------------------------

    def _after_access(self, *, grew: bool, keep: Iterable[str]) -> None:
        now = self._clock()
        if grew or now - self._last_evict >= self._evict_check_s:
            self._last_evict = now
            self.evict(keep=keep)

    def evict(self, *, now: float | None = None, keep: Iterable[str] = ()) -> list[str]:
        """One eviction pass (see the module doc). ``keep``: paths just accessed, never evicted
        by this pass. Returns the evicted paths. Never raises."""
        try:
            return self._evict(time.monotonic() if now is None else now, {_norm(k) for k in keep})
        except Exception:  # noqa: BLE001
            logger.exception("workspace.buffer: eviction pass failed")
            return []

    def _evict(self, now: float, keep: set[str]) -> list[str]:
        lim = self.limits
        rows: list[tuple[float, int, str]] = []
        for p in self.store.resident():
            buf = self.store.get(p)
            if buf is not None:
                rows.append((buf.last_used, len(buf.state.data), p))
        rows.sort()
        count = len(rows)
        total = sum(r[1] for r in rows)
        out: list[str] = []
        for last_used, size, p in rows:
            idle = now - last_used >= lim.idle_evict_s
            over = count > lim.max_files or total > lim.max_text_bytes
            if not (idle or over) or _norm(p) in keep:
                continue
            if self.store.discard_if_idle(p):
                out.append(p)
                count -= 1
                total -= size
        if out:
            self.evicted += len(out)
            logger.debug("workspace.buffer: evicted %d clean, unleased file(s)", len(out))
        return out

    # ---- shutdown -----------------------------------------------------------------------------

    def close(self, *, drain_s: float = 10.0) -> None:
        """Drain outstanding flushes (bounded), then stop the ledger pool, timer and dispatcher."""
        report = self.ledger.drain(drain_s)
        with self._cv:
            self._closed = True
            t, self._retry_timer = self._retry_timer, None
            self._cv.notify_all()
        if t is not None:
            t.cancel()
        self.ledger.close()
        self.events.close()
        if report.abandoned or report.failed:
            logger.warning(
                "workspace.buffer: closed with %d unflushed and %d failed file(s)", report.abandoned, report.failed
            )


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


# --------------------------------------------------------------------------------------------
# Process singleton
# --------------------------------------------------------------------------------------------

_singleton_lock = threading.Lock()


def get_registry() -> Registry:
    """The process registry, created with defaults on first use."""
    with _singleton_lock:
        try:
            reg = _slot_get()
        except LookupError:
            reg = Registry()
            set_registry(reg)
    if not isinstance(reg, Registry):
        raise TypeError(f"installed buffer registry is {type(reg).__name__}, not Registry")
    return reg


def install(registry: Registry | None) -> Registry | None:
    """Install (or clear) the process registry; returns the previous one (not closed)."""
    with _singleton_lock:
        prev = set_registry(registry)
    return prev if isinstance(prev, Registry) else None


def reset_for_tests(*, drain_s: float = 1.0) -> None:
    """Close and clear the process registry (test hook)."""
    prev = install(None)
    if prev is not None:
        prev.close(drain_s=drain_s)
