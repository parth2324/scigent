"""One persistent shell driven by the bash daemon (plan 03 3.4, build item DV4).

A :class:`ShellProcess` owns one long-lived ``bash`` (Git Bash on Windows) so a call does not pay
for a fresh shell launch. The pool (DV2) gives each bash worker one of these; the ``contract_bash`` tool
(DV6) formats what :meth:`ShellProcess.run` returns. Nothing here knows about sessions, the barrier
or the RAM semaphore.

Per-call isolation (the framing)
--------------------------------
At spawn the shell gets one function, ``__scg_run``. Each call writes three files in the shell's
private temp dir and sends ONE fixed-format line down the control pipe::

    __scg_run '<envfile>' '<cmdfile>' '<outfile>' '<pwdfile>' <nonce>

* The command and the per-call env (plus the cwd) travel as files, so nothing the model writes is
  ever quoted through the pipe.
* The command runs in a subshell ``( ... )``: ``cd``, ``export``, ``set -e``, traps, functions
  and aliases die with the call, so any shell can serve any caller.
* stdin is ``/dev/null`` (interactive programs get EOF at once); stdout and stderr go to the
  output file, never to the control pipe.
* The positional parameters (which carry the nonce) are cleared before the command runs.
* Completion is a done-line ``__SCG_DONE_<nonce> <rc>`` printed by the PARENT shell on its real
  stdout. The 128-bit nonce is fresh per call; the command's own output cannot reach that pipe.

Timeouts, interrupts and crashes
--------------------------------
On a deadline (exit 124) or an interrupt (exit 130) the whole shell tree is killed through
``proc_tree`` (a nested Job on Windows, the process group on POSIX), MSYS grandchildren included,
and a fresh shell is spawned at once. A shell that dies without a done-line gives
``shell_died``; it is never retried (side effects unknown) and respawns lazily on the next call.

Environment
-----------
The shell's env is :func:`default_shell_env`: the scrubbed worker env with NO credential
(``build_kernel_shell_env``: the model can never ``echo $CLAUDE_CODE_OAUTH_TOKEN``) plus a few fixed
non-interactive settings. Per-call ``env`` entries are additions on top of it.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from scigent.workspace.daemons.shell_discovery import ShellSpec, cached_shell, from_shell_path, to_shell_path
from scigent.workspace.errors import INVALID_PATH, SHELL_DIED, SHELL_UNAVAILABLE

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

#: Exit codes reported for calls the daemon cut short (Claude Code's Bash conventions).
EXIT_TIMEOUT = 124
EXIT_INTERRUPTED = 130

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_OUTPUT_CHARS = 30_000  # ``workspace_bash_output_chars`` (matches the CLI)
SPILL_CAP_BYTES = 10 * 1024 * 1024
DEFAULT_RECYCLE_CALLS = 500  # ``workspace_bash_recycle_calls``
DEFAULT_RECYCLE_RSS = 200 * 1024 * 1024
SPAWN_TIMEOUT_S = 15.0

#: Fixed additions on top of the scrubbed env (plan 03 3.4). ``MSYS_NO_PATHCONV`` is NOT set:
#: callers expect normal MSYS behaviour.
SHELL_ENV_FIXED: Mapping[str, str] = {
    "LANG": "C.UTF-8",
    "PYTHONUNBUFFERED": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
}

ShellStatus = Literal["ok", "timeout", "interrupted", "shell_died", "bad_cwd", "unavailable"]

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DONE_RE = re.compile(rb"^__SCG_DONE_([0-9a-f]{32}) (-?\d+)\s*$")
_READY_PREFIX = b"__SCG_READY_"
_RESERVED_PREFIX = "__scg"

# The function every shell gets at spawn. The bash flavour reads the command file with the
# ``read`` builtin (no fork); POSIX sh falls back to ``cat``. Inside the subshell the env file is
# sourced first (it also sets ``__scg_cwd``), then ``cd``, then the positional parameters (the
# nonce among them) are cleared, then the command is ``eval``'d. The EXIT trap records the final
# working directory for the "[cwd was reset]" note; a command that replaces it simply loses that.
_RUN_FN_TEMPLATE = r"""__scg_run() {
  __scg_c=
  %(read_cmd)s
  (
    __scg_pwdf=$4
    . "$1" || exit 97
    cd -- "$__scg_cwd" || exit 97
    unset __scg_cwd
    trap '{ pwd -W 2>/dev/null || pwd; } >"$__scg_pwdf" 2>/dev/null' EXIT
    set --
    eval "$__scg_c"
  ) </dev/null >"$3" 2>&1
  __scg_rc=$?
  __scg_c=
  printf '\n%%s %%d\n' "__SCG_DONE_$5" "$__scg_rc"
}
"""
_READ_CMD = {
    "bash": "IFS= read -r -d '' __scg_c <\"$2\"",
    "sh": '__scg_c=$(cat -- "$2")',
}


class ShellUnavailable(RuntimeError):
    """No shell could be started (none discovered, spawn failed, or it never became ready)."""


# --------------------------------------------------------------------------------------------
# Environment
# --------------------------------------------------------------------------------------------


def default_shell_env(source_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The complete env a daemon shell is spawned with: scrubbed, credential-free, non-interactive.

    ``build_kernel_shell_env`` is :func:`~scigent.model.providers.worker_env.build_worker_env`'s
    allowlist with every credential blanked; unlisted names are shadowed to ``''``.
    """
    from scigent.model.providers.worker_env import build_kernel_shell_env  # lazy: keeps this leaf light

    env = build_kernel_shell_env(source_env)
    env.update(SHELL_ENV_FIXED)
    return env


