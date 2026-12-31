"""Workspace lifecycle wiring for every session: tools, attach, turn end, flush before park, detach and shutdown.

The gateway calls :func:`install` once per start (session ports, the directory-change listener, the
``contract_*`` tool backends, the orphaned-shell reap), :func:`detach` when a session closes, is evicted or stopped, and :func:`shutdown`
in ``close_all`` (the runtime drains the flush ledger, then kills). A session attaches lazily on its
first workspace use (:func:`ensure_attached`) to the daemon group of its active directory, else of its
scratchpad. The kernel calls :func:`end_turn` when a user turn ends, :mod:`scigent.runtime.park` calls
:func:`flush_session` before it stops a session, and delegation calls :func:`detach` when a child ends.
Every hook is best effort and never raises into the caller.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, Final

from scigent.workspace import access
from scigent.workspace.active_dir import ActiveDir, DirKey, make_active_dir, on_dir_change
from scigent.workspace.interfaces import BarrierOutcome, ShutdownReport

__all__ = [
    "DEFAULT_PARK_FLUSH_S",
    "DEFAULT_SHUTDOWN_FLUSH_S",
    "SHELL_PROCESS_KIND",
    "attach",
    "detach",
    "end_turn",
    "ensure_attached",
    "flush_session",
    "install",
    "install_tools",
    "is_attached",
    "reconcile_shells",
    "reset_tools",
    "shutdown",
]

log = logging.getLogger(__name__)

SHELL_PROCESS_KIND: Final = "workspace_bash"
"""The ``worker_processes.kind`` of a workspace shell."""
DEFAULT_SHUTDOWN_FLUSH_S: Final = 10.0
DEFAULT_PARK_FLUSH_S: Final = 10.0

_attached_lock = threading.Lock()
_attached: set[str] = set()
_config: Any = None


def is_attached(session_id: str) -> bool:
    with _attached_lock:
        return session_id in _attached


def attach(session_id: str, active_dir: ActiveDir) -> DirKey | None:
    """Attach (or move) the session on the runtime. Refcount only; never spawns. Never raises."""
    from scigent.workspace.runtime import get_runtime

    try:
        root = get_runtime(_config).attach(session_id, active_dir)
    except Exception:  # noqa: BLE001 - serving the session must not fail over the runtime
        log.warning("workspace: attach failed for %s", session_id, exc_info=True)
        return None
    with _attached_lock:
        _attached.add(session_id)
    return root


def ensure_attached(session_id: str, active_dir: ActiveDir | None = None) -> ActiveDir | None:
    """The session's attached directory, attaching it on first use to ``active_dir``, else to its base
    directory (active directory, else scratchpad). ``None`` when it has neither. Never raises."""
    from scigent.workspace.runtime import get_runtime

    try:
        rt = get_runtime(_config)
        cur = rt.attached(session_id)
        if cur is not None:
            return cur
        if active_dir is None:
            base = access.session_base_dir(session_id)
            if base is None:
                return None
            active_dir = make_active_dir(base)
    except Exception:  # noqa: BLE001
        log.warning("workspace: resolving the directory of %s failed", session_id, exc_info=True)
        return None
    attach(session_id, active_dir)
    return rt.attached(session_id)


def detach(session_id: str | None) -> None:
    """Drop the session's hold on its daemon group. Idempotent; never raises."""
    if not session_id:
        return
    with _attached_lock:
        if session_id not in _attached:
            return
        _attached.discard(session_id)
    from scigent.workspace.runtime import get_runtime

    try:
        get_runtime().detach(session_id)
    except Exception:  # noqa: BLE001
        log.warning("workspace: detach failed for %s", session_id, exc_info=True)


def end_turn(session_id: str) -> None:
    """Drop the session's sticky region leases now that its user turn ended (owner decision Q6). Never raises."""
    from scigent.workspace import backend

    installed = backend.installed()
    if installed is not None:
        installed.end_turn(session_id)


def shutdown(*, flush_timeout_s: float = DEFAULT_SHUTDOWN_FLUSH_S) -> ShutdownReport | None:
    """``close_all``: drain the flush ledger, then close the daemons, and forget the process runtime so a
    later gateway in this process starts a fresh one. ``None`` when no runtime was created. Never raises."""
    from scigent.workspace.runtime import set_runtime

    with _attached_lock:
        _attached.clear()
    prev = set_runtime(None)
    if prev is None:
        return None
    try:
        return prev.shutdown(flush_timeout_s=flush_timeout_s)
    except Exception:  # noqa: BLE001
        log.exception("workspace: runtime shutdown failed")
        return None


