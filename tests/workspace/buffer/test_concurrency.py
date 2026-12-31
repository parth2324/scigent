"""BUF6 concurrency: 32 threads editing disjoint regions of one file equal a serial replay.

Each committed op returns the file version it produced; replaying the successful ops in that
order on a fresh store must give the same bytes and the same region versions. Flushes run
concurrently (``on_commit`` hands every version to a small pool, like the devd writer pool), and
disk equals the buffer once the last flush lands. A second test lets threads fight over shared
regions: every result is OK or BUSY, nothing is torn, and the replay still matches.
"""

from __future__ import annotations

import dataclasses
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scigent.workspace.buffer.flush import Flusher
from scigent.workspace.buffer.store import BufferStore
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    BufferLimits,
    Edit,
    LineAnchor,
    TextAnchor,
    WriteOp,
    region_id,
)
from scigent.workspace.interfaces import FlushTicket, Owner

THREADS = 32
OPS_PER_THREAD = 12


def _source() -> str:
    parts = ['"""Generated."""\n', "import os\n"]
    for i in range(THREADS // 2):
        parts.append(f"\n\ndef f{i}(x):\n    v = 0\n    return x + v\n")
    parts.append("\n\nclass K:\n    attr = 1\n")
    for i in range(THREADS - THREADS // 2):
        parts.append(f"\n    def m{i}(self):\n        v = 0\n        return v\n")
    return "".join(parts)


def _regions(path: str) -> list[str]:
    half = THREADS // 2
    return [region_id(path, f"f{i}") for i in range(half)] + [
        region_id(path, "K", f"m{i}") for i in range(THREADS - half)
    ]


def _op(rid: str, rng: random.Random, k: int, store: BufferStore) -> WriteOp:
    """A random non-structural edit of one region (text anchor, or a fresh line anchor)."""
    choice = rng.randrange(3)
    if choice == 0:
        return Edit(rid, TextAnchor("v = "), f"v = {k} + ")
    if choice == 1:
        view = store.resolve(rid)
        n = view.text.count("\n") + 1
        return Edit(rid, LineAnchor((n, n), view.version), view.text.split("\n")[-1] + f"  # t{k}")
    return Edit(rid, TextAnchor("def "), f"# note {k}\ndef ")


def _replay(live: str, path: Path, src: str, log: list[tuple[int, WriteOp]]) -> BufferStore:
    """Apply the logged ops in commit order to a fresh copy of ``src`` at ``path``."""
    path.write_bytes(src.encode())
    fresh = BufferStore()
    me = Owner("replay", None, 0.0)
    old_prefix = region_id(live, "@global").rsplit("::", 1)[0] + "::"
    new_prefix = region_id(str(path), "@global").rsplit("::", 1)[0] + "::"
    for _, op in sorted(log, key=lambda t: t[0]):
        assert isinstance(op, Edit)
        moved = dataclasses.replace(op, region=op.region.replace(old_prefix, new_prefix, 1))
        r = fresh.apply(moved, me)
        assert r.ok, (moved, r)
    return fresh


def _flushing_store(limits: BufferLimits) -> tuple[BufferStore, ThreadPoolExecutor, list]:
    pool = ThreadPoolExecutor(4)
    futures: list = []
    seq = iter(range(1, 1_000_000))
    lock = threading.Lock()
    holder: dict[str, Flusher] = {}

    def on_commit(path: str, version: int) -> FlushTicket:
        with lock:
            futures.append(pool.submit(holder["f"].flush_file, path))
            return FlushTicket(next(seq))

    store = BufferStore(limits, on_commit=on_commit)
    holder["f"] = Flusher(store.get)
    return store, pool, futures


def test_32_threads_disjoint_regions_equal_serial_replay(tmp_path: Path) -> None:
    src = _source()
    p = tmp_path / "fleet.py"
    p.write_bytes(src.encode())
    store, pool, futures = _flushing_store(BufferLimits(lock_wait_s=2.0))
    path = str(p)
    store.open(path)
    rids = _regions(path)
    log: list[tuple[int, WriteOp]] = []
    log_lock = threading.Lock()
    errors: list[object] = []
    barrier = threading.Barrier(THREADS)

    def worker(t: int) -> None:
        rng = random.Random(1000 + t)
        owner = Owner(f"s{t}", None, float(t + 1))
        barrier.wait()
        for k in range(OPS_PER_THREAD):
            op = _op(rids[t], rng, t * 100 + k, store)
            r = store.apply(op, owner)
            if not r.ok:
                errors.append((t, k, r))
                return
            assert r.changed == (rids[t],), r.changed  # disjoint: nothing else moved
            with log_lock:
                log.append((r.file_version, op))

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(THREADS)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert not errors, errors[:3]
    assert len(log) == THREADS * OPS_PER_THREAD
    versions = sorted(v for v, _ in log)
    assert versions == list(range(2, 2 + len(log)))  # one file version per commit, no gaps

    final = store.snapshot(path)
    fresh = _replay(path, tmp_path / "replay.py", src, log)
    replay = fresh.snapshot(str(tmp_path / "replay.py"))
    assert final.text() == replay.text()
    assert [r.version for r in final.regions] == [r.version for r in replay.regions]
    assert final.file_version == replay.file_version == 1 + len(log)

    for fut in list(futures):
        fut.result(30)
    pool.shutdown(wait=True)
    Flusher(store.get).flush_file(path)  # whatever the last concurrent flush left
    assert p.read_bytes() == final.text().encode()
    assert not store.get(path).dirty  # type: ignore[union-attr]
    store.locks.check_invariants()


def test_contended_regions_ok_or_busy_and_replay_matches(tmp_path: Path) -> None:
    src = _source()
    p = tmp_path / "contend.py"
    p.write_bytes(src.encode())
    store = BufferStore(BufferLimits(lock_wait_s=0.05, idle_release_s=0.0))
    path = str(p)
    store.open(path)
    shared = _regions(path)[:4]
    log: list[tuple[int, WriteOp]] = []
    log_lock = threading.Lock()
    codes: list[BufferErrorCode] = []
    barrier = threading.Barrier(16)

    def worker(t: int) -> None:
        rng = random.Random(t)
        owner = Owner(f"c{t}", None, float(t + 1))
        barrier.wait()
        for k in range(10):
            rid = shared[rng.randrange(len(shared))]
            op = Edit(rid, TextAnchor("v = "), f"v = {t} * {k} + ")
            r = store.apply(op, owner)
            store.release_owner(owner)
            with log_lock:
                codes.append(r.code)
                if r.ok:
                    log.append((r.file_version, op))

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(16)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert set(codes) <= {BufferErrorCode.OK, BufferErrorCode.BUSY}
    assert log, "some edits must land"
    final = store.snapshot(path)
    fresh = _replay(path, tmp_path / "replay2.py", src, log)
    assert final.text() == fresh.snapshot(str(tmp_path / "replay2.py")).text()
    store.locks.check_invariants()
