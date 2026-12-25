"""The ``bash`` MCP tool of the code-dev persona (plan 03 3.4/3.6, build item DV6; owner decision Q9).

One call runs one command on a persistent shell of the bash pool of the caller's daemon group:

1. **Resolve.** The calling session's :class:`~scigent.code_dev.authority.AccessView` (the
   :class:`BashBackend` seam), its active dir (the bound ContextVar wins), and the command's ``cwd``
   (default: the active dir; relative to it; ``..`` allowed: the active dir is a cwd, not a jail).
2. **Authorize.** ``authority.authorize("bash", cwd, ...)``: reach of the cwd (Q1/Q2), then
   ``command_policy.evaluate_bash``, then the autonomy mode (mode 0 lets only a read-only command
   through without asking; :func:`classify_shell`).
3. **Fence.** The global epoch barrier (``devd.ledger.fence``) with ``devd_barrier_timeout_s``:
   every buffered edit committed before this call is on disk before the command starts. A failed
   flush refuses the call unless ``allow_stale=true``; a timeout always refuses (no command runs).
4. **Run.** ``DaemonRegistry.submit("bash", active_dir, ...)``: routed by the caller's active dir
   to its group's bash pool, whose worker runs :func:`bash_handler` on the worker's
   :class:`~scigent.code_dev.devd.bash_shell.ShellProcess`. Cancelling the call (user Stop) sets
   the job's cancel event: the shell tree is killed and the result is exit 130.
5. **Reconcile.** ``after_external_op(None)``: the buffer re-stats every resident file, because
   a shell may have touched anything (also after a timeout, interrupt or a dead shell).

Result (a string)::

    <exit=N, ms=T[, queued_ms=Q][, waited_ms=W (F flushes)][, stale: <paths>][, truncated: full output at <path>]>
    [notes, one per line, e.g. "[cwd was reset to <active dir>]"]
    <stdout+stderr, head+tail capped at devd_bash_output_chars>

or a single ``error: <code> — <reason>`` line when nothing was run (or the shell died).

Model-facing wording: the barrier refusals render through ``devd.ledger.render_refusal`` (their one
authored home, shared with the PreToolUse hook); every other line the tool writes is authored in
this module (:data:`_ERRORS`, :data:`_NOTES`); the tool's description lives in its manifest
``tools/_bundled/code_dev/bash.yaml``.

Seams (Wave 5 wires the real ones; until then the tool refuses ``CODE_DEV_UNAVAILABLE``):
:class:`BashBackend` (RT2's ``session_dir.resolve`` and the session artifact dir) and
:class:`BashRunner` (a :class:`RegistryRunner` over the process registry built with
``resources={"bash": bash_resources()}`` and :func:`register_handler` applied). Install with
:func:`install`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from scigent.bio_tools.wrap import bio_tool
from scigent.code_dev import authority
from scigent.code_dev.devd import ledger as _ledger
from scigent.code_dev.devd.bash_shell import ShellCall, ShellProcess, ShellResult, validate_call_env
from scigent.code_dev.devd.pool import worker_resource
from scigent.code_dev.devd.settings import DevdSettings
from scigent.code_dev.interfaces import (
    ACTIVE_DIR_MISSING,
    BASH,
    BROKER_DENIED,
    INVALID_PATH,
    SHELL_DIED,
    SHELL_UNAVAILABLE,
    TIMEOUT,
    ActiveDir,
    BarrierOutcome,
    DevRequest,
    DevResult,
    Owner,
)
from scigent.code_dev.workspace.active_dir import make_active_dir, resolve_path
from scigent.code_dev.workspace.context import active_dir_or_none

__all__ = [
    "BASH_OP",
    "CODE_DEV_UNAVAILABLE",
    "DEFAULT_TIMEOUT_MS",
    "MAX_TIMEOUT_MS",
    "BashBackend",
    "BashJob",
    "BashRunner",
    "RegistryRunner",
    "bash",
    "bash_async",
    "bash_handler",
    "bash_resources",
    "classify_shell",
    "format_result",
    "install",
    "is_stubbed",
    "register_handler",
    "reset",
]

log = logging.getLogger(__name__)

BASH_OP = "bash"
"""The bash pool op this tool submits and :func:`bash_handler` serves."""

CODE_DEV_UNAVAILABLE = "CODE_DEV_UNAVAILABLE"
"""No code-dev session is bound to this call (same code as ``workspace.cd_tool``; Wave 5 moves it to
``interfaces.ERROR_CODES``)."""

DEFAULT_TIMEOUT_MS = 120_000
MAX_TIMEOUT_MS = 600_000
_NOTICE_WAIT_MS = _ledger.NOTICE_WAIT_MS  # barrier waits below this are invisible to the agent
_NOTICE_QUEUE_MS = 50
_MAX_PATHS_SHOWN = 5


# --------------------------------------------------------------------------------------------
# Shell classification (for the mode-0 rule of ``authority.check``)
# --------------------------------------------------------------------------------------------


def classify_shell(command: str) -> authority.ShellClass:
    """``read_only`` when the command is provably read-only, else ``mutating`` (conservative).

    The read-only rule has one home, ``scigent.permissions.policy.is_read_only_command`` (a pipeline
    of known read-only programs, no redirection or sequencing); when it is unavailable every
    command counts as mutating, so mode 0 asks."""
    try:
        from scigent.permissions.policy import is_read_only_command
    except ImportError:
        return "mutating"
    try:
        return "read_only" if is_read_only_command(command) else "mutating"
    except Exception:  # noqa: BLE001 - a classifier bug must never allow more
        log.debug("bash: read-only classification failed", exc_info=True)
        return "mutating"


# --------------------------------------------------------------------------------------------
# The pool side: one job, one handler, the per-worker shell
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BashJob:
    """The payload of a ``bash`` request. ``cancel`` interrupts the running command (exit 130)."""

    call: ShellCall
    cancel: threading.Event
    submitted: float  # time.monotonic() at submit: the handler derives queue wait from it


def bash_handler(req: DevRequest) -> DevResult:
    """Run one :class:`BashJob` on the calling worker's shell (sync: runs on the ``devd-io`` pool).

    The value is the :class:`~scigent.code_dev.devd.bash_shell.ShellResult`; ``detail["queued_ms"]``
    is the time the job waited before a worker took it."""
    job = req.payload
    if not isinstance(job, BashJob):
        return DevResult(ok=False, code=INVALID_PATH, detail={"reason": "bad_payload"})
    queued_ms = max(0, int((time.monotonic() - job.submitted) * 1000))
    if job.cancel.is_set():  # cancelled while queued but picked up before the pool skipped it
        return DevResult(ok=False, code=TIMEOUT, detail={"reason": "cancelled", "queued_ms": queued_ms})
    shell = worker_resource()
    try:
        result = shell.run(job.call, job.cancel)
    except ValueError as exc:
        return DevResult(ok=False, code=INVALID_PATH, detail={"reason": str(exc), "queued_ms": queued_ms})
    return DevResult(ok=True, value=result, detail={"queued_ms": queued_ms})


def bash_resources(
    *, env: Mapping[str, str] | None = None, recycle_calls: int | None = None
) -> tuple[Callable[[], ShellProcess], Callable[[Any], None]]:
    """``(factory, close)`` of the per-worker shell: pass as ``resources={"bash": ...}`` to
    :class:`~scigent.code_dev.devd.registry.DaemonRegistry`. Shells spawn lazily on first use."""

    def factory() -> ShellProcess:
        kw: dict[str, Any] = {}
        if recycle_calls is not None:
            kw["recycle_calls"] = recycle_calls
        return ShellProcess(env=env, **kw)

    def close(shell: Any) -> None:
        shell.close()

    return factory, close


def register_handler(registry: Any) -> None:
    """Register :func:`bash_handler` for ``("bash", BASH_OP)`` on ``registry`` (idempotent)."""
    registry.register_handler("bash", BASH_OP, bash_handler)


# --------------------------------------------------------------------------------------------
# Seams
# --------------------------------------------------------------------------------------------


@runtime_checkable
class BashBackend(Protocol):
    """What the tool needs about the calling session."""

    def access_view(self, session_id: str) -> authority.AccessView | None:
        """The session's directory and privileges, or ``None`` for a non-code session."""
        ...

    def spill_dir(self, session_id: str) -> str | None:
        """Where full logs of truncated outputs go (``artifacts/<sid>/bash``), or ``None``."""
        ...


