"""The process composition of the code-dev runtime (plan section 6, Wave 6 E2E, RT2 owner).

:func:`build_runtime` builds the REAL collaborators of :class:`~scigent.code_dev.runtime.Runtime`
and installs the process slots they are reached through:

- the daemon registry (``devd.registry.DaemonRegistry``) with the per-worker bash shell resource
  and the bash handler registered;
- the buffer registry (``buffer.registry.Registry``) whose flush ledger dispatches onto the devd
  writer pools (``DaemonRegistry.flush_dispatch``) and whose flush results also feed the runtime's
  status table (:meth:`Runtime.record_flush`);
- the barrier over that ledger (``Registry.make_barrier``), installed as the ``devd.ledger`` slot so
  ``bash``, the fan-out fence and ``fs_effect: external`` tools all fence on the same epoch;
- one graph (``graph.service.GraphService``) per owning root, built lazily over the buffer.

Nothing starts at build time: the devd loop starts on the first attach / submit / flush, a graph on
its first read, the event dispatcher on its first post. :meth:`Runtime.shutdown` drains the ledger,
closes the daemons and then runs the teardown registered here (buffer closed, slots cleared).

:func:`install_tool_backends` wires the code-dev tool modules (file tools, graph read and edit tools,
``bash``, ``change_directory``) to :class:`ProcessBackend`, a thin proxy that resolves the process
runtime and the session directory on every call, so installing it is cheap and a later
``set_runtime`` / ``session_dir.install`` is picked up without rewiring. Every write tool shares one
:class:`~scigent.code_dev.workspace.step_policy.StepBudget` (mode-0 caps count all of them).
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable, Hashable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scigent.code_dev.buffer.registry import Registry
from scigent.code_dev.buffer.types import BufferLimits, FileSnapshot, FlushOutcome, Unbufferable, set_registry
from scigent.code_dev.buffer.types import get_registry as slot_get
from scigent.code_dev.interfaces import ActiveDir, BarrierOutcome, DirKey, FlushTicket, Owner

if TYPE_CHECKING:
    from scigent.code_dev import authority
    from scigent.code_dev.devd.ledger import Barrier
    from scigent.code_dev.devd.registry import DaemonRegistry
    from scigent.code_dev.graph.service import GraphService
    from scigent.code_dev.runtime import Runtime
    from scigent.code_dev.session_dir import ActiveDirView

__all__ = [
    "BufferTextSource",
    "ProcessBackend",
    "StatusRegistry",
    "build_runtime",
    "end_turn",
    "install_tool_backends",
    "reset_tool_backends",
]

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------------
# Buffer side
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
                    log.warning("code-dev assembly: status sink failed", exc_info=True)


class BufferTextSource:
    """The graph's :class:`~scigent.code_dev.graph.model.TextSource` over the buffer registry:
    buffered text when resident (dirty edits included), disk otherwise."""

    def __init__(self, registry: Registry) -> None:
        self.registry = registry

    def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
        got = self.registry.open(path)
        if isinstance(got, Unbufferable):
            return got
        return self.registry.snapshot(path)

    def version(self, path: str) -> int | None:
        buf = self.registry.store.get(path)
        return None if buf is None else buf.file_version


# --------------------------------------------------------------------------------------------
# Composition
# --------------------------------------------------------------------------------------------


def _graph_root(runtime: Runtime | None, root: DirKey) -> str:
    """A display spelling of ``root`` (a normcased key): the real-path prefix of an attached session
    directory under it, else the key itself."""
    if runtime is not None:
        for ad in runtime.attached_dirs():
            real = ad.real
            if len(real) >= len(root) and os.path.normcase(real[: len(root)]) == root:
                return real[: len(root)]
    return root


def build_runtime(
    config: Any = None,
    *,
    alive_marker: str | os.PathLike[str] | None = None,
    limits: BufferLimits | None = None,
    daemons: DaemonRegistry | None = None,
    install_slots: bool = True,
) -> Runtime:
    """The process runtime over the real buffer, daemons, barrier and graph (see the module doc).

    ``install_slots`` False builds the same composition without touching the process slots (the
    buffer registry and barrier slots), for tests that run several runtimes side by side."""
    from scigent.code_dev.buffer import registry as buffer_registry
    from scigent.code_dev.devd import bash_tool
    from scigent.code_dev.devd import ledger as devd_ledger
    from scigent.code_dev.devd.registry import DaemonRegistry
    from scigent.code_dev.devd.settings import DevdSettings
    from scigent.code_dev.graph.service import GraphService
    from scigent.code_dev.runtime import Runtime

    settings = daemons.settings if daemons is not None else DevdSettings.from_config(config)
    if daemons is None:
        daemons = DaemonRegistry(
            settings,
            config=config,
            resources={"bash": bash_tool.bash_resources(recycle_calls=settings.bash_recycle_calls)},
        )
    bash_tool.register_handler(daemons)
    buf_limits = limits if limits is not None else BufferLimits(fsync=settings.flush_fsync)
    reg = StatusRegistry(buf_limits, dispatch=daemons.flush_dispatch)
    barrier: Barrier = reg.make_barrier(hook_timeout_s=settings.barrier_timeout_s)
    holder: dict[str, Runtime] = {}

    def graph_factory(root: DirKey) -> GraphService:
        return GraphService(_graph_root(holder.get("rt"), root), BufferTextSource(reg), on_external=reg.notify_external)

    if install_slots:
        if buffer_registry.install(reg) is not None:
            log.warning("code-dev assembly: replaced an existing buffer registry slot")
        devd_ledger.install(barrier)

    def teardown() -> None:
        reg.status_sink = None
        if install_slots:
            with contextlib.suppress(LookupError):
                if slot_get() is reg:
                    set_registry(None)
            if devd_ledger.get_barrier() is barrier:
                devd_ledger.install(None)
        try:
            reg.close(drain_s=0.0)  # the runtime drained the ledger before closing the daemons
        except Exception:  # noqa: BLE001
            log.warning("code-dev assembly: closing the buffer registry failed", exc_info=True)

    runtime = Runtime(
        daemons=daemons,
        ledger=reg.ledger,
        fence=barrier,
        buffer=reg,
        graph_factory=graph_factory,
        alive_marker=alive_marker,
        on_shutdown=teardown,
    )
    holder["rt"] = runtime
    reg.status_sink = runtime.record_flush
    return runtime


# --------------------------------------------------------------------------------------------
# Tool backends
# --------------------------------------------------------------------------------------------


def _turn_id(session_id: str) -> Hashable | None:
    """The current user turn of ``session_id`` (the ledger anchor bound for the turn), or ``None``."""
    try:
        from scigent.kernel.session_context import get_active_ledger_anchor

        anchor = get_active_ledger_anchor()
    except Exception:  # noqa: BLE001
        return None
    if anchor is None or getattr(anchor, "session_id", None) != session_id:
        return None
    return getattr(anchor, "turn_id", None)


class ProcessBackend:
    """One backend for every code-dev tool module, resolved per call against the process runtime
    (:func:`scigent.code_dev.runtime.get_runtime`) and session directory."""

    def __init__(self, config: Any = None, *, spill_root: str | os.PathLike[str] | None = None) -> None:
        self._config = config
        home = getattr(config, "scigent_home", None)
        self._spill_root = Path(spill_root) if spill_root is not None else (Path(home) / "artifacts" if home else None)
        self._owners: dict[str, Owner] = {}
        self._turns: dict[str, Hashable] = {}  # last user turn seen per session (lease turn end)
        self._lock = threading.Lock()

    # -- shared -------------------------------------------------------------------------------

    @staticmethod
    def _runtime() -> Runtime:
        from scigent.code_dev.runtime import get_runtime

        return get_runtime()

    @staticmethod
    def _view(session_id: str) -> ActiveDirView | None:
        from scigent.code_dev import session_dir

        return session_dir.resolve(session_id)

    def access_view(self, session_id: str) -> authority.AccessView | None:
        view = self._view(session_id)
        return None if view is None else view.access

    def _ensure_attached(self, session_id: str) -> ActiveDir | None:
        """The session's attached directory, attaching it (refcount only) when it is a code session
        the gateway has not attached (a delegated child, a fork)."""
        rt = self._runtime()
        cur = rt.attached(session_id)
        if cur is not None:
            return cur
        view = self._view(session_id)
        if view is None:
            return None
        from scigent.code_dev import integration

        integration.attach(session_id, view.active_dir, config=self._config)
        return rt.attached(session_id)

    # -- file / edit tools --------------------------------------------------------------------

    def buffer(self) -> Registry:
        reg = self._runtime().buffer_registry
        if not isinstance(reg, Registry):
            raise RuntimeError("the code-dev runtime has no buffer registry")
        return reg

    def owner(self, session_id: str) -> Owner:
        self._ensure_attached(session_id)
        got = self._runtime().owner_of(session_id)
        if got is None:
            with self._lock:
                got = self._owners.get(session_id)
                if got is None:
                    got = self._owners[session_id] = Owner(session_id, None, time.time())
        self._note_turn(session_id, got)
        return got

    def _note_turn(self, session_id: str, owner: Owner) -> None:
        """Turn end, observed at the next call: when a session's user turn changed since its last
        tool call, the previous turn ended, so its sticky leases go (owner decision Q6). The
        immediate seam is :meth:`end_turn`; this catches a turn end nobody reported."""
        turn = _turn_id(session_id)
        if turn is None:
            return
        with self._lock:
            prev = self._turns.get(session_id)
            self._turns[session_id] = turn
        if prev is not None and prev != turn:
            self._release_owner(owner)

    def end_turn(self, session_id: str) -> None:
        """Drop the session's sticky region leases: its user turn ended (Q6). Never raises."""
        try:
            owner = self._runtime().owner_of(session_id)
        except Exception:  # noqa: BLE001 - no runtime: only a fallback owner can hold leases
            owner = None
        with self._lock:
            self._turns.pop(session_id, None)
            if owner is None:
                owner = self._owners.get(session_id)
        if owner is not None:
            self._release_owner(owner)

    def _release_owner(self, owner: Owner) -> None:
        try:
            self.buffer().release_owner(owner)
        except Exception:  # noqa: BLE001 - leases also lapse after the idle window
            log.warning("code-dev assembly: releasing turn leases failed", exc_info=True)

    def turn_id(self, session_id: str) -> Hashable | None:
        return _turn_id(session_id)

    async def await_flush(
        self, ticket: FlushTicket | None, *, timeout_s: float, paths: Iterable[str] | None = None
    ) -> BarrierOutcome:
        """The per-write ack (Q7): wait for ``ticket``, reporting only the failures of the write's
        own files (``paths``; default the ticket's file), never an unrelated file's sticky one."""
        if ticket is None:
            return BarrierOutcome(waited_ms=0, flushed=0)
        ledger = self.buffer().ledger
        if paths is None:
            own = ledger.path_of(ticket.seq)
            paths = None if own is None else (own,)  # unknown (very old seq): report every file
        return await ledger.wait_resolved(ticket.seq, timeout_s, paths=paths)

    async def write_through(self, path: str, data: bytes) -> FlushOutcome:
        """Barrier, an atomic write of a file the buffer cannot hold, then a reconcile hint."""
        import asyncio

        from scigent.code_dev.buffer.flush import write_atomic
        from scigent.code_dev.devd import ledger as devd_ledger

        await devd_ledger.fence("code_write_file")
        outcome = await asyncio.to_thread(write_atomic, path, data)
        with contextlib.suppress(Exception):
            self.buffer().notify_external([path])
        return outcome

    # -- graph tools --------------------------------------------------------------------------

    def graph(self, session_id: str) -> GraphService | None:
        if self._ensure_attached(session_id) is None:
            return None
        return self._runtime().graph_for(session_id)  # type: ignore[return-value]

    def source(self, session_id: str) -> BufferTextSource:
        return BufferTextSource(self.buffer())

    # -- bash ---------------------------------------------------------------------------------

    def spill_dir(self, session_id: str) -> str | None:
        if self._spill_root is None or not session_id:
            return None
        return str(self._spill_root / session_id / "bash")

    # -- change_directory (the session directory is the cd backend) ---------------------------

    def commit(self, session_id: str, previous: ActiveDir, new: ActiveDir) -> None:
        from scigent.code_dev import session_dir

        session_dir.default_session_directory().commit(session_id, previous, new)


