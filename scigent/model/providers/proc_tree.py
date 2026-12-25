"""Process-tree containment for worker CLIs (plan 0.6).

Two jobs:

1. **Server-wide reaping.** :func:`install_server_job` puts the *current* process (the
   desktop core) into a Windows Job Object with ``KILL_ON_JOB_CLOSE`` before it
   spawns anything. Every descendant (Claude Code CLIs, their ``Bash`` shells, stdio MCP
   servers) inherits the job, and the only job handle lives in this process, so when the
   server dies, even by ``TerminateProcess``, the kernel kills the whole tree. Breakaway is
   allowed only for a child that asks for it with ``CREATE_BREAKAWAY_FROM_JOB``.
   POSIX has no kernel equivalent for an arbitrary tree; there it is a no-op, and trees that
   were registered with :func:`track` are swept at interpreter exit instead.

2. **Targeted kills.** :func:`track` wraps one CLI process. On Windows it assigns the
   process to its own *nested* job (Windows 8+), so :meth:`TrackedTree.kill` can
   ``TerminateJobObject`` everything spawned after tracking. A psutil sweep of the
   descendants snapshotted just before the kill covers what was spawned *before* tracking
   (those stay in the server job only). On POSIX, if the process leads its own process
   group the group is ``SIGKILL``ed, never the server's own group; the psutil sweep covers
   the rest (e.g. a CLI spawned in the server's group, or grandchildren that called
   ``setsid``).

Pure ctypes on Windows (no pywin32). psutil is optional: without it the sweep is skipped
and only the job / process group does the reaping.

Opt-out: ``SCIGENT_PROC_JOB=0`` makes :func:`install_server_job` a no-op (diagnostics only).
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

_OPT_OUT_ENV = "SCIGENT_PROC_JOB"

# --------------------------------------------------------------------------------------------
# Windows Job Object primitives (ctypes)
# --------------------------------------------------------------------------------------------

_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_KILLED_EXIT_CODE = 1

_k32 = None


def _kernel32():
    """kernel32 with explicit argtypes (HANDLE must be pointer-sized on x64/ARM64)."""
    global _k32
    if _k32 is not None:
        return _k32
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.AssignProcessToJobObject.restype = wintypes.BOOL
    k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateJobObject.restype = wintypes.BOOL
    k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    k.IsProcessInJob.restype = wintypes.BOOL
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    k.GetCurrentProcess.argtypes = []
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateProcess.restype = wintypes.BOOL
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.GetExitCodeProcess.restype = wintypes.BOOL
    k.GetCurrentProcess.restype = wintypes.HANDLE
    _k32 = k
    return k


def _extended_limit_struct():
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("R", "W", "O", "RB", "WB", "OB")]

    class _Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _Basic),
            ("IoInfo", _Io),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    return _Extended


def _create_job(limit_flags: int) -> int:
    """New anonymous, non-inheritable job handle with ``limit_flags``. Raises OSError."""
    import ctypes

    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    if limit_flags:
        info = _extended_limit_struct()()
        info.BasicLimitInformation.LimitFlags = limit_flags
        if not k.SetInformationJobObject(
            job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        ):
            err = ctypes.get_last_error()
            k.CloseHandle(job)
            raise ctypes.WinError(err)
    return job


def _assign_pid(job: int, pid: int) -> None:
    import ctypes

    k = _kernel32()
    handle = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not k.AssignProcessToJobObject(job, handle):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k.CloseHandle(handle)


def process_in_job(pid: int | None = None, job: int | None = None) -> bool:
    """Windows: is ``pid`` (default: this process) in ``job`` (default: any job)?"""
    if not IS_WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    own = pid is None or pid == os.getpid()
    handle = k.GetCurrentProcess() if own else k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        result = wintypes.BOOL()
        if not k.IsProcessInJob(handle, job, ctypes.byref(result)):
            return False
        return bool(result.value)
    finally:
        if not own:
            k.CloseHandle(handle)


# --------------------------------------------------------------------------------------------
# 1. Server-wide job
# --------------------------------------------------------------------------------------------

_server_job: int | None = None
_server_lock = threading.Lock()


def install_server_job() -> bool:
    """Assign this process to a ``KILL_ON_JOB_CLOSE`` job; call at boot before any spawn.

    Idempotent. Returns True when this process is now in the server job. The handle is held
    for the life of the process on purpose: its implicit close at process exit is what reaps
    the tree. Never raises; failures (e.g. a parent job that forbids nesting on pre-Win8) are
    logged and leave behaviour unchanged.
    """
    global _server_job
    if os.environ.get(_OPT_OUT_ENV, "").strip() == "0":
        log.info("proc_tree: %s=0; server job not installed", _OPT_OUT_ENV)
        return False
    if not IS_WINDOWS:
        return False
    with _server_lock:
        if _server_job is not None:
            return True
        try:
            job = _create_job(_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_BREAKAWAY_OK)
        except OSError as exc:
            log.warning("proc_tree: CreateJobObject failed: %s", exc)
            return False
        try:
            _assign_pid(job, os.getpid())
        except OSError as exc:
            _kernel32().CloseHandle(job)
            log.warning("proc_tree: could not assign server to a kill-on-close job: %s", exc)
            return False
        _server_job = job
        log.debug("proc_tree: server pid %s assigned to kill-on-close job", os.getpid())
        return True


def server_job_installed() -> bool:
    return _server_job is not None


# --------------------------------------------------------------------------------------------
# 2. Targeted tree kills
# --------------------------------------------------------------------------------------------


def _psutil():
    try:
        import psutil
    except ImportError:
        return None
    return psutil


def _snapshot(pid: int) -> list:
    """psutil.Process objects for ``pid`` and its live descendants (empty without psutil).

    psutil.Process records create_time, so a later ``kill()`` on a reused pid is refused.
    """
    psutil = _psutil()
    if psutil is None:
        return []
    try:
        root = psutil.Process(pid)
        return [root, *root.children(recursive=True)]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []


def _sweep(procs: list, timeout_s: float) -> list[int]:
    """Hard-kill every still-running process in ``procs``; returns pids that survived."""
    psutil = _psutil()
    if psutil is None or not procs:
        return []
    for p in procs:
        try:
            if p.is_running():
                p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=timeout_s)
    return [p.pid for p in alive]


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    psutil = _psutil()
    if psutil is not None:
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        k = _kernel32()
        handle = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not k.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass
class KillResult:
    root_pid: int
    killed: list[int] = field(default_factory=list)  # pids seen before the kill
    survivors: list[int] = field(default_factory=list)
    used_job: bool = False
    used_group: bool = False

    @property
    def ok(self) -> bool:
        return not self.survivors


@dataclass
class TrackedTree:
    """One process tree we may need to kill on its own (a hung or crashed CLI)."""

    pid: int
    job: int | None = None  # Windows nested job handle
    pgid: int | None = None  # POSIX process group the root leads (never ours)
    _closed: bool = False

    def kill(self, timeout_s: float = 5.0) -> KillResult:
        """Kill the root and every descendant; idempotent. Never raises."""
        result = KillResult(root_pid=self.pid)
        procs = _snapshot(self.pid)
        result.killed = [p.pid for p in procs]
        if IS_WINDOWS and self.job is not None and not self._closed:
            result.used_job = bool(_kernel32().TerminateJobObject(self.job, _KILLED_EXIT_CODE))
        elif not IS_WINDOWS and self.pgid is not None and not self._closed:
            try:
                os.killpg(self.pgid, signal.SIGKILL)
                result.used_group = True
            except (ProcessLookupError, PermissionError):
                pass
        if not procs and not result.used_job and not result.used_group:
            # No psutil and no job/group: kill the root at least.
            _kill_pid(self.pid)
        result.survivors = _sweep(procs, timeout_s)
        if not procs and _pid_alive(self.pid):
            deadline = time.monotonic() + timeout_s
            while _pid_alive(self.pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            if _pid_alive(self.pid):
                result.survivors.append(self.pid)
        self.close()
        _untrack(self)
        log.info(
            "proc_tree: killed tree of pid %s (%d procs, job=%s, group=%s, survivors=%s)",
            self.pid, len(result.killed), result.used_job, result.used_group, result.survivors,
        )  # fmt: skip
        return result

    def close(self) -> None:
        """Release the nested job handle without killing anything."""
        if self._closed:
            return
        self._closed = True
        if IS_WINDOWS and self.job is not None:
            _kernel32().CloseHandle(self.job)
        _untrack(self)


def _kill_pid(pid: int) -> None:
    if IS_WINDOWS:
        k = _kernel32()
        handle = k.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if handle:
            k.TerminateProcess(handle, _KILLED_EXIT_CODE)
            k.CloseHandle(handle)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


_tracked_objs: dict[int, TrackedTree] = {}  # POSIX only: live trackers, swept at exit
_tracked_lock = threading.Lock()
_atexit_registered = False


def _untrack(tree: TrackedTree) -> None:
    with _tracked_lock:
        _tracked_objs.pop(id(tree), None)


def _sweep_tracked_at_exit() -> None:
    with _tracked_lock:
        trees = list(_tracked_objs.values())
    for tree in trees:
        try:
            tree.kill(timeout_s=1.0)
        except Exception:  # noqa: BLE001 — best effort at interpreter exit
            pass


def track(pid: int) -> TrackedTree:
    """Start tracking ``pid`` (a CLI we spawned) for a later targeted :meth:`TrackedTree.kill`.

    Call it as soon as the pid is known. Never raises: if the nested job or the group cannot
    be used, the returned tracker still kills by psutil sweep.
    """
    global _atexit_registered
    tree = TrackedTree(pid=pid)
    if IS_WINDOWS:
        try:
            job = _create_job(0)
        except OSError as exc:
            log.warning("proc_tree: nested job for pid %s unavailable: %s", pid, exc)
        else:
            try:
                _assign_pid(job, pid)
                tree.job = job
            except OSError as exc:
                _kernel32().CloseHandle(job)
                log.warning("proc_tree: could not assign pid %s to a nested job: %s", pid, exc)
    else:
        try:
            pgid = os.getpgid(pid)
        except (ProcessLookupError, PermissionError, OSError):
            pgid = None
        if pgid is not None and pgid == pid and pgid != os.getpgrp():
            tree.pgid = pgid
        with _tracked_lock:
            _tracked_objs[id(tree)] = tree
            if not _atexit_registered:
                atexit.register(_sweep_tracked_at_exit)
                _atexit_registered = True
    return tree


def kill_tree(pid: int, timeout_s: float = 5.0) -> KillResult:
    """One-shot targeted kill of ``pid`` and its descendants (no prior :func:`track`)."""
    return track(pid).kill(timeout_s=timeout_s)


def new_group_popen_kwargs() -> dict:
    """Popen kwargs that let :func:`track` kill a child by process group on POSIX."""
    return {} if IS_WINDOWS else {"start_new_session": True}
