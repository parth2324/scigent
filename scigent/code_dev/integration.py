"""Code-dev wiring into the gateway, the session host and park (plan item I6).

The one place the existing app reaches into the code-dev runtime. The gateway calls:

- :func:`install` once per gateway start: the session directory reads rows from the State DB and
  persists moves through it; the throttling broker's code-dev binding
  (:func:`scigent.permissions.code_dev.install`) is wired and the access resolver's session ports
  (:func:`install_reach_ports`) read the session rows; ``x4_adapters`` reads the autonomy mode from
  :func:`scigent.runtime.autonomy.effective_mode`; leftover ``dev_bash`` shells of a dead server
  generation are reaped (the boot reconcile, restricted to that kind).
- :func:`validate_root_dir` before a code-dev root is created, then :func:`persist_root_dir`.
- :func:`attach` when a code session is served, :func:`detach` when it closes, is evicted or
  stopped, :func:`shutdown` in ``close_all`` (the runtime drains the flush ledger, then kills).
- :func:`move_session` for a directory change by the user or the ``set_active_dir`` host tool.

:mod:`scigent.runtime.park` calls :func:`flush_session` before it stops a session, so pending
code-dev writes land on disk first (devd drains first).

Every session may have an ``active_dir``; a session is a code session (attached to the runtime) when
its persona's ``capability_profile`` is :data:`CODE_DEV_PROFILE`, and such a persona needs a directory
at creation. Nothing here names a model
provider. Every hook is best effort and never raises into the caller, except the validation and
persistence calls, which refuse with :class:`ActiveDirError`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

from scigent.code_dev import session_dir, x4_adapters
from scigent.code_dev.interfaces import (
    ACTIVE_DIR_MISSING,
    INVALID_PATH,
    PROTECTED_PATH,
    ActiveDir,
    BarrierOutcome,
    DirKey,
    ShutdownReport,
)
from scigent.code_dev.workspace.active_dir import check_active_dir, make_active_dir

__all__ = [
    "ACTIVE_DIR_NOT_SAVED",
    "ACTIVE_DIR_REQUIRED",
    "ACTIVE_DIR_UNEXPECTED",
    "CODE_DEV_PROFILE",
    "DEFAULT_PARK_FLUSH_S",
    "DEFAULT_SHUTDOWN_FLUSH_S",
    "DEV_BASH_KIND",
    "ActiveDirError",
    "active_dir_of",
    "attach",
    "attach_row",
    "detach",
    "flush_session",
    "install",
    "install_reach_ports",
    "is_attached",
    "is_code_dev_manifest",
    "can_persist",
    "move_session",
    "persist_root_dir",
    "reconcile_dev_bash",
    "row_active_dir",
    "shutdown",
    "validate_root_dir",
]

log = logging.getLogger(__name__)

CODE_DEV_PROFILE: Final = "code_dev"
DEV_BASH_KIND: Final = "dev_bash"
DEFAULT_SHUTDOWN_FLUSH_S: Final = 10.0
DEFAULT_PARK_FLUSH_S: Final = 10.0

ACTIVE_DIR_REQUIRED: Final = "active_dir_required"
ACTIVE_DIR_UNEXPECTED: Final = "active_dir_unexpected"
ACTIVE_DIR_NOT_SAVED: Final = "active_dir_not_saved"


class ActiveDirError(ValueError):
    """A refused active-directory request. ``code`` is a stable machine string."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------------------------
# Predicates
# --------------------------------------------------------------------------------------------


def is_code_dev_manifest(manifest: object) -> bool:
    """Whether a persona manifest is a code-dev persona (needs an active directory)."""
    return getattr(manifest, "capability_profile", None) == CODE_DEV_PROFILE


def row_active_dir(row: Mapping[str, Any] | None) -> ActiveDir | None:
    """The session row's active directory, or ``None`` (unset or unusable)."""
    raw = (row or {}).get("active_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return make_active_dir(raw)
    except ValueError:
        return None


def _is_protected(path: str) -> bool:
    from scigent.code_dev.authority import protected_prefixes
    from scigent.kernel.fs_policy import is_within_any

    return is_within_any(path, tuple(Path(p) for p in protected_prefixes()))


def validate_root_dir(raw: object) -> ActiveDir:
    """The :class:`ActiveDir` for a user-picked directory. Refuses (``ActiveDirError``) a missing
    value, a relative or unusable path, a directory that does not exist and a protected system
    path. The user may pick any other directory (contracts govern access outside it later)."""
    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str) or not raw.strip():
        raise ActiveDirError(ACTIVE_DIR_REQUIRED, "A code session needs a directory.")
    try:
        active_dir = make_active_dir(raw)
    except ValueError as exc:
        raise ActiveDirError(INVALID_PATH, f"Not a usable directory path: {raw!r}.") from exc
    if check_active_dir(active_dir) is not None:
        raise ActiveDirError(ACTIVE_DIR_MISSING, f"The directory does not exist: {active_dir.logical}.")
    if _is_protected(active_dir.real) or _is_protected(active_dir.logical):
        raise ActiveDirError(PROTECTED_PATH, f"A system directory cannot be a session directory: {active_dir.logical}.")
    return active_dir


