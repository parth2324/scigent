"""BUF5: region leases (plan 02 section 3.6, owner decision Q6).

Compatibility matrix, multi-granularity tree conflicts, wait-die (incl. a 64-owner fuzz with no
deadlock), sticky idle release, explicit claims/TTL/hold cap, release_owner, rekey and drop.
"""

from __future__ import annotations

import random
import threading
import time

import pytest

from scigent.workspace.buffer import locks as lk
from scigent.workspace.buffer.types import LOCK_COMPAT, BufferErrorCode, BufferLimits, region_id
from scigent.workspace.interfaces import Owner

P = "/repo/pkg/mod.py"
Q = "/repo/pkg/other.py"
FILE = lk.file_node(P)
GLOBAL = region_id(P, "@global")
F = region_id(P, "f")
C = region_id(P, "C")
SHELL = region_id(P, "C", "@shell")
CM = region_id(P, "C", "m")
CN = region_id(P, "C", "n")
INNER_M = region_id(P, "C", "Inner", "m")
MODES = ("IS", "IX", "S", "X")


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def owner(name: str, born: float, agent: str | None = None) -> Owner:
    return Owner(session_id=name, agent_id=agent, born_at=born)


OLD = owner("old", 1.0)
YOUNG = owner("young", 2.0)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def mgr(clock: FakeClock) -> lk.LockManager:
    # A fake clock never advances during a wait, so fake-clock tests never wait (lock_wait_s=0).
    return lk.LockManager(BufferLimits(lock_wait_s=0.0), clock=clock)


# --------------------------------------------------------------------------------------------
# Node helpers
# --------------------------------------------------------------------------------------------


def test_ancestors_follow_the_id_grammar() -> None:
    assert lk.ancestors(FILE) == ()
    assert lk.ancestors(GLOBAL) == (FILE,)
    assert lk.ancestors(F) == (FILE,)
    assert lk.ancestors(CM) == (C, FILE)
    assert lk.ancestors(SHELL) == (C, FILE)
    assert lk.ancestors(INNER_M) == (region_id(P, "C", "Inner"), C, FILE)
    assert lk.file_of(INNER_M) == FILE


def test_file_node_normalizes_and_rejects_relative() -> None:
    assert lk.file_node("C:\\repo\\x.py") == "C:/repo/x.py"
    with pytest.raises(ValueError):
        lk.file_node("rel/x.py")
    with pytest.raises(ValueError):
        lk.file_node("/a/b.py::f")


def test_join_and_intention() -> None:
    assert lk.join_modes("S", "IX") == "X"
    assert lk.join_modes("IS", "S") == "S"
    assert lk.join_modes("IS", "IX") == "IX"
    assert lk.join_modes("X", "IS") == "X"
    assert lk.intention_for("X") == "IX" and lk.intention_for("S") == "IS"


def test_bad_requests_raise(mgr: lk.LockManager) -> None:
    with pytest.raises(ValueError):
        mgr.acquire(OLD, [])
    with pytest.raises(ValueError):
        mgr.acquire(OLD, {F: "Z"})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        mgr.acquire(OLD, ["relative::f"])
    with pytest.raises(ValueError):
        mgr.claim([F], OLD, mode="IX")


# --------------------------------------------------------------------------------------------
# Compatibility matrix
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("held", MODES)
@pytest.mark.parametrize("requested", MODES)
def test_same_node_matrix(mgr: lk.LockManager, held: str, requested: str) -> None:
    """A younger requester never waits, so the outcome is decided at once by the matrix."""
    assert mgr.acquire(OLD, {F: held}).ok
    res = mgr.acquire(YOUNG, {F: requested})
    assert res.ok == (requested in LOCK_COMPAT[held])
    if not res.ok:
        assert res.code is BufferErrorCode.BUSY
        assert res.detail["reason"] == "younger"
        assert {"holders", "held_since", "idle_for"} <= res.detail.keys()
        assert res.holders and res.holders[0].owner == OLD and res.holders[0].node == F
    mgr.check_invariants()


