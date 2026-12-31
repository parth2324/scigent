"""The pool side of the workspace shell tool: one job, one handler, the per-worker shell."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from scigent.workspace.daemons.bash_shell import ShellCall, ShellProcess
from scigent.workspace.daemons.pool import worker_resource
from scigent.workspace.errors import INVALID_PATH, TIMEOUT
from scigent.workspace.interfaces import DaemonRequest, DaemonResult

BASH_OP = "bash"
"""The bash pool op the ``contract_bash`` tool submits and :func:`bash_handler` serves."""


@dataclass(frozen=True, slots=True)
class BashJob:
    """The payload of a ``bash`` request. ``cancel`` interrupts the running command (exit 130)."""

    call: ShellCall
    cancel: threading.Event
    submitted: float  # time.monotonic() at submit: the handler derives queue wait from it


def bash_handler(req: DaemonRequest) -> DaemonResult:
    """Run one :class:`BashJob` on the calling worker's shell (sync: runs on the ``devd-io`` pool).

    The value is the :class:`~scigent.workspace.daemons.bash_shell.ShellResult`; ``detail["queued_ms"]``
    is the time the job waited before a worker took it."""
    job = req.payload
    if not isinstance(job, BashJob):
        return DaemonResult(ok=False, code=INVALID_PATH, detail={"reason": "bad_payload"})
    queued_ms = max(0, int((time.monotonic() - job.submitted) * 1000))
    if job.cancel.is_set():  # cancelled while queued but picked up before the pool skipped it
        return DaemonResult(ok=False, code=TIMEOUT, detail={"reason": "cancelled", "queued_ms": queued_ms})
    shell = worker_resource()
    try:
        result = shell.run(job.call, job.cancel)
    except ValueError as exc:
        return DaemonResult(ok=False, code=INVALID_PATH, detail={"reason": str(exc), "queued_ms": queued_ms})
    return DaemonResult(ok=True, value=result, detail={"queued_ms": queued_ms})


def bash_resources(
    *, env: Mapping[str, str] | None = None, recycle_calls: int | None = None
) -> tuple[Callable[[], ShellProcess], Callable[[Any], None]]:
    """``(factory, close)`` of the per-worker shell: pass as ``resources={"bash": ...}`` to
    :class:`~scigent.workspace.daemons.registry.DaemonRegistry`. Shells spawn lazily on first use."""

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