def _sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def validate_call_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Check per-call env additions; raises ``ValueError`` on a bad name or a NUL in a value."""
    out: dict[str, str] = {}
    for name, value in (env or {}).items():
        if not isinstance(name, str) or not _ENV_NAME_RE.match(name):
            raise ValueError(f"invalid environment variable name: {name!r}")
        if name.lower().startswith(_RESERVED_PREFIX):
            raise ValueError(f"reserved environment variable name: {name!r}")
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError(f"invalid value for environment variable {name!r}")
        out[name] = value
    return out


# --------------------------------------------------------------------------------------------
# Call / result
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ShellCall:
    """One command. ``cwd`` is a native absolute path; ``env`` are additions to the base env."""

    command: str
    cwd: str
    timeout_s: float = DEFAULT_TIMEOUT_S
    env: Mapping[str, str] | None = None
    output_chars: int = DEFAULT_OUTPUT_CHARS
    spill_path: str | None = None  # where the full log goes when the output is truncated


@dataclass(frozen=True, slots=True)
class ShellResult:
    status: ShellStatus
    exit_code: int | None  # the command's code; 124 timeout, 130 interrupted; None if unknown
    output: str  # stdout+stderr, decoded with replacement, head+tail capped
    truncated: bool = False
    total_bytes: int = 0
    spill_path: str | None = None  # full log (capped at 10 MB) when truncated and requested
    duration_ms: int = 0
    final_cwd: str | None = None  # where the command finished (native path), if known
    respawned: bool = False  # a fresh shell was started for (or after) this call
    detail: str = ""

    @property
    def error_code(self) -> str | None:
        """A :mod:`~scigent.workspace.errors` code, or ``None`` when the command ran."""
        return {
            "shell_died": SHELL_DIED,
            "unavailable": SHELL_UNAVAILABLE,
            "bad_cwd": INVALID_PATH,
        }.get(self.status)


# --------------------------------------------------------------------------------------------
# Output reading
# --------------------------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def read_capped(path: str, limit_chars: int) -> tuple[str, bool, int]:
    """Read ``path`` as text, keeping head and tail when it exceeds ``limit_chars``.

    Never loads more than about ``4 * limit_chars`` bytes. Returns ``(text, truncated, size)``.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return "", False, 0
    limit_chars = max(200, int(limit_chars))
    budget = limit_chars * 4
    with open(path, "rb") as fh:
        if size <= budget:
            text = _decode(fh.read())
            if len(text) <= limit_chars:
                return text, False, size
            head_b, tail_b = text[: limit_chars // 2].encode(), text[-(limit_chars // 2) :].encode()
        else:
            head_b = fh.read(budget // 2)
            fh.seek(max(0, size - budget // 2))
            tail_b = fh.read()
    half = (limit_chars - 64) // 2
    head = _decode(head_b)[:half]
    tail = _decode(tail_b)[-half:]
    omitted = max(0, size - len(head.encode()) - len(tail.encode()))
    return f"{head}\n\n... [{omitted} bytes omitted] ...\n\n{tail}", True, size


def spill(src: str, dest: str, cap_bytes: int | None = None) -> str | None:
    """Copy at most ``cap_bytes`` (default :data:`SPILL_CAP_BYTES`) of ``src`` to ``dest`` (parents
    created). Never raises."""
    if cap_bytes is None:
        cap_bytes = SPILL_CAP_BYTES
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        size = os.path.getsize(src)
        with open(src, "rb") as fin, open(dest, "wb") as fout:
            remaining = cap_bytes
            while remaining > 0:
                chunk = fin.read(min(1 << 20, remaining))
                if not chunk:
                    break
                fout.write(chunk)
                remaining -= len(chunk)
            if size > cap_bytes:
                fout.write(f"\n\n... [log truncated at {cap_bytes} of {size} bytes] ...\n".encode())
        return dest
    except OSError as exc:
        log.warning("bash: could not spill output to %s: %s", dest, exc)
        return None


# --------------------------------------------------------------------------------------------
# The shell
# --------------------------------------------------------------------------------------------


class _Incarnation:
    """One spawned shell process plus its pipe readers. Replaced wholesale on respawn."""

    def __init__(self, proc: subprocess.Popen[bytes], tree: object | None) -> None:
        self.proc = proc
        self.tree = tree
        self.lines: queue.Queue[bytes | None] = queue.Queue()
        self.stderr_tail: collections.deque[bytes] = collections.deque(maxlen=64)
        self._out = threading.Thread(target=self._pump_stdout, name=f"devd-bash-out-{proc.pid}", daemon=True)
        self._err = threading.Thread(target=self._pump_stderr, name=f"devd-bash-err-{proc.pid}", daemon=True)
        self._out.start()
        self._err.start()

    def _pump_stdout(self) -> None:
        stream = self.proc.stdout
        try:
            if stream is not None:
                for line in iter(stream.readline, b""):
                    self.lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put(None)

    def _pump_stderr(self) -> None:
        stream = self.proc.stderr
        try:
            if stream is not None:
                for line in iter(stream.readline, b""):
                    self.stderr_tail.append(line[:512])
        except (OSError, ValueError):
            pass

    def stderr_text(self) -> str:
        return _decode(b"".join(self.stderr_tail))[-2000:]

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        tree = self.tree
        if tree is not None:
            try:
                tree.kill(timeout_s=5.0)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 — kill is best effort; fall through to the root kill
                log.warning("bash: tree kill failed for pid %s", self.proc.pid, exc_info=True)
        if self.proc.poll() is None:
            with contextlib.suppress(OSError):
                self.proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            self.proc.wait(timeout=5.0)
        if self.proc.stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                self.proc.stdin.close()
        self._out.join(timeout=2.0)
        self._err.join(timeout=2.0)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


def _default_track(pid: int) -> object | None:
    try:
        from scigent.model.providers import proc_tree

        return proc_tree.track(pid)
    except Exception:  # noqa: BLE001 — containment is best effort; Popen.kill still works
        log.warning("bash: proc_tree.track(%s) unavailable", pid, exc_info=True)
        return None


def _popen_platform_kwargs() -> dict:
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


class ShellProcess:
    """One persistent shell. Serves one call at a time; thread-safe; never raises from :meth:`run`
    except ``ValueError`` for a malformed call.

    ``env`` is the complete spawn env (default :func:`default_shell_env`). ``track`` wraps a pid for
    a tree kill (default ``proc_tree.track``). ``on_spawn(pid)`` / ``on_exit(pid)`` let the owner
    record the shell (``worker_processes`` rows, ``kind='workspace_bash'``).
    """

    def __init__(
        self,
        spec: ShellSpec | None = None,
        *,
        env: Mapping[str, str] | None = None,
        tmp_root: str | None = None,
        track: Callable[[int], object | None] = _default_track,
        on_spawn: Callable[[int], None] | None = None,
        on_exit: Callable[[int], None] | None = None,
        spawn_timeout_s: float = SPAWN_TIMEOUT_S,
        recycle_calls: int = DEFAULT_RECYCLE_CALLS,
        respawn_after_kill: bool = True,
    ) -> None:
        self.spec = spec if spec is not None else cached_shell()
        self._env = dict(env) if env is not None else None
        self._tmp_root = tmp_root
        self._track = track
        self._on_spawn = on_spawn
        self._on_exit = on_exit
        self._spawn_timeout_s = spawn_timeout_s
        self._recycle_calls = recycle_calls
        self._respawn_after_kill = respawn_after_kill
        self._lock = threading.Lock()
        self._inc: _Incarnation | None = None
        self._tmp: str | None = None
        self._seq = 0
        self._spawns = 0
        self._closed = False
        self.calls_served = 0  # on the current incarnation

    # ---- lifecycle -------------------------------------------------------------------------

    @property
    def pid(self) -> int | None:
        inc = self._inc
        return inc.proc.pid if inc is not None and inc.alive() else None

    @property
    def alive(self) -> bool:
        inc = self._inc
        return inc is not None and inc.alive()

    @property
    def spawn_count(self) -> int:
        return self._spawns

    @property
    def env(self) -> dict[str, str]:
        if self._env is None:
            self._env = default_shell_env()
        return self._env

    def start(self) -> None:
        """Spawn the shell now (normally lazy). Raises :class:`ShellUnavailable`."""
        with self._lock:
            self._ensure_started()

    def _ensure_started(self) -> None:
        if self._closed:
            raise ShellUnavailable("shell is closed")
        if self._inc is not None and self._inc.alive():
            return
        if self._inc is not None:
            self._drop_incarnation()
        spec = self.spec
        if spec is None:
            raise ShellUnavailable("no bash shell found (Git Bash on Windows, /bin/bash or /bin/sh on POSIX)")
        if self._tmp is None or not os.path.isdir(self._tmp):
            self._tmp = tempfile.mkdtemp(prefix="scg-bash-", dir=self._tmp_root)
        try:
            proc = subprocess.Popen(  # noqa: S603 — argv is the discovered shell, no user input
                spec.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
                cwd=self._tmp,
                bufsize=0,
                **_popen_platform_kwargs(),
            )
        except OSError as exc:
            raise ShellUnavailable(f"could not start {spec.path}: {exc}") from exc
        inc = _Incarnation(proc, self._track(proc.pid))
        self._inc = inc
        self._spawns += 1
        self.calls_served = 0
        if self._on_spawn is not None:
            with contextlib.suppress(Exception):
                self._on_spawn(proc.pid)
        nonce = secrets.token_hex(16)
        script = _RUN_FN_TEMPLATE % {"read_cmd": _READ_CMD[spec.flavor]}
        script += f"printf '%s\\n' '{_READY_PREFIX.decode()}{nonce}'\n"
        want = _READY_PREFIX + nonce.encode()
        try:
            assert proc.stdin is not None
            proc.stdin.write(script.encode("utf-8"))
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self._drop_incarnation()
            raise ShellUnavailable(f"shell {spec.path} closed its input at spawn: {exc}") from exc
        deadline = time.monotonic() + self._spawn_timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                detail = inc.stderr_text()
                self._drop_incarnation()
                raise ShellUnavailable(f"shell {spec.path} did not become ready: {detail}".strip())
            try:
                line = inc.lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                detail = inc.stderr_text()
                self._drop_incarnation()
                raise ShellUnavailable(f"shell {spec.path} exited at spawn: {detail}".strip())
            if line.strip() == want:
                return

    def _drop_incarnation(self) -> None:
        inc, self._inc = self._inc, None
        if inc is None:
            return
        pid = inc.proc.pid
        inc.kill()
        if self._on_exit is not None:
            with contextlib.suppress(Exception):
                self._on_exit(pid)

    def close(self) -> None:
        """Kill the shell tree and remove the temp dir. Idempotent."""
        with self._lock:
            self._closed = True
            self._drop_incarnation()
            if self._tmp is not None:
                shutil.rmtree(self._tmp, ignore_errors=True)
                self._tmp = None

    def recycle(self) -> None:
        """Kill the current shell; the next call spawns a fresh one."""
        with self._lock:
            self._drop_incarnation()

    # ---- health ----------------------------------------------------------------------------

    def rss_bytes(self) -> int | None:
        """Resident memory of the whole shell tree (psutil), or ``None`` if unknown."""
        pid = self.pid
        if pid is None:
            return None
        try:
            import psutil

            root = psutil.Process(pid)
            total = 0
            for p in [root, *root.children(recursive=True)]:
                with contextlib.suppress(psutil.Error):
                    total += p.memory_info().rss
            return total
        except Exception:  # noqa: BLE001 — psutil missing or the process just exited
            return None

    def needs_recycle(self, max_rss_bytes: int = DEFAULT_RECYCLE_RSS) -> bool:
        if self.calls_served >= self._recycle_calls:
            return True
        rss = self.rss_bytes()
        return rss is not None and rss > max_rss_bytes

    # ---- calls -----------------------------------------------------------------------------

    def run(self, call: ShellCall, cancel: threading.Event | None = None) -> ShellResult:
        """Run one command to completion, timeout or interrupt (``cancel`` set). Blocking."""
        extra_env = validate_call_env(call.env)
        if "\x00" in call.command:
            raise ValueError("command contains a NUL byte")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("ShellProcess is already running a call")
        try:
            return self._run_locked(call, extra_env, cancel)
        finally:
            self._lock.release()

    async def arun(self, call: ShellCall, interrupt: asyncio.Event | None = None) -> ShellResult:
        """:meth:`run` off the event loop. Setting ``interrupt`` or cancelling the awaiting task
        interrupts the command (exit 130, tree killed); a cancelled task re-raises after cleanup."""
        cancel = threading.Event()
        fut = asyncio.ensure_future(asyncio.to_thread(self.run, call, cancel))
        watcher: asyncio.Task[None] | None = None
        if interrupt is not None:

            async def _watch() -> None:
                await interrupt.wait()
                cancel.set()

            watcher = asyncio.ensure_future(_watch())
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            cancel.set()
            with contextlib.suppress(Exception):
                await fut
            raise
        finally:
            if watcher is not None:
                watcher.cancel()

    def _run_locked(self, call: ShellCall, extra_env: dict[str, str], cancel: threading.Event | None) -> ShellResult:
        started = time.monotonic()
        if not os.path.isdir(call.cwd):
            return ShellResult("bad_cwd", None, "", detail=f"working directory does not exist: {call.cwd}")
        spawns_before = self._spawns
        had_shell = spawns_before > 0
        try:
            self._ensure_started()
        except ShellUnavailable as exc:
            return ShellResult("unavailable", None, "", duration_ms=_ms(started), detail=str(exc))
        respawned = had_shell and self._spawns > spawns_before
        inc = self._inc
        spec = self.spec
        assert inc is not None and spec is not None and self._tmp is not None

        self._seq += 1
        base = os.path.join(self._tmp, f"c{self._seq}")
        envf, cmdf, outf, pwdf = base + ".env", base + ".cmd", base + ".out", base + ".pwd"
        lines = [f"__scg_cwd={_sh_quote(to_shell_path(os.path.abspath(call.cwd), spec))}"]
        lines += [f"export {k}={_sh_quote(v)}" for k, v in extra_env.items()]
        nonce = secrets.token_hex(16)
        try:
            with open(envf, "wb") as fh:
                fh.write(("\n".join(lines) + "\n").encode("utf-8"))
            with open(cmdf, "wb") as fh:
                fh.write(call.command.encode("utf-8", errors="surrogateescape"))
            with contextlib.suppress(FileNotFoundError):
                os.remove(pwdf)
        except OSError as exc:
            return ShellResult("unavailable", None, "", duration_ms=_ms(started), detail=f"temp file error: {exc}")
        frame = " ".join(["__scg_run", *(_sh_quote(to_shell_path(p, spec)) for p in (envf, cmdf, outf, pwdf)), nonce])
        status: ShellStatus
        exit_code: int | None = None
        detail = ""
        try:
            assert inc.proc.stdin is not None
            inc.proc.stdin.write((frame + "\n").encode("utf-8"))
            inc.proc.stdin.flush()
        except (OSError, ValueError):
            status = "shell_died"
        else:
            status = self._await_done(inc, nonce, started + max(0.0, call.timeout_s), cancel)
            if status == "ok":
                exit_code = self._last_rc
        if status in ("timeout", "interrupted"):
            exit_code = EXIT_TIMEOUT if status == "timeout" else EXIT_INTERRUPTED
            self._drop_incarnation()
            if self._respawn_after_kill and not self._closed:
                try:
                    self._ensure_started()
                    respawned = True
                except ShellUnavailable as exc:
                    detail = f"respawn failed: {exc}"
        elif status == "shell_died":
            detail = inc.stderr_text()
            self._drop_incarnation()  # lazy respawn on the next call; never retried
        else:
            self.calls_served += 1

        output, truncated, total = read_capped(outf, call.output_chars)
        spilled = spill(outf, call.spill_path) if truncated and call.spill_path else None
        final_cwd = None
        with contextlib.suppress(OSError):
            with open(pwdf, "rb") as fh:
                raw = _decode(fh.read()).strip()
            if raw:
                final_cwd = os.path.normpath(from_shell_path(raw, spec))
        for p in (envf, cmdf, outf, pwdf):
            with contextlib.suppress(OSError):
                os.remove(p)
        if status == "ok" and self.calls_served >= self._recycle_calls:
            self._drop_incarnation()
        return ShellResult(
            status,
            exit_code,
            output,
            truncated=truncated,
            total_bytes=total,
            spill_path=spilled,
            duration_ms=_ms(started),
            final_cwd=final_cwd,
            respawned=respawned,
            detail=detail,
        )

    _last_rc: int | None = None

    def _await_done(
        self, inc: _Incarnation, nonce: str, deadline: float, cancel: threading.Event | None
    ) -> ShellStatus:
        want = nonce.encode()
        while True:
            if cancel is not None and cancel.is_set():
                return "interrupted"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            try:
                line = inc.lines.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            if line is None:
                return "shell_died"
            m = _DONE_RE.match(line)
            if m and m.group(1) == want:
                self._last_rc = int(m.group(2))
                return "ok"


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


__all__ = [
    "DEFAULT_OUTPUT_CHARS",
    "DEFAULT_TIMEOUT_S",
    "EXIT_INTERRUPTED",
    "EXIT_TIMEOUT",
    "SHELL_ENV_FIXED",
    "SPILL_CAP_BYTES",
    "ShellCall",
    "ShellProcess",
    "ShellResult",
    "ShellStatus",
    "ShellUnavailable",
    "default_shell_env",
    "read_capped",
    "spill",
    "validate_call_env",
]
