"""Change-event dispatcher for the region buffer (plan 02 section 3.13, build item BUF8).

The store (BUF6) emits a :class:`~scigent.workspace.buffer.types.ChangeEvent` for every commit and
every external reload or merge. It does so **under the file mutex, in commit order**, so the hook it
calls must only enqueue. :class:`EventDispatcher` is that hook: :meth:`EventDispatcher.post` is a
non-blocking append, and subscriber callbacks run later on one dedicated daemon thread, never under
a file mutex. One FIFO queue and one thread keep the commit order across files, which the graph's
incremental update (GR6) relies on.

- A callback that raises is logged and skipped; the others still receive the event.
- A slow callback delays later deliveries but never a commit.
- Events posted while nobody is subscribed are dropped (nobody could have seen them).
- :meth:`EventDispatcher.wait_idle` blocks until everything posted so far has been delivered (tests
  and shutdown use it); :meth:`EventDispatcher.close` stops the thread after draining.

This module has no model-facing text. It is unrelated to ``scigent.workspace.events`` (the
telemetry vocabulary).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable

from scigent.workspace.buffer.types import ChangeEvent, Unsubscribe

__all__ = ["EventDispatcher", "Subscriber"]

logger = logging.getLogger(__name__)

Subscriber = Callable[[ChangeEvent], None]

_THREAD_NAME = "workspace-buffer-events"


class EventDispatcher:
    """FIFO delivery of change events to subscribers on one daemon thread."""

    def __init__(self, *, thread_name: str = _THREAD_NAME) -> None:
        self._thread_name = thread_name
        self._cv = threading.Condition(threading.Lock())
        self._queue: deque[ChangeEvent] = deque()
        self._subs: tuple[Subscriber, ...] = ()
        self._thread: threading.Thread | None = None
        self._delivering = 0  # events taken off the queue but not yet delivered to everyone
        self._closed = False
        self.delivered = 0
        self.errors = 0

    # ---- subscription ------------------------------------------------------------------------

    def subscribe(self, cb: Subscriber) -> Unsubscribe:
        """Register ``cb``; the returned function unregisters it (idempotent)."""
        if not callable(cb):
            raise TypeError("subscriber must be callable")
        token = _Token(cb)
        with self._cv:
            self._subs = (*self._subs, token)

        def _unsubscribe() -> None:
            with self._cv:
                self._subs = tuple(s for s in self._subs if s is not token)

        return _unsubscribe

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    # ---- posting (called under a file mutex: must stay cheap and never block) ----------------

    def post(self, ev: ChangeEvent) -> None:
        if not self._subs or self._closed:
            return
        with self._cv:
            if self._closed:
                return
            self._queue.append(ev)
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name=self._thread_name, daemon=True)
                self._thread.start()
            self._cv.notify_all()

    # ---- introspection, draining, shutdown ---------------------------------------------------

    @property
    def backlog(self) -> int:
        """Events posted but not yet fully delivered."""
        with self._cv:
            return len(self._queue) + self._delivering

    @property
    def thread_ident(self) -> int | None:
        t = self._thread
        return None if t is None else t.ident

    def wait_idle(self, timeout_s: float = 5.0) -> bool:
        """Block until every event posted so far is delivered; ``False`` on timeout."""
        if threading.current_thread() is self._thread:
            raise RuntimeError("wait_idle called from the dispatcher thread would deadlock")
        deadline = time.monotonic() + timeout_s
        with self._cv:
            while self._queue or self._delivering:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True

    def close(self, timeout_s: float = 5.0) -> None:
        """Deliver what is queued (bounded by ``timeout_s``), then stop the thread."""
        if threading.current_thread() is not self._thread:
            self.wait_idle(timeout_s)
        with self._cv:
            self._closed = True
            self._queue.clear()
            self._cv.notify_all()
            t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout_s)

    # ---- the dispatcher thread ---------------------------------------------------------------

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._queue and not self._closed:
                    self._cv.wait()
                if self._closed:
                    self._cv.notify_all()
                    return
                ev = self._queue.popleft()
                subs = self._subs
                self._delivering += 1
            try:
                for cb in subs:
                    try:
                        cb(ev)
                    except Exception:  # noqa: BLE001 - one bad subscriber never stops delivery
                        self.errors += 1
                        logger.exception("workspace.buffer: change-event subscriber failed")
            finally:
                with self._cv:
                    self._delivering -= 1
                    self.delivered += 1
                    self._cv.notify_all()


class _Token:
    """Wraps a callback so the same function can be subscribed twice and removed once."""

    __slots__ = ("cb",)

    def __init__(self, cb: Subscriber) -> None:
        self.cb = cb

    def __call__(self, ev: ChangeEvent) -> None:
        self.cb(ev)
