"""The process feed of workspace file changes: files the workspace wrote to disk and external ops of unknown effect.

The runtime publishes ``written`` when a buffered flush or a write-through lands a file; the barrier
publishes ``external`` after a shell or ``fs_effect: external`` tool ran (``path`` is its scope, or
``None`` when any file may have changed). Subscribers run synchronously on the publishing thread, so
they must be quick and thread-safe; a failing subscriber is logged and skipped.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

__all__ = ["FileChange", "external", "subscribe", "written"]

log = logging.getLogger(__name__)

ChangeStage = Literal["written", "external"]


@dataclass(frozen=True, slots=True)
class FileChange:
    """One change: ``written`` names the file; ``external`` names its scope or ``None`` (anything)."""

    stage: ChangeStage
    path: str | None


Subscriber = Callable[[FileChange], None]

_lock = threading.Lock()
_subscribers: tuple[Subscriber, ...] = ()


def subscribe(cb: Subscriber) -> Callable[[], None]:
    """Deliver every later change to ``cb``; returns the unsubscribe function."""
    global _subscribers
    with _lock:
        _subscribers = (*_subscribers, cb)

    def unsubscribe() -> None:
        global _subscribers
        with _lock:
            _subscribers = tuple(s for s in _subscribers if s is not cb)

    return unsubscribe


def _publish(change: FileChange) -> None:
    for cb in _subscribers:
        try:
            cb(change)
        except Exception:  # noqa: BLE001 - one bad subscriber never stops the others or the writer
            log.warning("workspace changes: subscriber failed", exc_info=True)


def written(path: str) -> None:
    """A file landed on disk through the workspace. Never raises."""
    _publish(FileChange("written", path))


def external(scope: str | None) -> None:
    """An external op ran over ``scope`` (``None``: unknown). Never raises."""
    _publish(FileChange("external", scope))
