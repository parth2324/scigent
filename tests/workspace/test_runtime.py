"""RT2: the workspace runtime facade (plan 06 3.1/3.6), against fakes and the real daemon registry.

Acceptance: attach never spawns; nested dirs share one group; the ``close_all`` scenario flushes,
then kills. Plus: move/detach, status accounting from buffer events and flush outcomes, coalesced
subscriptions, barrier delegation, lazy index per owning root, the written-file feed, the crash
marker, the singleton.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.workspace import events
from scigent.workspace import runtime as runtime_mod
from scigent.workspace.active_dir import ActiveDir, dir_key
from scigent.workspace.buffer.types import ChangeEvent, FlushOutcome, RegionChange
from scigent.workspace.daemons.registry import DaemonRegistry
from scigent.workspace.interfaces import DAEMON_KINDS, BarrierOutcome, Owner, ShutdownReport, WorkspaceRuntime
from scigent.workspace.ledger import Ledger
from scigent.workspace.runtime import Runtime, get_runtime, reset_runtime, set_runtime


def ad(path: os.PathLike[str] | str) -> ActiveDir:
    logical = os.path.normpath(os.path.abspath(os.fspath(path)))
    return ActiveDir(logical=logical, real=os.path.realpath(logical), key=dir_key(logical))


# --------------------------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------------------------


class FakeDaemons:
    """Nearest-attached-ancestor routing, absorb on ancestor attach; no workers at all."""

    def __init__(self, log: list[str] | None = None) -> None:
        self.log = log if log is not None else []
        self.holders: dict[str, list[tuple[str, str]]] = {}

    def _covering(self, key: str) -> str | None:
        best = None
        for root in self.holders:
            if key == root or key.startswith(root.rstrip(os.sep) + os.sep):
                if best is None or len(root) > len(best):
                    best = root
        return best

    def attach(self, active_dir: ActiveDir, holder: Owner) -> str:
        self.log.append(f"attach:{holder.session_id}")
        root = self._covering(active_dir.key)
        if root is None:
            root = active_dir.key
            below = [r for r in self.holders if r.startswith(root.rstrip(os.sep) + os.sep)]
            merged = [h for r in below for h in self.holders.pop(r)]
            self.holders[root] = merged
        self.holders[root].append((holder.session_id, active_dir.key))
        return root

    def detach(self, active_dir: ActiveDir, holder: Owner) -> None:
        self.log.append(f"detach:{holder.session_id}")
        for hs in self.holders.values():
            if (holder.session_id, active_dir.key) in hs:
                hs.remove((holder.session_id, active_dir.key))
                return

    def group_for(self, active_dir: ActiveDir) -> Any:
        root = self._covering(active_dir.key)
        return None if root is None else SimpleNamespace(root=root)

    async def submit(self, *a: Any, **k: Any) -> Any:  # pragma: no cover - must never be called
        raise AssertionError("the runtime must never submit work")

    def close(self, *, timeout_s: float | None = None) -> None:
        self.log.append("daemons.close")


class FakeLedger:
    def __init__(self, log: list[str], report: ShutdownReport | None = None) -> None:
        self.log = log
        self.report = report or ShutdownReport(flushed=3, failed=0, abandoned=0)
        self.timeouts: list[float] = []

    def drain(self, timeout_s: float) -> ShutdownReport:
        self.timeouts.append(timeout_s)
        self.log.append("ledger.drain")
        return self.report


class FakeFence:
    def __init__(self, outcome: BarrierOutcome | None = None) -> None:
        self.calls: list[tuple[str, float, str]] = []
        self.outcome = outcome or BarrierOutcome(waited_ms=7, flushed=2)

    async def fence(self, tool_name: str, *, timeout_s: float, session_id: str = "") -> BarrierOutcome:
        self.calls.append((tool_name, timeout_s, session_id))
        return self.outcome


class FakeBuffer:
    def __init__(self) -> None:
        self.subs: list[Callable[[Any], None]] = []
        self.released: list[Owner] = []

    def subscribe(self, cb: Callable[[Any], None]) -> Callable[[], None]:
        self.subs.append(cb)
        return lambda: self.subs.remove(cb)

    def release_owner(self, owner: Owner) -> None:
        self.released.append(owner)

    def emit(self, ev: ChangeEvent) -> None:
        for cb in list(self.subs):
            cb(ev)


def change(path: str, version: int, *rids: str, cause: str = "op", text: str = "x = 1\n") -> ChangeEvent:
    return ChangeEvent(
        path=path,
        file_version=version,
        changed=tuple(RegionChange(id=r, uid=i, change="modified", new_text=text) for i, r in enumerate(rids)),
        cause=cause,  # type: ignore[arg-type]
    )


@pytest.fixture
def log() -> list[str]:
    return []


@pytest.fixture
def parts(log: list[str]) -> SimpleNamespace:
    return SimpleNamespace(daemons=FakeDaemons(log), ledger=FakeLedger(log), fence=FakeFence(), buffer=FakeBuffer())


@pytest.fixture
def rt(parts: SimpleNamespace) -> Iterator[Runtime]:
    r = Runtime(daemons=parts.daemons, ledger=parts.ledger, fence=parts.fence, buffer=parts.buffer, coalesce_s=0.02)
    yield r
    r.shutdown(flush_timeout_s=0)


@pytest.fixture
def real_registry() -> Iterator[DaemonRegistry]:
    reg = DaemonRegistry(autotick=False)
    yield reg
    reg.close(timeout_s=1.0)


# --------------------------------------------------------------------------------------------
# Protocol
# --------------------------------------------------------------------------------------------


def test_runtime_satisfies_the_pinned_protocol(rt: Runtime) -> None:
    assert isinstance(rt, WorkspaceRuntime)


def test_constructing_starts_nothing() -> None:
    r = Runtime()
    assert r._daemons is None  # noqa: SLF001 - lazy: no registry until the first attach
    assert r.status("nobody") is None
    assert r.owning_root(ad(os.getcwd())) == dir_key(os.getcwd())
    assert r._daemons is None  # noqa: SLF001 - owning_root never creates the registry


# --------------------------------------------------------------------------------------------
# Acceptance 1: attach never spawns
# --------------------------------------------------------------------------------------------


def test_attach_never_spawns_workers_on_the_real_registry(tmp_path: Any, real_registry: DaemonRegistry) -> None:
    (tmp_path / "sub").mkdir()
    r = Runtime(daemons=real_registry, ledger=FakeLedger([]), fence=FakeFence(), buffer=FakeBuffer())
    r.attach("host", ad(tmp_path))
    r.attach("child_same_dir", ad(tmp_path))
    r.attach("child_sub", ad(tmp_path / "sub"))
    groups = real_registry.groups()
    assert len(groups) == 1
    group = next(iter(groups.values()))
    assert group.holders == 3
    assert all(group.workers(k) == 0 for k in DAEMON_KINDS)
    r.detach("host")
    r.detach("child_same_dir")
    r.detach("child_sub")
    assert group.holders == 0
    assert all(group.workers(k) == 0 for k in DAEMON_KINDS)


def test_attach_never_submits_work(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    # FakeDaemons.submit raises: any submit from attach/move/detach would fail this test.
    rt.attach("s", ad(tmp_path))
    rt.move("s", ad(tmp_path.parent))
    rt.detach("s")
    assert parts.daemons.log == ["attach:s", "detach:s", "attach:s", "detach:s"]


def test_reattach_same_dir_is_a_noop(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    root1 = rt.attach("s", ad(tmp_path))
    root2 = rt.attach("s", ad(tmp_path))
    assert root1 == root2 == dir_key(tmp_path)
    assert parts.daemons.log == ["attach:s"]


# --------------------------------------------------------------------------------------------
# Acceptance 2: nested dirs share one group
# --------------------------------------------------------------------------------------------


def test_nested_dirs_share_one_group(tmp_path: Any, real_registry: DaemonRegistry) -> None:
    for d in ("a", "b", "a/deep"):
        (tmp_path / d).mkdir()
    r = Runtime(daemons=real_registry, ledger=FakeLedger([]), fence=FakeFence(), buffer=FakeBuffer())
    root = dir_key(tmp_path)
    assert r.attach("host", ad(tmp_path)) == root
    assert r.attach("a", ad(tmp_path / "a")) == root
    assert r.attach("b", ad(tmp_path / "b")) == root
    assert r.attach("deep", ad(tmp_path / "a" / "deep")) == root
    assert list(real_registry.groups()) == [root]
    for sid in ("host", "a", "b", "deep"):
        status = r.status(sid)
        assert status is not None and status.root == root


def test_ancestor_attach_absorbs_children_and_status_follows(tmp_path: Any, real_registry: DaemonRegistry) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    r = Runtime(daemons=real_registry, ledger=FakeLedger([]), fence=FakeFence(), buffer=FakeBuffer())
    assert r.attach("a", ad(tmp_path / "a")) == dir_key(tmp_path / "a")
    assert r.attach("b", ad(tmp_path / "b")) == dir_key(tmp_path / "b")
    assert len(real_registry.groups()) == 2  # siblings stay separate
    root = r.attach("host", ad(tmp_path))
    assert root == dir_key(tmp_path)
    assert list(real_registry.groups()) == [root]
    assert r.status("a").root == root  # type: ignore[union-attr] - read live, not cached at attach
    assert real_registry.groups()[root].holders == 3


def test_move_reattaches_and_keeps_the_owner(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    (tmp_path / "x").mkdir()
    rt.attach("s", ad(tmp_path))
    owner = rt.owner_of("s")
    rt.move("s", ad(tmp_path / "x"))
    assert rt.owner_of("s") == owner
    assert rt.attached("s") == ad(tmp_path / "x")
    # the fake keeps the (now empty) group at tmp_path, so x still routes to it: one holder, at x
    assert parts.daemons.holders == {dir_key(tmp_path): [("s", dir_key(tmp_path / "x"))]}


def test_detach_releases_leases_and_is_idempotent(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    owner = rt.owner_of("s")
    rt.detach("s")
    rt.detach("s")
    assert parts.buffer.released == [owner]
    assert rt.status("s") is None
    assert parts.daemons.log.count("detach:s") == 1


# --------------------------------------------------------------------------------------------
# Acceptance 3: close_all flushes, then kills
# --------------------------------------------------------------------------------------------


def test_shutdown_drains_before_closing_daemons(
    rt: Runtime, parts: SimpleNamespace, log: list[str], tmp_path: Any
) -> None:
    rt.attach("s", ad(tmp_path))
    report = rt.shutdown(flush_timeout_s=10)
    assert report == parts.ledger.report
    assert parts.ledger.timeouts == [10]
    assert log.index("ledger.drain") < log.index("daemons.close")
    assert rt.closed and rt.status("s") is None


def test_close_all_scenario_with_real_ledger_and_registry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    target = tmp_path / "f.py"

    def slow_flush(path: str, snapshot_fn: Any) -> FlushOutcome:
        time.sleep(0.15)
        target.write_text("x = 2\n", encoding="utf-8")
        order.append("flushed")
        return FlushOutcome(path, "ok", 2)

    registry = DaemonRegistry(autotick=False)
    real_close = registry.close

    def spy_close(*, timeout_s: float | None = None) -> None:
        order.append("daemons.close")
        real_close(timeout_s=1.0)

    monkeypatch.setattr(registry, "close", spy_close)
    shutdown_events: list[dict[str, int]] = []
    monkeypatch.setattr(events, "emit_shutdown", lambda **kw: shutdown_events.append(kw))
    r = Runtime(daemons=registry, fence=FakeFence(), buffer=FakeBuffer())
    ledger = Ledger(slow_flush, on_result=r.flush_result_hook(), dispatch=registry.flush_dispatch)
    r._ledger = ledger  # noqa: SLF001 - the E2E wiring step, done by hand here
    try:
        r.attach("host", ad(tmp_path))
        ledger.enqueue(str(target), None)
        report = r.shutdown(flush_timeout_s=5)
    finally:
        ledger.close()
    assert order == ["flushed", "daemons.close"]
    assert report.flushed == 1 and report.abandoned == 0
    assert target.read_text(encoding="utf-8") == "x = 2\n"
    assert shutdown_events == [{"flushed": 1, "failed": 0, "abandoned": 0}]
    assert not registry.healthy  # killed


def test_shutdown_is_idempotent_and_blocks_new_attaches(
    rt: Runtime, parts: SimpleNamespace, log: list[str], tmp_path: Any
) -> None:
    first = rt.shutdown(flush_timeout_s=1)
    second = rt.shutdown(flush_timeout_s=1)
    assert first is second
    assert log.count("ledger.drain") == 1
    assert rt.attach("late", ad(tmp_path)) == dir_key(tmp_path)
    assert rt.attached("late") is None


def test_shutdown_still_kills_when_drain_raises(parts: SimpleNamespace, log: list[str]) -> None:
    class Broken:
        def drain(self, timeout_s: float) -> ShutdownReport:
            raise RuntimeError("boom")

    r = Runtime(daemons=parts.daemons, ledger=Broken(), fence=parts.fence, buffer=parts.buffer)
    r.attach("s", ad(os.getcwd()))
    assert r.shutdown(flush_timeout_s=1) == ShutdownReport(0, 0, 0)
    assert "daemons.close" in log


def test_shutdown_without_any_attach_does_not_create_the_registry() -> None:
    r = Runtime(ledger=FakeLedger([]), fence=FakeFence(), buffer=FakeBuffer())
    r.shutdown(flush_timeout_s=0)
    assert r._daemons is None  # noqa: SLF001


# --------------------------------------------------------------------------------------------
# Barrier
# --------------------------------------------------------------------------------------------


def test_barrier_and_flush_session_delegate_to_the_fence(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    out = asyncio.run(rt.barrier("s", timeout_s=3.0))
    assert out is parts.fence.outcome
    out2 = asyncio.run(rt.flush_session("s", timeout_s=4.0))
    assert out2.ok
    assert parts.fence.calls == [
        (runtime_mod.BARRIER_TOOL_NAME, 3.0, "s"),
        (runtime_mod.BARRIER_TOOL_NAME, 4.0, "s"),
    ]


def test_barrier_after_shutdown_returns_at_once(rt: Runtime, parts: SimpleNamespace) -> None:
    rt.shutdown(flush_timeout_s=0)
    out = asyncio.run(rt.barrier("s", timeout_s=1.0))
    assert out.ok and out.waited_ms == 0 and parts.fence.calls == []


def test_default_fence_is_a_noop_without_an_installed_barrier(tmp_path: Any) -> None:
    from scigent.workspace import ledger as ledger_mod

    prev = ledger_mod.install(None)
    try:
        r = Runtime(daemons=FakeDaemons(), ledger=FakeLedger([]), buffer=FakeBuffer())
        assert asyncio.run(r.barrier("s", timeout_s=1.0)).ok
    finally:
        ledger_mod.install(prev)


# --------------------------------------------------------------------------------------------
# Status accounting
# --------------------------------------------------------------------------------------------


def test_status_counts_pending_then_clears_on_flush(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    f = str(tmp_path / "m.py")
    parts.buffer.emit(change(f, 1, "a", "b", text="abc"))
    st = rt.status("s")
    assert st is not None
    assert (st.pending_regions, st.pending_bytes, st.failed_regions, st.last_flush_ts) == (2, 6, 0, None)
    parts.buffer.emit(change(f, 2, "a", text="abcd"))  # same region again: still two regions
    assert rt.status("s").pending_regions == 2  # type: ignore[union-attr]
    rt.record_flush(f, FlushOutcome(f, "ok", 1))  # flushed version 1: region a (v2) stays pending
    st = rt.status("s")
    assert st.pending_regions == 1 and st.last_flush_ts is not None  # type: ignore[union-attr]
    rt.record_flush(f, FlushOutcome(f, "ok", 2))
    assert rt.status("s").pending_regions == 0  # type: ignore[union-attr]


def test_late_event_at_or_below_flushed_version_is_ignored(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    f = str(tmp_path / "m.py")
    rt.record_flush(f, FlushOutcome(f, "ok", 5))
    parts.buffer.emit(change(f, 4, "late"))
    assert rt.status("s").pending_regions == 0  # type: ignore[union-attr]


def test_failed_flush_is_sticky_until_success(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    f = str(tmp_path / "m.py")
    parts.buffer.emit(change(f, 1, "a", "b"))
    rt.record_flush(f, FlushOutcome(f, "failed", 0, error="io"))
    assert rt.status("s").failed_regions == 2  # type: ignore[union-attr]
    rt.record_flush(f, FlushOutcome(f, "conflict", 0))
    assert rt.status("s").failed_regions == 2  # type: ignore[union-attr]
    rt.record_flush(f, FlushOutcome(f, "ok", 1))
    st = rt.status("s")
    assert st.failed_regions == 0 and st.pending_regions == 0  # type: ignore[union-attr]


def test_status_is_scoped_to_the_owning_root(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    rt.attach("a", ad(tmp_path / "a"))
    rt.attach("b", ad(tmp_path / "b"))
    parts.buffer.emit(change(str(tmp_path / "a" / "x.py"), 1, "r"))
    assert rt.status("a").pending_regions == 1  # type: ignore[union-attr]
    assert rt.status("b").pending_regions == 0  # type: ignore[union-attr]
    rt.attach("host", ad(tmp_path))  # absorbs both: b now sees the shared root's pending work
    assert rt.status("b").pending_regions == 1  # type: ignore[union-attr]


def test_external_and_rename_events(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    f = str(tmp_path / "m.py")
    parts.buffer.emit(change(f, 1, "x", cause="external"))
    assert rt.status("s").pending_regions == 0  # type: ignore[union-attr]
    parts.buffer.emit(change(f, 2, "old"))
    parts.buffer.emit(
        ChangeEvent(f, 3, (RegionChange(id="new", uid=1, change="renamed", new_text="y", old_id="old"),), "op")
    )
    assert rt.status("s").pending_regions == 1  # type: ignore[union-attr]


def test_bad_event_never_raises_into_the_buffer(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    rt.attach("s", ad(tmp_path))
    parts.buffer.emit(object())  # type: ignore[arg-type]
    rt.record_flush("x", object())
    assert rt.status("s").pending_regions == 0  # type: ignore[union-attr]


def test_flush_result_hook_chains_the_inner_callback(rt: Runtime, tmp_path: Any) -> None:
    seen: list[tuple[str, int, str]] = []
    hook = rt.flush_result_hook(lambda p, s, o: seen.append((p, s, o.status)))
    f = str(tmp_path / "m.py")
    hook(f, 9, FlushOutcome(f, "ok", 1))
    assert seen == [(f, 9, "ok")]


# --------------------------------------------------------------------------------------------
# Subscriptions
# --------------------------------------------------------------------------------------------


def test_subscribe_coalesces_and_dedupes(rt: Runtime, parts: SimpleNamespace, tmp_path: Any) -> None:
    calls: list[tuple[str, int]] = []
    done = threading.Event()

    def cb(sid: str, st: Any) -> None:
        calls.append((sid, st.pending_regions))
        if st.pending_regions == 20:
            done.set()

    unsub = rt.subscribe(cb)
    rt.attach("s", ad(tmp_path))
    f = str(tmp_path / "m.py")
    for i in range(20):
        parts.buffer.emit(change(f, i + 1, f"r{i}"))
    assert done.wait(2.0)
    assert len(calls) < 20  # coalesced
    assert calls[-1] == ("s", 20)
    n = len(calls)
    rt.flush_notifications()  # nothing changed: nothing re-sent
    assert len(calls) == n
    unsub()
    parts.buffer.emit(change(f, 99, "late"))
    rt.flush_notifications()
    assert len(calls) == n


def test_a_failing_subscriber_does_not_stop_others(rt: Runtime, tmp_path: Any) -> None:
    got: list[str] = []
    rt.subscribe(lambda sid, st: (_ for _ in ()).throw(RuntimeError("bad")))
    rt.subscribe(lambda sid, st: got.append(sid))
    rt.attach("s", ad(tmp_path))
    rt.flush_notifications()
    deadline = time.monotonic() + 2.0  # the timer thread may be the one delivering
    while not got and time.monotonic() < deadline:
        time.sleep(0.01)
    assert got == ["s"]


# --------------------------------------------------------------------------------------------
# Index
# --------------------------------------------------------------------------------------------


class FakeIndex:
    def __init__(self, root: str) -> None:
        self.root = root
        self.events: list[Any] = []
        self.closed = False

    def on_change(self, event: Any) -> None:
        self.events.append(event)

    def close(self) -> None:
        self.closed = True


def test_index_is_lazy_per_owning_root(parts: SimpleNamespace, tmp_path: Any) -> None:
    (tmp_path / "a").mkdir()
    built: list[FakeIndex] = []

    def factory(rt: Runtime, root: str) -> FakeIndex:
        index = FakeIndex(root)
        built.append(index)
        return index

    r = Runtime(
        daemons=parts.daemons, ledger=parts.ledger, fence=parts.fence, buffer=parts.buffer, index_factory=factory
    )
    r.attach("a", ad(tmp_path / "a"))
    assert built == []  # attach never builds
    ia = r.index_for("a")
    assert isinstance(ia, FakeIndex) and ia.root == dir_key(tmp_path / "a")
    assert r.index_for("a") is ia
    ev = change(str(tmp_path / "a" / "m.py"), 1, "f")
    parts.buffer.emit(ev)
    assert ia.events == [ev]
    r.attach("host", ad(tmp_path))  # absorbs a's group
    i_root = r.index_for("a")
    assert i_root is not ia and i_root.root == dir_key(tmp_path)  # type: ignore[union-attr]
    assert ia.closed
    r.shutdown(flush_timeout_s=0)
    assert i_root.closed  # type: ignore[union-attr]
    assert r.index_for("a") is None


def test_installed_index_factory_is_read_at_use_time(parts: SimpleNamespace, tmp_path: Any) -> None:
    runtime_mod.install_extensions()
    r = Runtime(daemons=parts.daemons, ledger=parts.ledger, fence=parts.fence, buffer=parts.buffer)
    r.attach("s", ad(tmp_path))
    assert r.index_for("s") is None  # nothing installed
    runtime_mod.install_extensions(index_factory=lambda rt, root: FakeIndex(root))
    try:
        got = r.index_for("s")
        assert isinstance(got, FakeIndex) and got.root == dir_key(tmp_path)
    finally:
        runtime_mod.install_extensions()
        r.shutdown(flush_timeout_s=0)


def test_ok_flush_is_published_as_written(parts: SimpleNamespace, tmp_path: Any) -> None:
    from scigent.workspace import changes

    seen: list[changes.FileChange] = []
    unsubscribe = changes.subscribe(seen.append)
    try:
        r = Runtime(daemons=parts.daemons, ledger=parts.ledger, fence=parts.fence, buffer=parts.buffer)
        path = str(tmp_path / "m.py")
        r.record_flush(path, FlushOutcome(path, "ok", 1))
        r.record_flush(path, FlushOutcome(path, "skipped", 1))
        r.record_flush(path, FlushOutcome(path, "failed", 2, error="disk full"))
    finally:
        unsubscribe()
    assert seen == [changes.FileChange("written", path)]


# --------------------------------------------------------------------------------------------
# Crash marker
# --------------------------------------------------------------------------------------------


def test_alive_marker_written_on_attach_and_removed_on_shutdown(
    parts: SimpleNamespace, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    unclean: list[bool] = []
    monkeypatch.setattr(events, "emit_unclean_shutdown", lambda: unclean.append(True))
    marker = tmp_path / "run" / runtime_mod.ALIVE_MARKER_NAME
    r = Runtime(daemons=parts.daemons, ledger=parts.ledger, fence=parts.fence, buffer=parts.buffer, alive_marker=marker)
    assert not marker.exists()
    r.attach("s", ad(tmp_path))
    assert marker.exists() and unclean == []
    r.shutdown(flush_timeout_s=0)
    assert not marker.exists()


def test_leftover_marker_reports_unclean_shutdown(
    parts: SimpleNamespace, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    unclean: list[bool] = []
    monkeypatch.setattr(events, "emit_unclean_shutdown", lambda: unclean.append(True))
    marker = tmp_path / runtime_mod.ALIVE_MARKER_NAME
    marker.write_bytes(b"")
    r = Runtime(daemons=parts.daemons, ledger=parts.ledger, fence=parts.fence, buffer=parts.buffer, alive_marker=marker)
    r.attach("s", ad(tmp_path))
    r.attach("t", ad(tmp_path))
    assert unclean == [True]
    r.shutdown(flush_timeout_s=0)


# --------------------------------------------------------------------------------------------
# Singleton
# --------------------------------------------------------------------------------------------


def test_get_runtime_is_a_lazy_singleton(tmp_path: Any) -> None:
    prev = set_runtime(None)
    try:
        a = get_runtime(SimpleNamespace(scigent_home=tmp_path))
        assert get_runtime() is a
        assert a._marker == tmp_path / "run" / runtime_mod.ALIVE_MARKER_NAME  # noqa: SLF001
        # Wave 6: the real composition, built eagerly but starting nothing (no devd loop yet).
        from scigent.workspace import ledger as ws_ledger
        from scigent.workspace.buffer.registry import Registry
        from scigent.workspace.daemons.registry import DaemonRegistry

        assert isinstance(a.daemon_registry, DaemonRegistry) and not a.daemon_registry.started
        assert isinstance(a.buffer_registry, Registry)
        assert ws_ledger.get_barrier() is not None and ws_ledger.get_barrier().ledger is a.buffer_registry.ledger
        reset_runtime()
        assert a.closed
        assert ws_ledger.get_barrier() is None  # the teardown clears the slots it installed
        assert get_runtime() is not a
    finally:
        reset_runtime()
        set_runtime(prev)
