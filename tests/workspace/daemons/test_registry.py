"""DV5: daemon registry, groups and settings (plan 03 3.2/3.8).

Acceptance: invariant N property test; absorb; per-request routing; retirement TTL. Plus: attach
never spawns, siblings stay separate, Windows key normalisation, flush-ledger dispatch through the
writer pool (writer floor, follow-up routing, real ``Ledger`` wiring), mode-0 bash clamp, loop death
and restart-once, handler table, lazy start, close.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import random
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from scigent.workspace.active_dir import ActiveDir, dir_key
from scigent.workspace.buffer.types import FlushOutcome
from scigent.workspace.context import bind_active_dir
from scigent.workspace.daemons import registry as registry_mod
from scigent.workspace.daemons.autoscale import AutoscalePolicy
from scigent.workspace.daemons.pool import worker_resource
from scigent.workspace.daemons.registry import (
    DEVD_UNAVAILABLE,
    FLUSH_OP,
    DaemonRegistry,
    is_strictly_under,
)
from scigent.workspace.daemons.settings import DaemonSettings
from scigent.workspace.errors import NOT_FOUND
from scigent.workspace.interfaces import DAEMON_KINDS, DaemonGroupView, DaemonRequest, DaemonResult, Owner
from scigent.workspace.interfaces import DaemonRegistry as DaemonRegistryProtocol
from scigent.workspace.ledger import Ledger

VAR: contextvars.ContextVar[str] = contextvars.ContextVar("dv5_test_var", default="unset")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def ad(path: os.PathLike[str] | str) -> ActiveDir:
    logical = os.path.normpath(os.path.abspath(os.fspath(path)))
    real = os.path.realpath(logical)
    return ActiveDir(logical=logical, real=real, key=dir_key(logical))


def owner(session: str, agent: str | None = None) -> Owner:
    return Owner(session_id=session, agent_id=agent, born_at=0.0)


def req(session: str, op: str, payload: object = None) -> DaemonRequest:
    return DaemonRequest(caller=owner(session), op=op, payload=payload)


async def wait_until(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


class Shells:
    """Counting fake worker resource (stands in for a persistent shell)."""

    def __init__(self) -> None:
        self.created = 0
        self.closed = 0
        self._lock = threading.Lock()

    def factory(self) -> int:
        with self._lock:
            self.created += 1
            return self.created

    def close(self, _res: object) -> None:
        with self._lock:
            self.closed += 1


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def shells() -> Shells:
    return Shells()


@pytest.fixture
def make_registry(clock: Clock, shells: Shells) -> Iterator[Callable[..., DaemonRegistry]]:
    made: list[DaemonRegistry] = []

    def make(**kw: object) -> DaemonRegistry:
        kw.setdefault("clock", clock)
        kw.setdefault("autotick", False)
        kw.setdefault("resources", {"bash": (shells.factory, shells.close)})
        kw.setdefault("policy", AutoscalePolicy())
        reg = DaemonRegistry(DaemonSettings(cores=8), **kw)  # type: ignore[arg-type]
        made.append(reg)
        return reg

    yield make
    for reg in made:
        reg.close(timeout_s=1.0)


@pytest.fixture
def reg(make_registry: Callable[..., DaemonRegistry]) -> DaemonRegistry:
    return make_registry()


def roots(reg: DaemonRegistry) -> set[str]:
    return set(reg.groups())


def assert_invariant_n(reg: DaemonRegistry) -> None:
    rs = list(roots(reg))
    for a in rs:
        for b in rs:
            assert not is_strictly_under(b, a), f"nested groups: {b} under {a}"


# --------------------------------------------------------------------------------------------
# Shape, laziness, path helpers
# --------------------------------------------------------------------------------------------


def test_conforms_to_pinned_protocols(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    assert isinstance(reg, DaemonRegistryProtocol)
    reg.attach(ad(tmp_path), owner("s"))
    g = reg.group_for(ad(tmp_path))
    assert isinstance(g, DaemonGroupView)


def test_construction_starts_nothing(make_registry: Callable[..., DaemonRegistry]) -> None:
    before = {t.name for t in threading.enumerate()}
    reg = make_registry(autotick=True)
    assert not reg.started
    assert reg.gauges() == {"started": False, "healthy": True, "restarts": 0, "groups": {}}
    assert not reg.started
    assert "devd" not in {t.name for t in threading.enumerate()} - before


def test_is_strictly_under() -> None:
    sep = os.sep
    r = f"{sep}r"
    assert is_strictly_under(f"{r}{sep}a", r)
    assert is_strictly_under(f"{r}{sep}a{sep}b", r)
    assert not is_strictly_under(r, r)
    assert not is_strictly_under(f"{sep}rab", r)  # sibling sharing a prefix
    assert not is_strictly_under(r, f"{r}{sep}a")
    root = "c:\\" if sys.platform == "win32" else "/"
    assert is_strictly_under(os.path.join(root, "x"), root)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows case/drive normalisation")
def test_windows_case_and_separators_share_one_group(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    base = os.fspath(tmp_path)
    upper = ad(base.upper().replace("\\", "/") + "/Proj")
    lower = ad(base.lower() + "\\proj")
    assert reg.attach(upper, owner("a")) == reg.attach(lower, owner("b"))
    assert len(reg.groups()) == 1
    assert reg.group_for(lower).holders == 2  # type: ignore[union-attr]


# --------------------------------------------------------------------------------------------
# Attach, siblings, absorb
# --------------------------------------------------------------------------------------------


def test_attach_is_refcount_only(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    root = reg.attach(d, owner("s"))
    assert root == d.key
    g = reg.group_for(d)
    assert g is not None and g.holders == 1
    assert all(g.workers(k) == 0 for k in DAEMON_KINDS)
    reg.tick()
    assert all(g.workers(k) == 0 for k in DAEMON_KINDS)
    assert all(g.rate(k, reg._clock()) == 0 for k in DAEMON_KINDS)


def test_child_dir_routes_to_parent_group(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    parent = ad(tmp_path)
    child = ad(os.path.join(tmp_path, "sub", "deeper"))
    reg.attach(parent, owner("p"))
    assert reg.attach(child, owner("c")) == parent.key
    assert roots(reg) == {parent.key}
    assert reg.group_for(child).holders == 2  # type: ignore[union-attr]


def test_siblings_stay_separate_until_ancestor_attaches(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    a, b, r = ad(os.path.join(tmp_path, "a")), ad(os.path.join(tmp_path, "b")), ad(tmp_path)
    reg.attach(a, owner("sa"))
    reg.attach(b, owner("sb"))
    assert roots(reg) == {a.key, b.key}
    assert reg.attach(r, owner("sr")) == r.key
    assert roots(reg) == {r.key}
    g = reg.group_for(a)
    assert g is reg.group_for(b) is reg.group_for(r)
    assert g is not None and g.holders == 3
    # Detaching the absorbed holders works through the ancestor group.
    reg.detach(a, owner("sa"))
    reg.detach(b, owner("sb"))
    assert g.holders == 1


async def test_absorb_moves_shells_histories_and_records_no_arrivals(
    reg: DaemonRegistry, shells: Shells, clock: Clock, tmp_path: os.PathLike[str]
) -> None:
    a, b, r = ad(os.path.join(tmp_path, "a")), ad(os.path.join(tmp_path, "b")), ad(tmp_path)
    reg.register_handler("bash", "run", lambda rq: DaemonResult(ok=True, value=worker_resource()))
    reg.attach(a, owner("sa"))
    reg.attach(b, owner("sb"))
    assert (await reg.submit("bash", a, req("sa", "run"))).ok
    assert (await reg.submit("bash", b, req("sb", "run"))).ok
    assert shells.created == 2
    ga, gb = reg.group_for(a), reg.group_for(b)
    assert ga is not None and gb is not None and ga is not gb
    assert ga.workers("bash") == 1 and gb.workers("bash") == 1

    reg.attach(r, owner("sr"))
    g = reg.group_for(r)
    assert g is not None and roots(reg) == {r.key}
    now = clock()
    # Histories summed, nothing new recorded by attach or absorb.
    assert len(g._rates["bash"]) == 2
    assert g.rate("bash", now) == pytest.approx(2 / g._rates["bash"].window_s)
    assert g.state("bash").n == 2 and g.workers("bash") == 2
    assert ga.absorbed_into is g and gb.absorbed_into is g
    # The adopted shells are reused: two concurrent calls create no new shell.
    pool = g.pools["bash"]
    await wait_until(lambda: len(pool._spares) == 2)
    release = threading.Event()
    seen: list[object] = []

    def hold(rq: DaemonRequest) -> DaemonResult:
        seen.append(worker_resource())
        release.wait(5)
        return DaemonResult(ok=True)

    reg.register_handler("bash", "hold", hold)
    try:
        t1 = asyncio.create_task(reg.submit("bash", r, req("x", "hold")))
        t2 = asyncio.create_task(reg.submit("bash", r, req("y", "hold")))
        await wait_until(lambda: len(seen) == 2)
    finally:
        release.set()
    assert (await t1).ok and (await t2).ok
    assert shells.created == 2
    assert sorted(seen) == [1, 2]  # type: ignore[type-var]


async def test_absorb_moves_queued_requests(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    a, r = ad(os.path.join(tmp_path, "a")), ad(tmp_path)
    gate = threading.Event()
    reg.register_handler("reader", "slow", lambda rq: (gate.wait(5), DaemonResult(ok=True, value=rq.payload))[1])
    reg.attach(a, owner("sa"))
    # The rate term gives a's reader pool 2 workers (the fake clock never shows congestion), so most
    # of the 10 requests are still queued in a's pool when the ancestor attaches.
    tasks = [asyncio.create_task(reg.submit("reader", a, req("sa", "slow", i))) for i in range(10)]

    def queued_in_a() -> int:
        g = reg.group_for(a)
        if g is None:
            return 0
        st = g.pools["reader"].stats()
        return st.queued if st.queued + st.busy == 10 else 0

    await wait_until(lambda: queued_in_a() > 0)
    reg.attach(r, owner("sr"))
    gate.set()
    results = await asyncio.gather(*tasks)
    assert sorted(x.value for x in results) == list(range(10))


# --------------------------------------------------------------------------------------------
# Invariant N: property test over random attach/detach/submit sequences
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
async def test_invariant_n_under_random_attach_orders(
    make_registry: Callable[..., DaemonRegistry], tmp_path: os.PathLike[str], seed: int
) -> None:
    rng = random.Random(seed)
    reg = make_registry()
    reg.register_handler("reader", "noop", lambda rq: DaemonResult(ok=True))
    names = ["a", "b", "c"]
    paths = [os.fspath(tmp_path)]
    for depth in range(1, 4):
        for p in list(paths):
            if p.count(os.sep) - os.fspath(tmp_path).count(os.sep) == depth - 1:
                paths.extend(os.path.join(p, n) for n in names)
    dirs = [ad(p) for p in paths]
    owners = [owner(f"s{i}", rng.choice([None, "agent"])) for i in range(5)]
    model: Counter[tuple[str, str]] = Counter()
    for _ in range(120):
        op = rng.random()
        if op < 0.55 or not model:
            d, o = rng.choice(dirs), rng.choice(owners)
            root = reg.attach(d, o)
            assert d.key == root or is_strictly_under(d.key, root)
            model[(o.fair_key, d.key)] += 1
        elif op < 0.9:
            (fk, key) = rng.choice(sorted(model))
            sid, agent = fk.rsplit("/", 1)
            d = next(x for x in dirs if x.key == key)
            reg.detach(d, Owner(sid, None if agent == "-" else agent, 0.0))
            model[(fk, key)] -= 1
            if model[(fk, key)] == 0:
                del model[(fk, key)]
        else:
            d = rng.choice(dirs)
            assert (await reg.submit("reader", d, req("probe", "noop"))).ok
        assert_invariant_n(reg)
        groups = reg.groups()
        # Every attached holder is held by exactly the group covering its dir, counts conserved.
        held: Counter[tuple[str, str]] = Counter()
        for g in groups.values():
            held.update(g.holder_keys())
        assert held == model
        for (fk, key), _n in model.items():
            covering = [g for root, g in groups.items() if key == root or is_strictly_under(key, root)]
            assert len(covering) == 1
            assert covering[0].holder_keys()[(fk, key)] == model[(fk, key)]
        # Attaching never spawns bash or writer workers (only the reader probe submits).
        assert all(g.workers("bash") == 0 and g.workers("writer") == 0 for g in groups.values())


# --------------------------------------------------------------------------------------------
# Per-request routing
# --------------------------------------------------------------------------------------------


async def test_routing_uses_the_dir_on_each_request(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    a, b = ad(os.path.join(tmp_path, "a")), ad(os.path.join(tmp_path, "b"))
    reg.register_handler("reader", "where", lambda rq: DaemonResult(ok=True))
    reg.attach(a, owner("s"))
    # The session "cd"s to b mid-turn: the request carries b and lands on b's group.
    assert (await reg.submit("reader", b, req("s", "where"))).ok
    gb, ga = reg.group_for(b), reg.group_for(a)
    assert gb is not None and ga is not None and gb is not ga
    assert gb.root == b.key and gb.holders == 0
    assert gb.pools["reader"].completed == 1 and ga.pools["reader"].completed == 0
    # A nested dir goes to the covering ancestor group, not a new one.
    nested = ad(os.path.join(tmp_path, "a", "x", "y"))
    assert (await reg.submit("reader", nested, req("s", "where"))).ok
    assert ga.pools["reader"].completed == 1
    assert roots(reg) == {a.key, b.key}


async def test_submit_propagates_contextvars_and_unknown_ops(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    reg.register_handler("reader", "var", lambda rq: DaemonResult(ok=True, value=VAR.get()))
    token = VAR.set("from-caller")
    try:
        res = await reg.submit("reader", d, req("s", "var"))
    finally:
        VAR.reset(token)
    assert res.value == "from-caller"
    missing = await reg.submit("reader", d, req("s", "nope"))
    assert not missing.ok and missing.code == NOT_FOUND
    with pytest.raises(ValueError):
        await reg.submit("nonsense", d, req("s", "var"))  # type: ignore[arg-type]


async def test_first_request_scales_up_without_waiting_for_a_tick(
    reg: DaemonRegistry, tmp_path: os.PathLike[str]
) -> None:
    d = ad(tmp_path)
    reg.attach(d, owner("s"))
    reg.register_handler("writer", "w", lambda rq: DaemonResult(ok=True))
    res = await asyncio.wait_for(reg.submit("writer", d, req("s", "w")), 2.0)  # autotick is off
    assert res.ok
    assert reg.group_for(d).workers("writer") >= 1  # type: ignore[union-attr]


def test_handler_table_rules(reg: DaemonRegistry) -> None:
    def h(rq: DaemonRequest) -> DaemonResult:
        return DaemonResult(ok=True)

    reg.register_handler("reader", "x", h)
    reg.register_handler("reader", "x", h)  # same fn again: fine
    with pytest.raises(ValueError):
        reg.register_handler("reader", "x", lambda rq: DaemonResult(ok=True))
    reg.register_handler("reader", "x", lambda rq: DaemonResult(ok=True), replace=True)
    with pytest.raises(ValueError):
        reg.register_handler("writer", FLUSH_OP, h)
    with pytest.raises(ValueError):
        reg.register_handler("daemon", "x", h)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# Retirement TTL
# --------------------------------------------------------------------------------------------


async def test_idle_group_retires_after_ttl(
    reg: DaemonRegistry, clock: Clock, shells: Shells, tmp_path: os.PathLike[str]
) -> None:
    d = ad(tmp_path)
    reg.register_handler("bash", "run", lambda rq: DaemonResult(ok=True, value=worker_resource()))
    reg.attach(d, owner("s"))
    assert (await reg.submit("bash", d, req("s", "run"))).ok
    ttl = reg.settings.group_idle_ttl_s
    clock.t += ttl * 2
    reg.tick()
    assert roots(reg) == {d.key}, "a held group never retires"
    reg.detach(d, owner("s"))
    reg.tick()  # idle from now
    clock.t += ttl - 1
    reg.tick()
    assert roots(reg) == {d.key}
    clock.t += 2
    reg.tick()
    assert roots(reg) == set()
    await wait_until(lambda: shells.closed == shells.created == 1)
    # A later request rebuilds a fresh group on demand.
    assert (await reg.submit("bash", d, req("s", "run"))).ok
    assert roots(reg) == {d.key}


async def test_busy_group_does_not_retire(reg: DaemonRegistry, clock: Clock, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    gate = threading.Event()
    reg.register_handler("reader", "slow", lambda rq: (gate.wait(5), DaemonResult(ok=True))[1])
    task = asyncio.create_task(reg.submit("reader", d, req("s", "slow")))
    try:
        await wait_until(lambda: reg.group_for(d) is not None and reg.group_for(d).pools["reader"].stats().busy == 1)  # type: ignore[union-attr]
        for _ in range(3):
            clock.t += reg.settings.group_idle_ttl_s
            reg.tick()
        assert roots(reg) == {d.key}
    finally:
        gate.set()
    assert (await task).ok


# --------------------------------------------------------------------------------------------
# Flush ledger dispatch
# --------------------------------------------------------------------------------------------


async def test_flush_dispatch_writer_floor_followups_and_retirement(
    reg: DaemonRegistry, clock: Clock, tmp_path: os.PathLike[str]
) -> None:
    d = ad(tmp_path)
    reg.attach(d, owner("s"))
    gate = threading.Event()
    ran: list[str] = []

    def follow_up() -> None:
        ran.append("follow")

    def first() -> None:
        ran.append("first")
        gate.wait(5)
        reg.flush_dispatch(follow_up)  # as the ledger does from the completing writer thread

    with bind_active_dir(d):
        assert reg.flush_dispatch(first) is None
    g = reg.group_for(d)
    assert g is not None
    try:
        await wait_until(lambda: ran == ["first"])
        assert g.flush_outstanding == 1
        reg.detach(d, owner("s"))
        clock.t += 1000  # well past the writer idle TTL and the group TTL
        reg.tick()
        reg.tick()
        assert g.workers("writer") >= 1, "writer floor while a flush is outstanding"
        assert roots(reg) == {d.key}, "no retirement with an outstanding flush"
    finally:
        gate.set()
    await wait_until(lambda: ran == ["first", "follow"] and g.flush_outstanding == 0)
    assert g.pools["writer"].completed == 2  # the follow-up ran on the same group's writer
    reg.tick()
    clock.t += reg.settings.group_idle_ttl_s + 1
    reg.tick()
    assert roots(reg) == set()


async def test_flush_without_a_covering_group_runs_on_devd_io(reg: DaemonRegistry) -> None:
    done = threading.Event()
    reg.flush_dispatch(done.set)  # no active dir bound, no group
    await wait_until(done.is_set)
    assert roots(reg) == set()


async def test_real_ledger_flushes_through_the_writer_pool(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    reg.attach(d, owner("s"))
    written: list[tuple[str, bytes]] = []

    def flush(path: str, snapshot_fn: Callable[[], bytes] | None) -> FlushOutcome:
        assert snapshot_fn is not None
        data = snapshot_fn()
        written.append((path, data))
        return FlushOutcome(path, "ok", len(data))

    ledger = Ledger(flush, dispatch=reg.flush_dispatch)
    target = os.path.join(os.fspath(tmp_path), "f.py")
    try:
        with bind_active_dir(d):
            tickets = [ledger.enqueue(target, (lambda i=i: f"v{i}".encode())) for i in range(5)]
        out = await ledger.wait_resolved(tickets[-1].seq, 5.0)
        assert out.ok and ledger.resolved_through() >= tickets[-1].seq
        assert written[-1] == (target, b"v4")
        g = reg.group_for(d)
        assert g is not None
        # The pool counts a job after its handler returns, and the ledger resolves inside it.
        await wait_until(lambda: g.pools["writer"].completed >= 1)
        await wait_until(lambda: g.flush_outstanding == 0)
    finally:
        ledger.close()


# --------------------------------------------------------------------------------------------
# Policy caps (mode-0 bash clamp) and pressure
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("mode", "expected"), [(0, 1), (None, 3)])
async def test_mode_zero_clamps_bash_pool(
    make_registry: Callable[..., DaemonRegistry],
    clock: Clock,
    tmp_path: os.PathLike[str],
    mode: int | None,
    expected: int,
) -> None:
    reg = make_registry(policy=AutoscalePolicy(caps=[lambda k, _r: 1 if k == "bash" and mode == 0 else None]))
    d = ad(tmp_path)
    reg.attach(d, owner("tree"))
    gate = threading.Event()
    reg.register_handler("bash", "hold", lambda rq: (gate.wait(5), DaemonResult(ok=True))[1])
    tasks = [asyncio.create_task(reg.submit("bash", d, req(f"c{i}", "hold"))) for i in range(3)]
    g = None
    try:
        await wait_until(
            lambda: (
                (gg := reg.group_for(d)) is not None
                and gg.pools["bash"].stats().queued + gg.pools["bash"].stats().busy == 3
            )
        )
        g = reg.group_for(d)
        assert g is not None
        for _ in range(4):  # congestion: queue wait over the bash threshold, past the cooldown
            clock.t += 2.0
            reg.tick()
        assert g.workers("bash") == expected
    finally:
        gate.set()
    assert all(r.ok for r in await asyncio.gather(*tasks))


async def test_shed_idle_retires_idle_shells(reg: DaemonRegistry, shells: Shells, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    reg.register_handler("bash", "run", lambda rq: DaemonResult(ok=True, value=worker_resource()))
    assert (await reg.submit("bash", d, req("s", "run"))).ok
    g = reg.group_for(d)
    assert g is not None and g.workers("bash") == 1
    reg.shed_idle()
    assert g.workers("bash") == 0
    await wait_until(lambda: shells.closed == 1)


# --------------------------------------------------------------------------------------------
# Gauges, failure and close
# --------------------------------------------------------------------------------------------


async def test_gauges_report_groups(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    reg.attach(d, owner("s"))
    reg.register_handler("reader", "r", lambda rq: DaemonResult(ok=True))
    assert (await reg.submit("reader", d, req("s", "r"))).ok
    gauges = reg.gauges()
    assert gauges["started"] and gauges["healthy"]
    group = gauges["groups"][d.key]  # type: ignore[index]
    assert group["holders"] == 1
    assert group["kinds"]["reader"]["completed"] == 1
    assert set(group["kinds"]) == set(DAEMON_KINDS)


def _kill_loop(reg: DaemonRegistry) -> None:
    devd = reg._devd
    assert devd is not None
    devd.loop.call_soon_threadsafe(devd.loop.stop)
    devd.thread.join(5)
    assert not devd.alive()


async def test_loop_death_restarts_once_then_unavailable(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    reg.register_handler("reader", "r", lambda rq: DaemonResult(ok=True))
    reg.attach(d, owner("s"))
    _kill_loop(reg)
    assert reg.gauges()["restarts"] == 0  # reading gauges never restarts the loop
    assert (await reg.submit("reader", d, req("s", "r"))).ok
    assert reg._restarts == 1 and reg.healthy
    _kill_loop(reg)
    res = await reg.submit("reader", d, req("s", "r"))
    assert not res.ok and res.code == DEVD_UNAVAILABLE
    assert not reg.healthy
    assert reg.attach(d, owner("s")) == d.key  # degrades, never raises
    done = threading.Event()
    reg.flush_dispatch(done.set)  # flushes still run (devd-io fallback)
    await wait_until(done.is_set)


async def test_pending_submit_resolves_when_loop_dies(reg: DaemonRegistry, tmp_path: os.PathLike[str]) -> None:
    d = ad(tmp_path)
    started = threading.Event()

    async def forever(rq: DaemonRequest) -> DaemonResult:
        started.set()
        await asyncio.Event().wait()
        return DaemonResult(ok=True)

    reg.register_handler("reader", "forever", forever)
    task = asyncio.create_task(reg.submit("reader", d, req("s", "forever")))
    await wait_until(started.is_set)
    _kill_loop(reg)
    res = await asyncio.wait_for(task, 5)
    assert not res.ok and res.code == DEVD_UNAVAILABLE


async def test_close_closes_shells_and_refuses_after(
    make_registry: Callable[..., DaemonRegistry], shells: Shells, tmp_path: os.PathLike[str]
) -> None:
    reg = make_registry()
    d = ad(tmp_path)
    reg.register_handler("bash", "run", lambda rq: DaemonResult(ok=True, value=worker_resource()))
    assert (await reg.submit("bash", d, req("s", "run"))).ok
    await asyncio.to_thread(reg.close, timeout_s=1.0)
    assert shells.closed == shells.created == 1
    res = await reg.submit("bash", d, req("s", "run"))
    assert res.code == DEVD_UNAVAILABLE
    reg.close()  # idempotent


def test_default_registry_is_lazy_singleton() -> None:
    registry_mod.reset_default_registry()
    try:
        a = registry_mod.default_registry()
        assert a is registry_mod.default_registry()
        assert not a.started
    finally:
        registry_mod.reset_default_registry()


def test_package_exports_are_lazy() -> None:
    import scigent.workspace.daemons as devd

    assert devd.DaemonRegistry is DaemonRegistry
    assert devd.DaemonSettings is DaemonSettings
    with pytest.raises(AttributeError):
        _ = devd.nope  # type: ignore[attr-defined]


# --------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------


def test_settings_defaults_and_config() -> None:
    s = DaemonSettings.from_config(None)
    assert s == DaemonSettings()
    assert s.tick_s == 0.25 and s.group_idle_ttl_s == 300.0 and s.io_max_workers == 32
    cfg = SimpleNamespace(
        workspace_group_idle_ttl_s=60,
        workspace_bash_max=2,
        workspace_ram_policy="high_fanout",
        workspace_cores=16,
        workspace_flush_fsync=True,
        workspace_tick_s=None,  # unset field reads as default
    )
    s = DaemonSettings.from_config(cfg)
    assert s.group_idle_ttl_s == 60.0 and s.flush_fsync and s.tick_s == 0.25
    assert s.params("bash").max == 2
    assert s.params("reader").max == 8
    assert DaemonSettings.from_config(SimpleNamespace(workspace_ram_policy="NO_FANOUT")).params("reader").max == 1
    assert DaemonSettings(cores=2).params("writer").max == 2


@pytest.mark.parametrize(
    "cfg",
    [
        SimpleNamespace(workspace_tick_s=0),
        SimpleNamespace(workspace_tick_s="fast"),
        SimpleNamespace(workspace_io_max_workers=0),
        SimpleNamespace(workspace_bash_max=-1),
        SimpleNamespace(workspace_bash_max=True),
        SimpleNamespace(workspace_ram_policy="LOTS"),
        SimpleNamespace(workspace_flush_fsync="yes"),
        SimpleNamespace(workspace_group_idle_ttl_s=float("inf")),
    ],
)
def test_settings_reject_invalid_config(cfg: SimpleNamespace) -> None:
    with pytest.raises(ValueError):
        DaemonSettings.from_config(cfg)
