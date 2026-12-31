"""DV3: the global flush ledger (seq, watermark, coalescing) and the epoch fence (plan 03 3.3/3.6)."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections.abc import Callable

import pytest

from scigent.workspace.buffer.types import FlushOutcome
from scigent.workspace.errors import BARRIER_TIMEOUT, FLUSH_FAILED
from scigent.workspace.interfaces import BarrierOutcome, FlushFailure, FlushLedger, NullMetricsSink
from scigent.workspace.ledger import Barrier, Ledger, render_refusal


class ManualDispatch:
    """Collects flush jobs so a test decides when (and in which order) each one runs."""

    def __init__(self) -> None:
        self.jobs: list[Callable[[], None]] = []

    def __call__(self, fn: Callable[[], None]) -> None:
        self.jobs.append(fn)

    def run(self, i: int = 0) -> None:
        self.jobs.pop(i)()

    def run_all(self) -> None:
        while self.jobs:
            self.run()


class Recorder:
    """A flush function: records calls, returns a scripted status per path (default ok)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes | None]] = []
        self.status: dict[str, str] = {}

    def __call__(self, path: str, snapshot_fn: Callable[[], bytes] | None) -> FlushOutcome:
        data = snapshot_fn() if snapshot_fn is not None else None
        self.calls.append((path, data))
        st = self.status.get(path, "ok")
        return FlushOutcome(path, st, 1, error="PermissionError: locked" if st == "failed" else None)  # type: ignore[arg-type]


def _snap(b: bytes) -> Callable[[], bytes]:
    return lambda: b


def _manual(**kw: object) -> tuple[Ledger, ManualDispatch, Recorder]:
    d, r = ManualDispatch(), Recorder()
    return Ledger(r, dispatch=d, **kw), d, r  # type: ignore[arg-type]


def test_satisfies_pinned_protocol() -> None:
    led, _, _ = _manual()
    assert isinstance(led, FlushLedger)


def test_seq_is_global_and_monotonic(tmp_path) -> None:
    led, _, _ = _manual()
    seqs = [led.enqueue(str(tmp_path / f"f{i % 3}.py"), _snap(b"x")).seq for i in range(9)]
    assert seqs == list(range(1, 10))
    assert led.last_seq() == 9
    assert led.resolved_through() == 0


def test_watermark_with_out_of_order_completion(tmp_path) -> None:
    led, d, _ = _manual()
    for name in ("a", "b", "c"):
        led.enqueue(str(tmp_path / name), _snap(b"x"))
    assert len(d.jobs) == 3
    d.run(2)  # c (seq 3) finishes first
    assert led.resolved_through() == 0
    d.run(0)  # a (seq 1)
    assert led.resolved_through() == 1
    d.run(0)  # b (seq 2): contiguous prefix now 1..3
    assert led.resolved_through() == 3
    assert led.outstanding() == 0 and led.idle()


def test_watermark_property_random_orders(tmp_path) -> None:
    rnd = random.Random(1234)
    for _ in range(30):
        led, d, _ = _manual()
        resolved_seen = 0
        for _step in range(rnd.randint(5, 60)):
            if d.jobs and rnd.random() < 0.45:
                d.run(rnd.randrange(len(d.jobs)))
            else:
                led.enqueue(str(tmp_path / f"f{rnd.randrange(6)}"), _snap(b"x"))
            rt = led.resolved_through()
            assert rt >= resolved_seen  # monotone
            resolved_seen = rt
            with led._lock:
                unresolved = set(led._unresolved)
            expect = (min(unresolved) - 1) if unresolved else led.last_seq()
            assert rt == expect
        d.run_all()
        assert led.resolved_through() == led.last_seq()


def test_coalescing_per_file(tmp_path) -> None:
    led, d, rec = _manual()
    p = str(tmp_path / "a.py")
    led.enqueue(p, _snap(b"v1"))
    led.enqueue(p, _snap(b"v2"))
    led.enqueue(p, _snap(b"v3"))
    led.enqueue(str(tmp_path / "b.py"), _snap(b"b"))
    assert len(d.jobs) == 2  # one in flight per file; a's later enqueues wait as one follow-up
    d.run(0)  # a@1 done -> follow-up (seqs 2,3) dispatched at the newest content
    assert led.resolved_through() == 1
    assert len(d.jobs) == 2
    d.run(1)  # the follow-up
    assert led.resolved_through() == 3  # coalesced seqs complete together
    d.run_all()
    assert [c for c in rec.calls if c[0] == p] == [(p, b"v1"), (p, b"v3")]
    st = led.stats()
    assert st["coalesced"] == 1 and st["flushed"] == 3


