"""RAM governor (throttling plan layer A): policy knob, measured costs, deterministic admission,
NO_FANOUT depth-first tree gate, park-instead-of-kill under pressure. No real processes, no models."""

from __future__ import annotations

import threading
import time

import pytest
from pydantic import ValidationError

from scigent.config import ScigentConfig
from scigent.runtime import ram_governor as rg
from scigent.runtime.capacity import (
    PARK_GRACE_S,
    SUSTAINED_RED_S,
    CapacityManager,
    CapacityTimeout,
    SystemSample,
)

GB = 1024.0


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeProbe:
    def __init__(self, total_gb: float = 16, avail_gb: float = 8, cores: int = 8) -> None:
        self.total, self.avail, self.cores = total_gb * GB, avail_gb * GB, cores

    def __call__(self) -> SystemSample:
        return SystemSample(total_mb=self.total, avail_mb=self.avail, cores_logical=self.cores, platform="test")


def fixed_owned(cli_mb: float = 0.0, observations: tuple[rg.ProcessObservation, ...] = ()):
    def sampler(records: list[rg.ProcessRecord]) -> rg.OwnedSnapshot:
        return rg.OwnedSnapshot(ours_mb=600.0 + cli_mb, core_mb=600.0, cli_mb=cli_mb, observations=observations)

    return sampler


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for name in ("SCIGENT_FANOUT_POLICY", "SCIGENT_FANOUT_RESERVE_GB", "SCIGENT_CAPACITY_MANAGER",
                 "SCIGENT_MEMORY_RESERVE_MB", "SCIGENT_CLI_MEMORY_BUDGET_MB", "SCIGENT_MAX_CHILDREN_PER_FANOUT"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))


def manager(policy: str, *, probe: FakeProbe | None = None, clock: FakeClock | None = None, cli_mb: float = 0.0,
            reserve_gb: float = 2.0) -> CapacityManager:  # fmt: skip
    cfg = ScigentConfig(fanout_policy=policy, fanout_reserve_gb=reserve_gb)
    return CapacityManager(
        cfg, probe=probe or FakeProbe(), clock=clock or FakeClock(), owned_sampler=fixed_owned(cli_mb)
    )


# ---------- policy knob ----------


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("high", "high"),
        ("HIGH_FANOUT", "high"),
        ("custom", "custom"),
        ("Custom_Fanout", "custom"),
        ("none", "none"),
        ("no_fanout", "none"),
        ("", None),
        ("  ", None),
        (None, None),
    ],  # fmt: skip
)
def test_parse_policy(raw: str | None, want: str | None) -> None:
    assert rg.parse_fanout_policy(raw) == want


def test_parse_policy_rejects_unknown() -> None:
    with pytest.raises(ValueError, match="fanout_policy"):
        rg.parse_fanout_policy("max")


def test_policy_reserve() -> None:
    assert rg.policy_reserve_mb("high") == 256.0
    assert rg.policy_reserve_mb("custom") == 2048.0
    assert rg.policy_reserve_mb("custom", 3.5) == 3584.0
    assert rg.policy_reserve_mb("none", 1) == 1024.0


def test_config_policy_turns_manager_on_and_kill_switch_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ScigentConfig().capacity_manager is False
    assert ScigentConfig().fanout_policy == "" and ScigentConfig().fanout_reserve_gb == 2.0
    assert ScigentConfig(fanout_policy="high").capacity_manager is True
    assert ScigentConfig(fanout_policy="high", capacity_manager=False).capacity_manager is False
    monkeypatch.setenv("SCIGENT_FANOUT_POLICY", "custom")
    monkeypatch.setenv("SCIGENT_FANOUT_RESERVE_GB", "3")
    cfg = ScigentConfig.from_env()
    assert (cfg.capacity_manager, cfg.fanout_policy, cfg.fanout_reserve_gb) == (True, "custom", 3.0)
    monkeypatch.setenv("SCIGENT_CAPACITY_MANAGER", "0")
    assert ScigentConfig.from_env().capacity_manager is False


