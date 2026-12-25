"""In-process session-updates hub: the multiplexed channel for live fan-out child frames (wave 2,
plan §3.3 / I4).

Live fan-out progress (a child's derived status and tool beats) travels over this ONE multiplexed
channel rather than one stream per child. This module is that channel:

* :func:`publish` is thread-safe and non-blocking. It is called from the fan-out bridge's sink on the
  fan-out loop or any worker thread, and hops each frame onto the subscriber's own event loop.
* :func:`subscribe` is called by a consumer on its own loop (the desktop core subscribes once at
  boot). Each subscriber gets a BOUNDED queue; when a slow consumer falls behind, the OLDEST frame is
  dropped (the child-panel refresh re-converges it), so a stuck consumer can never grow memory.
* Frames are scoped to their owner: a subscriber sees a frame only when its caller identity equals the
  host session's owner (the desktop: both are ``"local"``).

With no subscriber (the CLI, headless runs, every test that does not subscribe) :func:`publish` is a
dict lookup and returns 0. Nothing here creates a thread, a loop or a task.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "CHILD_EVENT_FRAME",
    "DEFAULT_QUEUE_MAX",
    "child_event_frame",
    "publish",
    "reset_for_tests",
    "subscribe",
    "subscriber_count",
    "unsubscribe",
]

#: The frame ``type`` for one fan-out child update (WAVE2_INTERFACES.md §5.D "UI transport").
CHILD_EVENT_FRAME = "child_event"

#: Per-connection backlog bound. A burst of a few hundred beats is normal for a wide fan-out; past this
#: the client is not reading and the oldest frames are the least useful ones.
DEFAULT_QUEUE_MAX = 512


@dataclass
class _Subscriber:
    queue: asyncio.Queue[dict[str, Any]]
    loop: asyncio.AbstractEventLoop
    caller: str
    dropped: int = 0


_lock = threading.Lock()
_subscribers: dict[int, _Subscriber] = {}
_ids = itertools.count(1)


def child_event_frame(*, host_session_id: str, child_session_id: str, event: dict[str, Any]) -> dict[str, Any]:
    """``{"type":"child_event","host_session_id","child_session_id","event"}`` — ``event`` is the
    ``session.child_session.updated`` payload a consumer applies as a PATCH."""
    return {
        "type": CHILD_EVENT_FRAME,
        "host_session_id": host_session_id,
        "child_session_id": child_session_id,
        "event": event,
    }


def subscribe(caller: str = "local", *, maxsize: int = DEFAULT_QUEUE_MAX) -> asyncio.Queue[dict[str, Any]]:
    """Register one subscriber (the desktop core's). MUST be called on the subscriber's running loop."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max(1, int(maxsize)))
    with _lock:
        _subscribers[next(_ids)] = _Subscriber(queue=queue, loop=loop, caller=caller)
    return queue


def unsubscribe(queue: asyncio.Queue[dict[str, Any]]) -> None:
    """Drop the connection's registration (idempotent; call it in the handler's ``finally``)."""
    with _lock:
        for key in [k for k, sub in _subscribers.items() if sub.queue is queue]:
            del _subscribers[key]


def subscriber_count() -> int:
    with _lock:
        return len(_subscribers)


def _offer(sub: _Subscriber, frame: dict[str, Any]) -> None:
    """Runs ON the subscriber's loop: put, dropping the oldest frame when full."""
    while True:
        try:
            sub.queue.put_nowait(frame)
            return
        except asyncio.QueueFull:
            try:
                sub.queue.get_nowait()
                sub.dropped += 1
            except asyncio.QueueEmpty:  # pragma: no cover - a concurrent drain emptied it
                continue


def publish(frame: dict[str, Any], *, owner: str | None) -> int:
    """Deliver ``frame`` to every subscriber whose caller is ``owner``. Thread-safe, never blocks,
    never raises. ``owner=None`` (unknown owner) delivers to nobody: fail closed rather than leak one
    user's child status to another. Returns the number of subscribers it was handed to."""
    if owner is None:
        return 0
    with _lock:
        targets = [sub for sub in _subscribers.values() if sub.caller == owner]
    delivered = 0
    for sub in targets:
        try:
            if sub.loop.is_closed():
                unsubscribe(sub.queue)
                continue
            sub.loop.call_soon_threadsafe(_offer, sub, frame)
            delivered += 1
        except RuntimeError:  # the loop closed between the check and the call
            unsubscribe(sub.queue)
        except Exception:  # noqa: BLE001 — a display rail must never break its publisher
            logger.debug("session-updates hub publish failed", exc_info=True)
    return delivered


def reset_for_tests() -> None:
    with _lock:
        _subscribers.clear()
