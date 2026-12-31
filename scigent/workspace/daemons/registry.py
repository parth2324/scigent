"""The daemon registry: groups per directory root, routing, absorb and retirement (plan 03 3.2, DV5).

:class:`DaemonRegistry` implements :class:`scigent.workspace.interfaces.DaemonRegistry`. It owns:

- one devd event loop on a daemon thread (:class:`DevdLoop`), started lazily on the first
  ``attach``/``submit``, so a process that never uses code-dev never starts it;
- one bounded ``devd-io`` thread pool for sync handlers (global cap ``workspace_io_max_workers``, 32);
- the routing table ``root key -> DaemonGroup`` and the handler table ``(kind, op) -> handler``.

Every table mutation runs on the devd loop (callers on other threads hop there), so absorb, routing
and retirement are single-threaded by construction; a lock only guards cross-thread reads.

Invariant N
    No live group's root is a strict ancestor of another live group's root.

Routing
    ``submit(kind, active_dir, req)`` routes by the directory carried on **that request** (never a
    cached session binding, so a mid-turn ``cd`` is race-free) to the group whose root is the longest
    ancestor-or-equal of it. With invariant N at most one candidate exists per path chain. If none
    covers it, a holder-less group is created there (it retires after the idle TTL).

Attach / absorb
    ``attach`` bumps a refcount and spawns nothing. If no group covers the dir, one is created there
    and every group strictly under it is absorbed (workers' shells, queues, rate histories, holders
    and outstanding flushes move over; no arrival is recorded). Siblings stay separate until
    something attaches at a common ancestor. A filesystem root works but is logged.

Retirement
    A group with no holders, no queued or running request and no outstanding flush, idle for
    ``group_idle_ttl_s`` (300 s), is closed: its pools exit and shells are closed.

Flushes
    :meth:`DaemonRegistry.flush_dispatch` is the flush ledger's ``dispatch``: it runs each flush job on
    the writer pool of the group covering the committing caller's active dir (or, for a follow-up,
    the group whose writer ran the previous flush), counts it as an outstanding flush of that group
    (the writer floor and the idle check read it) and falls back to the ``devd-io`` pool when no group
    covers the caller.

Failure
    If the devd loop thread dies, pending submits resolve :data:`DEVD_UNAVAILABLE`; the next call
    restarts the loop once (groups are lost and rebuilt on demand). After a second death every call
    returns :data:`DEVD_UNAVAILABLE` and ``flush_dispatch`` runs flushes on the ``devd-io`` pool, so
    flushes never wedge.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from scigent.workspace import events as _events
from scigent.workspace.active_dir import ActiveDir, DirKey
from scigent.workspace.context import active_dir_or_none
from scigent.workspace.daemons.autoscale import AutoscaleParams, AutoscalePolicy
from scigent.workspace.daemons.group import DaemonGroup, ResourceHooks
from scigent.workspace.daemons.pool import PoolClosed
from scigent.workspace.daemons.settings import DaemonSettings
from scigent.workspace.interfaces import DAEMON_KINDS, DaemonHandler, DaemonKind, DaemonRequest, DaemonResult, Owner

__all__ = [
    "DEVD_UNAVAILABLE",
    "FLUSH_OP",
    "DaemonRegistry",
    "DevdLoop",
    "DevdUnavailable",
    "default_registry",
    "is_strictly_under",
    "reset_default_registry",
]

log = logging.getLogger(__name__)

T = TypeVar("T")

DEVD_UNAVAILABLE = "DEVD_UNAVAILABLE"
"""Result code when the devd loop is closed or dead (plan 03 3.8). Not yet in ``interfaces``'s
code set; Wave 5 folds it in."""

FLUSH_OP = "devd.flush_job"
"""Internal writer op that runs one flush-ledger job."""

_FLUSH_OWNER = Owner(session_id="devd", agent_id="flush", born_at=0.0)
_FLUSH_ROOT: contextvars.ContextVar[DirKey | None] = contextvars.ContextVar("devd_flush_root", default=None)
_MAX_RESTARTS = 1


class DevdUnavailable(RuntimeError):
    """The devd loop is closed, or died twice."""


# --------------------------------------------------------------------------------------------
# Path helpers (keys are ``workspace.active_dir.dir_key`` strings: normcase(realpath))
# --------------------------------------------------------------------------------------------


def is_strictly_under(child: DirKey, root: DirKey) -> bool:
    """``child`` lies strictly below ``root`` (both dir keys)."""
    if child == root:
        return False
    prefix = root if root.endswith(os.sep) else root + os.sep
    return child.startswith(prefix)


def _ancestors_or_self(key: DirKey) -> Iterable[DirKey]:
    cur = key
    while True:
        yield cur
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            return
        cur = parent


def _is_fs_root(key: DirKey) -> bool:
    return os.path.dirname(key) == key


# --------------------------------------------------------------------------------------------
# The devd loop thread
# --------------------------------------------------------------------------------------------


class DevdLoop:
    """One asyncio loop on a daemon thread (the ``LoopThread`` shape: ``loop``, ``submit``,
    ``in_loop``, ``stop``). ``on_exit(unexpected)`` runs on the thread when the loop stops."""

    def __init__(self, name: str = "devd", *, on_exit: Callable[[bool], None] | None = None) -> None:
        self.name = name
        self.loop = asyncio.new_event_loop()
        self._on_exit = on_exit
        self._stopping = False
        self._exited = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            unexpected = not self._stopping
            self._exited.set()
            if self._on_exit is not None:
                try:
                    self._on_exit(unexpected)
                except Exception:  # noqa: BLE001
                    log.exception("devd loop exit hook failed")
            self._cancel_leftovers()

    def _cancel_leftovers(self) -> None:
        """Cancel tasks still on the stopped loop and let them unwind, so none is torn down later
        by the garbage collector on a closed loop."""
        try:
            tasks = [t for t in asyncio.all_tasks(self.loop) if not t.done()]
            for t in tasks:
                t.cancel()
            if tasks:
                self.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
        except Exception:  # noqa: BLE001 - best effort on a dying loop
            log.debug("devd loop: cancelling leftover tasks failed", exc_info=True)

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    def alive(self) -> bool:
        return not self._exited.is_set() and self._thread.is_alive()

    def in_loop(self) -> bool:
        return threading.current_thread() is self._thread

    def submit(self, coro: Any) -> concurrent.futures.Future[Any]:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        if self.loop.is_closed():
            return
        if self.alive():
            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except RuntimeError:
                pass
            if not self.in_loop():
                self._thread.join(timeout)
        if not self._thread.is_alive():
            self.loop.close()


# --------------------------------------------------------------------------------------------
# The registry
# --------------------------------------------------------------------------------------------


class DaemonRegistry:
    """Groups of reader/writer/bash pools keyed by directory root. Thread-safe entry points.

    ``policy`` supplies per-tree ``max`` caps (mode-0 bash clamp, throttling caps), applied to a
    group as the smallest cap over the sessions holding or using it; ``tree_root_of(session_id)``
    maps a session to its tree root (identity until the integration wave wires lineage).
    ``resources`` gives per-kind worker resources (bash: shell factory and close). ``clock`` is the
    monotonic clock of the autoscaler and the idle TTL. ``autotick`` False disables the periodic
    ticker (tests call :meth:`tick`)."""

    def __init__(
        self,
        settings: DaemonSettings | None = None,
        *,
        config: Any = None,
        policy: AutoscalePolicy | None = None,
        tree_root_of: Callable[[str], str] | None = None,
        resources: Mapping[DaemonKind, ResourceHooks] | None = None,
        clock: Callable[[], float] = time.monotonic,
        autotick: bool = True,
    ) -> None:
        self.settings = settings if settings is not None else DaemonSettings.from_config(config)
        self._policy = policy if policy is not None else AutoscalePolicy()
        self._tree_root_of = tree_root_of or (lambda s: s)
        self._resources = dict(resources or {})
        self._clock = clock
        self._autotick = autotick
        self._handlers: dict[tuple[DaemonKind, str], DaemonHandler] = {("writer", FLUSH_OP): _run_flush_job}
        self._handler_lock = threading.Lock()
        self._groups: dict[DirKey, DaemonGroup] = {}
        self._table_lock = threading.Lock()
        self._life_lock = threading.RLock()
        self._devd: DevdLoop | None = None
        self._io: ThreadPoolExecutor | None = None
        self._restarts = 0
        self._unhealthy = False
        self._closed = False
        self._pending: set[concurrent.futures.Future[Any]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._last_gauges: dict[str, object] = {}

    # -- lifecycle ---------------------------------------------------------------------------

    @property
    def healthy(self) -> bool:
        return not self._unhealthy and not self._closed

    @property
    def started(self) -> bool:
        return self._devd is not None

    def _io_pool(self) -> ThreadPoolExecutor:
        with self._life_lock:
            if self._io is None:
                self._io = ThreadPoolExecutor(self.settings.io_max_workers, thread_name_prefix="devd-io")
            return self._io

    def _ensure_loop(self) -> DevdLoop:
        with self._life_lock:
            if self._closed:
                raise DevdUnavailable("devd registry is closed")
            if self._unhealthy:
                raise DevdUnavailable("devd loop died twice")
            devd = self._devd
            if devd is not None and devd.alive():
                return devd
            if devd is not None:
                self._restarts += 1
                with self._table_lock:
                    lost = len(self._groups)
                    self._groups.clear()
                self._tasks.clear()
                if self._restarts > _MAX_RESTARTS:
                    self._unhealthy = True
                    log.error("devd loop died again; code-dev daemons are unavailable (fence degrades)")
                    raise DevdUnavailable("devd loop died twice")
                log.error("devd loop died; restarting once (%d groups lost)", lost)
            self._io_pool()
            devd = self._devd = DevdLoop("devd", on_exit=self._on_loop_exit)
            if self._autotick:
                devd.loop.call_soon_threadsafe(self._start_ticker)
            return devd

    def _on_loop_exit(self, unexpected: bool) -> None:
        if not unexpected:
            return
        log.error("devd loop thread stopped unexpectedly")
        for cf in list(self._pending):
            if not cf.done():
                try:
                    cf.set_result(DaemonResult(ok=False, code=DEVD_UNAVAILABLE, detail={"reason": "loop_died"}))
                except concurrent.futures.InvalidStateError:
                    pass

    def _call_on_loop(self, fn: Callable[..., T], *args: Any, timeout: float = 10.0) -> T:
        devd = self._ensure_loop()
        if devd.in_loop():
            return fn(*args)
        cf: concurrent.futures.Future[T] = concurrent.futures.Future()

        def run() -> None:
            if not cf.set_running_or_notify_cancel():
                return
            try:
                cf.set_result(fn(*args))
            except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
                cf.set_exception(exc)

        devd.loop.call_soon_threadsafe(run)
        return cf.result(timeout)

    def close(self, *, timeout_s: float | None = None) -> None:
        """Close every group (busy workers get ``timeout_s``, then shells are closed), stop the
        loop and the ``devd-io`` pool. Draining the flush ledger is the caller's step before this."""
        bound = self.settings.shutdown_drain_s if timeout_s is None else timeout_s
        with self._life_lock:
            if self._closed:
                return
            self._closed = True
            devd, self._devd = self._devd, None
        if devd is not None and devd.alive():
            if devd.in_loop():
                raise RuntimeError("DaemonRegistry.close() from the devd loop would deadlock")
            try:
                devd.submit(self._aclose_groups(bound)).result(bound + 5.0)
            except Exception:  # noqa: BLE001 - shutdown is best effort
                log.warning("devd registry: closing groups did not finish cleanly", exc_info=True)
            devd.stop()
        with self._table_lock:
            self._groups.clear()
        io, self._io = self._io, None
        if io is not None:
            io.shutdown(wait=False, cancel_futures=False)

    async def _aclose_groups(self, timeout_s: float) -> None:
        with self._table_lock:
            groups = list(self._groups.values())
            self._groups.clear()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*(g.aclose(timeout_s=timeout_s) for g in groups), return_exceptions=True)

    # -- handlers ----------------------------------------------------------------------------

    def register_handler(self, kind: DaemonKind, op: str, fn: DaemonHandler, *, replace: bool = False) -> None:
        """Register the handler of ``op`` for ``kind`` pools (buffer and graph own them).

        Registering a different handler for a taken ``(kind, op)`` raises unless ``replace``."""
        if kind not in DAEMON_KINDS:
            raise ValueError(f"unknown daemon kind: {kind!r}")
        if op == FLUSH_OP:
            raise ValueError(f"{FLUSH_OP!r} is reserved for the flush ledger")
        with self._handler_lock:
            have = self._handlers.get((kind, op))
            if have is not None and have is not fn and not replace:
                raise ValueError(f"a handler for ({kind!r}, {op!r}) is already registered")
            self._handlers[(kind, op)] = fn

    def _handler_for(self, kind: DaemonKind, op: str) -> DaemonHandler | None:
        return self._handlers.get((kind, op))

    # -- routing table (devd loop only, except the locked reads) -----------------------------

    def _covering(self, key: DirKey) -> DaemonGroup | None:
        with self._table_lock:
            for k in _ancestors_or_self(key):
                g = self._groups.get(k)
                if g is not None:
                    return g
        return None

    def _params_for(self, kind: DaemonKind, group: DaemonGroup) -> AutoscaleParams:
        base = self.settings.params(kind)
        caps: list[int] = []
        for session in group.sessions():
            try:
                cap = self._policy.override_max(kind, self._tree_root_of(session))
            except Exception:  # noqa: BLE001 - a broken policy applies no cap
                log.debug("devd policy cap failed", exc_info=True)
                continue
            if cap is not None:
                caps.append(cap)
        return base.with_max(min(caps)) if caps else base

    def _create(self, key: DirKey, logical: str) -> DaemonGroup:
        group = DaemonGroup(
            key,
            logical=logical,
            handler_for=self._handler_for,
            params_for=self._params_for,
            clock=self._clock,
            executor=self._io_pool(),
            resources=self._resources,
        )
        with self._table_lock:
            below = [g for root, g in self._groups.items() if is_strictly_under(root, key)]
            for g in below:
                del self._groups[g.root]
            self._groups[key] = group
        for g in below:
            group.absorb(g)
        if _is_fs_root(key):
            log.warning("devd: a daemon group is rooted at a filesystem root (%s); it absorbs every group", key)
        return group

    def _attach_now(self, active_dir: ActiveDir, holder: Owner) -> DirKey:
        key = active_dir.key
        group = self._covering(key) or self._create(key, active_dir.logical)
        refs = group.add_holder((holder.fair_key, key))
        _events.emit_attach(session_id=holder.session_id, root=group.root, refcount=refs)
        return group.root

    def _detach_now(self, active_dir: ActiveDir, holder: Owner) -> None:
        hk = (holder.fair_key, active_dir.key)
        group = self._covering(active_dir.key)
        if group is None or not group.remove_holder(hk):
            with self._table_lock:
                others = list(self._groups.values())
            group = next((g for g in others if g.remove_holder(hk)), None)
        if group is None:
            log.debug("devd detach: no holder %s for %s", holder.fair_key, active_dir.key)
            return
        _events.emit_detach(session_id=holder.session_id, root=group.root, refcount=group.holders)

    # -- DaemonRegistry protocol -------------------------------------------------------------

    def attach(self, active_dir: ActiveDir, holder: Owner) -> DirKey:
        """Lifetime only: refcount, never a worker. Returns the root of the covering group."""
        try:
            return self._call_on_loop(self._attach_now, active_dir, holder)
        except DevdUnavailable:
            log.warning("devd attach while unavailable; %s is not tracked", active_dir.key)
            return active_dir.key

    def detach(self, active_dir: ActiveDir, holder: Owner) -> None:
        try:
            self._call_on_loop(self._detach_now, active_dir, holder)
        except DevdUnavailable:
            return

    async def submit(self, kind: DaemonKind, active_dir: ActiveDir, req: DaemonRequest) -> DaemonResult:
        """Run ``req`` on the ``kind`` pool of the group covering ``active_dir`` (this request's
        dir). Handler exceptions propagate; an unavailable devd returns :data:`DEVD_UNAVAILABLE`."""
        if kind not in DAEMON_KINDS:
            raise ValueError(f"unknown daemon kind: {kind!r}")
        try:
            devd = self._ensure_loop()
        except DevdUnavailable as exc:
            return DaemonResult(ok=False, code=DEVD_UNAVAILABLE, detail={"reason": str(exc)})
        ctx = contextvars.copy_context()
        coro = self._submit_on_loop(kind, active_dir, req, ctx)
        if devd.in_loop():
            return await coro
        try:
            cf = devd.submit(coro)
        except RuntimeError:  # the loop closed between the check and the hop
            coro.close()
            return DaemonResult(ok=False, code=DEVD_UNAVAILABLE, detail={"reason": "loop_closed"})
        # Relay through our own future so a dead loop can resolve it (``_on_loop_exit``) without
        # racing the asyncio chain of ``cf``.
        out: concurrent.futures.Future[DaemonResult] = concurrent.futures.Future()

        def relay(f: concurrent.futures.Future[DaemonResult]) -> None:
            try:
                if f.cancelled():
                    out.cancel()
                elif f.exception() is not None:
                    out.set_exception(f.exception())  # type: ignore[arg-type]
                else:
                    out.set_result(f.result())
            except concurrent.futures.InvalidStateError:
                pass

        cf.add_done_callback(relay)
        self._pending.add(out)
        try:
            return await asyncio.wrap_future(out)
        except asyncio.CancelledError:
            cf.cancel()
            raise
        finally:
            self._pending.discard(out)

    async def _submit_on_loop(
        self, kind: DaemonKind, active_dir: ActiveDir, req: DaemonRequest, ctx: contextvars.Context
    ) -> DaemonResult:
        group = self._covering(active_dir.key) or self._create(active_dir.key, active_dir.logical)
        session = req.caller.session_id
        group.active_callers[session] += 1
        try:
            return await group.pools[kind].submit(req, ctx=ctx)
        except PoolClosed:
            return DaemonResult(ok=False, code=DEVD_UNAVAILABLE, detail={"reason": "closed"})
        finally:
            live = group.live()
            live.active_callers[session] -= 1
            if live.active_callers[session] <= 0:
                del live.active_callers[session]

    def group_for(self, active_dir: ActiveDir) -> DaemonGroup | None:
        """The live group covering ``active_dir`` (read-only use: UI and tests)."""
        return self._covering(active_dir.key)

    def groups(self) -> dict[DirKey, DaemonGroup]:
        with self._table_lock:
            return dict(self._groups)

    def gauges(self) -> dict[str, object]:
        """Per-group pool gauges for the Usage drawer and the benchmark."""
        base: dict[str, object] = {
            "started": self.started,
            "healthy": self.healthy,
            "restarts": self._restarts,
        }
        devd = self._devd
        if devd is None or not self.healthy:
            return {**base, "groups": {}}
        if not devd.alive():  # never restart the loop just to read gauges
            return {**base, "groups": self._last_gauges}
        try:
            snap = self._call_on_loop(self._gauges_now, timeout=1.0)
        except Exception:  # noqa: BLE001 - gauges are best effort; serve the last snapshot
            snap = self._last_gauges
        return {**base, "groups": snap}

    def _gauges_now(self) -> dict[str, object]:
        now = self._clock()
        with self._table_lock:
            groups = list(self._groups.values())
        snap: dict[str, object] = {g.root: g.gauges(now) for g in groups}
        self._last_gauges = snap
        return snap

    # -- ticking and retirement --------------------------------------------------------------

    def _start_ticker(self) -> None:
        task = asyncio.get_running_loop().create_task(self._ticker(), name="devd-autoscale-tick")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _ticker(self) -> None:
        while not self._closed:
            await asyncio.sleep(self.settings.tick_s)
            try:
                self._tick_now()
            except Exception:  # noqa: BLE001 - one bad tick never stops the ticker
                log.exception("devd autoscale tick failed")

    def _tick_now(self) -> None:
        now = self._clock()
        with self._table_lock:
            groups = list(self._groups.values())
        ttl = self.settings.group_idle_ttl_s
        for g in groups:
            g.tick(now)
            if g.idle_since is not None and now - g.idle_since >= ttl:
                self._retire(g)

    def _retire(self, group: DaemonGroup) -> None:
        with self._table_lock:
            if self._groups.get(group.root) is group:
                del self._groups[group.root]
        group.closed = True
        task = asyncio.get_running_loop().create_task(group.aclose(timeout_s=self.settings.shutdown_drain_s))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        log.debug("devd: retired idle group %s", group.root)

    def tick(self) -> None:
        """Run one autoscale/retirement tick now (tests, or a caller that wants prompt shrink)."""
        self._call_on_loop(self._tick_now)

    def shed_idle(self, kinds: Iterable[DaemonKind] = ("bash",)) -> None:
        """Red memory pressure: retire idle workers of ``kinds`` in every group at once."""
        kinds = tuple(kinds)

        def run() -> None:
            for g in self.groups().values():
                g.shed_idle(kinds)

        try:
            self._call_on_loop(run)
        except DevdUnavailable:
            return

    # -- flush ledger dispatch ---------------------------------------------------------------

    def flush_dispatch(self, fn: Callable[[], None]) -> object:
        """The ledger's ``dispatch``: run one flush job on the right group's writer pool.

        Callable from any thread; never blocks. Routes by the group whose writer is running the
        previous flush of this file (follow-ups), else by the caller's active dir."""
        root = _FLUSH_ROOT.get()
        if root is None:
            ad = active_dir_or_none()
            root = ad.key if ad is not None else None
        try:
            devd = self._ensure_loop()
        except DevdUnavailable:
            return self._io_pool().submit(fn)
        ctx = contextvars.copy_context()
        try:
            devd.loop.call_soon_threadsafe(self._start_flush, root, fn, ctx)
        except RuntimeError:  # loop closed under us
            return self._io_pool().submit(fn)
        return None

    def _start_flush(self, root: DirKey | None, fn: Callable[[], None], ctx: contextvars.Context) -> None:
        loop = asyncio.get_running_loop()
        group = self._covering(root) if root is not None else None
        if group is None:
            loop.run_in_executor(self._io_pool(), ctx.run, fn)
            return
        group.flush_outstanding += 1
        task = loop.create_task(self._flush_via(group, fn, ctx))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _flush_via(self, group: DaemonGroup, fn: Callable[[], None], ctx: contextvars.Context) -> None:
        req = DaemonRequest(caller=_FLUSH_OWNER, op=FLUSH_OP, payload=(group.root, fn))
        try:
            await group.live().pools["writer"].submit(req, ctx=ctx)
        except PoolClosed:  # retired or closed before it ran: the flush must still happen
            await asyncio.get_running_loop().run_in_executor(self._io_pool(), ctx.run, fn)
        except Exception:  # noqa: BLE001 - the ledger's job catches its own errors; log anything else
            log.exception("devd flush job failed outside the ledger")
        finally:
            group.live().flush_outstanding -= 1


def _run_flush_job(req: DaemonRequest) -> DaemonResult:
    root, fn = req.payload
    token = _FLUSH_ROOT.set(root)
    try:
        fn()
    finally:
        _FLUSH_ROOT.reset(token)
    return DaemonResult(ok=True)


# --------------------------------------------------------------------------------------------
# Process default
# --------------------------------------------------------------------------------------------

_default: DaemonRegistry | None = None
_default_lock = threading.Lock()


def default_registry(config: Any = None) -> DaemonRegistry:
    """The process registry, created on first use (no loop until its first attach/submit)."""
    global _default
    with _default_lock:
        if _default is None:
            _default = DaemonRegistry(config=config)
        return _default


def reset_default_registry() -> None:
    """Close and forget the process registry (tests, shutdown)."""
    global _default
    with _default_lock:
        reg, _default = _default, None
    if reg is not None:
        reg.close()
