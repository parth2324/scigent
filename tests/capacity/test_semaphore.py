"""Global weighted process semaphore: weights, FIFO fairness, red-pressure queueing, timeouts."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from scigent.runtime.capacity import (
    CapacityTimeout,
    NullProcessSemaphore,
    ProcessSemaphore,
    WeightedProcessSemaphore,
)


def _acquire_in_thread(sem: WeightedProcessSemaphore, weight: float, order: list, tag: str, **kw) -> threading.Thread:
    def run() -> None:
        try:
            permit = sem.acquire(weight, label=tag, **kw)
            order.append(tag)
            order.append(permit)
        except CapacityTimeout as exc:
            order.append(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _wait_queued(sem: WeightedProcessSemaphore, n: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while sem.queue_length < n:
        assert time.monotonic() < deadline, "waiter never queued"
        time.sleep(0.005)


def test_protocol_conformance() -> None:
    assert isinstance(WeightedProcessSemaphore(100), ProcessSemaphore)
    assert isinstance(NullProcessSemaphore(), ProcessSemaphore)


def test_weighted_accounting_and_idempotent_release() -> None:
    sem = WeightedProcessSemaphore(1000)
    a = sem.acquire(420, kind="host")
    b = sem.acquire(570, kind="fanout")
    assert sem.in_use_mb == 990
    assert sem.try_acquire(360) is None  # E does not fit
    a.release()
    a.release()  # idempotent
    assert sem.in_use_mb == 570
    with sem.acquire(360) as c:
        assert sem.in_use_mb == 930
    assert c.released and sem.in_use_mb == 570
    b.release()
    assert sem.in_use_mb == 0


def test_blocks_13th_legacy_child_when_full() -> None:
    sem = WeightedProcessSemaphore(12 * 360)
    permits = [sem.acquire(360, kind="legacy_child") for _ in range(12)]
    with pytest.raises(CapacityTimeout) as ei:
        sem.acquire(360, kind="legacy_child", timeout=0.05)
    assert ei.value.code == "capacity_busy"
    permits[0].release()
    assert sem.acquire(360, kind="legacy_child", timeout=0.05) is not None


def test_fanout_timeout_code() -> None:
    sem = WeightedProcessSemaphore(100)
    held = sem.acquire(100)
    with pytest.raises(CapacityTimeout) as ei:
        sem.acquire(50, kind="fanout", timeout=0.02)
    assert ei.value.code == "fanout_capacity_full"
    held.release()


def test_strict_fifo_no_barging() -> None:
    """A big request at the head is not starved by small ones arriving later."""
    sem = WeightedProcessSemaphore(1000)
    held = sem.acquire(800)
    order: list = []
    t_big = _acquire_in_thread(sem, 600, order, "big")
    _wait_queued(sem, 1)
    assert sem.try_acquire(100) is None  # 100 would fit, but someone is queued ahead
    t_small = _acquire_in_thread(sem, 100, order, "small")
    _wait_queued(sem, 2)
    time.sleep(0.05)
    assert sem.in_use_mb == 800 and order == []  # small fits but waits behind the big head
    held.release()
    t_big.join(2)
    t_small.join(2)
    assert sorted(x for x in order if isinstance(x, str)) == ["big", "small"]
    assert sem.in_use_mb == 700


def test_timed_out_head_unblocks_followers() -> None:
    sem = WeightedProcessSemaphore(1000)
    held = sem.acquire(900)
    order: list = []
    t_big = _acquire_in_thread(sem, 500, order, "big", timeout=0.1)
    _wait_queued(sem, 1)
    t_small = _acquire_in_thread(sem, 100, order, "small", timeout=2.0)
    t_big.join(2)
    t_small.join(2)
    assert isinstance(order[0], CapacityTimeout)
    assert "small" in order
    held.release()


def test_oversized_request_runs_alone() -> None:
    sem = WeightedProcessSemaphore(300)
    p = sem.acquire(500)  # nothing held: granted rather than deadlocking
    assert sem.try_acquire(1) is None
    p.release()


def test_red_pressure_queues_then_drains() -> None:
    sem = WeightedProcessSemaphore(10_000)
    sem.set_paused(True)
    assert sem.try_acquire(10) is None
    order: list = []
    threads = [_acquire_in_thread(sem, 100, order, f"w{i}") for i in range(3)]
    _wait_queued(sem, 3)
    time.sleep(0.05)
    assert not [x for x in order if isinstance(x, str)]  # nothing granted while red
    sem.set_paused(False)
    for t in threads:
        t.join(2)
    assert sorted(x for x in order if isinstance(x, str)) == ["w0", "w1", "w2"]


def test_red_pressure_timeout_is_capacity_busy() -> None:
    sem = WeightedProcessSemaphore(10_000)
    sem.set_paused(True)
    with pytest.raises(CapacityTimeout) as ei:
        sem.acquire(10, kind="host", timeout=0.02)
    assert ei.value.code == "capacity_busy"


def test_lowering_capacity_never_revokes() -> None:
    sem = WeightedProcessSemaphore(1000)
    p = sem.acquire(800)
    sem.set_capacity(100)
    assert not p.released and sem.in_use_mb == 800
    assert sem.try_acquire(50) is None
    p.release()
    assert sem.try_acquire(50) is not None


def test_raising_capacity_grants_queued() -> None:
    sem = WeightedProcessSemaphore(100)
    held = sem.acquire(100)
    order: list = []
    t = _acquire_in_thread(sem, 100, order, "w")
    _wait_queued(sem, 1)
    sem.set_capacity(300)
    t.join(2)
    assert "w" in order
    held.release()


async def test_async_acquire_fifo_with_threads() -> None:
    sem = WeightedProcessSemaphore(1000)
    held = sem.acquire(1000)
    task = asyncio.create_task(sem.acquire_async(400, kind="fanout"))
    await asyncio.sleep(0.02)
    assert sem.queue_length == 1
    held.release()
    permit = await asyncio.wait_for(task, 2)
    assert permit.weight_mb == 400 and sem.in_use_mb == 400
    permit.release()


async def test_async_timeout_and_cancel_release_cleanly() -> None:
    sem = WeightedProcessSemaphore(100)
    held = sem.acquire(100)
    with pytest.raises(CapacityTimeout):
        await sem.acquire_async(50, kind="fanout", timeout=0.02)
    task = asyncio.create_task(sem.acquire_async(50))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sem.queue_length == 0
    held.release()
    assert sem.in_use_mb == 0


def test_null_semaphore_never_blocks() -> None:
    sem = NullProcessSemaphore()
    permits = [sem.acquire(10_000) for _ in range(50)]
    assert sem.in_use_mb == 500_000
    for p in permits:
        p.release()
    assert sem.in_use_mb == 0


def test_concurrent_stress_never_exceeds_capacity() -> None:
    sem = WeightedProcessSemaphore(1000)
    peak = [0.0]
    lock = threading.Lock()

    def worker(w: float) -> None:
        for _ in range(20):
            p = sem.acquire(w, timeout=5)
            with lock:
                peak[0] = max(peak[0], sem.in_use_mb)
            time.sleep(0.001)
            p.release()

    threads = [threading.Thread(target=worker, args=(w,)) for w in (420, 360, 570, 100, 250, 300)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert peak[0] <= 1000
    assert sem.in_use_mb == 0 and sem.queue_length == 0


def test_weight_adapter_matches_worker_process_protocol() -> None:
    from scigent.model.providers.worker_process import CapacitySemaphore
    from scigent.runtime.capacity import WeightCapacityAdapter

    sem = WeightedProcessSemaphore(1000)
    cap = WeightCapacityAdapter(sem, kind="host")
    assert isinstance(cap, CapacitySemaphore) if getattr(CapacitySemaphore, "_is_runtime_protocol", False) else True
    cap.acquire(420)
    cap.acquire(420)
    assert sem.in_use_mb == 840
    with pytest.raises(CapacityTimeout) as ei:
        sem.acquire(420, timeout=0.02)
    assert ei.value.code == "capacity_busy"
    cap.release(420)
    cap.release(420)
    cap.release(420)  # unmatched: ignored, never negative
    assert sem.in_use_mb == 0


def test_weight_adapter_with_worker_process_manager() -> None:
    """The real WorkerProcessManager accepts the adapter as its capacity (constructor contract)."""
    from scigent.model.providers.worker_process import WorkerProcessManager
    from scigent.runtime.capacity import WeightCapacityAdapter

    mgr = WorkerProcessManager(capacity=WeightCapacityAdapter(WeightedProcessSemaphore(1000)))
    try:
        assert isinstance(mgr.capacity, WeightCapacityAdapter)
    finally:
        close = getattr(mgr, "close_all", None) or getattr(mgr, "close", None)
        if close is not None:
            close()
