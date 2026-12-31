"""The workspace runtime facade (plan 06 3.1, item RT2): the one object gateway, tools and Qt touch.

:class:`Runtime` implements :class:`scigent.workspace.interfaces.WorkspaceRuntime` as a thin
composition with no algorithms of its own:

- **daemons** (``daemons.registry.DaemonRegistry``): ``attach`` / ``move`` / ``detach`` forward the
  session's lifetime. Attaching is a refcount and NEVER spawns a worker (reactive scaling: the first
  real request does); nested directories share the group of their nearest attached ancestor, and a
  later attach at an ancestor absorbs the groups under it (the registry's invariant N). The owning
  root is therefore read live (:meth:`Runtime.owning_root`), never cached.
- **flush ledger / barrier** (``workspace.ledger``): ``barrier`` and ``flush_session`` are the global
  epoch fence (flush-ASAP means a session's pending regions are already enqueued, so waiting for
  every flush enqueued before the call covers them); ``shutdown`` drains the ledger FIRST and only
  then closes the daemon registry (flushes, then kills).
- **buffer** (``buffer.types.BufferRegistry``): its change events and the ledger's flush results
  feed the per-session :class:`~scigent.workspace.interfaces.BufferStatus` (pending / failed regions,
  last flush time), pushed to subscribers coalesced to at most one burst per 250 ms; a successful
  flush is also published on :mod:`scigent.workspace.changes`. ``detach`` releases the session's
  main-thread leases.
- **index** (optional, one per owning root, built lazily by a factory on first use, never on attach):
  buffer change events are forwarded to the index covering the file. The code layer installs its
  graph as the index factory (:func:`install_extensions`).

Every collaborator is injected; ``None`` means the process default, resolved lazily at first use
(``daemons.registry.default_registry()``, ``ledger.get_barrier()``, ``buffer.types.get_registry()``),
so building a runtime starts nothing. The process runtime (:func:`get_runtime`) is composed by
:func:`build_runtime` over the real buffer registry, daemon registry and barrier; its ``on_shutdown``
teardown runs after the ledger drain and the daemon close.

Crash marker: with ``alive_marker`` set (``<scigent_home>/run/`` + :data:`ALIVE_MARKER_NAME`), the first attach
emits ``workspace.unclean_shutdown`` if the marker is already there, then writes it; a clean
:meth:`Runtime.shutdown` removes it. It holds no data.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from scigent.workspace import changes, events
from scigent.workspace.active_dir import ActiveDir, DirKey, dir_key, is_within
from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.types import BufferLimits, FlushOutcome
from scigent.workspace.interfaces import (
    BARRIER_TIMEOUT_TOOL_S,
    BarrierOutcome,
    BufferStatus,
    Owner,
    ShutdownReport,
    StatusCallback,
    Unsubscribe,
)

__all__ = [
    "ALIVE_MARKER_NAME",
    "BARRIER_TOOL_NAME",
    "COALESCE_S",
    "BufferPort",
    "DaemonsPort",
    "FencePort",
    "IndexFactory",
    "IndexPort",
    "LedgerPort",
    "Runtime",
    "StatusRegistry",
    "build_runtime",
    "get_runtime",
    "install_extensions",
    "reset_runtime",
    "set_runtime",
]

if TYPE_CHECKING:
    from scigent.workspace.daemons.registry import DaemonRegistry

log = logging.getLogger(__name__)

COALESCE_S = 0.25
ALIVE_MARKER_NAME = "workspace-runtime.alive"
"""Crash-marker file name under ``<scigent_home>/run`` (hyphenated: ``workspace.*`` strings are
reserved for telemetry event names by the vocabulary test)."""
BARRIER_TOOL_NAME = "runtime_barrier"
"""Tool name the runtime's own fences report under (telemetry only)."""


# --------------------------------------------------------------------------------------------
# Ports: the slices of each collaborator the runtime uses (fakes implement just these)
# --------------------------------------------------------------------------------------------


@runtime_checkable
class DaemonsPort(Protocol):
    def attach(self, active_dir: ActiveDir, holder: Owner) -> DirKey: ...

    def detach(self, active_dir: ActiveDir, holder: Owner) -> None: ...

    def group_for(self, active_dir: ActiveDir) -> Any: ...  # DaemonGroupView | None

    def close(self, *, timeout_s: float | None = None) -> None: ...


