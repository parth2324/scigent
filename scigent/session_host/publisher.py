"""The frame-publisher seam the session host and its rails publish through.

Every live rail (``turns.streaming_callbacks``, ``activity.activity_observer``, ``ChildStreams``,
``WakeStream``, ``IdleNotify`` and :class:`~scigent.session_host.host.SessionHost` itself) publishes
``(session_id, event_type, data)`` frames through one :class:`FramePublisher`. The desktop's
implementation is the Qt core's frame sink, which translates each frame into UI events; headless
callers use :class:`NullFramePublisher`.

INVARIANT: every publisher call runs on the event loop that owns the publisher (the loop
:meth:`SessionHost.start` was awaited on). Worker-thread producers hop onto it with
:func:`marshal_to_loop`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol, runtime_checkable


@runtime_checkable
class FramePublisher(Protocol):
    """Where a session's live frames go.

    ``publish`` returns how many live consumers the frame was handed to (``> 0`` = delivered); a
    publisher with no consumer for the session returns 0, which is a deliberate no-op rather than
    an error. The other three methods are the in-flight-replay surface the turn rails drive; a
    publisher that keeps no replay buffer implements them as no-ops.

    Since the web platform's SSE hub (the one replaying publisher) was removed, EVERY implementation
    (``QtFrameSink``, :class:`NullFramePublisher`) makes them no-ops. They are kept, pinned by
    ``docs/WEB_REMOVAL.md`` s2.1, for a future replaying sink; collapsing the protocol to ``publish``
    and dropping the rails' ``if_current``/checkpoint plumbing is an open follow-up (s8 there).
    """

    def publish(self, session_id: str, event_type: str, data: dict) -> int: ...

    def end_inflight(self, session_id: str) -> None: ...

    def checkpoint_inflight(self, session_id: str, response_id: str) -> None: ...

    def set_flush_hook(
        self,
        session_id: str,
        hook: Callable[[], bool] | None,
        *,
        if_current: Callable[[], bool] | None = None,
    ) -> None: ...


class NullFramePublisher:
    """A :class:`FramePublisher` with no consumers: ``publish`` returns 0, the rest are no-ops."""

    def publish(self, session_id: str, event_type: str, data: dict) -> int:  # noqa: ARG002
        return 0

    def end_inflight(self, session_id: str) -> None:  # noqa: ARG002
        return None

    def checkpoint_inflight(self, session_id: str, response_id: str) -> None:  # noqa: ARG002
        return None

    def set_flush_hook(
        self,
        session_id: str,  # noqa: ARG002
        hook: Callable[[], bool] | None,  # noqa: ARG002
        *,
        if_current: Callable[[], bool] | None = None,  # noqa: ARG002
    ) -> None:
        return None


def marshal_to_loop(loop: asyncio.AbstractEventLoop, fn: Callable[..., object], *args: object) -> bool:
    """Run ``fn(*args)`` on ``loop`` from a worker thread. Returns False when the loop is already gone.

    The one sanctioned way to satisfy the publisher's loop-affinity INVARIANT (module docstring)
    from off the loop. Every worker-thread publisher needs the same two-part guard, so it lives here
    once rather than being re-derived per caller: on shutdown the loop can close while beats/events
    are still firing, and ``call_soon_threadsafe`` then raises — which ``Topic.publish`` and the
    async drain both swallow, but only after logging a full ERROR traceback *per event*. The
    ``is_closed()`` pre-check is not atomic with the call, so the ``except`` is load-bearing, not
    belt-and-braces: teardown must be a quiet no-op, not a log flood.
    """
    if loop.is_closed():
        return False
    try:
        loop.call_soon_threadsafe(fn, *args)
        return True
    except RuntimeError:  # loop closed between the check and the call
        return False


__all__ = ["FramePublisher", "NullFramePublisher", "marshal_to_loop"]