_installed: ProcessBackend | None = None  # the backend install_tool_backends wired (end_turn)


class _RuntimeBashRunner:
    """``bash_tool.BashRunner`` over the process runtime's daemon registry (resolved per call)."""

    def run(self, active_dir: ActiveDir, req: Any) -> Any:
        from scigent.code_dev.runtime import get_runtime

        daemons = get_runtime().daemon_registry
        if daemons is None:
            raise RuntimeError("the code-dev runtime has no daemon registry")
        return daemons.submit("bash", active_dir, req)


def install_tool_backends(config: Any = None) -> ProcessBackend:
    """Wire every code-dev tool module to one :class:`ProcessBackend` and one shared step budget.
    Cheap (nothing is built); idempotent (a later call rebinds)."""
    from scigent.code_dev import file_tools
    from scigent.code_dev.devd import bash_tool
    from scigent.code_dev.devd.settings import DevdSettings
    from scigent.code_dev.graph import tools_edit, tools_read
    from scigent.code_dev.workspace import cd_tool
    from scigent.code_dev.workspace.step_policy import StepBudget

    global _installed
    backend = ProcessBackend(config)
    _installed = backend
    budget = StepBudget(config=config)
    file_tools.install(backend=backend, budget=budget)
    tools_edit.install(backend=backend, budget=budget)
    tools_read.install(backend=backend)
    bash_tool.install(backend=backend, runner=_RuntimeBashRunner(), settings=DevdSettings.from_config(config))
    cd_tool.install(backend=backend)
    return backend


def end_turn(session_id: str) -> None:
    """The turn-end seam (owner decision Q6): drop ``session_id``'s sticky region leases now.
    Call it when a user turn of a code session completes or fails. No-op before
    :func:`install_tool_backends`; never raises."""
    backend = _installed
    if backend is not None:
        backend.end_turn(session_id)


def reset_tool_backends() -> None:
    """Restore the unwired stubs of every code-dev tool module (tests)."""
    global _installed
    _installed = None
    from scigent.code_dev import file_tools
    from scigent.code_dev.devd import bash_tool
    from scigent.code_dev.graph import tools_edit, tools_read
    from scigent.code_dev.workspace import cd_tool

    for mod in (file_tools, tools_edit, tools_read, bash_tool, cd_tool):
        mod.reset()