def test_config_rejects_bad_policy_and_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="fanout_policy"):
        ScigentConfig(fanout_policy="lots")
    with pytest.raises(ValidationError, match="fanout_reserve_gb"):
        ScigentConfig(fanout_reserve_gb=-1)
    monkeypatch.delenv("SCIGENT_FANOUT_RESERVE_GB", raising=False)
    default = ScigentConfig.from_env().fanout_reserve_gb
    monkeypatch.setenv("SCIGENT_FANOUT_RESERVE_GB", "two")
    assert ScigentConfig.from_env().fanout_reserve_gb == default


# ---------- pure caps ----------


def _caps(
    policy: rg.FanoutPolicy, *, avail_mb: float = 8 * GB, cli_mb: float = 0.0, costs: rg.MeasuredCosts | None = None
):
    return rg.compute_policy_caps(
        policy=policy,
        reserve_mb=rg.policy_reserve_mb(policy),
        total_mb=16 * GB,
        avail_mb=avail_mb,
        cores=8,
        cli_mb=cli_mb,
        costs=costs or rg.MeasuredCosts(),
        profile="desktop",
    )


def test_same_snapshot_same_caps() -> None:
    costs = rg.MeasuredCosts({rg.KIND_HOST: 350.0, rg.KIND_FANOUT: 320.0, rg.KIND_CHILD: 15.0})
    assert _caps("custom", cli_mb=900, costs=costs) == _caps("custom", cli_mb=900, costs=costs)


def test_budget_formula_high_vs_custom() -> None:
    high, custom = _caps("high"), _caps("custom")
    assert high.cli_budget_mb == 8 * GB - 256
    assert custom.cli_budget_mb == 8 * GB - 2048
    assert high.reserve_mb == 256 and custom.reserve_mb == 2048
    assert high.policy == "high" and custom.policy == "custom"
    assert high.max_live_sessions >= custom.max_live_sessions
    assert high.semaphore_capacity_mb > custom.semaphore_capacity_mb


def test_budget_counts_our_cli_memory_once() -> None:
    """Spawning a CLI moves memory from ``avail`` to ``ours_cli``: the budget must not shrink."""
    before = _caps("custom", avail_mb=8 * GB, cli_mb=0)
    after = _caps("custom", avail_mb=8 * GB - 700, cli_mb=700)
    assert after.cli_budget_mb == before.cli_budget_mb


def test_custom_budget_clamped_to_one_host() -> None:
    caps = _caps("custom", avail_mb=1 * GB)  # avail below the 2 GB reserve
    assert caps.cli_budget_mb == pytest.approx(rg.MeasuredCosts().charge(rg.KIND_HOST))
    assert caps.max_live_sessions >= 1


def test_no_fanout_plans_one_child_per_fanout() -> None:
    assert _caps("none").max_children_per_fanout == 1
    assert _caps("custom").max_children_per_fanout > 1


def test_measured_costs_drive_caps() -> None:
    cheap = _caps("custom", costs=rg.MeasuredCosts({rg.KIND_HOST: 200.0, rg.KIND_FANOUT: 200.0, rg.KIND_CHILD: 10.0}))
    dear = _caps("custom", costs=rg.MeasuredCosts({rg.KIND_HOST: 800.0, rg.KIND_FANOUT: 800.0, rg.KIND_CHILD: 60.0}))
    assert cheap.max_live_sessions > dear.max_live_sessions


# ---------- measured cost model ----------


def test_charges_are_ewma_times_safety() -> None:
    costs = rg.MeasuredCosts()
    assert costs.charge(rg.KIND_HOST) == pytest.approx(300 * 1.15)
    assert costs.fanout_charge(4) == pytest.approx((300 + 4 * 13) * 1.15)