# --------------------------------------------------------------------------------------------
# Persistence (the I3 State DB setters)
# --------------------------------------------------------------------------------------------


def _setter(state_db: Any, name: str) -> Callable[..., object] | None:
    fn = getattr(state_db, name, None)
    return fn if callable(fn) else None


def can_persist(state_db: Any) -> bool:
    """Whether the State DB can store a session's active directory (the I3 columns are there)."""
    return _setter(state_db, "set_session_active_dir") is not None


def persist_root_dir(state_db: Any, session_id: str, active_dir: ActiveDir) -> None:
    """Store a new root's starting directory as its active directory."""
    bind = _setter(state_db, "bind_root_session_dir")
    if bind is not None:  # the row was minted without a directory; a move setter refuses that row
        bind(session_id, active_dir.logical)
        session_dir.default_session_directory().invalidate(session_id)
        return
    set_dir = _setter(state_db, "set_session_active_dir")
    if set_dir is None:
        raise ActiveDirError(ACTIVE_DIR_NOT_SAVED, "This install cannot store session directories yet.")
    set_dir(session_id, active_dir.logical)
    session_dir.default_session_directory().invalidate(session_id)


def _persist_move(state_db: Any) -> Callable[[str, str], object]:
    def persist(session_id: str, logical: str) -> object:
        set_dir = _setter(state_db, "set_session_active_dir")
        if set_dir is None:
            raise RuntimeError("session directory persistence is not available")
        return set_dir(session_id, logical)

    return persist


def move_session(state_db: Any, session_id: str, new_dir: ActiveDir, *, config: Any = None) -> None:
    """A user-driven directory change: persist, drop cached views, re-attach an attached code session."""
    set_dir = _setter(state_db, "set_session_active_dir")
    if set_dir is None:
        raise ActiveDirError(ACTIVE_DIR_NOT_SAVED, "This install cannot store session directories yet.")
    set_dir(session_id, new_dir.logical)
    session_dir.default_session_directory().invalidate(session_id)
    if is_attached(session_id):
        attach(session_id, new_dir, config=config)


# --------------------------------------------------------------------------------------------
# Runtime lifetime hooks
# --------------------------------------------------------------------------------------------

_attached_lock = threading.Lock()
_attached: set[str] = set()


def is_attached(session_id: str) -> bool:
    with _attached_lock:
        return session_id in _attached


def attach(session_id: str, active_dir: ActiveDir, *, config: Any = None) -> DirKey | None:
    """Attach (or move) the session on the runtime. Refcount only; never spawns. Never raises."""
    from scigent.code_dev.runtime import get_runtime

    try:
        root = get_runtime(config).attach(session_id, active_dir)
    except Exception:  # noqa: BLE001 - serving the session must not fail over the runtime
        log.warning("code-dev: attach failed for %s", session_id, exc_info=True)
        return None
    with _attached_lock:
        _attached.add(session_id)
    return root


def attach_row(session_id: str, row: Mapping[str, Any] | None, *, config: Any = None) -> DirKey | None:
    """:func:`attach` from a session row; a row without an active directory is a no-op."""
    active_dir = row_active_dir(row)
    if active_dir is None:
        return None
    return attach(session_id, active_dir, config=config)


def detach(session_id: str | None) -> None:
    """Drop the session's hold on its daemon group. Idempotent; never raises."""
    if not session_id:
        return
    with _attached_lock:
        if session_id not in _attached:
            return
        _attached.discard(session_id)
    from scigent.code_dev.runtime import get_runtime

    try:
        get_runtime().detach(session_id)
    except Exception:  # noqa: BLE001
        log.warning("code-dev: detach failed for %s", session_id, exc_info=True)
    session_dir.default_session_directory().invalidate(session_id)


def shutdown(*, flush_timeout_s: float = DEFAULT_SHUTDOWN_FLUSH_S) -> ShutdownReport | None:
    """``close_all``: drain the flush ledger, then close the daemons (the runtime's own order), and
    forget the process runtime so a later gateway in this process starts a fresh one. ``None`` when
    no runtime was ever created. Never raises."""
    from scigent.code_dev.runtime import set_runtime

    with _attached_lock:
        _attached.clear()
    prev = set_runtime(None)
    if prev is None:
        return None
    try:
        return prev.shutdown(flush_timeout_s=flush_timeout_s)
    except Exception:  # noqa: BLE001
        log.exception("code-dev: runtime shutdown failed")
        return None


