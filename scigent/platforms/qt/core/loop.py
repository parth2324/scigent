"""RealCore's private asyncio loop thread.

The session host's rails (idle notify, wake drain, wake stream, child streams) and the turn runner
marshal onto ONE owning loop; for the desktop that is this daemon-thread loop. ``SessionHost.start``,
``SessionHost.close`` and every ``SessionHost.post_event`` run here; sync host methods run on worker
threads, never on this loop.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

T = TypeVar("T")


class LoopThread:
    """A private asyncio loop on a daemon thread (the loop the session host's rails marshal onto)."""

    def __init__(self, name: str = "scigent-qt-core-loop") -> None:
        self._name = name
        self.loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self) -> asyncio.AbstractEventLoop:
        if self.loop is not None:
            return self.loop

        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            self._ready.set()
            try:
                loop.run_forever()
            finally:
                try:
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.run_until_complete(loop.shutdown_asyncgens())
                finally:
                    loop.close()

        self._thread = threading.Thread(target=_run, name=self._name, daemon=True)
        self._thread.start()
        self._ready.wait(10)
        assert self.loop is not None, "asyncio loop thread did not start"
        return self.loop

    @property
    def running(self) -> bool:
        return (
            self.loop is not None and not self.loop.is_closed() and self._thread is not None and self._thread.is_alive()
        )

    def submit(self, coro: Awaitable[T]) -> concurrent.futures.Future[T]:
        if self.loop is None:
            raise RuntimeError("loop thread not started")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)  # type: ignore[arg-type]

    def run(self, coro: Awaitable[T], timeout: float | None = None) -> T:
        if self._thread is threading.current_thread():
            raise RuntimeError("LoopThread.run called on its own loop thread (would deadlock)")
        return self.submit(coro).result(timeout)

    def call(self, fn: Callable[..., T], *args: Any, timeout: float | None = 30.0) -> T:
        """Run a plain callable ON the loop and wait for its result."""

        async def _wrap() -> T:
            return fn(*args)

        return self.run(_wrap(), timeout)

    def stop(self, timeout: float = 10.0) -> None:
        loop, thread = self.loop, self._thread
        if loop is None or thread is None:
            return
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        thread.join(timeout)
        self.loop = None
        self._thread = None