@runtime_checkable
class BashRunner(Protocol):
    """Runs one bash request on the pool of the group covering ``active_dir``."""

    def run(self, active_dir: ActiveDir, req: DevRequest) -> Awaitable[DevResult]: ...


class RegistryRunner:
    """:class:`BashRunner` over a :class:`~scigent.code_dev.devd.registry.DaemonRegistry` (or any
    object with its ``submit``). Registers :func:`bash_handler` on construction."""

    def __init__(self, registry: Any) -> None:
        self.registry = registry
        register_handler(registry)

    def run(self, active_dir: ActiveDir, req: DevRequest) -> Awaitable[DevResult]:
        return self.registry.submit("bash", active_dir, req)


class _UnwiredBackend:
    def access_view(self, session_id: str) -> authority.AccessView | None:
        return None

    def spill_dir(self, session_id: str) -> str | None:
        return None


class _UnwiredRunner:
    async def run(self, active_dir: ActiveDir, req: DevRequest) -> DevResult:
        return DevResult(ok=False, code=CODE_DEV_UNAVAILABLE, detail={"reason": "bash runner is not wired"})


def _kernel_session_id() -> str:
    from scigent.kernel.session_context import get_active_session_id  # lazy: scigent.kernel is heavy

    return get_active_session_id()