@runtime_checkable
class LedgerPort(Protocol):
    def drain(self, timeout_s: float) -> ShutdownReport: ...


@runtime_checkable
class FencePort(Protocol):
    async def fence(self, tool_name: str, *, timeout_s: float, session_id: str = "") -> BarrierOutcome: ...


@runtime_checkable
class BufferPort(Protocol):
    def subscribe(self, cb: Callable[[Any], None]) -> Unsubscribe: ...

    def release_owner(self, owner: Owner) -> None: ...


@runtime_checkable
class IndexPort(Protocol):
    """An index over one owning root that follows buffer changes (the code graph)."""

    def on_change(self, event: Any) -> None: ...


IndexFactory = Callable[["Runtime", DirKey], IndexPort]


@dataclass(slots=True)
class _Attachment:
    active_dir: ActiveDir
    owner: Owner


@dataclass(slots=True)
class _FileState:
    """Per file (path key): regions committed but not yet flushed, and the flush history."""

    pending: dict[str, tuple[int, int]]  # region id -> (file_version of the commit, text bytes)
    flushed_version: int = 0
    failed: bool = False
    last_flush_ts: float | None = None


class _ModuleFence:
    """Default fence: the process barrier installed in ``workspace.ledger`` (a no-op when none is)."""

    async def fence(self, tool_name: str, *, timeout_s: float, session_id: str = "") -> BarrierOutcome:
        from scigent.workspace import ledger

        return await ledger.fence(tool_name, timeout_s=timeout_s, session_id=session_id)


def _path_key(path: str) -> str:
    return dir_key(path)


# --------------------------------------------------------------------------------------------
# The runtime
# --------------------------------------------------------------------------------------------


