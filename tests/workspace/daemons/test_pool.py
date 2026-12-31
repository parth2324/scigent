"""DV2: generic devd pool (plan 03 3.2/3.3).

Acceptance: deficit round-robin fairness, per-caller in-flight caps, idle-only retirement on
``scale_to``, ContextVar propagation. Plus deadlines, worker resources, absorb and shutdown.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

from scigent.workspace.daemons.pool import (
    DEFAULT_PER_CALLER_CAP,
    FairQueue,
    Histogram,
    Pool,
    PoolClosed,
    _Job,
    discard_worker_resource,
    worker_resource,
)
from scigent.workspace.errors import NOT_FOUND, TIMEOUT
from scigent.workspace.interfaces import DaemonRequest, DaemonResult, Owner

VAR: contextvars.ContextVar[str] = contextvars.ContextVar("dv2_test_var", default="unset")


def owner(name: str, agent: str | None = None) -> Owner:
    return Owner(session_id=name, agent_id=agent, born_at=0.0)


def req(name: str, op: str = "op", payload: object = None, deadline_s: float | None = None) -> DaemonRequest:
    return DaemonRequest(caller=owner(name), op=op, payload=payload, deadline_s=deadline_s)


@pytest.fixture
def executor() -> Iterator[ThreadPoolExecutor]:
    ex = ThreadPoolExecutor(max_workers=16, thread_name_prefix="dv2-test")
    yield ex
    ex.shutdown(wait=True, cancel_futures=True)


async def settle(n: int = 5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def wait_until(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------------------------
# Deficit round-robin fairness
# ---------------------------------------------------------------------------------------------


async def test_flooding_caller_cannot_starve_a_sibling() -> None:
    order: list[str] = []

    async def handler(r: DaemonRequest) -> DaemonResult:
        order.append(r.caller.session_id)
        await asyncio.sleep(0)
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    flood = [asyncio.create_task(pool.submit(req("A"))) for _ in range(50)]
    await settle()
    late = [asyncio.create_task(pool.submit(req("B"))) for _ in range(5)]
    await settle()
    pool.scale_to(1)
    await asyncio.gather(*flood, *late)
    # B arrived after 50 A requests but is served alternately, not after the flood.
    assert order[:10] == ["A", "B"] * 5
    assert order.count("A") == 50 and order.count("B") == 5
    await pool.aclose()


async def test_three_callers_round_robin() -> None:
    order: list[str] = []

    def handler(r: DaemonRequest) -> DaemonResult:
        order.append(r.caller.session_id)
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    tasks = [asyncio.create_task(pool.submit(req(name))) for name in "AAAABBBBCCCC"]
    await settle()
    pool.scale_to(1)
    await asyncio.gather(*tasks)
    assert "".join(order) == "ABCABCABCABC"
    await pool.aclose()


async def test_cost_weighted_deficit_round_robin() -> None:
    order: list[str] = []

    async def handler(r: DaemonRequest) -> DaemonResult:
        order.append(r.caller.session_id)
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler, quantum=1.0)
    heavy = [asyncio.create_task(pool.submit(req("heavy"), cost=2.0)) for _ in range(30)]
    light = [asyncio.create_task(pool.submit(req("light"), cost=1.0)) for _ in range(30)]
    await settle()
    pool.scale_to(1)
    await asyncio.gather(*heavy, *light)
    first = order[:30]
    # Equal service per round: the cost-2 lane gets half as many requests through.
    assert first.count("light") == 20 and first.count("heavy") == 10
    await pool.aclose()


async def test_fair_key_separates_agents_of_one_session() -> None:
    order: list[str] = []

    async def handler(r: DaemonRequest) -> DaemonResult:
        order.append(r.caller.agent_id or "main")
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    main = [asyncio.create_task(pool.submit(DaemonRequest(caller=owner("s"), op="x"))) for _ in range(6)]
    child = [asyncio.create_task(pool.submit(DaemonRequest(caller=owner("s", "c1"), op="x"))) for _ in range(2)]
    await settle()
    pool.scale_to(1)
    await asyncio.gather(*main, *child)
    assert order[:4] == ["main", "c1", "main", "c1"]
    await pool.aclose()


async def test_fair_queue_unit_all_capped_returns_none() -> None:
    loop = asyncio.get_running_loop()
    q = FairQueue(per_caller_cap=1)

    def job(name: str) -> _Job:
        return _Job(req(name), 1.0, contextvars.copy_context(), loop.create_future(), 0.0, None)

    q.put(job("A"))
    q.put(job("A"))
    q.put(job("B"))
    a1 = q.pop_ready()
    b1 = q.pop_ready()
    assert a1 is not None and a1.key == "A/-"
    assert b1 is not None and b1.key == "B/-"
    assert q.pop_ready() is None  # A at its cap, B empty
    q.done(a1.key)
    a2 = q.pop_ready()
    assert a2 is not None and a2.key == "A/-"
    assert len(q) == 0
    with pytest.raises(ValueError):
        FairQueue(quantum=0)
    with pytest.raises(ValueError):
        FairQueue(per_caller_cap=0)


# ---------------------------------------------------------------------------------------------
# Per-caller in-flight caps
# ---------------------------------------------------------------------------------------------


async def _max_concurrency(kind: str, n_workers: int, n_requests: int) -> tuple[int, int, Pool]:
    gate = asyncio.Event()
    running: dict[str, int] = {}
    peak: dict[str, int] = {}

    async def handler(r: DaemonRequest) -> DaemonResult:
        k = r.caller.session_id
        running[k] = running.get(k, 0) + 1
        peak[k] = max(peak.get(k, 0), running[k])
        await gate.wait()
        running[k] -= 1
        return DaemonResult(ok=True)

    pool = Pool(kind, lambda op: handler)  # type: ignore[arg-type]
    pool.scale_to(n_workers)
    flood = [asyncio.create_task(pool.submit(req("A"))) for _ in range(n_requests)]
    await settle(10)
    other = asyncio.create_task(pool.submit(req("B")))
    await settle(10)
    b_started = peak.get("B", 0)
    gate.set()
    await asyncio.gather(*flood, other)
    return peak["A"], b_started, pool


@pytest.mark.parametrize(("kind", "cap"), [("reader", 8), ("bash", 2)])
async def test_per_caller_cap_bounds_one_caller_and_leaves_room(kind: str, cap: int) -> None:
    assert DEFAULT_PER_CALLER_CAP[kind] == cap  # type: ignore[index]
    peak_a, b_started, pool = await _max_concurrency(kind, n_workers=cap + 4, n_requests=cap * 3)
    assert peak_a == cap
    assert b_started == 1  # the sibling runs at once on a spare worker
    await pool.aclose()


async def test_writer_has_no_per_caller_cap() -> None:
    assert DEFAULT_PER_CALLER_CAP["writer"] is None
    peak_a, _b, pool = await _max_concurrency("writer", n_workers=10, n_requests=10)
    assert peak_a == 10
    await pool.aclose()


async def test_capped_lane_resumes_when_a_slot_frees_and_stats_report_it() -> None:
    gates = [asyncio.Event() for _ in range(4)]

    async def handler(r: DaemonRequest) -> DaemonResult:
        await gates[r.payload].wait()  # type: ignore[index]
        return DaemonResult(ok=True, value=r.payload)

    pool = Pool("reader", lambda op: handler, per_caller_cap=2)
    pool.scale_to(4)
    tasks = [asyncio.create_task(pool.submit(req("A", payload=i))) for i in range(4)]
    await settle(10)
    st = pool.stats()
    assert st.busy == 2 and st.queued == 2 and st.inflight_by_caller == {"A/-": 2}
    assert st.queued_by_caller == {"A/-": 2}
    gates[0].set()
    await tasks[0]
    await settle(10)
    assert pool.stats().busy == 2  # request 2 took the freed slot
    for g in gates:
        g.set()
    await asyncio.gather(*tasks)
    assert [t.result().value for t in tasks] == [0, 1, 2, 3]
    await pool.aclose()


# ---------------------------------------------------------------------------------------------
# scale_to: idle-only retirement
# ---------------------------------------------------------------------------------------------


async def test_scale_down_retires_idle_workers_only() -> None:
    gate = asyncio.Event()
    started = 0
    cancelled = False

    async def handler(r: DaemonRequest) -> DaemonResult:
        nonlocal started, cancelled
        started += 1
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    pool.scale_to(3)
    busy = [asyncio.create_task(pool.submit(req(f"c{i}"))) for i in range(2)]
    await wait_until(lambda: started == 2)
    pool.scale_to(1)
    await settle(10)
    st = pool.stats()
    assert st.workers == 1 and st.busy == 2 and st.retiring == 1
    assert len(pool._workers) == 2  # the idle worker exited at once; both busy ones still serve
    gate.set()
    results = await asyncio.gather(*busy)
    assert all(r.ok for r in results) and not cancelled
    await wait_until(lambda: len(pool._workers) == 1)
    assert pool.stats().retiring == 0
    await pool.aclose()


async def test_scale_up_revives_retiring_workers_before_spawning() -> None:
    gate = asyncio.Event()

    async def handler(r: DaemonRequest) -> DaemonResult:
        await gate.wait()
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    pool.scale_to(2)
    tasks = [asyncio.create_task(pool.submit(req(f"c{i}"))) for i in range(2)]
    await settle(10)
    pool.scale_to(0)
    assert pool.workers == 0 and len(pool._workers) == 2
    pool.scale_to(2)
    assert pool.workers == 2 and len(pool._workers) == 2  # no new tasks
    gate.set()
    await asyncio.gather(*tasks)
    await settle(10)
    assert len(pool._workers) == 2
    await pool.aclose()


async def test_zero_workers_queue_until_scaled() -> None:
    def handler(r: DaemonRequest) -> DaemonResult:
        return DaemonResult(ok=True, value=r.payload)

    pool = Pool("reader", lambda op: handler)
    t = asyncio.create_task(pool.submit(req("A", payload=7)))
    await settle(10)
    assert not t.done() and pool.stats().queued == 1
    pool.scale_to(1)
    assert (await t).value == 7
    await pool.aclose()


# ---------------------------------------------------------------------------------------------
# ContextVar propagation
# ---------------------------------------------------------------------------------------------


async def test_contextvars_reach_sync_handlers_on_the_executor(executor: ThreadPoolExecutor) -> None:
    seen: list[tuple[str, bool]] = []

    def handler(r: DaemonRequest) -> DaemonResult:
        seen.append((VAR.get(), threading.current_thread() is not threading.main_thread()))
        VAR.set("handler-wrote")  # must not leak back
        return DaemonResult(ok=True, value=VAR.get())

    pool = Pool("reader", lambda op: handler, executor=executor)
    pool.scale_to(4)

    async def caller(value: str) -> DaemonResult:
        VAR.set(value)
        return await pool.submit(req(value))

    results = await asyncio.gather(*(caller(f"v{i}") for i in range(8)))
    assert sorted(s for s, _ in seen) == sorted(f"v{i}" for i in range(8))
    assert all(on_thread for _, on_thread in seen)
    assert all(r.value == "handler-wrote" for r in results)
    assert VAR.get() == "unset"
    await pool.aclose()


async def test_contextvars_reach_async_handlers_and_do_not_leak() -> None:
    async def handler(r: DaemonRequest) -> DaemonResult:
        before = VAR.get()
        VAR.set("inside")
        await asyncio.sleep(0)
        return DaemonResult(ok=True, value=before)

    pool = Pool("writer", lambda op: handler)
    pool.scale_to(1)
    token = VAR.set("caller")
    try:
        assert (await pool.submit(req("A"))).value == "caller"
        assert VAR.get() == "caller"
    finally:
        VAR.reset(token)
    await pool.aclose()


async def test_explicit_context_is_used_and_copied(executor: ThreadPoolExecutor) -> None:
    def writer(r: DaemonRequest) -> DaemonResult:
        VAR.set("mutated")
        return DaemonResult(ok=True, value=r.payload)

    def reader(r: DaemonRequest) -> DaemonResult:
        return DaemonResult(ok=True, value=VAR.get())

    handlers = {"w": writer, "r": reader}
    pool = Pool("reader", handlers.get, executor=executor)
    pool.scale_to(2)
    ctx = contextvars.copy_context()
    ctx.run(VAR.set, "carried")
    # The same Context object for two concurrent requests: each run gets its own copy.
    a, b = await asyncio.gather(
        pool.submit(DaemonRequest(caller=owner("A"), op="r"), ctx=ctx),
        pool.submit(DaemonRequest(caller=owner("B"), op="w", payload=1), ctx=ctx),
    )
    assert a.value == "carried" and b.value == 1
    assert ctx[VAR] == "carried"
    await pool.aclose()


# ---------------------------------------------------------------------------------------------
# Results, errors, deadlines, cancellation
# ---------------------------------------------------------------------------------------------


async def test_unknown_op_exception_and_plain_return() -> None:
    def boom(r: DaemonRequest) -> DaemonResult:
        raise ValueError("handler failed")

    def plain(r: DaemonRequest) -> int:
        return 42

    handlers = {"boom": boom, "plain": plain}
    pool = Pool("reader", handlers.get)  # type: ignore[arg-type]
    pool.scale_to(1)
    missing = await pool.submit(req("A", op="nope"))
    assert not missing.ok and missing.code == NOT_FOUND and missing.detail["op"] == "nope"
    with pytest.raises(ValueError, match="handler failed"):
        await pool.submit(req("A", op="boom"))
    assert await pool.submit(req("A", op="plain")) == DaemonResult(ok=True, value=42)
    await pool.aclose()


async def test_deadline_expired_in_queue_never_runs() -> None:
    calls = 0

    def handler(r: DaemonRequest) -> DaemonResult:
        nonlocal calls
        calls += 1
        return DaemonResult(ok=True)

    pool = Pool("reader", lambda op: handler)
    t = asyncio.create_task(pool.submit(req("A", deadline_s=0.01)))
    await asyncio.sleep(0.05)
    pool.scale_to(1)
    res = await t
    assert res.code == TIMEOUT and res.detail["stage"] == "queued" and calls == 0
    assert pool.stats().timeouts == 1
    await pool.aclose()


async def test_deadline_while_running_async_cancels_handler() -> None:
    cancelled = asyncio.Event()

    async def handler(r: DaemonRequest) -> DaemonResult:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    pool.scale_to(1)
    res = await pool.submit(req("A", deadline_s=0.05))
    assert res.code == TIMEOUT and res.detail["stage"] == "running"
    await asyncio.wait_for(cancelled.wait(), 2)
    await pool.aclose()


async def test_deadline_while_running_sync_keeps_worker_and_slot_until_thread_returns(
    executor: ThreadPoolExecutor,
) -> None:
    release = threading.Event()

    def handler(r: DaemonRequest) -> DaemonResult:
        release.wait(5)
        return DaemonResult(ok=True)

    pool = Pool("bash", lambda op: handler, executor=executor)
    pool.scale_to(1)
    res = await pool.submit(req("A", deadline_s=0.05))
    assert res.code == TIMEOUT
    st = pool.stats()
    assert st.busy == 1 and st.inflight_by_caller == {"A/-": 1}  # the thread still runs
    release.set()
    await wait_until(lambda: pool.stats().busy == 0)
    assert pool.stats().inflight_by_caller == {}
    await pool.aclose()


async def test_cancelled_submitter_while_queued_is_skipped() -> None:
    ran: list[object] = []

    def handler(r: DaemonRequest) -> DaemonResult:
        ran.append(r.payload)
        return DaemonResult(ok=True)

    pool = Pool("reader", lambda op: handler)
    t1 = asyncio.create_task(pool.submit(req("A", payload=1)))
    t2 = asyncio.create_task(pool.submit(req("A", payload=2)))
    await settle()
    t1.cancel()
    await settle()
    assert pool.stats().queued == 1
    pool.scale_to(1)
    await t2
    assert ran == [2]
    await pool.aclose()


# ---------------------------------------------------------------------------------------------
# Hooks, stats, histogram
# ---------------------------------------------------------------------------------------------


async def test_hooks_and_histograms() -> None:
    arrivals: list[float] = []
    starts: list[tuple[float, float]] = []

    def handler(r: DaemonRequest) -> DaemonResult:
        return DaemonResult(ok=True)

    pool = Pool("reader", lambda op: handler, on_arrival=arrivals.append, on_start=lambda t, w: starts.append((t, w)))
    tasks = [asyncio.create_task(pool.submit(req("A"))) for _ in range(3)]
    await settle()
    assert len(arrivals) == 3 and starts == []  # arrivals only from submit; nothing started yet
    assert pool.stats().oldest_wait_s >= 0.0
    pool.scale_to(1)
    await asyncio.gather(*tasks)
    assert len(starts) == 3 and all(w >= 0 for _, w in starts)
    st = pool.stats()
    assert st.completed == 3 and st.queue_wait["count"] == 3 and st.service["count"] == 3
    await pool.aclose()


def test_histogram_quantiles_and_merge() -> None:
    h = Histogram()
    assert h.quantile(0.5) == 0.0
    for ms in (0.05, 0.3, 3, 3, 3, 40, 400_000):
        h.record(ms)
    assert h.quantile(0.5) == 5
    assert h.quantile(1.0) == 400_000  # overflow bucket reports the max
    g = Histogram()
    g.record(1)
    h.merge(g)
    snap = h.snapshot()
    assert snap["count"] == 8 and snap["max_ms"] == 400_000


# ---------------------------------------------------------------------------------------------
# Worker resources and absorb
# ---------------------------------------------------------------------------------------------


async def test_worker_resource_lazy_reused_discarded_and_closed(executor: ThreadPoolExecutor) -> None:
    made: list[int] = []
    closed: list[int] = []

    def factory() -> int:
        made.append(len(made))
        return made[-1]

    def handler(r: DaemonRequest) -> DaemonResult:
        if r.op == "noop":
            return DaemonResult(ok=True)
        res = worker_resource()
        if r.op == "kill":
            discard_worker_resource()
        return DaemonResult(ok=True, value=res)

    pool = Pool("bash", lambda op: handler, executor=executor, resource_factory=factory, resource_close=closed.append)
    pool.scale_to(1)
    assert (await pool.submit(req("A", op="noop"))).ok and made == []  # lazy
    assert (await pool.submit(req("A", op="use"))).value == 0
    assert (await pool.submit(req("A", op="use"))).value == 0  # reused by the same worker
    assert (await pool.submit(req("A", op="kill"))).value == 0
    assert closed == [0]
    assert (await pool.submit(req("A", op="use"))).value == 1  # recreated on next use
    pool.scale_to(0)
    await wait_until(lambda: not pool._workers)
    assert closed == [0, 1]
    with pytest.raises(RuntimeError):
        worker_resource()
    await pool.aclose()


async def test_absorb_hands_idle_resources_over_without_spawning(executor: ThreadPoolExecutor) -> None:
    made: list[str] = []
    closed: list[str] = []

    def make_child() -> str:
        made.append("child")
        return "shell-child"

    def make_parent() -> str:
        made.append("parent")
        return "shell-parent"

    def handler(r: DaemonRequest) -> DaemonResult:
        return DaemonResult(ok=True, value=worker_resource())

    child = Pool("bash", lambda op: handler, executor=executor, resource_factory=make_child)
    parent = Pool(
        "bash", lambda op: handler, executor=executor, resource_factory=make_parent, resource_close=closed.append
    )
    child.scale_to(1)
    assert (await child.submit(req("A"))).value == "shell-child"
    assert parent.absorb(child) == 1
    assert parent.workers == 0  # absorbing spawns nothing
    await wait_until(lambda: not child._workers)
    assert parent._spares == ["shell-child"]
    with pytest.raises(PoolClosed):
        await child.submit(req("A"))
    parent.scale_to(1)
    assert (await parent.submit(req("B"))).value == "shell-child"  # warm shell reused
    assert made == ["child"]
    await parent.aclose()
    assert closed == ["shell-child"]


async def test_absorb_moves_queued_requests_keeping_lanes() -> None:
    order: list[str] = []

    def handler(r: DaemonRequest) -> DaemonResult:
        order.append(r.caller.session_id)
        return DaemonResult(ok=True)

    child = Pool("reader", lambda op: handler)
    parent = Pool("reader", lambda op: handler)
    moved = [asyncio.create_task(child.submit(req(n))) for n in "AAAB"]
    own = [asyncio.create_task(parent.submit(req("C")))]
    await settle()
    assert parent.absorb(child) == 0
    assert parent.stats().queued == 5 and child.stats().queued == 0
    parent.scale_to(1)
    await asyncio.gather(*moved, *own)
    assert "".join(order) == "CABAA"
    await child.aclose()
    await parent.aclose()


async def test_absorb_busy_worker_hands_resource_after_finishing(executor: ThreadPoolExecutor) -> None:
    release = threading.Event()

    def handler(r: DaemonRequest) -> DaemonResult:
        res = worker_resource()
        if r.op == "slow":
            release.wait(5)
        return DaemonResult(ok=True, value=res)

    child = Pool("bash", lambda op: handler, executor=executor, resource_factory=lambda: "shell-c")
    parent = Pool("bash", lambda op: handler, executor=executor, resource_factory=lambda: "shell-p")
    child.scale_to(1)
    slow = asyncio.create_task(child.submit(req("A", op="slow")))
    await wait_until(lambda: child.stats().busy == 1)
    moved = asyncio.create_task(child.submit(req("B")))
    await settle()
    assert parent.absorb(child) == 1
    assert parent.stats().queued == 1 and child.stats().queued == 0
    release.set()
    assert (await slow).value == "shell-c"  # in-flight work finished where it was
    await wait_until(lambda: parent._spares == ["shell-c"])
    parent.scale_to(1)
    assert (await moved).value == "shell-c"
    await parent.aclose()


async def test_absorb_self_rejected() -> None:
    pool = Pool("reader", lambda op: None)
    with pytest.raises(ValueError):
        pool.absorb(pool)


# ---------------------------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------------------------


async def test_aclose_fails_queued_and_refuses_new_submits() -> None:
    gate = asyncio.Event()
    closed: list[str] = []

    async def handler(r: DaemonRequest) -> DaemonResult:
        worker_resource()
        await gate.wait()
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler, resource_factory=lambda: "r", resource_close=closed.append)
    pool.scale_to(1)
    running = asyncio.create_task(pool.submit(req("A")))
    await settle(10)
    queued = asyncio.create_task(pool.submit(req("B")))
    await settle()
    closer = asyncio.create_task(pool.aclose(timeout_s=5))
    await settle(10)
    with pytest.raises(PoolClosed):
        await queued
    gate.set()
    await closer
    assert (await running).ok  # the busy request finished
    assert closed == ["r"]
    with pytest.raises(PoolClosed):
        await pool.submit(req("C"))
    pool.scale_to(3)  # no-op once closed
    assert not pool._workers


async def test_aclose_cancels_stuck_async_workers_after_timeout() -> None:
    async def handler(r: DaemonRequest) -> DaemonResult:
        await asyncio.sleep(30)
        return DaemonResult(ok=True)

    pool = Pool("writer", lambda op: handler)
    pool.scale_to(1)
    t = asyncio.create_task(pool.submit(req("A")))
    await settle(10)
    await pool.aclose(timeout_s=0.05)
    assert not pool._workers
    t.cancel()