FenceFn = Callable[..., Awaitable[BarrierOutcome]]
AfterFn = Callable[["str | None"], None]

_STUB_BACKEND = _UnwiredBackend()
_STUB_RUNNER = _UnwiredRunner()
_LOCK = threading.Lock()
_backend: BashBackend = _STUB_BACKEND
_runner: BashRunner = _STUB_RUNNER
_session_id_fn: Callable[[], str] = _kernel_session_id
_settings: DevdSettings | None = None


def install(
    *,
    backend: BashBackend | None = None,
    runner: BashRunner | None = None,
    session_id: Callable[[], str] | None = None,
    settings: DevdSettings | None = None,
) -> None:
    """Wire the real seams (or test fakes). Arguments left ``None`` keep their binding."""
    global _backend, _runner, _session_id_fn, _settings
    with _LOCK:
        if backend is not None:
            _backend = backend
        if runner is not None:
            _runner = runner
        if session_id is not None:
            _session_id_fn = session_id
        if settings is not None:
            _settings = settings


def reset() -> None:
    """Restore the unwired stubs (test hook)."""
    global _backend, _runner, _session_id_fn, _settings
    with _LOCK:
        _backend, _runner, _session_id_fn, _settings = _STUB_BACKEND, _STUB_RUNNER, _kernel_session_id, None


def is_stubbed() -> bool:
    return _backend is _STUB_BACKEND or _runner is _STUB_RUNNER


def _current_settings() -> DevdSettings:
    global _settings
    if _settings is None:
        _settings = DevdSettings()
    return _settings


# --------------------------------------------------------------------------------------------
# Model-facing wording (its one authored home; barrier refusals: ``ledger.render_refusal``)
# --------------------------------------------------------------------------------------------

_ERRORS: dict[str, str] = {
    CODE_DEV_UNAVAILABLE: "bash works only in a code-dev session with an active directory",
    ACTIVE_DIR_MISSING: "your active directory is unusable; ask the user to set one",
    INVALID_PATH: "not a usable working directory or argument",
    BROKER_DENIED: "running this command was not approved",
    SHELL_DIED: (
        "the shell exited before the command finished; its side effects are unknown and it was not "
        "retried. Check the state, then run it again if needed"
    ),
    SHELL_UNAVAILABLE: "no shell could be started",
    TIMEOUT: "the command was cancelled before it started",
}
_NOTES: dict[str, str] = {
    "timeout": "[timed out after {s:g} s; the command was killed and the shell restarted]",
    "interrupted": "[interrupted; the command was killed and the shell restarted]",
    "cwd_reset": "[cwd was reset to {cwd}]",
    "respawn_failed": "[the shell could not be restarted: {detail}]",
}


