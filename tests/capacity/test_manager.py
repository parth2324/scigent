"""CapacityManager: hysteresis, pressure loop (fake probe), AIMD limiter."""

from __future__ import annotations

import pytest

from scigent.config import ScigentConfig
from scigent.runtime import ram_governor as rg
from scigent.runtime.capacity import (
    AimdLimiter,
    CapacityManager,
    SystemSample,
    WeightedProcessSemaphore,
    classify_pressure,
    get_capacity_manager,
    reset_capacity_manager,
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


@pytest.fixture
def cfg(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ScigentConfig:
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))
    monkeypatch.delenv("SCIGENT_FANOUT_POLICY", raising=False)
    monkeypatch.delenv("SCIGENT_FANOUT_RESERVE_GB", raising=False)
    return ScigentConfig()


def _manager(cfg: ScigentConfig, probe: FakeProbe | None = None, clock: FakeClock | None = None) -> CapacityManager:
    return CapacityManager(
        cfg, probe=probe or FakeProbe(), clock=clock or FakeClock(), owned_sampler=lambda records: rg.OwnedSnapshot()
    )


def test_manager_initial_caps_and_semaphore(cfg: ScigentConfig) -> None:
    mgr = _manager(cfg)
    assert isinstance(mgr.semaphore, WeightedProcessSemaphore)
    assert mgr.caps.max_live_sessions == 12
    assert mgr.semaphore.capacity_mb == 6144
    assert mgr.pressure == "green"


def test_caps_rise_only_after_two_recomputes(cfg: ScigentConfig) -> None:
    probe = FakeProbe(total_gb=16, avail_gb=8)
    mgr = _manager(cfg, probe)
    assert mgr.caps.max_live_sessions == 12
    probe.avail = 12 * GB  # more memory available
    mgr.recompute()
    assert mgr.caps.max_live_sessions == 12  # first differing recompute: held
    assert mgr.semaphore.capacity_mb == 6144
    mgr.recompute()
    assert mgr.caps.max_live_sessions > 12  # second: applied
    assert mgr.semaphore.capacity_mb == mgr.caps.semaphore_capacity_mb > 6144


def test_transient_blip_does_not_change_caps(cfg: ScigentConfig) -> None:
    probe = FakeProbe(total_gb=16, avail_gb=8)
    mgr = _manager(cfg, probe)
    probe.avail = 4 * GB
    mgr.recompute()
    probe.avail = 8 * GB
    mgr.recompute()
    probe.avail = 4 * GB
    mgr.recompute()
    assert mgr.caps.max_live_sessions == 12


def test_classify_pressure_bands() -> None:
    assert classify_pressure(3073, 2048) == "green"
    assert classify_pressure(3072, 2048) == "yellow"
    assert classify_pressure(2049, 2048) == "yellow"
    assert classify_pressure(2048, 2048) == "red"


def test_pressure_sequence_hysteresis_and_queueing(cfg: ScigentConfig) -> None:
    clock = FakeClock()
    probe = FakeProbe(total_gb=16, avail_gb=8)  # reserve 2048
    mgr = _manager(cfg, probe, clock)
    changes: list[tuple[str, str]] = []
    reds: list[float] = []
    mgr.add_pressure_listener(lambda old, new: changes.append((old, new)))
    mgr.add_sustained_red_listener(lambda: reds.append(clock.t))

    probe.avail = 2500  # yellow band
    assert mgr.sample_pressure() == "green"  # 1 sample: not yet
    assert mgr.sample_pressure() == "yellow"
    assert not mgr.admits_new_fanouts()
    assert mgr.live_session_target() == 6

    probe.avail = 1500  # red band
    mgr.sample_pressure()
    assert mgr.sample_pressure() == "red"
    assert mgr.semaphore.paused
    assert mgr.semaphore.try_acquire(mgr.host_weight_mb()) is None  # queues, never reroutes
    assert mgr.live_session_target() == 0

    clock.t += 29
    mgr.sample_pressure()
    assert reds == []
    clock.t += 1
    mgr.sample_pressure()
    assert len(reds) == 1  # sustained red after 30 s
    clock.t += 5
    mgr.sample_pressure()
    assert len(reds) == 1
    clock.t += 25
    mgr.sample_pressure()
    assert len(reds) == 2  # fires again every 30 s while red persists

    probe.avail = 8 * GB
    mgr.sample_pressure()
    assert mgr.semaphore.paused  # still red after one green sample
    assert mgr.sample_pressure() == "green"
    assert not mgr.semaphore.paused
    assert changes == [("green", "yellow"), ("yellow", "red"), ("red", "green")]


def test_listener_errors_do_not_break_loop(cfg: ScigentConfig) -> None:
    probe = FakeProbe()
    mgr = _manager(cfg, probe)
    mgr.add_pressure_listener(lambda old, new: (_ for _ in ()).throw(RuntimeError("boom")))
    probe.avail = 1000
    mgr.sample_pressure()
    assert mgr.sample_pressure() == "red"


def test_boot_in_red_starts_paused(cfg: ScigentConfig) -> None:
    mgr = _manager(cfg, FakeProbe(total_gb=8, avail_gb=1))
    assert mgr.pressure == "red" and mgr.semaphore.paused


def test_aimd_halves_and_recovers() -> None:
    clock = FakeClock()
    lim = AimdLimiter(clock=clock)
    n = 8
    assert lim.effective_children(n) == 8 and lim.dispatch_allowed()
    lim.record_overload(n)
    assert lim.effective_children(n) == 4
    assert not lim.dispatch_allowed()
    clock.t += 30
    assert lim.dispatch_allowed()
    clock.t += 29  # 59 s since the 429
    assert lim.effective_children(n) == 4
    clock.t += 1
    assert lim.effective_children(n) == 5  # +1/N after a quiet 60 s
    clock.t += 180
    assert lim.effective_children(n) == 8  # capped at 1
    for _ in range(10):
        lim.record_overload(n)
    assert lim.alpha(n) == pytest.approx(1 / 8)
    assert lim.effective_children(n) == 1


def test_manager_aimd_wiring(cfg: ScigentConfig) -> None:
    mgr = _manager(cfg)
    assert mgr.effective_children_per_fanout() == 8
    mgr.record_api_overload()
    assert mgr.effective_children_per_fanout() == 4
    assert not mgr.child_dispatch_allowed()


def test_weights(cfg: ScigentConfig) -> None:
    mgr = _manager(cfg)
    assert mgr.host_weight_mb() == pytest.approx(300 * 1.15)
    assert mgr.ephemeral_weight_mb() == pytest.approx(300 * 1.15)
    assert mgr.fanout_weight_mb(4) == pytest.approx((300 + 4 * 13) * 1.15)  # fresh (j=0)
    assert mgr.fanout_weight_mb(4, j_mb=1.0) == pytest.approx((300 + 4 * 13 + 30) * 1.15)


def test_gauges_shape(cfg: ScigentConfig) -> None:
    g = _manager(cfg).gauges()
    for key in ("pressure", "cli_budget_mb", "alpha", "semaphore", "max_live_sessions", "effective_children_per_fanout"):
        assert key in g


def test_memoized_singleton(cfg: ScigentConfig) -> None:
    reset_capacity_manager()
    try:
        a = get_capacity_manager(cfg)
        assert get_capacity_manager() is a
    finally:
        reset_capacity_manager()


def test_real_probe_smoke() -> None:
    from scigent.runtime import probe_system

    s = probe_system()
    assert s.total_mb > 0 and 0 <= s.avail_mb <= s.total_mb and s.cores_logical >= 1
