"""BUF8: the buffer registry end to end (store + flush + reconcile + ledger + change events).

Acceptance (plan section 6): LRU eviction of clean, unleased files only; the change-event
dispatcher runs callbacks off the file mutex; benchmarks are informational (``bench_buffer.py``).
Also covers ack-after-flush (Q7), on-read and hinted external detection, a flush conflict that
merges and re-flushes, flush failure with the retry timer, the singleton and the devd barrier.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import threading
import time
from pathlib import Path

import pytest

from scigent.workspace.buffer import registry as regmod
from scigent.workspace.buffer import types as btypes
from scigent.workspace.buffer.events import EventDispatcher
from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.store import FileBuffer
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    BufferLimits,
    BufferRefError,
    BufferRegistry,
    ChangeEvent,
    CreateFile,
    Edit,
    FlushOutcome,
    TextAnchor,
    region_id,
)
from scigent.workspace.interfaces import Owner

A = Owner("a", None, 1.0)
B = Owner("b", None, 2.0)
OK = BufferErrorCode.OK

SRC = "import os\n\n\ndef f():\n    return 1\n\n\ndef g():\n    return 2\n\n\nclass C:\n    def m(self):\n        return 'm'\n"


def _write(p: Path, text: str = SRC) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode())
    return str(p)


def R(path: str, *segs: str) -> str:
    return region_id(path, *segs)


@pytest.fixture
def reg() -> Registry:
    r = Registry(BufferLimits(lock_wait_s=1.0, flush_retry_s=0.05))
    yield r
    r.close(drain_s=2.0)


def _wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if pred():
                return True
        except PermissionError:  # Windows: a read racing the flush's os.replace sees a share lock
            pass
        time.sleep(0.005)
    return pred()


# --------------------------------------------------------------------------------------------
# Wiring, flush-ASAP and ack after flush
# --------------------------------------------------------------------------------------------


def test_implements_protocol_and_commit_flushes_asap(reg: Registry, tmp_path: Path) -> None:
    assert isinstance(reg, BufferRegistry)
    py = _write(tmp_path / "m.py")
    assert isinstance(reg.open(py), FileBuffer)
    r = reg.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 10"), A)
    assert r.ok and r.flush_ticket is not None and r.flush_ticket.seq >= 1
    assert "return 10" in reg.snapshot(py).text()  # visible at commit, before flush
    w = reg.wait_flushed(py, r.file_version, timeout_s=10)
    assert w.ok and w.flushed_version >= r.file_version
    assert Path(py).read_bytes() == reg.snapshot(py).text().encode()
    assert _wait_until(lambda: reg.ledger.idle())


def test_apply_acked_returns_after_flush(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    for i in range(5):
        old = "return 1" if i == 0 else f"return {i * 100}"
        r = reg.apply_acked(Edit(R(py, "f"), TextAnchor(old), f"return {(i + 1) * 100}"), A, timeout_s=10)
        assert r.ok, r
        assert f"return {(i + 1) * 100}".encode() in Path(py).read_bytes()  # on disk at ack
    new = str(tmp_path / "pkg" / "new.py")
    os.makedirs(os.path.dirname(new))
    r = reg.write_batch_acked([CreateFile(new, "x = 1\n"), Edit(R(py, "g"), TextAnchor("return 2"), "return 3")], A)
    assert r.ok and Path(new).read_bytes() == b"x = 1\n" and b"return 3" in Path(py).read_bytes()


def test_failed_acked_write_keeps_commit_and_retry_timer_recovers(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    py = _write(tmp_path / "m.py")
    reg.open(py)
    real = reg.flush_side.flush_file
    broken = threading.Event()
    broken.set()

    def flaky(path: str) -> FlushOutcome:
        if broken.is_set():
            return FlushOutcome(path, "failed", 0, error="disk full (simulated)")
        return real(path)

    monkeypatch.setattr(reg.flush_side, "flush_file", flaky)
    r = reg.apply_acked(Edit(R(py, "f"), TextAnchor("return 1"), "return 7"), A, timeout_s=5)
    assert r.code is BufferErrorCode.FLUSH_FAILED and "simulated" in r.detail["error"]
    assert r.detail["committed"]["changed"] == (R(py, "f"),)
    assert "return 7" in reg.snapshot(py).text() and b"return 7" not in Path(py).read_bytes()
    # Sticky in the ledger (every fence reports it, Q9); recorded just after on_result returns.
    assert _wait_until(lambda: bool(reg.ledger.failures()))
    broken.clear()  # "fix the cause": the 50 ms retry timer flushes without a new op
    assert _wait_until(lambda: b"return 7" in Path(py).read_bytes())
    assert _wait_until(lambda: not reg.ledger.failures())
    assert reg.wait_flushed(py, r.detail["committed"]["file_version"], timeout_s=5).ok


def test_wait_flushed_timeout_and_gone(tmp_path: Path) -> None:
    held: list = []
    r = Registry(dispatch=held.append)  # the "writer pool" never runs the job
    try:
        py = _write(tmp_path / "m.py")
        res = r.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 2"), A)
        w = r.wait_flushed(py, res.file_version, timeout_s=0.1)
        assert w.code is BufferErrorCode.TIMEOUT and not w.ok and w.waited_ms >= 90
        acked = r.apply_acked(Edit(R(py, "f"), TextAnchor("return 2"), "return 3"), A, timeout_s=0.05)
        assert acked.code is BufferErrorCode.TIMEOUT and acked.detail["paths"] == [py]
        for job in held:  # now let the writer pool run
            job()
        assert r.wait_flushed(py, acked.detail["committed"]["file_version"], timeout_s=5).ok
        os.remove(py)
        r.notify_external([py])
        assert r.wait_flushed(py, 999, timeout_s=1).code is BufferErrorCode.FILE_GONE
        with pytest.raises(BufferRefError) as ei:
            r.snapshot(py)
        assert ei.value.code is BufferErrorCode.FILE_GONE
    finally:
        r.close(drain_s=0.5)


# --------------------------------------------------------------------------------------------
# Change events: off the file mutex, in commit order, isolated subscribers
# --------------------------------------------------------------------------------------------


def test_events_delivered_off_mutex_on_dispatcher_thread(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    buf = reg.open(py)
    assert isinstance(buf, FileBuffer)
    seen: list[tuple[ChangeEvent, bool, int]] = []

    def cb(ev: ChangeEvent) -> None:
        free = buf.mutex.acquire(blocking=False)  # under the mutex this would fail
        if free:
            buf.mutex.release()
        seen.append((ev, free, threading.get_ident()))

    unsub = reg.subscribe(cb)
    assert reg.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 5"), A).ok
    assert reg.events.wait_idle(5)
    [(ev, free, ident)] = seen
    assert free and ident != threading.get_ident() and ident == reg.events.thread_ident
    assert ev.cause == "op" and ev.changed[0].id == R(py, "f") and ev.changed[0].change == "modified"
    unsub()
    assert reg.apply(Edit(R(py, "f"), TextAnchor("return 5"), "return 6"), A).ok
    assert reg.events.wait_idle(5) and len(seen) == 1


def test_slow_subscriber_never_blocks_commits_and_order_is_kept(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    gate = threading.Event()
    versions: list[int] = []

    def slow(ev: ChangeEvent) -> None:
        gate.wait(10)
        versions.append(ev.file_version)

    reg.subscribe(slow)
    t0 = time.perf_counter()
    cur = "return 1"
    for i in range(20):
        new = f"return {i + 100}"
        assert reg.apply(Edit(R(py, "f"), TextAnchor(cur), new), A).ok
        cur = new
    assert time.perf_counter() - t0 < 5.0  # commits proceeded while the subscriber was stuck
    assert reg.events.backlog >= 19
    gate.set()
    assert reg.events.wait_idle(10)
    assert versions == sorted(versions) and len(versions) == 20


def test_raising_subscriber_does_not_starve_others(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    got: list[ChangeEvent] = []

    def bad(_ev: ChangeEvent) -> None:
        raise RuntimeError("boom")

    reg.subscribe(bad)
    reg.subscribe(got.append)
    assert reg.apply(Edit(R(py, "g"), TextAnchor("return 2"), "return 4"), A).ok
    assert reg.events.wait_idle(5)
    assert len(got) == 1 and reg.events.errors == 1


def test_dispatcher_unit_behaviour() -> None:
    d = EventDispatcher()
    ev = ChangeEvent("/x.py", 1, (), "op")
    d.post(ev)  # nobody subscribed: dropped, no thread started
    assert d.thread_ident is None and d.backlog == 0
    got: list[ChangeEvent] = []
    unsub = d.subscribe(got.append)
    d.subscribe(got.append)  # the same callable twice is two subscriptions
    d.post(ev)
    assert d.wait_idle(5) and got == [ev, ev]
    unsub()
    unsub()  # idempotent
    d.post(ev)
    assert d.wait_idle(5) and len(got) == 3
    d.close()
    d.post(ev)
    assert len(got) == 3
    with pytest.raises(TypeError):
        d.subscribe("nope")  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# External changes through the registry
# --------------------------------------------------------------------------------------------


def test_on_read_and_hinted_external_reload(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    reg.open(py)
    events: list[ChangeEvent] = []
    reg.subscribe(events.append)
    Path(py).write_bytes(SRC.replace("return 2", "return 'disk'").encode())
    reg.notify_external([py])  # precise hint: reconciled now
    assert "return 'disk'" in reg.snapshot(py).text()
    assert reg.events.wait_idle(5) and events[-1].cause == "external"
    Path(py).write_bytes(SRC.replace("return 2", "return 'later'").encode())
    time.sleep(reg.limits.stat_throttle_s + 0.05)
    assert "return 'later'" in reg.snapshot(py).text()  # throttled on-read stat compare
    assert reg.sweep_external(str(tmp_path)) == []  # already in sync


def test_flush_conflict_merges_and_reflushes_both_sides(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    reg.open(py)
    with reg.pause_flush(str(tmp_path)):
        r = reg.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 'ours'"), A)
        assert r.ok
        time.sleep(0.05)
        Path(py).write_bytes(SRC.replace("return 2", "return 'theirs'").encode())  # external, other region
    assert reg.wait_flushed(py, r.file_version, timeout_s=10).ok
    assert _wait_until(lambda: reg.ledger.idle() and not reg.store.get(py).dirty)  # type: ignore[union-attr]
    disk = Path(py).read_bytes()
    assert b"return 'ours'" in disk and b"return 'theirs'" in disk
    assert disk == reg.snapshot(py).text().encode()


def test_conflict_reconcile_cannot_settle_is_sticky_and_retried(
    reg: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review #10: a flush conflict whose reconcile gives up leaves the edit dirty in the buffer;
    # the ledger must not resolve it as flushed (fences and acks would lie) and must retry it.
    py = _write(tmp_path / "m.py")
    reg.open(py)
    real = reg.reconciler.reconcile_external
    stuck = threading.Event()
    stuck.set()

    def maybe(paths):
        return [] if stuck.is_set() else real(paths)  # "kept moving": nothing applied

    monkeypatch.setattr(reg.reconciler, "reconcile_external", maybe)
    with reg.pause_flush(str(tmp_path)):
        r = reg.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 'ours'"), A)
        assert r.ok
        time.sleep(0.05)
        Path(py).write_bytes(SRC.replace("return 2", "return 'theirs'").encode())
    assert _wait_until(lambda: bool(reg.ledger.failures()))
    (fail,) = reg.ledger.failures()
    assert "conflict" in fail.error and b"return 'ours'" not in Path(py).read_bytes()
    assert reg.store.get(py).dirty  # type: ignore[union-attr]
    out = asyncio.run(reg.ledger.wait_resolved(r.flush_ticket.seq, 1, paths=[py]))  # type: ignore[union-attr]
    assert not out.ok  # the per-write ack does not claim the bytes are on disk
    stuck.clear()  # reconcile works again: the retry timer settles it without a new op
    assert _wait_until(lambda: reg.ledger.idle() and not reg.store.get(py).dirty, 10)  # type: ignore[union-attr]
    disk = Path(py).read_bytes()
    assert b"return 'ours'" in disk and b"return 'theirs'" in disk


def test_versions_stay_monotonic_across_eviction(reg: Registry, tmp_path: Path) -> None:
    # Review #7: a base version read before an LRU eviction must not match the reloaded buffer,
    # or a write on that stale base silently overwrites an external edit made meanwhile.
    from scigent.workspace.buffer.types import ReplaceRegion, WriteFile

    py = _write(tmp_path / "m.py")
    f_id = R(py, "f")
    before = {v.id: v.version for v in reg.snapshot(py).regions}
    assert reg.store.discard_if_idle(py)  # clean, unleased: evicted
    user = SRC.replace("return 1", "return 'user'")
    Path(py).write_bytes(user.encode())  # the user edits f while it is not resident
    snap = reg.snapshot(py)  # transparent reload
    after = {v.id: v.version for v in snap.regions}
    assert after.keys() == before.keys() and all(after[k] > before[k] for k in before)
    agent = SRC.replace("return 1", "return 'agent'")
    stale = reg.apply(WriteFile(py, agent, base_versions={f_id: before[f_id]}), A)
    assert stale.code is BufferErrorCode.STALE
    stale = reg.apply(ReplaceRegion(f_id, "def f():\n    return 'agent'", base_version=before[f_id]), A)
    assert stale.code is BufferErrorCode.STALE
    assert reg.snapshot(py).text() == user
    # A region removed and re-added never reuses a version the removed one handed out.
    gone = reg.apply(WriteFile(py, user.replace("def f():\n    return 'user'\n\n\n", ""), force=True), A)
    assert gone.ok and f_id not in {v.id for v in reg.snapshot(py).regions}
    back = reg.apply(WriteFile(py, user, force=True), A)
    assert back.ok and reg.resolve(f_id).version > after[f_id]


# --------------------------------------------------------------------------------------------
# LRU eviction: clean, unleased files only
# --------------------------------------------------------------------------------------------


def _resident(reg: Registry) -> set[str]:
    return {os.path.normcase(p) for p in reg.resident()}


def test_lru_evicts_only_clean_unleased_files(tmp_path: Path) -> None:
    held: list = []
    reg = Registry(BufferLimits(max_files=2), dispatch=held.append, evict_check_s=3600)
    try:
        leased = _write(tmp_path / "leased.py")
        dirty = _write(tmp_path / "dirty.py")
        clean = _write(tmp_path / "clean.py")
        extra = _write(tmp_path / "extra.py")
        reg.open(leased)
        assert reg.claim([R(leased, "f")], A).ok
        reg.open(dirty)
        assert reg.apply(Edit(R(dirty, "f"), TextAnchor("return 1"), "return 9"), A).ok  # flush never runs
        reg.release_owner(A)  # the dirty file is now unleased but still dirty
        assert reg.claim([R(leased, "f")], A).ok
        reg.open(clean)  # 3 resident > 2, but leased, dirty and just-opened are all kept
        assert len(reg.resident()) == 3 and reg.evicted == 0
        reg.open(extra)  # the pass takes `clean`: the only clean, unleased, older file
        res = _resident(reg)
        assert os.path.normcase(leased) in res and os.path.normcase(dirty) in res
        assert os.path.normcase(extra) in res and os.path.normcase(clean) not in res
        assert reg.evicted == 1 and reg.store.get(dirty).dirty  # type: ignore[union-attr]
        # Transparent reload after eviction; the pass it triggers takes `extra` (LRU, clean).
        assert "return 1" in reg.snapshot(clean).text()
        assert os.path.normcase(extra) not in _resident(reg) and reg.evicted == 2
        # Once flushed and unleased, the others become evictable.
        for job in held:
            job()
        reg.release_owner(A)
        assert _wait_until(lambda: not reg.store.get(dirty).dirty)  # type: ignore[union-attr]
        reg.evict()
        assert len(reg.resident()) <= 2
    finally:
        reg.close(drain_s=0.5)


def test_idle_and_text_byte_eviction(tmp_path: Path) -> None:
    reg = Registry(BufferLimits(max_text_bytes=len(SRC) * 2 + 10, idle_evict_s=60), evict_check_s=3600)
    try:
        a, b, c = (_write(tmp_path / f"{n}.py") for n in "abc")
        for p in (a, b):
            reg.open(p)
        assert len(reg.resident()) == 2 and reg.evict() == []
        reg.open(c)  # 3 * len(SRC) bytes > cap: the least recently used goes at once
        assert os.path.normcase(a) not in _resident(reg) and reg.evicted == 1
        assert reg.evict() == []
        buf = reg.store.get(b)
        assert buf is not None
        buf.last_used -= 120  # idle past idle_evict_s
        assert [os.path.normcase(p) for p in reg.evict()] == [os.path.normcase(b)]
        assert [os.path.normcase(p) for p in reg.resident()] == [os.path.normcase(c)]
    finally:
        reg.close(drain_s=0.5)


# --------------------------------------------------------------------------------------------
# Barrier, singleton, shutdown
# --------------------------------------------------------------------------------------------


def test_barrier_over_registry_ledger(reg: Registry, tmp_path: Path) -> None:
    py = _write(tmp_path / "m.py")
    barrier = reg.make_barrier()

    async def go() -> None:
        assert (await barrier.fence("contract_bash")).ok  # idle: one compare
        r = reg.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 2"), A)
        assert r.ok
        out = await barrier.fence("contract_bash", timeout_s=10)
        assert out.ok
        assert Path(py).read_bytes() == reg.snapshot(py).text().encode()

    asyncio.run(go())


def test_singleton_install_and_reset(tmp_path: Path) -> None:
    prev = regmod.install(None)
    try:
        a = regmod.get_registry()
        assert regmod.get_registry() is a and btypes.get_registry() is a
        regmod.reset_for_tests()
        with pytest.raises(LookupError):
            btypes.get_registry()
        mine = Registry()
        assert regmod.install(mine) is None and regmod.get_registry() is mine
        regmod.reset_for_tests()
    finally:
        regmod.install(prev)


def test_close_drains_outstanding_flushes(tmp_path: Path) -> None:
    reg = Registry()
    py = _write(tmp_path / "m.py")
    cur = "return 1"
    for i in range(10):
        new = f"return {i + 50}"
        assert reg.apply(Edit(R(py, "f"), TextAnchor(cur), new), B).ok
        cur = new
    final = reg.snapshot(py).text()
    reg.close(drain_s=10)
    assert Path(py).read_bytes() == final.encode()
    assert reg.ledger.outstanding() == 0


def test_bench_buffer_runs(tmp_path: Path) -> None:
    """Keeps the informational benchmark script working (tiny pass; no timing assertions)."""
    spec = importlib.util.spec_from_file_location("bench_buffer", Path(__file__).with_name("bench_buffer.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    res = mod.run(iterations=5, root=tmp_path)
    assert res["file_lines"] == 2000.0
    for k in ("commit_p50_ms", "flush_p50_ms", "idle_barrier_p50_ms", "ack_p50_ms"):
        assert res[k] > 0