def test_cost_tracker_measures_child_increment_and_base() -> None:
    t = rg.CostTracker(alpha=1.0)  # alpha 1: the latest observation wins, exact arithmetic
    t.observe([rg.ProcessObservation("b1", rg.KIND_FANOUT, 400.0, children=2)])
    t.observe([rg.ProcessObservation("b1", rg.KIND_FANOUT, 440.0, children=4)])
    snap = t.snapshot()
    assert snap.mb(rg.KIND_CHILD) == pytest.approx(20.0)  # Δmem 40 / Δn 2
    assert snap.mb(rg.KIND_FANOUT) == pytest.approx(440.0 - 4 * 20.0)


def test_cost_tracker_ewma_and_noise() -> None:
    t = rg.CostTracker(alpha=0.5)
    t.observe([rg.ProcessObservation("h", rg.KIND_HOST, 500.0)])
    assert t.snapshot().mb(rg.KIND_HOST) == pytest.approx(400.0)  # 300 + 0.5·(500−300)
    t.observe([rg.ProcessObservation("h", rg.KIND_HOST, 0.0)])  # implausible: ignored
    t.observe([rg.ProcessObservation("h", rg.KIND_HOST, float("nan"))])
    assert t.snapshot().mb(rg.KIND_HOST) == pytest.approx(400.0)


def test_measure_owned_dedupes_and_skips_gone() -> None:
    sizes = {1: 1000.0, 10: 350.0, 11: None}
    snap = rg.measure_owned(
        [rg.ProcessRecord("a", 10, "host"), rg.ProcessRecord("a2", 10, "host"), rg.ProcessRecord("b", 11, "fanout")],
        core_pid=1,
        measure_tree=sizes.get,
        measure_one=lambda pid: 600.0,
    )
    assert (snap.ours_mb, snap.core_mb, snap.cli_mb) == (1000.0, 600.0, 350.0)
    assert [o.key for o in snap.observations] == ["a"]


# ---------- delegation tree ----------


def test_no_fanout_is_depth_first_one_active_child() -> None:
    tree = rg.DelegationTree(sequential=True)
    root = tree.try_admit("R")
    a = tree.try_admit("A", "R")
    assert root is not None and a is not None
    assert tree.try_admit("B", "R") is None  # sibling waits while A's subtree runs
    a1 = tree.try_admit("A1", "A")  # A is the deepest active node: its child may go
    assert a1 is not None
    assert tree.try_admit("A2", "A") is None  # one active child at a time at every level
    a1.release()
    a2 = tree.try_admit("A2", "A")
    assert a2 is not None
    a2.release()
    a.release()
    assert tree.try_admit("B", "R") is not None  # A's subtree done: the next sibling runs


def test_no_fanout_blocking_admit_is_fifo() -> None:
    tree = rg.DelegationTree(sequential=True)
    tree.try_admit("R")
    first = tree.try_admit("C0", "R")
    assert first is not None
    order: list[str] = []

    def run(nid: str) -> None:
        slot = tree.admit(nid, "R", timeout=5)
        order.append(nid)
        slot.release()

    def wait_for_waiting(n: int) -> None:
        deadline = time.monotonic() + 5
        while tree.snapshot()["waiting"] < n and time.monotonic() < deadline:
            time.sleep(0.001)

    t1 = threading.Thread(target=run, args=("C1",))
    t1.start()
    wait_for_waiting(1)
    t2 = threading.Thread(target=run, args=("C2",))
    t2.start()
    wait_for_waiting(2)
    first.release()
    t1.join(5)
    t2.join(5)
    assert order == ["C1", "C2"]


def test_sequential_admit_times_out_and_withdraws() -> None:
    tree = rg.DelegationTree(sequential=True)
    tree.try_admit("R")
    tree.try_admit("A", "R")
    with pytest.raises(rg.TreeAdmissionTimeout) as exc:
        tree.admit("B", "R", timeout=0.01)
    assert exc.value.code == "capacity_busy"
    assert tree.snapshot()["waiting"] == 0