@pytest.mark.parametrize(
    ("first", "second", "ok"),
    [
        (CM, CN, True),  # sibling methods
        (CM, SHELL, True),  # method vs class shell (insert elsewhere / docstring)
        (CM, F, True),  # different top-level regions
        (CM, GLOBAL, True),
        (CM, C, False),  # whole-class lease covers its methods
        (SHELL, C, False),
        (CM, FILE, False),  # whole-file lease covers everything in the file
        (GLOBAL, FILE, False),
        (INNER_M, C, False),  # nested class member under the class
        (INNER_M, CM, True),
        (CM, region_id(Q, "f"), True),  # other file
    ],
)
def test_tree_conflicts_for_writes(mgr: lk.LockManager, first: str, second: str, ok: bool) -> None:
    assert mgr.acquire(OLD, [first]).ok
    assert mgr.acquire(YOUNG, [second]).ok is ok
    mgr.check_invariants()
    mgr.release_owner(OLD)
    mgr.release_owner(YOUNG)
    # symmetric
    assert mgr.acquire(OLD, [second]).ok
    assert mgr.acquire(YOUNG, [first]).ok is ok


def test_shared_claim_blocks_writes_but_not_readers_or_other_shared(mgr: lk.LockManager) -> None:
    assert mgr.claim([C], OLD, mode="S").ok
    assert not mgr.acquire(YOUNG, [CM]).ok  # X under S needs IX on C
    assert mgr.claim([CM], owner("y2", 3.0), mode="S").ok  # IS on C is compatible with S
    assert mgr.claim([C], owner("y3", 4.0), mode="S").ok
    mgr.check_invariants()


def test_same_owner_reentry_and_upgrade(mgr: lk.LockManager) -> None:
    assert mgr.acquire(OLD, [CM]).ok
    assert mgr.acquire(OLD, [CM]).ok  # re-entry
    assert mgr.acquire(OLD, [C]).ok  # own IX on C does not block own X on C
    assert mgr.claim([F], OLD, mode="S").ok
    assert mgr.acquire(OLD, [F]).ok  # upgrade S -> X, nobody else holds it
    modes = {h.node: h.mode for h in mgr.leases_of(OLD)}
    assert modes == {C: "X", CM: "X", F: "X"}
    mgr.check_invariants()


def test_upgrade_conflicts_with_other_shared_holder(mgr: lk.LockManager) -> None:
    assert mgr.claim([F], OLD, mode="S").ok
    assert mgr.claim([F], YOUNG, mode="S").ok
    res = mgr.acquire(YOUNG, [F])  # younger upgrade dies
    assert not res.ok and res.detail["reason"] == "younger"
    assert {h.mode for h in mgr.leases_of(YOUNG)} == {"S"}  # nothing partial, S kept


def test_all_or_nothing(mgr: lk.LockManager) -> None:
    assert mgr.acquire(OLD, [CN]).ok
    res = mgr.acquire(YOUNG, [F, GLOBAL, CN])
    assert not res.ok
    assert mgr.leases_of(YOUNG) == ()
    assert mgr.acquire(YOUNG, [F, GLOBAL]).ok
    assert mgr.acquire(YOUNG, {F: "X", CM: "X", SHELL: "X"}).ok
    mgr.check_invariants()


def test_granted_is_ordered_file_then_preorder(mgr: lk.LockManager) -> None:
    res = mgr.acquire(OLD, [region_id(Q, "g"), CM, SHELL, C, F])
    assert res.granted == (C, SHELL, CM, F, region_id(Q, "g"))


# --------------------------------------------------------------------------------------------
# Wait-die
# --------------------------------------------------------------------------------------------


def test_younger_requester_fails_immediately() -> None:
    mgr = lk.LockManager()
    assert mgr.acquire(OLD, [F]).ok
    t0 = time.monotonic()
    res = mgr.acquire(YOUNG, [F], wait_s=5.0)
    assert time.monotonic() - t0 < 0.5
    assert res.code is BufferErrorCode.BUSY and res.detail["reason"] == "younger"
    assert res.detail["waited_s"] == 0


