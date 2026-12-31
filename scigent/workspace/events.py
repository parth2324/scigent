"""The single telemetry vocabulary of the workspace runtime.

Every ``workspace.*`` event name is defined here, once, with one ``emit_*`` helper each. Helpers wrap
:func:`scigent.telemetry.events.emit`, which is off unless telemetry is enabled and never raises;
these wrappers never raise either. Fields are ids and counts only: never file contents, command
text, prompts or environment values.

A structural test (``tests/workspace/test_events_vocab.py``) fails when any ``workspace.*`` string
literal anywhere under ``scigent/`` is not defined here.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

logger = logging.getLogger(__name__)

PREFIX = "workspace."

ATTACH = "workspace.attach"
DETACH = "workspace.detach"
DAEMON_SCALE = "workspace.daemon.scale"
FLUSH = "workspace.flush"
FLUSH_FAILED = "workspace.flush_failed"
BARRIER_WAIT = "workspace.barrier_wait"
LOCK_CONFLICT = "workspace.lock_conflict"
ANCHOR_REJECT = "workspace.anchor_reject"
SHUTDOWN = "workspace.shutdown"
UNCLEAN_SHUTDOWN = "workspace.unclean_shutdown"
AUTHORITY_DENY = "workspace.authority_deny"

ALL_EVENTS: frozenset[str] = frozenset(
    {
        ATTACH,
        DETACH,
        DAEMON_SCALE,
        FLUSH,
        FLUSH_FAILED,
        BARRIER_WAIT,
        LOCK_CONFLICT,
        ANCHOR_REJECT,
        SHUTDOWN,
        UNCLEAN_SHUTDOWN,
        AUTHORITY_DENY,
    }
)

FlushFailReason = Literal["conflict", "io", "lock", "gone", "timeout"]
AuthorityOp = Literal["read", "write", "bash"]


def _emit(event: str, **fields: Any) -> None:
    if event not in ALL_EVENTS:  # a programming error; still never raise into the caller
        logger.debug("workspace events: unknown event %r dropped", event)
        return
    try:
        from scigent.telemetry.events import emit

        emit(event, **fields)
    except Exception:  # noqa: BLE001 - telemetry never breaks its caller
        logger.debug("workspace events: emit failed for %s", event, exc_info=True)


def emit_attach(*, session_id: str, root: str, refcount: int) -> None:
    _emit(ATTACH, session_id=session_id, root=root, refcount=refcount)


def emit_detach(*, session_id: str, root: str, refcount: int) -> None:
    _emit(DETACH, session_id=session_id, root=root, refcount=refcount)


def emit_daemon_scale(*, root: str, kind: str, from_n: int, to_n: int, rate: float, reason: str = "") -> None:
    _emit(DAEMON_SCALE, root=root, kind=kind, **{"from": from_n, "to": to_n}, rate=rate, reason=reason)


def emit_flush(*, root: str, regions: int, bytes_: int, ms: float) -> None:
    _emit(FLUSH, root=root, regions=regions, bytes=bytes_, ms=ms)


def emit_flush_failed(*, root: str, path: str, reason: FlushFailReason) -> None:
    _emit(FLUSH_FAILED, root=root, path=path, reason=reason)


def emit_barrier_wait(*, session_id: str, root: str, waited_ms: int, ok: bool) -> None:
    _emit(BARRIER_WAIT, session_id=session_id, root=root, waited_ms=waited_ms, ok=ok)


def emit_lock_conflict(*, root: str, region_id: str, holder: str, waiter: str, waited_ms: int) -> None:
    _emit(LOCK_CONFLICT, root=root, region_id=region_id, holder=holder, waiter=waiter, waited_ms=waited_ms)


def emit_anchor_reject(*, root: str, region_id: str, reason: str) -> None:
    _emit(ANCHOR_REJECT, root=root, region_id=region_id, reason=reason)


def emit_shutdown(*, flushed: int, failed: int, abandoned: int) -> None:
    _emit(SHUTDOWN, flushed=flushed, failed=failed, abandoned=abandoned)


def emit_unclean_shutdown() -> None:
    _emit(UNCLEAN_SHUTDOWN)


def emit_authority_deny(*, session_id: str, op: AuthorityOp, reason: str) -> None:
    """``reason`` is a workspace error code, not free text."""
    _emit(AUTHORITY_DENY, session_id=session_id, op=op, reason=reason)
