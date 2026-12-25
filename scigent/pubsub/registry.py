"""Typed in-process pub/sub registry — the seam for the epic-ps migration (SOFT-1898, SOFT-1906).

One ``Topic[T]`` per named channel. Sync subscribers run inline on the publisher's thread (default);
async subscribers (opt-in via ``async_=True``) run on the topic's dedicated drain thread — the
publisher never blocks on them. SOFT-1906 owns the isolation contract, which is pinned by
``tests/pubsub/test_registry.py``.

**Convention:** any subscriber that touches sockets, DB, file I/O, external services, or any
operation with unbounded latency MUST pass ``async_=True``. Reviewers gate this in PR review — a
violation may stall an agent's hot path.

SOFT-3154 sharpens the socket clause, because it was being read one hop too wide: a handler that only
*marshals* to an event loop (``loop.call_soon_threadsafe`` — a ready-queue append) does no I/O on the
publisher's thread, however socket-bound the work it hands off is. The latency that clause guards
against lives on the loop, not here, so such a handler may be sync — and gains real-time ordering with
the publisher's other loop-marshaled frames by being so. ``session_host/activity.py``'s card
subscriber is the worked example; anything that WAITS on the handed-off work still needs
``async_=True``.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any, Generic, TypeVar, cast

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Far above real per-topic event volume, so drop-oldest only trips when the drain is genuinely stuck
# — a subscriber wedged on network/DB/lock — never under normal load. (Matches SOFT-1838's constant.)
_QUEUE_MAXSIZE = 2048

# How often to re-log the drop counter once overflow starts. First drop always logs; subsequent
# drops log every N so a stuck drain doesn't spam a WARNING per discarded event.
_DROP_LOG_EVERY = 512


class Topic(Generic[T]):
    """A named channel that carries payloads of exactly one Python class.

    **Sync subscribers** run inline on the publisher's thread with per-subscriber ``try/except``
    isolation and snapshot iteration (safe to ``unsubscribe`` mid-publish).

    **Async subscribers** (``async_=True``) run on the topic's dedicated drain thread — the publisher
    enqueues the event on a bounded queue and returns immediately. A slow or hung async subscriber
    can only stall the drain thread; the publisher never blocks. Overflow is drop-oldest,
    best-effort, with a WARNING logged on the first drop and every ``_DROP_LOG_EVERY`` thereafter.

    Drain thread starts LAZILY on the first ``async_=True`` subscribe. Topics without async subs
    pay zero thread / queue overhead.
    """

    def __init__(self, name: str, payload_cls: type[T]) -> None:
        self.name = name
        self.payload_cls = payload_cls
        # Sync subs run inline; async subs run on the drain thread.
        self._sync_subs: list[Callable[[T], None]] = []
        self._async_subs: list[Callable[[T], None]] = []
        # Lazy async machinery — allocated on first async_=True subscribe.
        self._lock = threading.Lock()  # guards sub-list mutations + drain-thread startup
        self._queue: queue.Queue[T] | None = None
        self._drain_thread: threading.Thread | None = None
        self._stop: threading.Event | None = None
        self._dropped = 0

    @property
    def _subscribers(self) -> list[Callable[[T], None]]:
        """Legacy backward-compat view: union of sync + async subs (order: sync first).

        Existing tests (``test_idle_push.py``, ``test_web_activity.py`` etc.) read this to count /
        inspect subscribers. Reads only; do not mutate.
        """
        return self._sync_subs + self._async_subs

    def publish(self, event: T) -> None:
        """Fan out ``event`` to sync subs inline; enqueue for async subs on the drain thread.

        Never blocks on an async subscriber. Sync subscribers may raise — the exception is logged
        and does not propagate to the publisher or block sibling subs (per-sub ``try/except``,
        snapshot iteration).
        """
        self._publish(event)

    def publish_with_adoption_receipt(self, event: T) -> bool:
        """Publish and report whether any subscriber adopted the event.

        A synchronous subscriber adopts only after returning normally. An async
        subscription adopts when its queue accepts the event; delivery remains
        nonblocking and subscriber failures stay isolated on the drain thread.
        """
        return self._publish(event)

    def _publish(self, event: T) -> bool:
        """Shared fan-out implementation for the legacy and receipt surfaces."""
        if not isinstance(event, self.payload_cls):
            raise TypeError(f"Topic {self.name!r} expects {self.payload_cls.__name__} but got {type(event).__name__}")
        adopted = False
        # 1) Sync fan-out inline.
        for fn in list(self._sync_subs):  # snapshot — safe if a sub unsubscribes mid-publish
            try:
                fn(event)
                adopted = True
            except Exception:  # noqa: BLE001 — publisher must never crash
                logger.exception("subscriber raised on topic=%s (sync)", self.name)
        # 2) Async fan-out via queue → drain thread (if any async subs exist).
        if self._queue is not None and self._async_subs:
            adopted = self._enqueue_or_drop(event) or adopted
        return adopted

    def subscribe(self, fn: Callable[[T], None], *, async_: bool = False) -> None:
        """Register ``fn`` as a subscriber.

        By default, ``fn`` runs synchronously on the publisher's thread. Pass ``async_=True`` if
        ``fn`` may block (network, DB, file I/O, external services) — the subscriber will run on
        the topic's drain thread instead. Same callable registered twice yields two calls per
        publish (no dedup — matches existing bus semantics).
        """
        with self._lock:
            if async_:
                self._async_subs.append(fn)
                self._ensure_drain_thread()  # lazy start / revive-if-dead
            else:
                self._sync_subs.append(fn)

    def unsubscribe(self, fn: Callable[[T], None]) -> None:
        """Remove ``fn`` from whichever list it's registered under. No-op if not registered."""
        with self._lock:
            for lst in (self._sync_subs, self._async_subs):
                try:
                    lst.remove(fn)
                    return
                except ValueError:
                    continue  # try the other list

    def join(self, timeout: float | None = None) -> bool:
        """Block until all queued events have been dispatched (or dropped). Test sync-point.

        Returns True when the drain queue reaches zero unfinished tasks; False on timeout.
        No-op returns True if the queue was never created (only sync subs on this topic).
        """
        q = self._queue
        if q is None:
            return True
        cond = q.all_tasks_done
        deadline = None if timeout is None else time.monotonic() + timeout
        with cond:
            while q.unfinished_tasks:
                if deadline is None:
                    cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                cond.wait(remaining)
            return True

    def _reset_for_tests(self) -> None:
        """Test-isolation hatch. Clears sync + async subs, tears down + swaps drain machinery."""
        with self._lock:
            self._sync_subs.clear()
            self._async_subs.clear()
            old_thread = self._drain_thread
            if self._stop is not None:
                self._stop.set()  # signal old drain to exit at next 0.1s get() timeout
            # Fresh state — an abandoned drain thread keeps the OLD queue/stop it captured.
            self._drain_thread = None
            self._stop = None
            self._queue = None
            self._dropped = 0
        if old_thread is not None:
            old_thread.join(timeout=0.2)  # best-effort; a wedged thread is left to be reaped

    # ---- internal: drain thread machinery (moved from ActivityBus shim, SOFT-1838) ----

    def _ensure_drain_thread(self) -> None:
        """Start the single daemon drain thread lazily (idempotent). Caller must hold ``self._lock``.

        Treats a *dead* thread as restartable — the loop is blanket-guarded so it should never die,
        but if it ever did we revive dispatch on the next async_=True subscribe.
        """
        if self._drain_thread is not None and self._drain_thread.is_alive():
            return
        if self._queue is None:
            self._queue = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        if self._stop is None:
            self._stop = threading.Event()
        self._drain_thread = threading.Thread(
            target=self._drain_loop,
            args=(self._queue, self._stop),  # bind CURRENT queue/stop so reset can swap them
            name=f"topic-{self.name}-drain",
            daemon=True,
        )
        self._drain_thread.start()

    def _drain_loop(self, q: queue.Queue[T], stop: threading.Event) -> None:
        """Pull events from the queue and fan out to async subs. A hung sub wedges only here."""
        while not stop.is_set():
            try:
                try:
                    event = q.get(timeout=0.1)  # bounded so a stopped/abandoned thread notices stop
                except queue.Empty:
                    continue
                try:
                    for fn in list(self._async_subs):  # snapshot — allow deregistration mid-drain
                        try:
                            fn(event)
                        except Exception:  # noqa: BLE001 — one bad sub must not stop siblings
                            logger.exception("subscriber raised on topic=%s (async)", self.name)
                finally:
                    q.task_done()  # balances get() so join()'s task accounting stays exact
            except Exception:  # noqa: BLE001 — sub-independent error must not kill the drain
                logger.exception("Topic drain loop error — keeping thread alive (topic=%s)", self.name)

    def _enqueue_or_drop(self, event: T) -> bool:
        """Enqueue ``event`` on the drain queue. On overflow, drop-oldest to admit the new one.

        Every discarded event is balanced by exactly one ``task_done`` so ``join()`` accounting
        stays exact — a dropped event is "done" for accounting; it will never dispatch.
        """
        q = self._queue
        assert q is not None  # caller (publish) checked
        try:
            q.put_nowait(event)
            return True
        except queue.Full:
            pass
        try:
            q.get_nowait()
            q.task_done()
        except queue.Empty:
            pass
        self._note_drop()
        try:
            q.put_nowait(event)
            return True
        except queue.Full:
            # Extreme concurrent burst; drop the new event too. No task_done to issue.
            self._note_drop()
            return False

    def _note_drop(self) -> None:
        """Bump the drop counter and WARNING-log on first drop + every ``_DROP_LOG_EVERY`` after."""
        self._dropped += 1
        if self._dropped == 1 or self._dropped % _DROP_LOG_EVERY == 0:
            logger.warning(
                "Topic %s queue full — dropping oldest beat (dropped=%s, drain likely stuck)",
                self.name,
                self._dropped,
            )