def test_path_aliases_share_a_lane(tmp_path) -> None:
    led, d, _ = _manual()
    led.enqueue(str(tmp_path / "a.py"), _snap(b"1"))
    led.enqueue(str(tmp_path / "x" / ".." / "a.py"), _snap(b"2"))
    assert len(d.jobs) == 1


async def test_fence_idle_is_immediate() -> None:
    led, _, _ = _manual()
    b = Barrier(led)
    t0 = time.perf_counter()
    out = await b.fence("bash", timeout_s=5)
    assert out.ok and out.waited_ms == 0 and out.flushed == 0
    assert time.perf_counter() - t0 < 0.05


async def test_fence_is_an_epoch_snapshot(tmp_path) -> None:
    led, d, _ = _manual()
    led.enqueue(str(tmp_path / "a"), _snap(b"x"))
    task = asyncio.create_task(Barrier(led).fence("bash", timeout_s=5))
    await asyncio.sleep(0.01)
    led.enqueue(str(tmp_path / "b"), _snap(b"x"))  # after the snapshot: must not hold the fence
    d.run(0)
    out = await asyncio.wait_for(task, 2)
    assert out.ok and out.flushed == 1
    assert led.outstanding() == 1  # b still pending; the fence did not wait for it


async def test_fence_does_not_starve_under_continuous_enqueue(tmp_path) -> None:
    def slow_ok(path: str, fn: Callable[[], bytes] | None) -> FlushOutcome:
        time.sleep(0.003)
        return FlushOutcome(path, "ok", 1)

    led = Ledger(slow_ok, max_workers=4)
    stop = threading.Event()

    def hammer() -> None:
        i = 0
        while not stop.is_set():
            led.enqueue(str(tmp_path / f"f{i % 3}.py"), _snap(b"x"))  # same files: coalescing pressure
            i += 1
            time.sleep(0.0005)

    threads = [threading.Thread(target=hammer, daemon=True) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        await asyncio.sleep(0.05)
        b = Barrier(led)
        for _ in range(5):
            before = led.last_seq()
            t0 = time.perf_counter()
            out = await b.fence("bash", timeout_s=5)
            assert out.ok, out
            assert time.perf_counter() - t0 < 2.0
            assert led.resolved_through() >= before
        assert led.outstanding() > 0 or led.last_seq() > before  # writes kept flowing throughout
    finally:
        stop.set()
        for t in threads:
            t.join()
        rep = led.drain(5)
        led.close()
    assert rep.abandoned == 0


async def test_fence_timeout_outcome(tmp_path) -> None:
    gate = threading.Event()

    def blocked(path: str, fn: Callable[[], bytes] | None) -> FlushOutcome:
        gate.wait(5)
        return FlushOutcome(path, "ok", 1)

    led = Ledger(blocked, max_workers=2)
    p = str(tmp_path / "stuck.py")
    led.enqueue(p, _snap(b"x"))
    try:
        t0 = time.perf_counter()
        out = await Barrier(led).fence("bash", timeout_s=0.2)
        assert time.perf_counter() - t0 < 1.0
        assert out.timed_out and not out.ok and out.code == BARRIER_TIMEOUT
        assert out.pending == (p,)
        assert out.waited_ms >= 150
    finally:
        gate.set()
        led.drain(5)
        led.close()
    assert led.idle()


async def test_failed_outcome_is_sticky_and_retried_by_the_next_fence(tmp_path) -> None:
    led, d, rec = _manual()
    p = str(tmp_path / "locked.py")
    rec.status[p] = "failed"
    led.enqueue(p, _snap(b"x"))
    d.run_all()
    assert led.resolved_through() == 1  # failure resolves the seq (watermark moves)
    assert not led.idle()
    b = Barrier(led)
    task = asyncio.create_task(b.fence("bash", timeout_s=5))
    await asyncio.sleep(0.01)
    assert len(d.jobs) == 1  # the fence re-enqueued the failed file once
    d.run_all()  # still locked
    out = await task
    assert not out.ok and out.code == FLUSH_FAILED
    assert out.failed[0].path == p and "locked" in out.failed[0].error
    rec.status[p] = "ok"  # the user fixed the cause
    task = asyncio.create_task(b.fence("bash", timeout_s=5))
    await asyncio.sleep(0.01)
    d.run_all()
    out = await task
    assert out.ok
    assert led.idle() and led.failures() == ()


def test_raising_flush_and_raising_dispatch_become_failures(tmp_path) -> None:
    def boom(path: str, fn: object) -> FlushOutcome:
        raise OSError("disk on fire")

    d = ManualDispatch()
    led = Ledger(boom, dispatch=d)
    led.enqueue(str(tmp_path / "a"), _snap(b"x"))
    d.run_all()
    assert led.resolved_through() == 1
    assert "disk on fire" in led.failures()[0].error

    def bad_dispatch(fn: object) -> None:
        raise RuntimeError("pool gone")

    led2 = Ledger(Recorder(), dispatch=bad_dispatch)
    led2.enqueue(str(tmp_path / "b"), _snap(b"x"))
    assert led2.resolved_through() == 1  # never wedges
    assert "pool gone" in led2.failures()[0].error


async def test_conflict_seqs_carry_into_the_reconciled_reflush(tmp_path) -> None:
    p = str(tmp_path / "c.py")
    d = ManualDispatch()
    calls: list[str] = []
    ledger_ref: list[Ledger] = []

    def flush(path: str, fn: object) -> FlushOutcome:
        calls.append(path)
        return FlushOutcome(path, "conflict" if len(calls) == 1 else "ok", 1)

    def on_result(path: str, seq: int, out: FlushOutcome) -> None:
        if out.status == "conflict":  # the buffer 3-way merges and re-enqueues
            ledger_ref[0].enqueue(path, _snap(b"merged"))

    led = Ledger(flush, dispatch=d, on_result=on_result)
    ledger_ref.append(led)
    led.enqueue(p, _snap(b"x"))
    task = asyncio.create_task(Barrier(led).fence("bash", timeout_s=5))
    await asyncio.sleep(0.01)
    d.run(0)  # conflict -> carried, not resolved
    await asyncio.sleep(0.01)
    assert not task.done()
    assert led.resolved_through() == 0
    d.run(0)  # the re-flush of the merged content
    out = await asyncio.wait_for(task, 2)
    assert out.ok and led.idle()
    assert led.stats()["carried"] == 1


def test_conflict_without_reflush_resolves_cleanly(tmp_path) -> None:
    led, d, rec = _manual()
    p = str(tmp_path / "c.py")
    rec.status[p] = "conflict"  # disk wins (Q8); buffer reloaded, nothing to re-flush
    led.enqueue(p, _snap(b"x"))
    d.run_all()
    assert led.idle() and led.failures() == ()


def test_conflict_left_dirty_without_reflush_is_a_sticky_failure(tmp_path) -> None:
    # Review #10: reconcile gave up ("kept moving") or could not apply the merge, so the buffer
    # still owes disk its bytes and nothing re-enqueued them: never resolve that as a success.
    d, rec = ManualDispatch(), Recorder()
    p = str(tmp_path / "c.py")
    rec.status[p] = "conflict"
    led = Ledger(rec, dispatch=d, still_dirty=lambda path: True)
    led.enqueue(p, _snap(b"x"))
    d.run_all()
    assert led.resolved_through() == 1  # resolved (fences do not hang) ...
    assert not led.idle()  # ... but as a sticky failure
    (fail,) = led.failures()
    assert fail.path == p and "conflict" in fail.error
    assert led.stats()["conflicts"] == 1 and led.stats()["failed"] == 1
    assert led.retry_failed() == 1  # and it is re-enqueued for another try
    rec.status[p] = "ok"
    d.run_all()
    assert led.idle() and led.failures() == ()


def test_conflict_with_a_clean_buffer_and_no_reflush_still_resolves_cleanly(tmp_path) -> None:
    d, rec = ManualDispatch(), Recorder()
    p = str(tmp_path / "c.py")
    rec.status[p] = "conflict"  # disk won: the buffer reloaded clean
    led = Ledger(rec, dispatch=d, still_dirty=lambda path: False)
    led.enqueue(p, _snap(b"x"))
    d.run_all()
    assert led.idle() and led.failures() == ()


async def test_a_scoped_wait_reports_only_its_own_files_failures(tmp_path) -> None:
    # Review #9: a sticky failure on x.py must not make a successful write to y.py look unflushed.
    led, d, rec = _manual()
    x, y = str(tmp_path / "x.py"), str(tmp_path / "y.py")
    rec.status[x] = "failed"
    led.enqueue(x, _snap(b"x"))
    d.run_all()
    ty = led.enqueue(y, _snap(b"y"))
    d.run_all()
    assert led.path_of(ty.seq) == y
    own = await led.wait_resolved(ty.seq, 1, paths=[y])
    assert own.ok and own.failed == ()
    fence = await led.wait_resolved(ty.seq, 1)  # an unscoped wait (a fence) still sees x.py
    assert not fence.ok and fence.failed[0].path == x
    mine = await led.wait_resolved(ty.seq, 1, paths=[x])
    assert not mine.ok and mine.failed[0].path == x


async def test_on_slow_reports_pending_paths(tmp_path) -> None:
    led, d, _ = _manual()
    p = str(tmp_path / "slow.py")
    led.enqueue(p, _snap(b"x"))
    seen: list[tuple[str, ...]] = []
    task = asyncio.create_task(led.wait_resolved(led.last_seq(), 5, on_slow=seen.append, slow_after_s=0.05))
    await asyncio.sleep(0.15)
    assert seen == [(p,)]
    d.run_all()
    out = await asyncio.wait_for(task, 2)
    assert out.ok and out.waited_ms >= 50


def test_drain_reports_abandoned(tmp_path) -> None:
    led, d, _ = _manual()
    led.enqueue(str(tmp_path / "a"), _snap(b"x"))
    led.enqueue(str(tmp_path / "b"), _snap(b"x"))
    d.run(0)
    rep = led.drain(0.05)
    assert rep.flushed == 1 and rep.abandoned == 1


def test_metrics_sink_sees_every_flush(tmp_path) -> None:
    class Sink(NullMetricsSink):
        def __init__(self) -> None:
            self.events: list[tuple[str, int, bool | None]] = []

        def flush_start(self, root: str, path: str, seq: int) -> None:
            self.events.append(("start", seq, None))

        def flush_done(self, root: str, path: str, seq: int, ok: bool, ms: float) -> None:
            self.events.append(("done", seq, ok))

    sink = Sink()
    led, d, rec = _manual(metrics=sink)
    rec.status[str(tmp_path / "bad")] = "failed"
    led.enqueue(str(tmp_path / "good"), _snap(b"x"))
    led.enqueue(str(tmp_path / "bad"), _snap(b"x"))
    d.run_all()
    assert sink.events == [("start", 1, None), ("done", 1, True), ("start", 2, None), ("done", 2, False)]


def test_render_refusal_texts() -> None:
    ok = BarrierOutcome(waited_ms=3, flushed=1)
    assert render_refusal(ok, tool_name="contract_bash", allow_stale=True, timeout_s=30) is None
    t = BarrierOutcome(waited_ms=25000, flushed=0, timed_out=True, pending=("/r/a.py", "/r/b.py"))
    assert render_refusal(t, tool_name="contract_bash", allow_stale=True, timeout_s=30) == (
        "error: barrier_timeout \u2014 waited 30 s for 2 pending flushes (/r/a.py, /r/b.py); "
        "no command was run. Retry, or check the writer status."
    )
    assert "the process_document call was not run" in render_refusal(t, tool_name="process_document", allow_stale=False, timeout_s=25)  # type: ignore[operator]
    f = BarrierOutcome(waited_ms=1, flushed=0, failed=(FlushFailure("/r/a.py", 4, "PermissionError: locked"),))
    bash_txt = render_refusal(f, tool_name="contract_bash", allow_stale=True, timeout_s=30)
    assert bash_txt == (
        "error: flush_failed \u2014 buffered edits to /r/a.py are NOT on disk (PermissionError: locked); "
        "no command was run. Fix the cause (e.g. the file is locked), or pass allow_stale=true to run "
        "against disk as it is."
    )
    tool_txt = render_refusal(f, tool_name="process_document", allow_stale=False, timeout_s=25)
    assert tool_txt is not None and "allow_stale" not in tool_txt and tool_txt.endswith("then retry.")
    many = BarrierOutcome(waited_ms=1, flushed=0, timed_out=True, pending=tuple(f"/r/{i}" for i in range(8)))
    assert "and 3 more" in render_refusal(many, tool_name="contract_bash", allow_stale=True, timeout_s=30)  # type: ignore[operator]


@pytest.mark.parametrize("n_files", [1, 8])
async def test_threaded_completion_wakes_async_waiter(tmp_path, n_files: int) -> None:
    led = Ledger(Recorder(), max_workers=4)
    try:
        for i in range(50):
            led.enqueue(str(tmp_path / f"f{i % n_files}"), _snap(b"x"))
        out = await Barrier(led).fence("bash", timeout_s=5)
        assert out.ok
        assert led.resolved_through() >= 50
    finally:
        led.drain(5)
        led.close()