def _error(code: str, detail: str = "") -> str:
    base = _ERRORS.get(code, "the command was not run")
    return f"error: {code.lower()} \u2014 {base}{f' ({detail})' if detail else ''}."


def _paths(paths: list[str]) -> str:
    shown = ", ".join(paths[:_MAX_PATHS_SHOWN])
    return f"{shown} and {len(paths) - _MAX_PATHS_SHOWN} more" if len(paths) > _MAX_PATHS_SHOWN else shown


def _same_dir(a: str, b: str) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def format_result(
    res: ShellResult,
    *,
    start_cwd: str,
    timeout_s: float,
    queued_ms: int = 0,
    barrier: BarrierOutcome | None = None,
    stale_paths: tuple[str, ...] = (),
) -> str:
    """Render a finished (or timed-out / interrupted) command as the tool's result text."""
    if res.status == "shell_died":
        return _error(SHELL_DIED, res.detail.strip()[-300:])
    if res.status == "unavailable":
        return _error(SHELL_UNAVAILABLE, res.detail.strip()[-300:])
    if res.status == "bad_cwd":
        return _error(INVALID_PATH, res.detail)
    fields = [f"exit={res.exit_code}", f"ms={res.duration_ms}"]
    if queued_ms >= _NOTICE_QUEUE_MS:
        fields.append(f"queued_ms={queued_ms}")
    if barrier is not None and barrier.waited_ms >= _NOTICE_WAIT_MS:
        n = barrier.flushed
        fields.append(f"waited_ms={barrier.waited_ms} ({n} flush{'es' if n != 1 else ''})")
    if stale_paths:
        fields.append(f"stale: {_paths(list(stale_paths))}")
    if res.truncated:
        fields.append(f"truncated: full output at {res.spill_path}" if res.spill_path else "truncated")
    lines = [f"<{', '.join(fields)}>"]
    if res.status == "timeout":
        lines.append(_NOTES["timeout"].format(s=timeout_s))
    elif res.status == "interrupted":
        lines.append(_NOTES["interrupted"])
    if res.detail.startswith("respawn failed"):
        lines.append(_NOTES["respawn_failed"].format(detail=res.detail.partition(": ")[2]))
    if res.status == "ok" and res.final_cwd and not _same_dir(res.final_cwd, start_cwd):
        lines.append(_NOTES["cwd_reset"].format(cwd=start_cwd))
    lines.append(res.output)
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
# The tool
# --------------------------------------------------------------------------------------------


def _split_denial(reason: str) -> tuple[str, str]:
    """``authorize`` denies with ``"<CODE>: <reason>"``."""
    code, sep, rest = reason.partition(":")
    code = code.strip()
    if sep and code.isupper():
        return code, rest.strip()
    return BROKER_DENIED, reason


def _timeout_s(timeout_ms: object) -> float:
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)) or timeout_ms != timeout_ms:
        return DEFAULT_TIMEOUT_MS / 1000.0
    return min(max(float(timeout_ms), 1.0), float(MAX_TIMEOUT_MS)) / 1000.0


def _spill_path(be: BashBackend, sid: str) -> str | None:
    try:
        d = be.spill_dir(sid)
    except Exception:  # noqa: BLE001 - no spill is better than no result
        log.debug("bash: spill_dir failed", exc_info=True)
        return None
    if not d:
        return None
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}.log"
    return os.path.join(d, name)