def test_older_requester_waits_and_gets_lock_on_release() -> None:
    mgr = lk.LockManager()
    assert mgr.acquire(YOUNG, [F]).ok
    out: list = []
    t = threading.Thread(target=lambda: out.append(mgr.acquire(OLD, [F], wait_s=5.0)))
    t.start()
    time.sleep(0.1)
    assert not out  # still waiting
    mgr.release_owner(YOUNG)  # turn end
    t.join(2.0)
    assert out and out[0].ok


def test_older_requester_times_out() -> None:
    mgr = lk.LockManager()
    assert mgr.acquire(YOUNG, [F]).ok
    t0 = time.monotonic()
    res = mgr.acquire(OLD, [F], wait_s=0.15)
    assert 0.1 <= time.monotonic() - t0 < 2.0
    assert res.code is BufferErrorCode.BUSY and res.detail["reason"] == "timeout"
    assert res.detail["waited_s"] > 0


def test_waiter_wakes_at_holder_idle_expiry_and_reports_metrics() -> None:
    waits: list[tuple[str, str, float]] = []

    class Sink:
        def lock_wait(self, root: str, region: str, ms: float) -> None:
            waits.append((root, region, ms))

    mgr = lk.LockManager(BufferLimits(idle_release_s=0.2), metrics=Sink(), root_of=lambda n: "ROOT")  # type: ignore[arg-type]
    assert mgr.acquire(YOUNG, [F]).ok
    res = mgr.acquire(OLD, [F], wait_s=3.0)  # nobody notifies: the waiter must wake at the deadline
    assert res.ok
    assert waits and waits[0][0] == "ROOT" and waits[0][1] == F and waits[0][2] > 0


def test_age_ties_broken_deterministically(mgr: lk.LockManager) -> None:
    a, b = owner("a", 5.0), owner("b", 5.0)
    assert lk.age_key(a) < lk.age_key(b)
    assert mgr.acquire(a, [F]).ok
    assert mgr.acquire(b, [F], wait_s=5.0).detail["reason"] == "younger"
    child = owner("a", 5.0, agent="kid")  # parent and child are different owners
    assert not mgr.acquire(child, [F], wait_s=0).ok