def _run_coroutine(factory: Callable[[], Any], timeout_s: float) -> Any:
    """Run ``factory()``'s coroutine to completion from sync code, on a private loop (a helper thread
    when a loop is already running here)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="workspace-flush") as pool:
        return pool.submit(lambda: asyncio.run(factory())).result(timeout=timeout_s + 5.0)


def flush_session(session_id: str, *, timeout_s: float = DEFAULT_PARK_FLUSH_S) -> BarrierOutcome | None:
    """Wait (bounded) for the session's pending writes to reach disk, before a park stops it. ``None``
    for a session that is not attached. Never raises."""
    if not session_id or not is_attached(session_id):
        return None
    from scigent.workspace.runtime import get_runtime

    runtime = get_runtime()
    try:
        return _run_coroutine(lambda: runtime.flush_session(session_id, timeout_s=timeout_s), timeout_s)
    except Exception:  # noqa: BLE001 - a failed drain must not block the park
        log.warning("workspace: flush before park failed for %s", session_id, exc_info=True)
        return None


def reconcile_shells(state_db: Any, *, owner_generation: str) -> int:
    """Boot reconcile restricted to workspace shells: kill the shells a dead server generation left
    behind (``create_time``-checked, the worker-process reconcile's own rule). Returns the count."""
    live = getattr(state_db, "live_worker_processes", None)
    if not callable(live):
        return 0

    def shell_rows(*, exclude_generation: str) -> list[dict[str, Any]]:
        return [r for r in live(exclude_generation=exclude_generation) or [] if r.get("kind") == SHELL_PROCESS_KIND]

    view = SimpleNamespace(live_worker_processes=shell_rows)
    update = getattr(state_db, "update_worker_process", None)
    if callable(update):
        view.update_worker_process = update
    from scigent.model.providers import worker_process as wp

    return wp.reconcile_orphaned_worker_processes(view, owner_generation=str(owner_generation))


def _moved(session_id: str, new_dir: ActiveDir) -> None:
    """A stored directory change re-attaches an attached session to its new directory."""
    if is_attached(session_id):
        attach(session_id, new_dir)


_unsubscribe_moves: Callable[[], None] | None = None


def install_tools(config: Any = None) -> Any:
    """Wire the ``contract_*`` tool modules to one installed :class:`~scigent.workspace.backend.WorkspaceBackend`
    and one shared step budget (mode-0 caps count every write tool); returns the backend. Cheap; idempotent."""
    from scigent.tools.workspace import bash_tool, edit_tools, file_tools
    from scigent.workspace import backend as workspace_backend
    from scigent.workspace.daemons.settings import DaemonSettings
    from scigent.workspace.step_mode import StepBudget

    backend = workspace_backend.WorkspaceBackend(config)
    workspace_backend.install(backend)
    budget = StepBudget(config=config)
    file_tools.install(backend=backend, budget=budget)
    edit_tools.install(backend=backend, budget=budget)
    runner = workspace_backend.RuntimeBashRunner()
    bash_tool.install(backend=backend, runner=runner, settings=DaemonSettings.from_config(config))
    return backend


def reset_tools() -> None:
    """Restore the unwired stubs of the ``contract_*`` tool modules and drop the installed backend (tests)."""
    from scigent.tools.workspace import bash_tool, edit_tools, file_tools
    from scigent.workspace import backend as workspace_backend

    workspace_backend.install(None)
    for mod in (file_tools, edit_tools, bash_tool):
        mod.reset()


def install(state_db: Any, *, config: Any = None, owner_generation: str | None = None) -> None:
    """Wire the workspace into a starting gateway. Idempotent (a later call rebinds). Never raises."""
    global _config, _unsubscribe_moves
    _config = config
    try:
        access.install_state_ports(state_db, config)
        if _unsubscribe_moves is not None:
            _unsubscribe_moves()
        _unsubscribe_moves = on_dir_change(_moved)
    except Exception:  # noqa: BLE001
        log.exception("workspace: startup wiring failed")
    try:
        install_tools(config)
    except Exception:  # noqa: BLE001 - a failed wiring leaves the tools unwired (they refuse)
        log.exception("workspace: tool wiring failed; the contract tools stay unwired")
    if owner_generation is not None:
        try:
            killed = reconcile_shells(state_db, owner_generation=owner_generation)
            if killed:
                log.info("workspace boot reconcile: killed %d orphaned shell(s)", killed)
        except Exception:  # noqa: BLE001 - bookkeeping must never block boot
            log.warning("workspace boot reconcile failed", exc_info=True)