async def bash_async(
    command: str,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    description: str = "",
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    allow_stale: bool = False,
    *,
    session_id: str | None = None,
    backend: BashBackend | None = None,
    runner: BashRunner | None = None,
    settings: DevdSettings | None = None,
    fence: FenceFn | None = None,
    after_external_op: AfterFn | None = None,
) -> str:
    """The tool body. Keyword-only arguments default to the installed seams and ``devd.ledger``."""
    del description  # shown to the user by the UI from the call's arguments; not used here
    be = backend if backend is not None else _backend
    run = runner if runner is not None else _runner
    cfg = settings if settings is not None else _current_settings()
    fence_fn = fence if fence is not None else _ledger.fence
    after_fn = after_external_op if after_external_op is not None else _ledger.after_external_op

    if not isinstance(command, str) or not command.strip():
        return _error(INVALID_PATH, "command is empty")
    if "\x00" in command:
        return _error(INVALID_PATH, "command contains a NUL byte")
    if env is not None and not isinstance(env, Mapping):
        return _error(INVALID_PATH, "env must be an object of NAME: value strings")
    try:
        extra_env = validate_call_env(env)
    except ValueError as exc:
        return _error(INVALID_PATH, str(exc))

    sid = session_id if session_id is not None else _session_id_fn()
    view = be.access_view(sid) if sid else None
    if view is None:
        return _error(CODE_DEV_UNAVAILABLE)
    cur = active_dir_or_none()
    if cur is None:
        try:
            cur = make_active_dir(view.active_dir)
        except ValueError:
            return _error(ACTIVE_DIR_MISSING)
    if not os.path.isdir(cur.logical):
        return _error(ACTIVE_DIR_MISSING, cur.logical)

    if cwd is None or cwd == "":
        work = cur.logical
    else:
        res = resolve_path(cur, cwd)
        if res.refusal is not None:
            return _error(INVALID_PATH, f"cwd {cwd!r}")
        if not os.path.isdir(res.logical):
            return _error(INVALID_PATH, f"no such directory: {res.logical}")
        work = res.logical

    decision = await authority.authorize(
        "bash", work, view, tool_name=BASH, command=command, shell_class=classify_shell(command)
    )
    if not decision.allow:
        code, reason = _split_denial(decision.reason)
        return f"error: {code.lower()} \u2014 {reason or _ERRORS.get(code, 'the command was not run')}"

    budget = cfg.barrier_timeout_s
    outcome = await fence_fn(BASH, timeout_s=budget, session_id=sid)
    stale: tuple[str, ...] = ()
    if not outcome.ok:
        if outcome.timed_out or not allow_stale:
            refusal = _ledger.render_refusal(outcome, tool_name=BASH, allow_stale=True, timeout_s=budget)
            return refusal or _error(TIMEOUT)
        stale = tuple(dict.fromkeys(f.path for f in outcome.failed))

    timeout_s = _timeout_s(timeout_ms)
    call = ShellCall(
        command=command,
        cwd=work,
        timeout_s=timeout_s,
        env=extra_env or None,
        output_chars=cfg.bash_output_chars,
        spill_path=_spill_path(be, sid),
    )
    job = BashJob(call=call, cancel=threading.Event(), submitted=time.monotonic())
    req = DevRequest(caller=Owner(sid, view.agent_id, 0.0), op=BASH_OP, payload=job)
    ran = False
    try:
        result = await run.run(cur, req)
        ran = result.ok  # a not-ok DevResult means the command never reached a shell
    except asyncio.CancelledError:
        job.cancel.set()  # the worker kills the shell tree (exit 130); side effects possible
        ran = True
        raise
    finally:
        if ran:
            with contextlib.suppress(Exception):
                after_fn(None)

    if not result.ok:
        detail = result.detail.get("reason", "") if isinstance(result.detail, Mapping) else ""
        return _error(result.code or SHELL_UNAVAILABLE, str(detail))
    shell_result = result.value
    if not isinstance(shell_result, ShellResult):
        return _error(SHELL_UNAVAILABLE, "unexpected worker result")
    queued = result.detail.get("queued_ms", 0) if isinstance(result.detail, Mapping) else 0
    return format_result(
        shell_result,
        start_cwd=work,
        timeout_s=timeout_s,
        queued_ms=int(queued or 0),
        barrier=outcome,
        stale_paths=stale,
    )


@bio_tool()
def bash(
    command: str,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    description: str = "",
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    allow_stale: bool = False,
) -> str:
    """Run a shell command in your active directory (Git Bash on Windows)."""
    from scigent.code_dev.workspace.cd_tool import _run_sync

    return _run_sync(lambda: bash_async(command, timeout_ms, description, cwd, env, allow_stale))