def test_wait_die_fuzz_64_owners_no_deadlock() -> None:
    """64 threads with distinct ages take random multi-node lock sets. Asserts: all finish (no
    deadlock), the table never holds incompatible modes, and every BUSY is justified by wait-die
    (``younger`` -> some holder older; ``timeout`` -> every holder younger)."""
    rng = random.Random(1234)
    files = [f"/fuzz/f{i}.py" for i in range(3)]
    universe: list[str] = []
    for p in files:
        universe += [lk.file_node(p), region_id(p, "@global"), region_id(p, "C"), region_id(p, "C", "@shell")]
        universe += [region_id(p, "C", f"m{k}") for k in range(4)] + [region_id(p, f"f{k}") for k in range(4)]
    weights = [1 if "::" not in n else 3 for n in universe]
    mgr = lk.LockManager(BufferLimits(idle_release_s=0.05, lock_wait_s=0.05))
    owners = [owner(f"s{i:02d}", float(i)) for i in rng.sample(range(64), 64)]
    errors: list[str] = []
    stats = {"ok": 0, "younger": 0, "timeout": 0}
    stats_lock = threading.Lock()
    start = threading.Barrier(64)

    def run(o: Owner, seed: int) -> None:
        r = random.Random(seed)
        start.wait()
        try:
            for _ in range(40):
                req = {n: r.choice(("X", "X", "S")) for n in r.choices(universe, weights, k=r.randint(1, 3))}
                if r.random() < 0.2:
                    res = mgr.claim(list(req), o, mode=r.choice(("X", "S")), ttl_s=0.05, wait_s=r.uniform(0, 0.03))
                else:
                    res = mgr.acquire(o, req, wait_s=r.uniform(0, 0.03))
                me = lk.age_key(o)
                if res.ok:
                    kind = "ok"
                else:
                    kind = res.detail["reason"]
                    ages = [lk.age_key(h.owner) for h in res.holders]
                    if not ages:
                        errors.append(f"{o.session_id}: BUSY without holders")
                    elif kind == "younger" and not any(a < me for a in ages):
                        errors.append(f"{o.session_id}: died but no older holder")
                    elif kind == "timeout" and not all(a > me for a in ages):
                        errors.append(f"{o.session_id}: waited on an older holder")
                with stats_lock:
                    stats[kind] += 1
                if r.random() < 0.3:
                    time.sleep(r.uniform(0, 0.004))
                roll = r.random()
                if roll < 0.4:
                    mgr.release_owner(o)
                elif roll < 0.7:
                    mgr.release(list(req), o)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{o.session_id}: {exc!r}")

    def checker(stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                mgr.check_invariants()
            except AssertionError as exc:
                errors.append(f"invariant: {exc}")
                return
            time.sleep(0.01)

    threads = [threading.Thread(target=run, args=(o, rng.random()), daemon=True) for o in owners]
    stop = threading.Event()
    chk = threading.Thread(target=checker, args=(stop,), daemon=True)
    chk.start()
    for t in threads:
        t.start()
    deadline = time.monotonic() + 60.0
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    stop.set()
    chk.join(2.0)
    assert not [t for t in threads if t.is_alive()], "deadlock: threads still running"
    assert not errors, errors[:5]
    assert stats["ok"] > 0 and stats["younger"] > 0  # the fuzz exercised both outcomes
    for o in owners:
        mgr.release_owner(o)
    mgr.check_invariants()
    assert mgr.holders(lk.file_node(files[0])) == ()


# --------------------------------------------------------------------------------------------
# Sticky leases (Q6), explicit claims, TTL, hold cap
# --------------------------------------------------------------------------------------------


def test_sticky_idle_release(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.acquire(YOUNG, [CM]).ok
    clock.advance(19.0)
    assert not mgr.acquire(OLD, [CM], wait_s=0).ok  # still sticky
    clock.advance(1.0)  # 20 s idle
    assert mgr.acquire(OLD, [CM], wait_s=0).ok
    assert mgr.leases_of(YOUNG) == ()


def test_activity_renews_sticky_lease(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.acquire(YOUNG, [CM]).ok
    clock.advance(15.0)
    assert mgr.acquire(YOUNG, [CM]).ok  # another write renews
    clock.advance(15.0)
    assert mgr.touch(YOUNG, [CM]) == 1
    clock.advance(15.0)
    assert not mgr.acquire(OLD, [CM], wait_s=0).ok
    (h,) = mgr.leases_of(YOUNG)
    assert h.idle_for == pytest.approx(15.0) and h.held_since == 1000.0
    clock.advance(5.0)
    assert mgr.acquire(OLD, [CM], wait_s=0).ok


def test_busy_detail_reports_holder_timing(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.acquire(OLD, [CM]).ok
    clock.advance(7.0)
    res = mgr.acquire(YOUNG, [C])
    assert res.detail["held_since"] == 1000.0
    assert res.detail["idle_for"] == pytest.approx(7.0)
    assert res.detail["holders"] == [{"session_id": "old", "agent_id": None, "node": CM, "mode": "X"}]


def test_explicit_claim_outlives_idle_until_ttl(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.claim([C], YOUNG, ttl_s=120.0).ok
    clock.advance(60.0)
    assert not mgr.acquire(OLD, [CM], wait_s=0).ok  # not released at 20 s idle
    clock.advance(60.0)
    assert mgr.acquire(OLD, [CM], wait_s=0).ok


def test_explicit_claim_hard_cap_renewed_by_activity(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.claim([F], YOUNG).ok  # no ttl: only the 10-minute cap
    clock.advance(500.0)
    mgr.touch(YOUNG, [F])
    clock.advance(500.0)
    assert not mgr.acquire(OLD, [F], wait_s=0).ok
    clock.advance(100.0)
    assert mgr.acquire(OLD, [F], wait_s=0).ok


def test_write_on_claimed_node_keeps_it_explicit(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.claim([F], YOUNG, ttl_s=300.0).ok
    assert mgr.acquire(YOUNG, [F]).ok
    clock.advance(30.0)
    assert not mgr.acquire(OLD, [F], wait_s=0).ok


def test_expire_sweeps_everything_due(mgr: lk.LockManager, clock: FakeClock) -> None:
    assert mgr.acquire(OLD, [F, CM]).ok
    assert mgr.claim([GLOBAL], YOUNG, ttl_s=100.0).ok
    clock.advance(25.0)
    assert mgr.expire() == 2
    assert mgr.has_leases(P)  # the claim is still live
    clock.advance(100.0)
    assert mgr.expire() == 1
    assert not mgr.has_leases(P)


# --------------------------------------------------------------------------------------------
# Release paths
# --------------------------------------------------------------------------------------------


def test_release_owner_frees_everything_and_only_that_owner(mgr: lk.LockManager) -> None:
    assert mgr.acquire(YOUNG, [CM, F, region_id(Q, "g")]).ok
    assert mgr.acquire(OLD, [CN]).ok
    assert mgr.release_owner(YOUNG) == 3
    assert mgr.release_owner(YOUNG) == 0
    assert [h.node for h in mgr.holders(FILE)] == [CN]
    assert mgr.acquire(owner("z", 9.0), [CM, F, region_id(Q, "g")]).ok
    mgr.check_invariants()


def test_release_subset(mgr: lk.LockManager) -> None:
    assert mgr.acquire(YOUNG, [CM, CN]).ok
    assert mgr.release([CM, F], YOUNG) == 1
    assert mgr.acquire(OLD, [CM]).ok
    assert not mgr.acquire(OLD, [CN]).ok
    assert not mgr.acquire(OLD, [C]).ok


def test_drop_nodes_reports_and_frees(mgr: lk.LockManager) -> None:
    assert mgr.acquire(OLD, [CM]).ok
    assert mgr.acquire(YOUNG, [region_id(Q, "g")]).ok
    dropped = mgr.drop_nodes([P])  # file deleted on disk
    assert [(h.owner, h.node) for h in dropped] == [(OLD, CM)]
    assert not mgr.has_leases(P) and mgr.has_leases(Q)
    mgr.check_invariants()


def test_rekey_keeps_ownership_on_rename_and_move(mgr: lk.LockManager) -> None:
    assert mgr.acquire(OLD, [CM, INNER_M]).ok
    assert mgr.rekey({C: region_id(P, "D")}) == 2
    assert {h.node for h in mgr.leases_of(OLD)} == {region_id(P, "D", "m"), region_id(P, "D", "Inner", "m")}
    assert mgr.acquire(YOUNG, [CM]).ok  # old name is free
    assert not mgr.acquire(YOUNG, [region_id(P, "D")], wait_s=0).ok
    # move a method to top level: ancestors change
    assert mgr.rekey({region_id(P, "D", "m"): region_id(P, "m")}) == 1
    assert mgr.acquire(owner("z", 9.0), [region_id(P, "D", "@shell")]).ok
    assert not mgr.acquire(owner("z", 9.0), [region_id(P, "m")], wait_s=0).ok
    mgr.check_invariants()


def test_release_wakes_waiters_across_threads() -> None:
    mgr = lk.LockManager()
    holders = [owner(f"y{i}", 10.0 + i) for i in range(4)]
    for i, h in enumerate(holders):
        assert mgr.acquire(h, [region_id(P, f"f{i}")]).ok
    out: list = []
    t = threading.Thread(target=lambda: out.append(mgr.acquire(OLD, [FILE], wait_s=5.0)))
    t.start()
    for h in holders:
        time.sleep(0.03)
        assert not out
        mgr.release_owner(h)
    t.join(2.0)
    assert out and out[0].ok


async def test_aacquire_runs_off_loop() -> None:
    mgr = lk.LockManager()
    res = await mgr.aacquire(OLD, [F])
    assert res.ok