class Runtime:
    """:class:`~scigent.workspace.interfaces.WorkspaceRuntime` over injected collaborators."""

    def __init__(
        self,
        *,
        daemons: DaemonsPort | None = None,
        ledger: LedgerPort | None = None,
        fence: FencePort | None = None,
        buffer: BufferPort | None = None,
        index_factory: IndexFactory | None = None,
        alive_marker: str | os.PathLike[str] | None = None,
        coalesce_s: float = COALESCE_S,
        wall: Callable[[], float] = time.time,
        on_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self._daemons = daemons
        self._ledger = ledger
        self._fence: FencePort = fence if fence is not None else _ModuleFence()
        self._buffer = buffer
        self._index_factory = index_factory
        self._marker = Path(alive_marker) if alive_marker is not None else None
        self._marker_written = False
        self._coalesce_s = coalesce_s
        self._wall = wall
        self._on_shutdown = on_shutdown

        self._life = threading.RLock()  # serializes attach / move / detach / shutdown
        self._state = threading.Lock()  # short sections; taken by event and flush callbacks
        self._sessions: dict[str, _Attachment] = {}
        self._files: dict[str, _FileState] = {}
        self._indexes: dict[DirKey, IndexPort] = {}
        self._subs: list[StatusCallback] = []
        self._last_sent: dict[str, BufferStatus] = {}
        self._timer: threading.Timer | None = None
        self._last_emit = 0.0
        self._buffer_unsub: Unsubscribe | None = None
        self._closed = False
        self._report: ShutdownReport | None = None

    # -- collaborator resolution (lazy process defaults) --------------------------------------

    def _daemon_port(self, *, create: bool = True) -> DaemonsPort | None:
        if self._daemons is None and create:
            from scigent.workspace.daemons.registry import default_registry

            self._daemons = default_registry()
        return self._daemons

    def _ledger_port(self) -> LedgerPort | None:
        if self._ledger is not None:
            return self._ledger
        from scigent.workspace import ledger

        barrier = ledger.get_barrier()
        return None if barrier is None else barrier.ledger

    def _buffer_port(self) -> BufferPort | None:
        if self._buffer is not None:
            return self._buffer
        from scigent.workspace.buffer.types import get_registry

        try:
            return get_registry()
        except LookupError:
            return None

    def _ensure_buffer_subscription(self) -> None:
        if self._buffer_unsub is not None:
            return
        buf = self._buffer_port()
        if buf is None:
            return
        try:
            self._buffer_unsub = buf.subscribe(self._on_buffer_change)
        except Exception:  # noqa: BLE001 - status is advisory; never fail an attach over it
            log.warning("workspace runtime: buffer subscription failed", exc_info=True)

    # -- lifetime -----------------------------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def buffer_registry(self) -> BufferPort | None:
        """The buffer registry the runtime composes (the process default when none was injected)."""
        return self._buffer_port()

    @property
    def daemon_registry(self) -> DaemonsPort | None:
        """The daemon registry the runtime composes (``None`` after shutdown)."""
        return None if self._closed else self._daemon_port()

    def attached_dirs(self) -> list[ActiveDir]:
        """The directories of every attached session (a snapshot)."""
        with self._life:
            return [a.active_dir for a in self._sessions.values()]

    def attach(self, session_id: str, active_dir: ActiveDir) -> DirKey:
        """Refcount only (no worker is spawned). Re-attaching at the same dir is a no-op; at another
        dir it is a :meth:`move`. Returns the owning root."""
        with self._life:
            if self._closed:
                log.warning("workspace runtime: attach after shutdown ignored (%s)", session_id)
                return active_dir.key
            cur = self._sessions.get(session_id)
            daemons = self._daemon_port()
            assert daemons is not None
            if cur is not None and cur.active_dir.key == active_dir.key:
                cur.active_dir = active_dir  # keep the newest logical spelling
                return self.owning_root(active_dir)
            owner = cur.owner if cur is not None else Owner(session_id, None, self._wall())
            if cur is not None:
                daemons.detach(cur.active_dir, owner)
            root = daemons.attach(active_dir, owner)
            self._sessions[session_id] = _Attachment(active_dir, owner)
            self._touch_marker()
            self._ensure_buffer_subscription()
        self._schedule()
        return root

    def move(self, session_id: str, new_dir: ActiveDir) -> DirKey:
        """The session's ``cd``: detach from the old dir, attach to the new one."""
        return self.attach(session_id, new_dir)

    def detach(self, session_id: str) -> None:
        """Drop the session's hold on its group and release its main-thread leases. Idempotent."""
        with self._life:
            cur = self._sessions.pop(session_id, None)
            if cur is None:
                return
            daemons = self._daemon_port(create=False)
            if daemons is not None and not self._closed:
                daemons.detach(cur.active_dir, cur.owner)
            buf = self._buffer_port()
            if buf is not None:
                try:
                    buf.release_owner(cur.owner)
                except Exception:  # noqa: BLE001
                    log.warning("workspace runtime: releasing leases of %s failed", session_id, exc_info=True)
        with self._state:
            self._last_sent.pop(session_id, None)

    def attached(self, session_id: str) -> ActiveDir | None:
        with self._life:
            cur = self._sessions.get(session_id)
            return None if cur is None else cur.active_dir

    def owner_of(self, session_id: str) -> Owner | None:
        with self._life:
            cur = self._sessions.get(session_id)
            return None if cur is None else cur.owner

    def owning_root(self, active_dir: ActiveDir) -> DirKey:
        """The root of the daemon group covering ``active_dir`` now (absorb may have moved it), else
        the dir itself. Never creates a group or starts the daemon loop."""
        daemons = self._daemon_port(create=False)
        if daemons is not None:
            try:
                group = daemons.group_for(active_dir)
            except Exception:  # noqa: BLE001
                group = None
            if group is not None:
                return group.root
        return active_dir.key

    # -- barrier ------------------------------------------------------------------------------

    async def barrier(self, session_id: str, *, timeout_s: float = BARRIER_TIMEOUT_TOOL_S) -> BarrierOutcome:
        """Global epoch fence: waits for every flush enqueued before the call."""
        if self._closed:
            return BarrierOutcome(waited_ms=0, flushed=0)
        return await self._fence.fence(BARRIER_TOOL_NAME, timeout_s=timeout_s, session_id=session_id)

    async def flush_session(self, session_id: str, *, timeout_s: float = BARRIER_TIMEOUT_TOOL_S) -> BarrierOutcome:
        """Flush the session's pending regions before a park or stop. Flush-ASAP has already
        enqueued them, so this is the fence (it also covers other sessions' earlier flushes)."""
        out = await self.barrier(session_id, timeout_s=timeout_s)
        self._schedule()
        return out

    # -- status -------------------------------------------------------------------------------

    def status(self, session_id: str) -> BufferStatus | None:
        cur = self.attached(session_id)
        if cur is None:
            return None
        return self._status_for(self.owning_root(cur))

    def _status_for(self, root: DirKey) -> BufferStatus:
        pending = pbytes = failed = 0
        last: float | None = None
        with self._state:
            for key, fs in self._files.items():
                if not is_within(key, root):
                    continue
                n = len(fs.pending)
                pending += n
                pbytes += sum(b for _, b in fs.pending.values())
                if fs.failed:
                    failed += max(n, 1)
                if fs.last_flush_ts is not None and (last is None or fs.last_flush_ts > last):
                    last = fs.last_flush_ts
        return BufferStatus(root, pending, pbytes, failed, last)

    def subscribe(self, cb: StatusCallback) -> Unsubscribe:
        """``cb(session_id, status)`` from a timer thread, coalesced (at most one burst per
        ``coalesce_s``) and only for sessions whose status changed since the last call."""
        with self._state:
            self._subs.append(cb)

        def unsubscribe() -> None:
            with self._state, contextlib.suppress(ValueError):
                self._subs.remove(cb)

        return unsubscribe

    def _schedule(self) -> None:
        with self._state:
            if self._closed or not self._subs or self._timer is not None:
                return
            delay = max(0.0, self._last_emit + self._coalesce_s - time.monotonic())
            timer = threading.Timer(delay, self._emit)
            timer.daemon = True
            self._timer = timer
        timer.start()

    def _emit(self) -> None:
        with self._state:
            self._timer = None
            self._last_emit = time.monotonic()
            subs = list(self._subs)
        if not subs:
            return
        with self._life:
            sessions = list(self._sessions)
        changed: list[tuple[str, BufferStatus]] = []
        for sid in sessions:
            st = self.status(sid)
            if st is None:
                continue
            with self._state:
                if self._last_sent.get(sid) == st:
                    continue
                self._last_sent[sid] = st
            changed.append((sid, st))
        for sid, st in changed:
            for cb in subs:
                try:
                    cb(sid, st)
                except Exception:  # noqa: BLE001 - one bad subscriber never stops the others
                    log.warning("workspace runtime: status subscriber failed", exc_info=True)

    def flush_notifications(self) -> None:
        """Emit pending status notifications now (tests and shutdown)."""
        with self._state:
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        self._emit()

    # -- buffer and ledger feeds --------------------------------------------------------------

    def _on_buffer_change(self, event: Any) -> None:
        """Buffer ``ChangeEvent``: committed ops become pending regions; forward to the index."""
        try:
            path = event.path
            key = _path_key(path)
            if event.cause == "op":
                version = int(event.file_version)
                with self._state:
                    fs = self._files.setdefault(key, _FileState({}))
                    if version > fs.flushed_version:
                        for ch in event.changed:
                            if ch.change == "renamed" and ch.old_id:
                                fs.pending.pop(ch.old_id, None)
                            text = ch.new_text or ""
                            fs.pending[ch.id] = (version, len(text.encode("utf-8", "replace")))
            index = self._index_covering(key)
            if index is not None:
                index.on_change(event)
        except Exception:  # noqa: BLE001 - a status bug must never break a buffer commit
            log.warning("workspace runtime: change event handling failed", exc_info=True)
        self._schedule()

    def flush_result_hook(
        self, inner: Callable[[str, int, Any], None] | None = None
    ) -> Callable[[str, int, Any], None]:
        """A ledger ``on_result``: records the ``FlushOutcome`` for status, then calls ``inner``
        (the buffer's ``on_flush_result``)."""

        def on_result(path: str, seq: int, outcome: Any) -> None:
            self.record_flush(path, outcome)
            if inner is not None:
                inner(path, seq, outcome)

        return on_result

    def record_flush(self, path: str, outcome: Any) -> None:
        """Account one flush outcome: ``ok``/``skipped`` clear regions committed at or before the
        flushed version; ``failed`` marks the file failed (sticky until a later success). An ``ok``
        flush is published as ``written``."""
        try:
            key = _path_key(path)
            status = outcome.status
            with self._state:
                fs = self._files.setdefault(key, _FileState({}))
                if status in ("ok", "skipped"):
                    ver = int(outcome.file_version)
                    fs.flushed_version = max(fs.flushed_version, ver)
                    fs.pending = {r: v for r, v in fs.pending.items() if v[0] > fs.flushed_version}
                    fs.failed = False
                    fs.last_flush_ts = self._wall()
                elif status == "failed":
                    fs.failed = True
        except Exception:  # noqa: BLE001
            log.warning("workspace runtime: flush accounting failed", exc_info=True)
        if getattr(outcome, "status", None) == "ok":
            changes.written(path)
        self._schedule()

    # -- index --------------------------------------------------------------------------------

    def _index_covering(self, key: str) -> IndexPort | None:
        with self._state:
            for root, index in self._indexes.items():
                if is_within(key, root):
                    return index
        return None

    def index_for(self, session_id: str) -> IndexPort | None:
        """The index of the session's owning root, built on first use (never on attach). Indexes
        of roots that were absorbed under it are closed."""
        cur = self.attached(session_id)
        factory = self._index_factory or _extensions.index_factory
        if cur is None or factory is None or self._closed:
            return None
        root = self.owning_root(cur)
        with self._state:
            have = self._indexes.get(root)
            if have is not None:
                return have
            stale = [r for r in self._indexes if r != root and is_within(r, root)]
            dropped = [self._indexes.pop(r) for r in stale]
        for index in dropped:
            _close_quietly(index)
        built = factory(self, root)
        with self._state:
            return self._indexes.setdefault(root, built)

    # -- shutdown -----------------------------------------------------------------------------

    def shutdown(self, *, flush_timeout_s: float = 10.0) -> ShutdownReport:
        """``close_all``: drain the flush ledger (up to ``flush_timeout_s``), THEN close the daemon
        registry (workers exit, shells are killed). Idempotent: later calls return the first report."""
        with self._life:
            if self._report is not None:
                return self._report
            self._closed = True
            ledger = self._ledger_port()
            try:
                report = ledger.drain(flush_timeout_s) if ledger is not None else ShutdownReport(0, 0, 0)
            except Exception:  # noqa: BLE001 - shutdown is best effort but must still kill
                log.exception("workspace runtime: ledger drain failed")
                report = ShutdownReport(0, 0, 0)
            daemons = self._daemon_port(create=False)
            if daemons is not None:
                try:
                    daemons.close(timeout_s=None)
                except Exception:  # noqa: BLE001
                    log.exception("workspace runtime: closing daemons failed")
            self._sessions.clear()
            with self._state:
                timer, self._timer = self._timer, None
                indexes = list(self._indexes.values())
                self._indexes.clear()
                self._subs.clear()
            if timer is not None:
                timer.cancel()
            for index in indexes:
                _close_quietly(index)
            if self._buffer_unsub is not None:
                with contextlib.suppress(Exception):
                    self._buffer_unsub()
                self._buffer_unsub = None
            if self._on_shutdown is not None:
                try:
                    self._on_shutdown()
                except Exception:  # noqa: BLE001
                    log.exception("workspace runtime: shutdown teardown failed")
            events.emit_shutdown(flushed=report.flushed, failed=report.failed, abandoned=report.abandoned)
            self._remove_marker()
            self._report = report
            return report

    # -- crash marker -------------------------------------------------------------------------

    def _touch_marker(self) -> None:
        if self._marker is None or self._marker_written:
            return
        self._marker_written = True
        try:
            if self._marker.exists():
                events.emit_unclean_shutdown()
            self._marker.parent.mkdir(parents=True, exist_ok=True)
            self._marker.write_bytes(b"")
        except OSError:
            log.warning("workspace runtime: cannot write the alive marker %s", self._marker, exc_info=True)

    def _remove_marker(self) -> None:
        if self._marker is None or not self._marker_written:
            return
        with contextlib.suppress(OSError):
            self._marker.unlink()


def _close_quietly(obj: object) -> None:
    close = getattr(obj, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            log.warning("workspace runtime: closing %r failed", obj, exc_info=True)


# --------------------------------------------------------------------------------------------
# Composition
# --------------------------------------------------------------------------------------------


class StatusRegistry(Registry):
    """The process buffer registry whose flush results also reach ``status_sink(path, outcome)``
    (the runtime's status table), after the registry's own accounting."""

    status_sink: Callable[[str, Any], None] | None = None

    def on_flush_result(self, path: str, seq: int, outcome: FlushOutcome) -> None:
        try:
            super().on_flush_result(path, seq, outcome)
        finally:
            sink = self.status_sink
            if sink is not None:
                try:
                    sink(path, outcome)
                except Exception:  # noqa: BLE001 - status is advisory
                    log.warning("workspace runtime: status sink failed", exc_info=True)


@dataclass(slots=True)
class _Extensions:
    index_factory: IndexFactory | None = None


_extensions = _Extensions()


def install_extensions(*, index_factory: IndexFactory | None = None) -> None:
    """Install the code layer's index factory, read at use time."""
    _extensions.index_factory = index_factory


def build_runtime(
    config: Any = None,
    *,
    alive_marker: str | os.PathLike[str] | None = None,
    limits: BufferLimits | None = None,
    daemons: DaemonRegistry | None = None,
    install_slots: bool = True,
    index_factory: IndexFactory | None = None,
) -> Runtime:
    """The runtime over the real buffer, daemons and barrier; nothing starts until first use.

    The daemon registry gets the per-worker bash shell and handler; the buffer registry's flush ledger
    dispatches onto the writer pools and its results feed :meth:`Runtime.record_flush`; the barrier over
    that ledger is installed as the ``workspace.ledger`` slot, so the shell tool, the fan-out fence and
    ``fs_effect: external`` tools all fence on the same epoch. ``install_slots`` False leaves the process
    slots alone (tests that run several runtimes side by side)."""
    from scigent.workspace import ledger
    from scigent.workspace.buffer import registry as buffer_registry
    from scigent.workspace.buffer.types import get_registry, set_registry
    from scigent.workspace.daemons import bash_pool
    from scigent.workspace.daemons.autoscale import AutoscalePolicy
    from scigent.workspace.daemons.registry import DaemonRegistry
    from scigent.workspace.daemons.settings import DaemonSettings
    from scigent.workspace.step_mode import pool_cap

    settings = daemons.settings if daemons is not None else DaemonSettings.from_config(config)
    if daemons is None:
        daemons = DaemonRegistry(
            settings,
            config=config,
            policy=AutoscalePolicy(caps=(pool_cap(config),)),
            resources={"bash": bash_pool.bash_resources(recycle_calls=settings.bash_recycle_calls)},
        )
    bash_pool.register_handler(daemons)
    buf_limits = limits if limits is not None else BufferLimits(fsync=settings.flush_fsync)
    reg = StatusRegistry(buf_limits, dispatch=daemons.flush_dispatch)
    barrier = reg.make_barrier()
    if install_slots:
        if buffer_registry.install(reg) is not None:
            log.warning("workspace runtime: replaced an existing buffer registry slot")
        ledger.install(barrier)

    def teardown() -> None:
        reg.status_sink = None
        if install_slots:
            with contextlib.suppress(LookupError):
                if get_registry() is reg:
                    set_registry(None)
            if ledger.get_barrier() is barrier:
                ledger.install(None)
        try:
            reg.close(drain_s=0.0)  # the runtime drained the ledger before closing the daemons
        except Exception:  # noqa: BLE001
            log.warning("workspace runtime: closing the buffer registry failed", exc_info=True)

    runtime = Runtime(
        daemons=daemons,
        ledger=reg.ledger,
        fence=barrier,
        buffer=reg,
        index_factory=index_factory,
        alive_marker=alive_marker,
        on_shutdown=teardown,
    )
    reg.status_sink = runtime.record_flush
    return runtime


# --------------------------------------------------------------------------------------------
# Process singleton
# --------------------------------------------------------------------------------------------

_singleton: Runtime | None = None
_singleton_lock = threading.Lock()


def get_runtime(config: Any = None) -> Runtime:
    """The lazy process runtime (:func:`build_runtime`; building starts nothing). ``config`` (a
    ``ScigentConfig``) is read once, on creation: ``workspace_*`` settings and the crash-marker
    location under ``scigent_home``."""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            home = getattr(config, "scigent_home", None)
            marker = Path(home) / "run" / ALIVE_MARKER_NAME if home else None
            _singleton = build_runtime(config, alive_marker=marker)
        return _singleton


def set_runtime(runtime: Runtime | None) -> Runtime | None:
    """Install (or clear) the process runtime; returns the previous one (tests, E2E wiring)."""
    global _singleton
    with _singleton_lock:
        prev, _singleton = _singleton, runtime
    return prev


def reset_runtime(*, flush_timeout_s: float = 0.0) -> None:
    """Shut down and forget the process runtime (tests)."""
    prev = set_runtime(None)
    if prev is not None:
        prev.shutdown(flush_timeout_s=flush_timeout_s)
