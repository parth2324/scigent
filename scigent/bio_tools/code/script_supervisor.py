"""Policy and supervision for killable driver-local authored scripts."""

from __future__ import annotations

import json
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from scigent.config import ScigentConfig
from scigent.state.db import StateDB, get_state_db

# The supervisor is POSIX-only today: process groups (os.killpg/getpgid), pass_fds, select() on
# pipes, /proc and cgroup v2 accounting, and resource rlimits. On Windows the module must still
# IMPORT (the gateway imports it at startup), and run_script refuses with a stable error instead.
LOCAL_SCRIPTS_SUPPORTED = os.name == "posix"
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _posix_killpg(pgid: int, sig: int) -> None:
    killpg = getattr(os, "killpg", None)
    if killpg is None:
        raise ProcessLookupError(f"process groups are not supported on {sys.platform}")
    killpg(pgid, sig)

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
_LOG_TAIL_BYTES = 16 * 1024
_ARTIFACT_LIMIT = 200
_ARTIFACT_MAX_DEPTH = 8
_READY_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class LocalScriptLimits:
    timeout_seconds: int
    max_rss_mb: int


class LocalScriptPolicyError(ValueError):
    """Stable refusal raised when a caller requests more authority than the operator."""

    def __init__(self, *, field: str, requested: Any, ceiling: int, reason: str | None = None) -> None:
        self.error = "policy_limit_exceeded"
        self.field = field
        self.requested = requested
        self.ceiling = ceiling
        detail = reason or f"requested {field}={requested!r} exceeds operator ceiling {ceiling}"
        self.detail = detail[:500]
        super().__init__(self.detail)

    def as_result(self) -> dict[str, object]:
        return {
            "ok": False,
            "error": self.error,
            "field": self.field,
            "requested": self.requested,
            "operator_ceiling": self.ceiling,
            "detail": self.detail,
        }


