"""Run blocking core calls off the GUI thread and deliver the result back on it.

``run_async(fn, *args, on_result=..., on_error=...)`` is the ONLY sanctioned way for a widget to call
a :class:`~scigent.platforms.qt.contracts.CoreFacade` method. ``fn`` runs on a pool thread; the
callbacks run on the thread that called ``run_async`` (the GUI thread) via a queued signal. If the
``context`` QObject (usually the calling widget) is destroyed first, the callbacks are dropped.
"""

from __future__ import annotations

import logging
import threading
import traceback
from collections.abc import Callable
from typing import Any

import shiboken6
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

logger = logging.getLogger(__name__)

_POOL: QThreadPool | None = None
_POOL_LOCK = threading.Lock()
_LIVE: set[_Relay] = set()


def io_pool() -> QThreadPool:
    """The pool for core/DB/file calls (separate from the global pool so rendering work cannot starve it)."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = QThreadPool()
            _POOL.setObjectName("scigent-qt-io")
            _POOL.setMaxThreadCount(8)
        return _POOL


class _Relay(QObject):
    done = Signal(object)
    failed = Signal(object)


class _Job(QRunnable):
    def __init__(self, relay: _Relay, fn: Callable[..., Any], args: tuple, kwargs: dict) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._relay, self._fn, self._args, self._kwargs = relay, fn, args, kwargs

    def run(self) -> None:  # pool thread
        try:
            result = self._fn(*self._args, **self._kwargs)
        except BaseException as exc:  # noqa: BLE001 - delivered to on_error on the GUI thread
            exc.__scigent_tb__ = traceback.format_exc()  # type: ignore[attr-defined]
            self._relay.failed.emit(exc)
        else:
            self._relay.done.emit(result)


def run_async(
    fn: Callable[..., Any],
    *args: Any,
    on_result: Callable[[Any], None] | None = None,
    on_error: Callable[[BaseException], None] | None = None,
    context: QObject | None = None,
    pool: QThreadPool | None = None,
    **kwargs: Any,
) -> None:
    """Run ``fn(*args, **kwargs)`` on a worker thread; deliver the outcome on the caller's thread."""
    relay = _Relay()  # lives on the calling (GUI) thread, so its slots run there
    _LIVE.add(relay)

    def alive() -> bool:
        # Checked at delivery instead of connecting to ``context.destroyed`` per call: a long-lived
        # widget would otherwise collect one connection per request over a working day.
        return context is None or shiboken6.isValid(context)

    def _finish() -> None:
        _LIVE.discard(relay)
        relay.deleteLater()

    def _ok(result: Any) -> None:
        try:
            if on_result is not None and alive():
                on_result(result)
        finally:
            _finish()

    def _err(exc: BaseException) -> None:
        try:
            if not alive():
                return
            if on_error is not None:
                on_error(exc)
            else:
                logger.error(
                    "unhandled core error in %s: %s\n%s",
                    getattr(fn, "__name__", fn),
                    exc,
                    getattr(exc, "__scigent_tb__", ""),
                )
        finally:
            _finish()

    relay.done.connect(_ok)
    relay.failed.connect(_err)
    (pool or io_pool()).start(_Job(relay, fn, args, kwargs))


def wait_for_pool(timeout_ms: int = 5000) -> bool:
    """Block until the IO pool is idle (tests and shutdown)."""
    return io_pool().waitForDone(timeout_ms)
