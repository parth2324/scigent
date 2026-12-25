"""Cross-platform child-process helpers: spawn detached from the console, liveness, stop."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from scigent_launcher.paths import IS_WINDOWS

log = logging.getLogger("scigent_launcher")

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def spawn(
    argv: Sequence[str | os.PathLike[str]],
    *,
    log_path: Path,
    env: Mapping[str, str],
    cwd: Path | None = None,
) -> subprocess.Popen:
    """Start a long-lived child with stdout+stderr appended to ``log_path``.

    The child gets its own process group / session so a terminal Ctrl-C reaches only the
    launcher, which then stops children in reverse boot order (instead of every process racing).
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logfile = open(log_path, "ab", buffering=0)  # noqa: SIM115 — handle lives as long as the child
    kwargs: dict = {"stdout": logfile, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "env": dict(env)}
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if IS_WINDOWS:
        kwargs["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    log.debug("spawn: %s (log: %s)", " ".join(map(str, argv)), log_path)
    proc = subprocess.Popen([str(a) for a in argv], **kwargs)
    proc._scigent_logfile = logfile  # type: ignore[attr-defined]  # closed in stop()
    return proc


def run_logged(
    argv: Sequence[str | os.PathLike[str]],
    *,
    log_path: Path,
    env: Mapping[str, str],
    cwd: Path | None = None,
    timeout: float | None = None,
) -> int:
    """Run a short-lived child to completion, output appended to ``log_path``; returns exit code."""
    proc = spawn(argv, log_path=log_path, env=env, cwd=cwd)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop(proc, name=str(argv[0]), grace_s=5)
        raise
    finally:
        _close_log(proc)


def _close_log(proc: subprocess.Popen) -> None:
    handle = getattr(proc, "_scigent_logfile", None)
    if handle is not None:
        handle.close()


def stop(proc: subprocess.Popen, *, name: str, grace_s: float, soft_signal: int | None = None) -> None:
    """Graceful stop, then hard kill after ``grace_s``.

    POSIX: ``soft_signal`` (default SIGTERM). Windows has no SIGTERM for console-less children, so
    the soft step is skipped there unless the caller already asked the child to stop some other way
    (e.g. ``pg_ctl stop``); see OPEN_QUESTIONS.md "Required app changes".
    """
    if proc.poll() is None:
        if not IS_WINDOWS:
            try:
                proc.send_signal(soft_signal if soft_signal is not None else signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            log.warning("%s did not stop within %.0fs; killing", name, grace_s)
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log.error("%s (pid %s) survived kill", name, proc.pid)
    _close_log(proc)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        # os.kill(pid, 0) would TerminateProcess on Windows; query the handle instead.
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tail(path: Path, lines: int = 30) -> str:
    try:
        data = path.read_bytes()[-16384:].decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-lines:])