def test_parallel_policies_admit_freely_and_track_depth() -> None:
    tree = rg.DelegationTree(sequential=False)
    for nid, parent in (("A", "R"), ("B", "R"), ("A1", "A"), ("A11", "A1")):
        assert tree.try_admit(nid, parent) is not None
    assert tree.depth("A11") == 3  # unknown "R" became an implicit root
    assert tree.snapshot()["active"] == 4


def test_park_order_is_bottom_up_and_victim_is_newest_first_level_subtree() -> None:
    tree = rg.DelegationTree()
    tree.try_admit("R")
    for nid, parent in (("A", "R"), ("A1", "A"), ("A2", "A"), ("A1x", "A1"), ("B", "R"), ("B1", "B")):
        tree.try_admit(nid, parent)
    assert tree.park_order("A") == ("A1x", "A2", "A1", "A")
    victim = tree.park_victim()
    assert victim is not None
    assert (victim.node_ids, victim.root_id, victim.reason) == (("B1", "B"), "R", "paused_memory")
    tree.mark_parked(victim.node_ids)
    assert tree.park_victim().node_ids == ("A1x", "A2", "A1", "A")  # type: ignore[union-attr]


# ---------- manager ----------


def test_manager_policy_mode_uses_measured_weights() -> None:
    mgr = manager("custom")
    assert mgr.enabled and mgr.policy == "custom" and mgr.caps.policy == "custom"
    assert mgr.caps.reserve_mb == 2048
    assert mgr.host_weight_mb() == pytest.approx(300 * 1.15)
    assert mgr.ephemeral_weight_mb() == pytest.approx(300 * 1.15)
    assert mgr.in_host_subagent_weight_mb(first=True) == pytest.approx(13 * 1.15)
    assert mgr.fanout_weight_mb(4) == pytest.approx((300 + 4 * 13) * 1.15)
    g = mgr.gauges()
    assert g["policy"] == "custom" and g["measured_cost_mb"][rg.KIND_HOST] == 300.0