class LocalScriptLaunchError(RuntimeError):
    """Stable launch/admission refusal."""

    def __init__(self, error: str, detail: str) -> None:
        self.error = error
        self.detail = (detail or error)[:500]
        super().__init__(self.detail)

    def as_result(self) -> dict[str, object]:
        return {"ok": False, "error": self.error, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    pid: int
    pgid: int
    boot_id: str
    start_ticks: int


def same_process_identity(expected: ProcessIdentity, actual: ProcessIdentity | None) -> bool:
    return actual is not None and expected == actual


def fallback_rlimit_as_bytes(max_rss_mb: int) -> int:
    """Virtual-address guard with headroom; aggregate RSS is enforced by sampling.

    RLIMIT_AS cannot equal the RSS ceiling: Python, shared libraries, mmap-backed
    files, and allocator arenas all consume address space without equivalent RSS.
    """
    rss_bytes = max_rss_mb * _MIB
    return rss_bytes + max(512 * _MIB, rss_bytes // 2)


def select_memory_backend(
    config: ScigentConfig,
    *,
    platform: str | None = None,
    proc_root: Path = Path("/proc"),
) -> str:
    platform = platform or sys.platform
    cgroup_root = config.local_script_cgroup_root
    if cgroup_root is not None:
        root = Path(cgroup_root)
        if (
            platform.startswith("linux")
            and root.is_dir()
            and (root / "cgroup.controllers").is_file()
            and (root / "cgroup.procs").exists()
            and os.access(root, os.W_OK)
        ):
            return "cgroup_v2"
        raise LocalScriptLaunchError(
            "resource_control_unavailable",
            f"configured delegated cgroup v2 root is absent or not writable: {root}",
        )
    if platform.startswith("linux") and (proc_root / "self" / "stat").is_file():
        try:
            import resource

            resource.RLIMIT_AS
        except (ImportError, AttributeError):
            pass
        else:
            return "proc_rlimit"
    raise LocalScriptLaunchError(
        "resource_control_unavailable",
        "no enforcing cgroup v2 or Linux /proc+RLIMIT_AS backend is available",
    )


def classify_local_script_terminal(
    *,
    stop_requested: bool,
    timed_out: bool,
    memory_limited: bool,
    returncode: int | None,
) -> str:
    if stop_requested:
        return "stopped"
    if timed_out:
        return "timed_out"
    if memory_limited:
        return "memory_limited"
    return "succeeded" if returncode == 0 else "failed"


def terminate_process_group(
    pgid: int,
    *,
    stop_grace_s: float,
    group_members: Callable[[int], set[int]],
    signal_group: Callable[[int, int], None] = _posix_killpg,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
) -> None:
    """TERM then KILL a process group, never holding caller registry locks."""
    if not group_members(pgid):
        return
    try:
        signal_group(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = monotonic() + stop_grace_s
    while group_members(pgid) and monotonic() < deadline:
        wait(0.02)
    if not group_members(pgid):
        return
    try:
        signal_group(pgid, _SIGKILL)
    except ProcessLookupError:
        return
    deadline = monotonic() + 2.0
    while group_members(pgid) and monotonic() < deadline:
        wait(0.02)


def tail_file(path: Path, *, limit: int = _LOG_TAIL_BYTES) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            data = handle.read(limit)
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


def build_artifact_manifest(output_dir: Path) -> dict[str, object]:
    """Inventory only the run-scoped output directory with explicit bounds."""
    entries: list[dict[str, object]] = []
    truncated = False

    def visit(directory: Path, relative: Path, depth: int) -> None:
        nonlocal truncated
        if truncated or depth > _ARTIFACT_MAX_DEPTH:
            truncated = True
            return
        try:
            children = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            return
        for child in children:
            if len(entries) >= _ARTIFACT_LIMIT:
                truncated = True
                return
            rel = relative / child.name
            try:
                if child.is_symlink():
                    continue
                if child.is_dir(follow_symlinks=False):
                    visit(Path(child.path), rel, depth + 1)
                elif child.is_file(follow_symlinks=False):
                    entries.append({"path": rel.as_posix(), "size": child.stat(follow_symlinks=False).st_size})
            except OSError:
                continue

    visit(output_dir, Path(), 0)
    return {"entries": entries, "truncated": truncated}


def _parse_proc_stat(raw: str) -> tuple[str, int, int]:
    close = raw.rfind(")")
    if close < 0:
        raise ValueError("malformed /proc stat")
    fields = raw[close + 2 :].split()
    return fields[0], int(fields[2]), int(fields[19])


def read_process_identity(pid: int, *, proc_root: Path = Path("/proc")) -> ProcessIdentity | None:
    try:
        boot_id = (proc_root / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
        _state, pgid, start_ticks = _parse_proc_stat((proc_root / str(pid) / "stat").read_text())
    except (OSError, ValueError, IndexError):
        return None
    return ProcessIdentity(pid=pid, pgid=pgid, boot_id=boot_id, start_ticks=start_ticks)


class _MemoryController(Protocol):
    backend: str
    rlimit_as_bytes: int | None

    def prepare(self) -> str | None: ...

    def attach(self, pid: int) -> None: ...

    def group_members(self, pgid: int) -> set[int]: ...

    def memory_limited(self, pgid: int) -> bool: ...

    def signal_group(self, pgid: int, sig: int) -> None: ...

    def cleanup(self) -> None: ...


class _ProcRlimitController:
    backend = "proc_rlimit"

    def __init__(self, *, max_rss_mb: int, proc_root: Path = Path("/proc")) -> None:
        self._proc_root = proc_root
        self._max_rss_bytes = max_rss_mb * _MIB
        self.rlimit_as_bytes = fallback_rlimit_as_bytes(max_rss_mb)

    def prepare(self) -> None:
        return None

    def attach(self, pid: int) -> None:
        return None

    def group_members(self, pgid: int) -> set[int]:
        members: set[int] = set()
        for entry in self._proc_root.iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                state, member_pgid, _ticks = _parse_proc_stat((entry / "stat").read_text())
            except (OSError, ValueError, IndexError):
                continue
            if member_pgid == pgid and state != "Z":
                members.add(int(entry.name))
        return members

    def memory_limited(self, pgid: int) -> bool:
        pages = 0
        for pid in self.group_members(pgid):
            try:
                resident_pages = int((self._proc_root / str(pid) / "statm").read_text().split()[1])
            except (OSError, ValueError, IndexError):
                continue
            pages += resident_pages
        return pages * os.sysconf("SC_PAGE_SIZE") > self._max_rss_bytes

    def signal_group(self, pgid: int, sig: int) -> None:
        _posix_killpg(pgid, sig)

    def cleanup(self) -> None:
        return None


class _CgroupV2Controller:
    backend = "cgroup_v2"
    rlimit_as_bytes = None

    def __init__(self, *, root: Path, run_id: str, max_rss_mb: int) -> None:
        self._path = root / run_id
        self._max_bytes = max_rss_mb * _MIB
        self._oom_baseline = 0
        self._last_members: set[int] = set()

    def prepare(self) -> str:
        try:
            self._path.mkdir(mode=0o700)
            (self._path / "memory.max").write_text(str(self._max_bytes))
            swap = self._path / "memory.swap.max"
            if swap.exists():
                swap.write_text("0")
            self._oom_baseline = self._oom_kills()
        except OSError as exc:
            raise LocalScriptLaunchError(
                "resource_control_unavailable", f"could not create enforcing run cgroup: {exc}"
            ) from None
        return str(self._path)

    def attach(self, pid: int) -> None:
        try:
            (self._path / "cgroup.procs").write_text(str(pid))
        except OSError as exc:
            raise LocalScriptLaunchError("launch_failed", f"could not attach child to run cgroup: {exc}") from None
        self._last_members = {pid}

    def _oom_kills(self) -> int:
        try:
            values = {
                fields[0]: int(fields[1])
                for line in (self._path / "memory.events").read_text().splitlines()
                if len(fields := line.split()) == 2
            }
        except (OSError, ValueError) as exc:
            raise LocalScriptLaunchError(
                "resource_control_unavailable", f"could not read enforcing cgroup memory events: {exc}"
            ) from None
        return values.get("oom_kill", 0)

    def group_members(self, pgid: int) -> set[int]:
        try:
            members = {int(value) for value in (self._path / "cgroup.procs").read_text().split()}
        except (OSError, ValueError):
            # A control-file fault cannot prove the group is empty. Retaining the last
            # membership keeps capacity and delivery closed until enforcement is readable.
            return set(self._last_members)
        self._last_members = members
        return members

    def memory_limited(self, pgid: int) -> bool:
        return self._oom_kills() > self._oom_baseline

    def signal_group(self, pgid: int, sig: int) -> None:
        if sig == _SIGKILL and (self._path / "cgroup.kill").exists():
            (self._path / "cgroup.kill").write_text("1")
        else:
            _posix_killpg(pgid, sig)

    def cleanup(self) -> None:
        try:
            if not self.group_members(0):
                self._path.rmdir()
        except OSError:
            logger.warning("local-script cgroup cleanup deferred path=%s", self._path, exc_info=True)


@dataclass(slots=True)
class _TrackedRun:
    run_id: str
    session_id: str
    process: subprocess.Popen[bytes]
    identity: ProcessIdentity
    controller: _MemoryController
    stop_event: threading.Event
    limits: LocalScriptLimits
    run_dir: Path
    output_dir: Path
    stdout_path: Path
    stderr_path: Path
    started_monotonic: float
    termination_reason: str | None = None
    term_sent_at: float | None = None
    kill_sent: bool = False
    memory_observed: bool = False
    timeout_observed: bool = False


class LocalScriptSupervisor:
    """One-process supervisor for start-gated authored-script process groups."""

    def __init__(
        self,
        *,
        config: ScigentConfig,
        state_db: StateDB | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        controller_factory: Callable[[str, LocalScriptLimits], _MemoryController] | None = None,
        identity_reader: Callable[[int], ProcessIdentity | None] = read_process_identity,
    ) -> None:
        self.config = config
        self._state_db = state_db or get_state_db(config)
        self._monotonic = monotonic
        self._controller_factory = controller_factory or self._default_controller
        self._identity_reader = identity_reader
        self._lock = threading.Lock()
        self._tracked: dict[str, _TrackedRun] = {}
        self._reserved: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = "new"

    def _default_controller(self, run_id: str, limits: LocalScriptLimits) -> _MemoryController:
        backend = select_memory_backend(self.config)
        if backend == "cgroup_v2":
            assert self.config.local_script_cgroup_root is not None
            return _CgroupV2Controller(
                root=Path(self.config.local_script_cgroup_root), run_id=run_id, max_rss_mb=limits.max_rss_mb
            )
        return _ProcRlimitController(max_rss_mb=limits.max_rss_mb)

    def start(self) -> None:
        if not LOCAL_SCRIPTS_SUPPORTED:
            # Stay in "new": stop() is then a no-op and submit() refuses with a stable error.
            logger.info("local script supervisor disabled: run_script is POSIX-only (platform %s)", sys.platform)
            return
        with self._lock:
            if self._state == "healthy":
                return
            if self._state not in {"new", "stopped"}:
                raise LocalScriptLaunchError("resource_control_unavailable", f"supervisor is {self._state}")
            self._state = "starting"
            self._stop.clear()
        try:
            self._reconcile()
        except Exception:
            with self._lock:
                self._state = "unhealthy"
            raise
        with self._lock:
            self._state = "healthy"
            self._thread = threading.Thread(target=self._run, name="local-script-supervisor", daemon=True)
            self._thread.start()

    def _claim_capacity(self, session_id: str, run_id: str) -> None:
        with self._lock:
            if self._state != "healthy":
                raise LocalScriptLaunchError("resource_control_unavailable", f"supervisor is {self._state}")
            owners = list(self._reserved.values()) + [run.session_id for run in self._tracked.values()]
            if owners.count(session_id) >= self.config.local_script_max_per_session:
                raise LocalScriptLaunchError(
                    "local_script_session_busy", "this session already has its maximum local scripts in flight"
                )
            if len(owners) >= self.config.local_script_max_global:
                raise LocalScriptLaunchError(
                    "local_script_capacity_exhausted", "the driver local-script capacity is exhausted"
                )
            self._reserved[run_id] = session_id

    def submit(
        self,
        *,
        session_id: str,
        session_root: Path,
        python_file: str,
        source_bytes: bytes,
        timeout_seconds: int | None = None,
        max_rss_mb: int | None = None,
    ) -> dict[str, object]:
        limits = resolve_local_script_limits(config=self.config, timeout_seconds=timeout_seconds, max_rss_mb=max_rss_mb)
        if not LOCAL_SCRIPTS_SUPPORTED:
            raise LocalScriptLaunchError(
                "local_script_unsupported_platform",
                f"run_script is not available on {sys.platform} yet (POSIX-only process supervision); "
                "use run_python for in-sandbox analysis instead",
            )
        if self._state == "new":
            self.start()
        run_id = f"lsr_{uuid.uuid4().hex}"
        self._claim_capacity(session_id, run_id)
        process: subprocess.Popen[bytes] | None = None
        controller: _MemoryController | None = None
        registered = False
        row_reserved = False
        run_dir = session_root / ".run_script" / run_id
        output_dir = run_dir / "output"
        stdout_path = run_dir / "stdout.log"
        stderr_path = run_dir / "stderr.log"
        staged_path = run_dir / "source.py"
        start_w = ready_r = -1
        try:
            controller = self._controller_factory(run_id, limits)
            cgroup_path = controller.prepare()
            run_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            run_dir.mkdir(mode=0o700)
            output_dir.mkdir(mode=0o700)
            from scigent.bio_tools.code.script_preflight import stage_inspected_source

            stage_inspected_source(source_bytes, staged_path)
            stdout_fd = os.open(stdout_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            stderr_fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self._state_db.reserve_local_script_run(
                run_id=run_id,
                session_id=session_id,
                source_display_path=python_file,
                effective_timeout_s=limits.timeout_seconds,
                effective_max_rss_mb=limits.max_rss_mb,
                memory_backend=controller.backend,
                run_dir=str(run_dir),
                output_dir=str(output_dir),
                stdout_path=str(stdout_path),
                stderr_path=str(stderr_path),
                staged_source_path=str(staged_path),
            )
            row_reserved = True
            start_r, start_w = os.pipe()
            ready_r, ready_w = os.pipe()
            env = os.environ.copy()
            env.update(
                {
                    "ARTIFACT_DIR": str(output_dir),
                    "OUTPUT_DIR": str(output_dir),
                    "PYTHONUNBUFFERED": "1",
                    "SCIGENT_LOCAL_SCRIPT_RUN_ID": run_id,
                }
            )
            if controller.rlimit_as_bytes is not None:
                env["SCIGENT_LOCAL_SCRIPT_RLIMIT_AS_BYTES"] = str(controller.rlimit_as_bytes)
            else:
                env.pop("SCIGENT_LOCAL_SCRIPT_RLIMIT_AS_BYTES", None)
            try:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "scigent.bio_tools.code.script_child",
                        "--run-id",
                        run_id,
                        "--source",
                        str(staged_path),
                        "--start-fd",
                        str(start_r),
                        "--ready-fd",
                        str(ready_w),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_fd,
                    stderr=stderr_fd,
                    cwd=session_root,
                    env=env,
                    start_new_session=True,
                    pass_fds=(start_r, ready_w),
                    close_fds=True,
                )
            finally:
                os.close(stdout_fd)
                os.close(stderr_fd)
                os.close(start_r)
                os.close(ready_w)
            readable, _, _ = select.select([ready_r], [], [], _READY_TIMEOUT_S)
            if not readable or os.read(ready_r, 1) != b"R":
                raise LocalScriptLaunchError("launch_failed", "child bootstrap did not arm resources in time")
            controller.attach(process.pid)
            identity = self._identity_reader(process.pid)
            if identity is None:
                raise LocalScriptLaunchError("launch_failed", "could not persist Linux process identity")
            if not self._state_db.attach_local_script_identity(
                run_id,
                pid=identity.pid,
                pgid=identity.pgid,
                boot_id=identity.boot_id,
                leader_start_ticks=identity.start_ticks,
                cgroup_path=cgroup_path,
            ):
                raise LocalScriptLaunchError("launch_failed", "durable process identity attach was refused")
            stop_event = threading.Event()
            from scigent.delegation.stop_registry import register_resource

            register_resource(session_id, run_id, stop_event)
            registered = True
            tracked = _TrackedRun(
                run_id=run_id,
                session_id=session_id,
                process=process,
                identity=identity,
                controller=controller,
                stop_event=stop_event,
                limits=limits,
                run_dir=run_dir,
                output_dir=output_dir,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                started_monotonic=self._monotonic(),
            )
            with self._lock:
                self._reserved.pop(run_id, None)
                self._tracked[run_id] = tracked
            current = self._state_db.get_local_script_run(run_id)
            if stop_event.is_set() or (current and current.get("stop_requested_at")):
                raise LocalScriptLaunchError("launch_failed", "stop raced local-script launch")
            self._release_start_gate(start_w)
            start_w = -1
            return {
                "ok": True,
                "kind": "local_script",
                "run_id": run_id,
                "status": "running",
                "artifact_dir": str(output_dir),
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "effective_limits": {
                    "timeout_seconds": limits.timeout_seconds,
                    "max_rss_mb": limits.max_rss_mb,
                    "memory_backend": controller.backend,
                },
            }
        except Exception as exc:
            if process is not None:
                self._kill_launch_failure(process, controller)
            if row_reserved:
                try:
                    self._state_db.finish_local_script_run(
                        run_id,
                        status="launch_failed",
                        exit_code=process.returncode if process else None,
                        terminating_signal=None,
                        error=str(exc),
                        stdout_tail=tail_file(stdout_path),
                        stderr_tail=tail_file(stderr_path),
                        artifact_manifest=json.dumps(build_artifact_manifest(output_dir)),
                    )
                except Exception:
                    logger.exception("local-script launch failure could not be finalized run_id=%s", run_id)
            if registered:
                from scigent.delegation.stop_registry import unregister_resource

                unregister_resource(session_id, run_id, stop_event)  # type: ignore[possibly-undefined]
            if controller is not None:
                controller.cleanup()
            with self._lock:
                self._reserved.pop(run_id, None)
                self._tracked.pop(run_id, None)
            if isinstance(exc, (LocalScriptLaunchError, LocalScriptPolicyError)):
                raise
            raise LocalScriptLaunchError("launch_failed", f"local script launch failed: {exc}") from None
        finally:
            for fd in (start_w, ready_r):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def _release_start_gate(self, start_fd: int) -> None:
        os.write(start_fd, b"S")
        os.close(start_fd)

    def _kill_launch_failure(self, process: subprocess.Popen[bytes], controller: _MemoryController | None) -> None:
        try:
            pgid = os.getpgid(process.pid)
        except ProcessLookupError:
            process.wait(timeout=2)
            return
        member_reader = controller.group_members if controller is not None else lambda candidate: {process.pid}
        signaller = controller.signal_group if controller is not None else _posix_killpg
        terminate_process_group(
            pgid,
            stop_grace_s=min(1, self.config.local_script_stop_grace_s),
            group_members=member_reader,
            signal_group=signaller,
        )
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)

    def request_stop(self, run_id: str) -> bool:
        durable = self._state_db.request_local_script_stop(run_id)
        from scigent.delegation.stop_registry import request_resource_stop

        return request_resource_stop(run_id) or durable

    def _run(self) -> None:
        while not self._stop.wait(0.1):
            try:
                self._tick()
            except Exception:  # noqa: BLE001 - an unrecoverable loop error makes admission fail closed
                logger.exception("local-script monitor loop failed")
                with self._lock:
                    self._state = "unhealthy"
                return

    def _tick(self) -> None:
        with self._lock:
            tracked = list(self._tracked.values())
        for run in tracked:
            try:
                self._process_run(run)
            except Exception:  # noqa: BLE001 - quarantine one row; keep monitoring its siblings
                logger.exception("local-script monitor row failed run_id=%s", run.run_id)

    def _process_run(self, run: _TrackedRun) -> None:
        now = self._monotonic()
        run.timeout_observed = run.timeout_observed or now - run.started_monotonic >= run.limits.timeout_seconds
        run.memory_observed = run.memory_observed or run.controller.memory_limited(run.identity.pgid)
        stopped = run.stop_event.is_set()
        returncode = run.process.poll()
        members = run.controller.group_members(run.identity.pgid)
        if stopped:
            run.termination_reason = "stopped"
        elif run.timeout_observed:
            run.termination_reason = "timed_out"
        elif run.memory_observed:
            run.termination_reason = "memory_limited"
        elif returncode is not None and members:
            run.termination_reason = "succeeded" if returncode == 0 else "failed"
        if run.termination_reason is not None and members:
            if run.term_sent_at is None:
                try:
                    run.controller.signal_group(run.identity.pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                run.term_sent_at = now
            elif not run.kill_sent and now - run.term_sent_at >= self.config.local_script_stop_grace_s:
                try:
                    run.controller.signal_group(run.identity.pgid, _SIGKILL)
                except ProcessLookupError:
                    pass
                run.kill_sent = True
            return
        if members or returncode is None:
            return
        status = classify_local_script_terminal(
            stop_requested=stopped,
            timed_out=run.timeout_observed,
            memory_limited=run.memory_observed,
            returncode=returncode,
        )
        self._finalize(run, status=status, returncode=returncode)

    def _finalize(self, run: _TrackedRun, *, status: str, returncode: int | None) -> None:
        error = None if status == "succeeded" else f"local script terminated with status {status}"
        manifest = build_artifact_manifest(run.output_dir)
        won = self._state_db.finish_local_script_run(
            run.run_id,
            status=status,
            exit_code=returncode if returncode is not None and returncode >= 0 else None,
            terminating_signal=-returncode if returncode is not None and returncode < 0 else None,
            error=error,
            stdout_tail=tail_file(run.stdout_path),
            stderr_tail=tail_file(run.stderr_path),
            artifact_manifest=json.dumps(manifest, sort_keys=True),
        )
        if not won:
            current = self._state_db.get_local_script_run(run.run_id)
            if current is None or current.get("status") in {"launching", "running", "stop_requested"}:
                return
        from scigent.delegation.stop_registry import unregister_resource

        unregister_resource(run.session_id, run.run_id, run.stop_event)
        run.controller.cleanup()
        with self._lock:
            self._tracked.pop(run.run_id, None)
        row = self._state_db.get_local_script_run(run.run_id)
        if row is not None:
            self._publish_completion(row)

    def _publish_completion(self, row: dict[str, Any]) -> None:
        from scigent.tools.host_background import HOST_TOOL_FINISHED

        HOST_TOOL_FINISHED.publish(local_script_completion_event(row))

    def _reconcile(self) -> None:
        for row in self._state_db.list_nonterminal_local_script_runs():
            pid = row.get("pid")
            if not pid:
                self._state_db.finish_local_script_run(
                    row["run_id"],
                    status="launch_failed",
                    exit_code=None,
                    terminating_signal=None,
                    error="launch reservation had no durable process identity",
                    stdout_tail=tail_file(Path(row["stdout_path"])),
                    stderr_tail=tail_file(Path(row["stderr_path"])),
                    artifact_manifest=json.dumps(build_artifact_manifest(Path(row["output_dir"]))),
                )
                continue
            expected = ProcessIdentity(
                pid=int(pid),
                pgid=int(row["pgid"]),
                boot_id=str(row["boot_id"]),
                start_ticks=int(row["leader_start_ticks"]),
            )
            actual = read_process_identity(expected.pid)
            if same_process_identity(expected, actual):
                controller = self._controller_for_recovery(row)
                terminate_process_group(
                    expected.pgid,
                    stop_grace_s=self.config.local_script_stop_grace_s,
                    group_members=controller.group_members,
                    signal_group=controller.signal_group,
                )
                status = "orphan_reaped"
                error = "identity-verified orphan was terminated during recovery"
            else:
                status = "outcome_unknown_after_restart"
                error = "stored PID identity no longer matches; unrelated process was not signalled"
            self._state_db.finish_local_script_run(
                row["run_id"],
                status=status,
                exit_code=None,
                terminating_signal=None,
                error=error,
                stdout_tail=tail_file(Path(row["stdout_path"])),
                stderr_tail=tail_file(Path(row["stderr_path"])),
                artifact_manifest=json.dumps(build_artifact_manifest(Path(row["output_dir"]))),
            )
        for row in self._state_db.list_terminal_undelivered_local_script_runs():
            self._publish_completion(row)

    def _controller_for_recovery(self, row: dict[str, Any]) -> _MemoryController:
        if row.get("memory_backend") == "cgroup_v2" and row.get("cgroup_path"):
            controller = _CgroupV2Controller.__new__(_CgroupV2Controller)
            controller._path = Path(row["cgroup_path"])
            controller._max_bytes = int(row["effective_max_rss_mb"]) * _MIB
            controller._oom_baseline = 0
            controller._last_members = {int(row["pid"])} if row.get("pid") else set()
            return controller
        return _ProcRlimitController(max_rss_mb=int(row["effective_max_rss_mb"]))

    def stop(self, *, timeout: float = 30.0) -> None:
        with self._lock:
            if self._state in {"new", "stopped"}:
                self._state = "stopped"
                return
            self._state = "shutting_down"
            runs = list(self._tracked.values())
            thread = self._thread
        for run in runs:
            run.stop_event.set()
            self._state_db.request_local_script_stop(run.run_id)
        self._stop.set()
        if thread is not None:
            thread.join(timeout=timeout)
        deadline = self._monotonic() + timeout
        while self._tracked and self._monotonic() < deadline:
            self._tick()
            time.sleep(0.02)
        with self._lock:
            remaining = list(self._tracked.values())
        for run in remaining:
            terminate_process_group(
                run.identity.pgid,
                stop_grace_s=0,
                group_members=run.controller.group_members,
                signal_group=run.controller.signal_group,
            )
            self._process_run(run)
        with self._lock:
            self._state = "stopped"


def local_script_completion_event(row: dict[str, Any]) -> Any:
    """Rebuild the stable completion event from one durable terminal row."""
    from scigent.tools.host_background import HostToolFinishedEvent

    try:
        manifest = json.loads(row.get("artifact_manifest") or "{}")
    except (TypeError, json.JSONDecodeError):
        manifest = {"entries": [], "truncated": True}
    result = {
        "ok": row.get("status") == "succeeded",
        "kind": "local_script",
        "run_id": row["run_id"],
        "status": row["status"],
        "exit_code": row.get("exit_code"),
        "terminating_signal": row.get("terminating_signal"),
        "artifacts": manifest,
        "artifact_dir": row["output_dir"],
        "stdout_path": row["stdout_path"],
        "stderr_path": row["stderr_path"],
        "stdout_tail": row.get("stdout_tail") or "",
        "stderr_tail": row.get("stderr_tail") or "",
    }
    return HostToolFinishedEvent(
        operation_id=row["run_id"],
        parent_session_id=row["session_id"],
        tool_name="run_script",
        ok=bool(result["ok"]),
        result=result,
        delivery_kind="local_script",
    )


_PROCESS_SUPERVISOR_LOCK = threading.Lock()
_PROCESS_SUPERVISOR: LocalScriptSupervisor | None = None


def get_local_script_supervisor(
    config: ScigentConfig | None = None, state_db: StateDB | None = None
) -> LocalScriptSupervisor:
    global _PROCESS_SUPERVISOR
    with _PROCESS_SUPERVISOR_LOCK:
        if _PROCESS_SUPERVISOR is None or _PROCESS_SUPERVISOR._state == "stopped":
            effective_config = config or ScigentConfig.from_env()
            _PROCESS_SUPERVISOR = LocalScriptSupervisor(config=effective_config, state_db=state_db)
        return _PROCESS_SUPERVISOR


def _resolve_limit(*, field: str, requested: int | None, ceiling: int) -> int:
    if requested is None:
        return ceiling
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        raise LocalScriptPolicyError(
            field=field,
            requested=requested,
            ceiling=ceiling,
            reason=f"requested {field} must be a positive integer no greater than {ceiling}; got {requested!r}",
        )
    if requested > ceiling:
        raise LocalScriptPolicyError(field=field, requested=requested, ceiling=ceiling)
    return requested


def resolve_local_script_limits(
    *,
    config: ScigentConfig,
    timeout_seconds: int | None = None,
    max_rss_mb: int | None = None,
) -> LocalScriptLimits:
    """Resolve caller requests below immutable operator ceilings.

    This function is intentionally repeated at the supervisor admission seam;
    wrappers may pass requests through, but none can pre-resolve or widen them.
    """
    return LocalScriptLimits(
        timeout_seconds=_resolve_limit(
            field="timeout_seconds", requested=timeout_seconds, ceiling=config.local_script_timeout_s
        ),
        max_rss_mb=_resolve_limit(field="max_rss_mb", requested=max_rss_mb, ceiling=config.local_script_max_rss_mb),
    )