class PubSubRegistry:
    """Process-scoped topic registry. Topics are looked up by name.

    ``topic(name, cls)`` is idempotent for the same ``(name, cls)`` pair — the same Topic instance
    is returned. A second call with a DIFFERENT payload class for an existing name raises TypeError.

    ``_QUEUE_MAXSIZE`` is mirrored here so that test code reaching the registry instance via
    ``import scigent.pubsub.registry as reg_mod`` (which resolves to the singleton instance due to the
    ``__init__.py`` attribute shadow) can still read the constant.
    """

    _QUEUE_MAXSIZE: int = _QUEUE_MAXSIZE  # mirror for test access via the singleton

    def __init__(self) -> None:
        self._topics: dict[str, Topic[Any]] = {}
        # In practice every topic registers at module import (serialized by Python's import lock);
        # lock is defense-in-depth against a future caller constructing topics dynamically.
        self._lock = threading.Lock()

    def topic(self, name: str, payload_cls: type[T]) -> Topic[T]:
        with self._lock:
            existing = self._topics.get(name)
            if existing is None:
                new_topic: Topic[T] = Topic(name, payload_cls)
                self._topics[name] = new_topic
                return new_topic
            if existing.payload_cls is not payload_cls:
                raise TypeError(
                    f"Topic {name!r} already bound to {existing.payload_cls.__name__}, "
                    f"cannot re-bind to {payload_cls.__name__}"
                )
            return cast(Topic[T], existing)

    def reset_for_tests(self) -> None:
        """Test-isolation hatch. Clears every topic's subscribers + tears down async machinery."""
        for t in self._topics.values():
            t._reset_for_tests()