def test_manager_without_policy_keeps_profile_behaviour(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    mgr = CapacityManager(ScigentConfig(capacity_manager=True), probe=FakeProbe(), clock=FakeClock())
    assert mgr.policy is None and mgr.caps.policy is None
    assert mgr.host_weight_mb() == mgr.cost.h_hw
    assert mgr.semaphore.capacity_mb == 4065  # the profile number pinned in test_manager.py


def test_refresh_costs_folds_sources_into_ewma() -> None:
    seen: list[list[rg.ProcessRecord]] = []

    def sampler(records: list[rg.ProcessRecord]) -> rg.OwnedSnapshot:
        seen.append(records)
        obs = tuple(rg.ProcessObservation(r.key, r.kind, 500.0) for r in records)
        return rg.OwnedSnapshot(ours_mb=1100, core_mb=600, cli_mb=500.0 * len(records), observations=obs)

    cfg = ScigentConfig(fanout_policy="high")
    mgr = CapacityManager(cfg, probe=FakeProbe(), clock=FakeClock(), owned_sampler=sampler)
    mgr.add_process_source(lambda: [rg.ProcessRecord("h1", 42, rg.KIND_HOST)])
    mgr.add_process_source(lambda: (_ for _ in ()).throw(RuntimeError("boom")))  # a broken source is skipped
    mgr.refresh_costs()
    assert [r.key for r in seen[-1]] == ["h1"]
    assert mgr.costs.snapshot().mb(rg.KIND_HOST) == pytest.approx(300 + 0.2 * 200)
    assert mgr.owned is not None and mgr.owned.cli_mb == 500.0


def _drive_red(mgr: CapacityManager, probe: FakeProbe, clock: FakeClock, avail_mb: float) -> None:
    probe.avail = avail_mb
    mgr.sample_pressure()
    mgr.sample_pressure()
    assert mgr.pressure == "red"
    clock.t += SUSTAINED_RED_S
    mgr.sample_pressure()


def test_sustained_red_parks_instead_of_killing() -> None:
    probe, clock = FakeProbe(), FakeClock()
    mgr = manager("custom", probe=probe, clock=clock)
    kills: list[int] = []
    parks: list[rg.ParkRequest] = []
    mgr.add_sustained_red_listener(lambda: kills.append(1))
    mgr.add_park_listener(parks.append)
    mgr.tree.try_admit("R")
    mgr.tree.try_admit("A", "R")
    mgr.tree.try_admit("A1", "A")
    _drive_red(mgr, probe, clock, avail_mb=1500)  # below the 2 GB reserve, above the hard floor
    assert kills == []
    assert len(parks) == 1 and parks[0].node_ids == ("A1", "A") and parks[0].trigger == "sustained_red"
    assert mgr.tree.snapshot()["parked"] == 2 and mgr.parks_total == 1


def test_sustained_red_without_parker_or_victim_falls_back_to_kill() -> None:
    probe, clock = FakeProbe(), FakeClock()
    mgr = manager("custom", probe=probe, clock=clock)
    kills: list[int] = []
    mgr.add_sustained_red_listener(lambda: kills.append(1))
    mgr.add_park_listener(lambda req: None)  # a parker, but nothing admitted to park
    _drive_red(mgr, probe, clock, avail_mb=1500)
    assert kills == [1]


def test_hard_floor_parks_at_once_then_kills_after_grace() -> None:
    probe, clock = FakeProbe(), FakeClock()
    mgr = manager("high", probe=probe, clock=clock)
    kills: list[int] = []
    parks: list[rg.ParkRequest] = []
    mgr.add_sustained_red_listener(lambda: kills.append(1))
    mgr.add_park_listener(parks.append)
    mgr.tree.try_admit("R")
    mgr.tree.try_admit("A", "R")
    probe.avail = 100.0
    mgr.sample_pressure()
    mgr.sample_pressure()  # second sample below the floor: park now, no 30 s wait
    assert [p.trigger for p in parks] == ["hard_floor"] and kills == []
    clock.t += PARK_GRACE_S - 1
    mgr.sample_pressure()
    assert kills == []
    clock.t += 1
    mgr.sample_pressure()  # still below the floor after the grace: hard-kill fallback
    assert kills == [1] and mgr.hard_kills_total == 1
    probe.avail = 4 * GB
    mgr.sample_pressure()
    assert mgr._floor_parked_at is None  # episode over


def test_profile_mode_sustained_red_still_kills() -> None:
    probe, clock = FakeProbe(), FakeClock()
    mgr = CapacityManager(ScigentConfig(capacity_manager=True), probe=probe, clock=clock)
    kills: list[int] = []
    parks: list[rg.ParkRequest] = []
    mgr.add_sustained_red_listener(lambda: kills.append(1))
    mgr.add_park_listener(parks.append)
    mgr.tree.try_admit("A", "R")
    _drive_red(mgr, probe, clock, avail_mb=1000)
    assert kills == [1] and parks == []


def test_admit_child_no_fanout_and_release() -> None:
    mgr = manager("none")
    a = mgr.admit_child("A", "R", kind="fanout")
    assert mgr.semaphore.in_use_mb == pytest.approx(mgr.fanout_weight_mb(1))
    with pytest.raises(rg.TreeAdmissionTimeout):
        mgr.admit_child("B", "R", timeout=0.01)
    a.release()
    a.release()  # idempotent
    assert mgr.semaphore.in_use_mb == 0
    with mgr.admit_child("B", "R", kind="single_delegate") as b:
        assert b.permit is not None and b.permit.weight_mb == pytest.approx(13 * 1.15)


def test_admit_child_permit_timeout_gives_slot_back() -> None:
    mgr = manager("custom")
    mgr.semaphore.set_paused(True)
    with pytest.raises(CapacityTimeout):
        mgr.admit_child("A", "R", timeout=0.01)
    assert mgr.tree.snapshot()["nodes"] == 0
