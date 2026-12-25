"""Finding 18: nested delegators waiting on the shared fan-out executor must not starve it.

A B child's MCP tool body runs through ``asyncio.to_thread`` on the fan-out ``LoopThread``'s
executor; a nested ``delegate_task`` there waits (``spawn._await_nested_children``) for its
grandchildren, whose own tool bodies / finalization need a thread of the SAME pool. With more
waiters than pool workers that used to deadlock until the child timeout. No CLI, no model call.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest

from scigent.delegation import spawn
from scigent.model.providers import worker_process as wp

POOL = 8
DELEGATORS = POOL + 4  # more nested waiters than the pool has workers


class _DB:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def get_session(self, sid: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.rows.get(sid)
            return dict(row) if row else None


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _DB:
    fake = _DB()
    monkeypatch.setattr(spawn, "_state_db", lambda: fake)
    monkeypatch.setattr(spawn, "_NESTED_POLL_S", 0.01)
    return fake


def test_more_nested_waiters_than_pool_workers_do_not_deadlock(db: _DB) -> None:
    lt = wp.LoopThread("fanout-test", executor_workers=POOL)
    try:
        for i in range(DELEGATORS):
            db.rows[f"d{i}"] = {"status": "active"}
            db.rows[f"g{i}"] = {"status": "active"}
        started = threading.Barrier(POOL + 1, timeout=10)

        def delegator(i: int) -> str | None:
            # the nested delegate_task tool body: waits for its grandchild on a pool thread
            if i < POOL:
                started.wait()  # every pool worker is now held by a waiter
            return spawn._await_nested_children([f"g{i}"], deadline=time.monotonic() + 20, delegator_session_id=f"d{i}")

        def grandchild_finalize(i: int) -> None:
            # the grandchild's tool body / bridge finalization hops onto the same pool
            with db.lock:
                db.rows[f"g{i}"]["status"] = "completed"

        async def scenario() -> list[Any]:
            waits = [asyncio.to_thread(delegator, i) for i in range(DELEGATORS)]
            wait_tasks = [asyncio.ensure_future(w) for w in waits]
            return await asyncio.gather(*wait_tasks)

        fut = lt.submit(scenario())
        started.wait()  # all POOL workers blocked in nested waits
        finals = [lt.submit(asyncio.to_thread(grandchild_finalize, i)) for i in range(DELEGATORS)]
        t0 = time.monotonic()
        assert fut.result(15) == [None] * DELEGATORS  # every delegator saw its grandchild finish
        assert time.monotonic() - t0 < 10, "the waits only ended by timing out"
        for f in finals:
            f.result(5)
        assert lt.pool.compensation == 0  # every blocking section released its slot
    finally:
        lt.stop()


def test_managed_blocking_is_a_noop_off_the_pool() -> None:
    with wp.managed_blocking():
        pass
    lt = wp.LoopThread("fanout-noop", executor_workers=1)
    try:
        seen: list[int] = []

        def inside() -> None:
            with wp.managed_blocking():
                seen.append(lt.pool.compensation)

        lt.call(asyncio.to_thread(inside), 5)
        assert seen == [1] and lt.pool.compensation == 0
    finally:
        lt.stop()


# --------------------------------------------------------------------------------------------
# The owned elastic pool itself (no private ThreadPoolExecutor attributes).
# --------------------------------------------------------------------------------------------


def _wait_until(pred: Any, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_pool_nested_children_beyond_the_bound_do_not_deadlock() -> None:
    pool = wp.ElasticPool(max_workers=2, thread_name_prefix="nest")
    try:
        parents = 12  # > 8 parents, each blocked on a child that needs a thread of the same pool

        def child(i: int) -> int:
            return i * 10

        def parent(i: int) -> int:
            fut = pool.submit(child, i)
            with wp.managed_blocking():
                return fut.result(10)

        futs = [pool.submit(parent, i) for i in range(parents)]
        assert [f.result(15) for f in futs] == [i * 10 for i in range(parents)]
        assert pool.compensation == 0
    finally:
        pool.shutdown(wait=True)


def test_pool_deep_recursive_nesting_does_not_deadlock() -> None:
    pool = wp.ElasticPool(max_workers=1, thread_name_prefix="deep")
    try:

        def level(n: int) -> int:
            if n == 0:
                return 0
            fut = pool.submit(level, n - 1)
            with wp.managed_blocking():
                return 1 + fut.result(10)

        assert pool.submit(level, 10).result(15) == 10
        assert pool.compensation == 0
    finally:
        pool.shutdown(wait=True)


def test_pool_propagates_exceptions_and_keeps_serving() -> None:
    pool = wp.ElasticPool(max_workers=2, thread_name_prefix="exc")
    try:

        def boom() -> None:
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            pool.submit(boom).result(5)

        def blocked_boom() -> None:
            with wp.managed_blocking():
                raise KeyError("inside")

        with pytest.raises(KeyError):
            pool.submit(blocked_boom).result(5)
        assert pool.compensation == 0  # the slot is released on the exception path too
        assert pool.submit(lambda: 7).result(5) == 7
        assert list(pool.map(lambda x: x + 1, [1, 2, 3])) == [2, 3, 4]
    finally:
        pool.shutdown(wait=True)


def test_pool_shutdown_drains_joins_and_rejects() -> None:
    pool = wp.ElasticPool(max_workers=2, thread_name_prefix="shut")
    done: list[int] = []
    futs = [pool.submit(lambda i=i: (time.sleep(0.01), done.append(i))) for i in range(6)]
    pool.shutdown(wait=True)
    assert all(f.done() for f in futs) and sorted(done) == list(range(6))
    assert pool.worker_count == 0
    with pytest.raises(RuntimeError):
        pool.submit(lambda: None)


def test_pool_shutdown_cancel_futures_cancels_queued_work() -> None:
    pool = wp.ElasticPool(max_workers=1, thread_name_prefix="cancel")
    gate = threading.Event()
    running = pool.submit(gate.wait, 5)
    queued = [pool.submit(lambda: None) for _ in range(3)]
    assert _wait_until(lambda: running.running())
    pool.shutdown(wait=False, cancel_futures=True)
    assert all(f.cancelled() for f in queued)
    gate.set()
    assert running.result(5) is True
    assert _wait_until(lambda: pool.worker_count == 0)


def test_pool_shutdown_from_a_worker_does_not_self_join() -> None:
    pool = wp.ElasticPool(max_workers=1, thread_name_prefix="selfjoin")
    assert pool.submit(lambda: pool.shutdown(wait=True)).result(5) is None
    assert _wait_until(lambda: pool.worker_count == 0)


def test_pool_grows_while_blocking_then_shrinks_after_idle() -> None:
    pool = wp.ElasticPool(max_workers=1, thread_name_prefix="shrink", idle_s=0.05)
    try:
        release = threading.Event()

        def waiter() -> None:
            with wp.managed_blocking():
                release.wait(5)

        w = pool.submit(waiter)
        assert _wait_until(lambda: pool.compensation == 1)
        assert pool.max_workers == 2
        assert pool.submit(lambda: "ran").result(5) == "ran"  # the temporary worker served it
        assert pool.worker_count == 2
        release.set()
        w.result(5)
        assert pool.compensation == 0
        assert _wait_until(lambda: pool.worker_count == 1), "surplus worker never shrank"
        assert pool.submit(lambda: 1).result(5) == 1  # the core worker still serves
    finally:
        pool.shutdown(wait=True)


def test_pool_is_a_default_executor_and_uses_no_private_stdlib_state() -> None:
    import inspect

    src = inspect.getsource(wp.ElasticPool)
    for private in (
        "_work_queue",
        "_adjust_thread_count",
        "_max_workers",
        "_shutdown_lock",
        "_thread_name_prefix",
        "super().__init__",
    ):
        assert private not in src, private
    lt = wp.LoopThread("fanout-default", executor_workers=1)
    try:
        assert lt.call(asyncio.to_thread(threading.current_thread), 5).name.startswith("fanout-default-x")
    finally:
        lt.stop()