def _run_coroutine(factory: Callable[[], Any], timeout_s: float) -> Any:
    """Run ``factory()``'s coroutine to completion from sync code, on a private loop. From inside a
    running loop the coroutine runs on a helper thread (a loop cannot be nested)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="code-dev-flush") as pool:
        return pool.submit(lambda: asyncio.run(factory())).result(timeout=timeout_s + 5.0)


def flush_session(session_id: str, *, timeout_s: float = DEFAULT_PARK_FLUSH_S) -> BarrierOutcome | None:
    """Wait (bounded) for the session's pending code-dev writes to reach disk: the park step that
    runs before a session is stopped. ``None`` for a session that is not attached. Never raises."""
    if not session_id or not is_attached(session_id):
        return None
    from scigent.code_dev.runtime import get_runtime

    runtime = get_runtime()
    try:
        return _run_coroutine(lambda: runtime.flush_session(session_id, timeout_s=timeout_s), timeout_s)
    except Exception:  # noqa: BLE001 - a failed drain must not block the park
        log.warning("code-dev: flush before park failed for %s", session_id, exc_info=True)
        return None


# --------------------------------------------------------------------------------------------
# Startup
# --------------------------------------------------------------------------------------------


def active_dir_of(session_id: str) -> str | None:
    """The session's active directory (logical path) from its row, or ``None``."""
    cur = session_dir.default_session_directory().active_dir(session_id)
    return None if cur is None else cur.logical


class _RuntimeMover:
    """``SessionDirectory``'s runtime port: a committed ``cd`` re-attaches through :func:`attach`."""

    def __init__(self, config: Any) -> None:
        self._config = config

    def move(self, session_id: str, new_dir: ActiveDir) -> DirKey:
        return attach(session_id, new_dir, config=self._config) or new_dir.key


def _root_of(config: Any) -> session_dir.RootOf:
    def root_of(session_id: str, active_dir: ActiveDir) -> DirKey:
        from scigent.code_dev.runtime import get_runtime

        return get_runtime(config).owning_root(active_dir)

    return root_of


def install_reach_ports(state_db: Any) -> None:
    """Wire the process access resolver's session ports (active dir, scratchpad, project) to ``state_db``."""
    from scigent.permissions import access
    from scigent.state.sessions import ensure_scratchpad

    def scratchpad_of(session_id: str) -> str | None:
        artifact_dir = (state_db.get_session(session_id) or {}).get("artifact_dir")
        return str(ensure_scratchpad(artifact_dir)) if artifact_dir else None

    def project_of(session_id: str) -> str | None:
        project = (state_db.get_session(session_id) or {}).get("project_id")
        return None if project is None else str(project)

    access.install_ports(active_dir_of=active_dir_of, scratchpad_of=scratchpad_of, project_of=project_of)


def reconcile_dev_bash(state_db: Any, *, owner_generation: str) -> int:
    """Boot reconcile restricted to ``dev_bash`` rows: kill the shells a dead server generation left
    behind (``create_time``-checked, the worker-process reconcile's own rule). Returns the count."""
    live = getattr(state_db, "live_worker_processes", None)
    if not callable(live):
        return 0

    def dev_bash_rows(*, exclude_generation: str) -> list[dict[str, Any]]:
        return [r for r in live(exclude_generation=exclude_generation) or [] if r.get("kind") == DEV_BASH_KIND]

    view = SimpleNamespace(live_worker_processes=dev_bash_rows)
    update = getattr(state_db, "update_worker_process", None)
    if callable(update):
        view.update_worker_process = update
    from scigent.model.providers import worker_process as wp

    return wp.reconcile_orphaned_worker_processes(view, owner_generation=str(owner_generation))


def install(state_db: Any, *, config: Any = None, owner_generation: str | None = None) -> None:
    """Wire code-dev into a starting gateway. Idempotent (a later call rebinds). Never raises."""
    try:
        session_dir.install(
            session_dir.SessionDirectory(
                state_db.get_session,
                persist=_persist_move(state_db),
                runtime=_RuntimeMover(config),
                root_of=_root_of(config),
            )
        )
        from scigent.permissions import code_dev as code_dev_permissions
        from scigent.runtime import autonomy

        install_reach_ports(state_db)
        code_dev_permissions.install()
        x4_adapters.install(mode=autonomy.effective_mode)
        from scigent.code_dev import assembly

        assembly.install_tool_backends(config)
    except Exception:  # noqa: BLE001 - a failed wiring leaves the stubs (deny / no contracts)
        log.exception("code-dev: startup wiring failed; code-dev permissions stay stubbed")
    if owner_generation is not None:
        try:
            killed = reconcile_dev_bash(state_db, owner_generation=owner_generation)
            if killed:
                log.info("code-dev boot reconcile: killed %d orphaned dev_bash shell(s)", killed)
        except Exception:  # noqa: BLE001 - bookkeeping must never block boot
            log.warning("code-dev boot reconcile failed", exc_info=True)
