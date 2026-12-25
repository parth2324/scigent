"""Abortable in-flight LLM streams (SOFT-3118) — the mid-generation half of a stop.

Stopping a run is cooperative: the cancel Event is read at the kernel loop head
(``ScigentAgent._delegation_stop``), so a stop is honoured only *between* turns. A worker turn is
mostly one 60-90 second LLM generation, and for that whole window the stop is invisible: the child
keeps thinking, keeps billing, and keeps the user waiting on a request they already withdrew. That
generation is the single biggest chunk of uninterruptible wall clock in the system.

Unlike in-process compute it is not actually uninterruptible. A provider's in-flight call (a
streamed read, or a CLI turn it can interrupt) can be closed from any thread, which ends it and
returns the call promptly. The only thing missing was reach: the provider holds that handle in a
local variable on the worker thread, so nothing outside that frame could touch it.

This module is that reach and nothing more: a session-keyed table of closers, plus the verdict flag
the streaming loop consults so a closed read is reported as a STOP rather than as the transient
network fault it superficially resembles. It holds no locks while calling a closer, mints no
threads, and is a no-op for every call that arrives without a session id (compression, bg_review,
the classifier — none of which a user stops by name).

Ownership: :func:`register_stream` / :func:`unregister_stream` are called by the provider around
its own stream; :func:`abort_inflight` is called by the stop verb (``scigent.delegation.stop_registry``
and friends) on the thread handling the stop request. Lifetime is RAM-only and single-process,
matching the thing it indexes — a live socket.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

__all__ = [
    "StreamAborted",
    "abort_inflight",
    "disarm",
    "register_stream",
    "reset_for_tests",
    "soft_stop_inflight",
    "stream_aborted",
    "stream_soft_stopped",
    "unregister_stream",
]


class StreamAborted(RuntimeError):
    """A model stream was closed out from under its reader by :func:`abort_inflight`.

    A DEDICATED type, deliberately not any of the SDK's error classes, because every consumer on the
    way out has to be able to tell this apart from a model fault:

    * ``ModelRouter._send_with_transient_retry`` must NOT retry it. The exception a closed socket
      actually produces is an ``httpx.RemoteProtocolError`` / ``APIConnectionError``, both of which
      the router classifies as transient and re-issues — which would restart the exact 90-second
      generation the stop just killed, once per retry budget slot.
    * ``ModelRouter.send_with_fallback`` must not escalate it to another model, for the same reason.
    * ``ScigentAgent._call_llm`` must not treat it as a failed SDK-session resume and reseed.
    * The turn boundary must report it as a stop, not as an error to the user. For a delegated child
      that already works: ``delegation.spawn`` catches a raising ``run_conversation`` and stamps the
      child non-terminally ``interrupted`` (resumable, partial work readable) instead of crashing
      the delegation — which is exactly what a stop should look like.

    ``partial_text`` carries whatever the SDK had accumulated when the read died, best-effort. The
    streamed deltas were already forwarded to the stream/thinking callbacks as they arrived, so
    nothing the user saw is lost; this is for a consumer that wants the same text without having
    subscribed.
    """

    def __init__(self, session_id: str, *, cause: BaseException | None = None, partial_text: str = "") -> None:
        detail = f" (read ended with {type(cause).__name__})" if cause is not None else ""
        super().__init__(f"LLM stream aborted for session {session_id!r}{detail}")
        self.session_id = session_id
        self.cause_name = type(cause).__name__ if cause is not None else ""
        self.partial_text = partial_text


# How long an abort that found NO live stream stays armed (see :func:`abort_inflight`). It exists to
# cover ONE narrow window: the stop arrived after the kernel committed to a model call but before
# the SDK handed back a closable stream (prompt assembly + the per-turn DB reads + HTTP connect and
# time-to-first-byte). Seconds, not minutes — and one-shot, consumed by the next registration for
# that session. That alone does NOT keep it from poisoning a later, legitimately-restarted turn: the
# next registration can belong to a turn the user started, not to the call the stop was aimed at (a
# force close on an idle session arms it, and the conversation can be reopened immediately). The
# explicit-resume disarm in :func:`disarm` is what closes that gap.
_ARM_WINDOW_S = 10.0


def _now() -> float:
    """Monotonic clock, as a module function so a test can pin the arm window without sleeping."""
    return time.monotonic()


class _Registration:
    """One in-flight stream. The opaque token :func:`register_stream` hands back.

    ``aborted`` is the load-bearing field. Closing the socket is what makes the read RETURN; this
    flag is what makes the resulting exception mean "stopped". They are set in that order — flag
    first, close second — so a reader woken by the close always finds the verdict already in place.

    ``soft_stopped`` / ``soft_closer`` are the GRACEFUL half (:func:`soft_stop_inflight`): only a
    provider that can end its call cleanly — returning a normal, truncated response rather than
    raising — registers a ``soft_closer``. A soft stop never sets ``aborted``.
    """

    __slots__ = ("aborted", "closed", "closer", "session_id", "soft_closer", "soft_stopped")

    def __init__(
        self, session_id: str, closer: Callable[[], None], soft_closer: Callable[[], None] | None = None
    ) -> None:
        self.session_id = session_id
        self.closer = closer
        self.soft_closer = soft_closer
        self.aborted = False
        self.closed = False
        self.soft_stopped = False


_LOCK = threading.Lock()
# session_id -> that session's live stream registrations. A list, not a single slot: nothing stops a
# session from having two model calls in flight (a tool-loop turn and a secondary call on another
# thread), and a stop means all of them.
_STREAMS: dict[str, list[_Registration]] = {}
# session_id -> monotonic timestamp of an abort that found nothing to close. See _ARM_WINDOW_S.
_ARMED: dict[str, float] = {}


def register_stream(
    session_id: str, closer: Callable[[], None], *, soft_closer: Callable[[], None] | None = None
) -> object:
    """Record a closable in-flight stream for a session. Returns an opaque token to unregister with.

    ``closer`` is called from a FOREIGN thread (whoever handles the stop), exactly once, with no lock
    held. It must be safe there and it must be cheap — the SDK's ``MessageStream.close`` is both: it
    is a straight ``httpx.Response.close()``, which is idempotent and does not touch the iterator.

    If a stop for this session arrived in the last :data:`_ARM_WINDOW_S` seconds and found nothing to
    close, the returned token comes back ALREADY aborted, and the arm is consumed. That closes the
    only way this design can lose a stop: an abort that lands between the kernel deciding to call the
    model and the SDK producing a handle to close.

    ``soft_closer`` (optional) opts the stream into :func:`soft_stop_inflight`; same calling rules as
    ``closer``.
    """
    reg = _Registration(session_id, closer, soft_closer)
    if not session_id:
        # No id ⇒ not addressable by any stop, so there is nothing to index. Still return a live
        # token so the caller's unregister/abort-check path needs no special case.
        return reg
    with _LOCK:
        armed_at = _ARMED.pop(session_id, None)
        if armed_at is not None and (_now() - armed_at) <= _ARM_WINDOW_S:
            reg.aborted = True
        _STREAMS.setdefault(session_id, []).append(reg)
    return reg


def unregister_stream(session_id: str, token: object) -> None:
    """Drop a stream registration. Safe to call twice; safe if never registered."""
    if not session_id or not isinstance(token, _Registration):
        return
    with _LOCK:
        regs = _STREAMS.get(session_id)
        if not regs:
            return
        # Identity removal: two registrations for one session are distinct objects and
        # ``_Registration`` has no ``__eq__``, so ``remove`` compares by identity.
        try:
            regs.remove(token)
        except ValueError:
            return
        if not regs:
            _STREAMS.pop(session_id, None)


def abort_inflight(session_id: str, *, arm: bool = True) -> bool:
    """Close every in-flight stream for the session. Returns whether anything was closed.

    Two effects, in this order, and the order is the contract:

    1. Every live registration is marked ``aborted`` UNDER THE LOCK. This is the verdict the
       streaming loop reads, so it is in place before any reader can be woken. The same critical
       section atomically CLAIMS each closer (``closed = True``), so at-most-once is settled by the
       lock rather than by timing: a concurrent abort that arrives later sees ``closed`` and skips.
    2. Each claimed closer then runs OUTSIDE the lock. A closer reaches into httpx/httpcore and
       ultimately ``socket.close()``; holding ``_LOCK`` across that would let a slow teardown block
       the next stop, and a closer that re-entered this module would deadlock.

    Returns ``True`` when at least one live registration was present. ``False`` means there was
    nothing in flight — in which case the abort is ARMED for a short window so the model call this
    stop was aimed at still dies if it is only just starting (see :func:`register_stream`).

    ``arm=False`` closes only LIVE registrations and never arms. For a caller that already has its
    own between-calls check and must not leave a stale arm for the session's NEXT, legitimate turn:
    the deadline watchdog, which polls instead (``delegation.spawn._DeadlineWatchdog``).
    """
    if not session_id:
        return False
    claimed: list[_Registration] = []
    with _LOCK:
        regs = _STREAMS.get(session_id)
        if not regs:
            if arm:
                _ARMED[session_id] = _now()
            return False
        for reg in regs:
            reg.aborted = True  # verdict BEFORE the close — see the docstring
            if not reg.closed:
                reg.closed = True  # claim, still under the lock — at-most-once
                claimed.append(reg)
    # Closers run OUTSIDE the lock: a slow teardown no longer blocks the next stop, and a closer
    # that re-enters this module (an unregister on the way out) can acquire _LOCK without deadlock.
    for reg in claimed:
        _invoke_closer(reg)
    return True


def disarm(session_id: str) -> bool:
    """Drop any pending armed abort for *session_id*. Returns whether one was actually cleared.

    The arm exists to catch a model call this session's stop was aimed at but that had not yet
    registered a closable stream. It is one-shot and short — but "the next registration for that
    session" is not necessarily the call the stop meant. A force CLOSE aborts the host's own stream,
    so a session idle at that moment gets armed; the user then reopens the conversation and types,
    and THAT turn's first model call is the next registration. It comes back already-aborted and the
    turn dies with ``StreamAborted`` for no reason the user can see.

    So an explicit human turn disarms first. That is the same boundary the gateway treats as "the
    human has resumed this session" for its close fence, and it is the one signal that distinguishes
    a fresh intent from the turn the stop was aimed at — which is precisely what this module cannot
    tell from a session id alone.
    """
    if not session_id:
        return False
    with _LOCK:
        return _ARMED.pop(session_id, None) is not None


def soft_stop_inflight(session_id: str) -> bool:
    """GRACEFUL stop (MD-1): ask every live stream of the session that opted in to END CLEANLY.

    For a host's graceful Stop on a provider whose single "model call" is a whole multi-tool run (the
    one-shot claude_code CLI turn): the kernel's interrupt flag is read only after that call returns,
    so without this the turn runs every remaining tool round first. A soft stop marks the
    registration ``soft_stopped`` (the provider's tool gate then denies further tools) and runs its
    ``soft_closer`` once; the provider returns a normal, truncated response — NOT ``StreamAborted`` —
    and the kernel exits the turn as ``interrupted_by_user`` with its partial text persisted.

    Never arms (a graceful stop that found nothing live is the kernel loop head's to honour) and
    never touches a registration without a ``soft_closer`` (an api stream, whose closed socket would
    read as a transient fault). Returns whether anything was soft-stopped.
    """
    if not session_id:
        return False
    claimed: list[_Registration] = []
    with _LOCK:
        for reg in _STREAMS.get(session_id, ()):
            if reg.soft_closer is None or reg.aborted or reg.soft_stopped:
                continue
            reg.soft_stopped = True  # verdict BEFORE the closer, as in abort_inflight
            claimed.append(reg)
    for reg in claimed:
        try:
            reg.soft_closer()  # type: ignore[misc]
        except Exception:  # noqa: BLE001 — a stop must never fail on a torn-down client
            logger.debug("soft_stop_inflight: closer raised for session %s", reg.session_id, exc_info=True)
    return bool(claimed)


def stream_soft_stopped(token: object) -> bool:
    """Whether ``token``'s stream was gracefully stopped (:func:`soft_stop_inflight`)."""
    return isinstance(token, _Registration) and token.soft_stopped


def stream_aborted(token: object) -> bool:
    """Whether ``token``'s stream has been aborted. The streaming loop's per-event stop check.

    Read without the lock on purpose: it runs once per SSE event on the hot path, and a plain bool
    read/write needs no mutual exclusion under CPython. The worst case is observing the flag one
    event late, which costs milliseconds — the close is racing the same read anyway.
    """
    return isinstance(token, _Registration) and token.aborted


def reset_for_tests() -> None:
    """Drop all registry state. Module-level tables outlive a test otherwise."""
    with _LOCK:
        _STREAMS.clear()
        _ARMED.clear()


def _invoke_closer(reg: _Registration) -> None:
    """Run a claimed registration's closer, swallowing whatever it raises.

    Never raises: a stop must not fail because a socket was already gone, and the ``aborted`` flag
    already guarantees the read is reported as a stop the moment it returns for any reason. One
    closer raising must not keep the rest from running, so the exception is caught per registration
    and the loop in :func:`abort_inflight` continues to the next.
    """
    try:
        reg.closer()
    except Exception:  # noqa: BLE001 — a stop must never fail on a torn-down socket
        logger.debug("abort_inflight: closer raised for session %s", reg.session_id, exc_info=True)
