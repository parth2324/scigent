"""DV1: the pure congestion-driven autoscaler (plan 03 3.5, owner decision Q11)."""

from __future__ import annotations

import math
import random
from dataclasses import replace

import pytest

from scigent.code_dev import x4_adapters
from scigent.code_dev.devd.autoscale import (
    DEFAULT_PARAMS,
    AutoscaleParams,
    AutoscalePolicy,
    AutoscaleState,
    RateWindow,
    WaitWindow,
    decide,
    default_params,
    policy_max,
    rate_target,
)

BASH = DEFAULT_PARAMS["bash"]
READER = DEFAULT_PARAMS["reader"]
WRITER = DEFAULT_PARAMS["writer"]


def _p(**kw: object) -> AutoscaleParams:
    base = dict(
        window_s=2.0,
        a=1.0,
        b=0.5,
        min=0,
        max=10,
        up_step=10,
        up_cooldown_s=0.0,
        hysteresis=1,
        down_hold_s=10.0,
        idle_ttl_s=60.0,
        congestion_window_s=1.0,
        congestion_wait_s=0.5,
    )
    base.update(kw)
    return AutoscaleParams(**base)  # type: ignore[arg-type]


def _tick(p, s, now, **kw):
    kw.setdefault("rate", 0.0)
    kw.setdefault("busy", 0)
    kw.setdefault("queued", 0)
    return decide(p, s, now=now, **kw)


# ---------------------------------------------------------------- determinism


def test_decide_is_deterministic() -> None:
    rng = random.Random(7)
    for _ in range(500):
        p = rng.choice(list(DEFAULT_PARAMS.values()))
        s = AutoscaleState(
            n=rng.randint(0, 8),
            last_up=rng.choice([float("-inf"), rng.uniform(0, 100)]),
            below_since=rng.choice([None, rng.uniform(0, 100)]),
            last_arrival=rng.choice([None, rng.uniform(0, 100)]),
        )
        kw = dict(
            now=rng.uniform(100, 300),
            rate=rng.uniform(0, 20),
            busy=rng.randint(0, 8),
            queued=rng.randint(0, 5),
            queue_wait_s=rng.uniform(0, 3),
            outstanding_flushes=rng.randint(0, 2),
        )
        first = decide(p, s, **kw)
        assert decide(p, s, **kw) == first
        assert first[0] == first[1].n
        assert first[0] >= 0


# ---------------------------------------------------------------- rate term


def test_rate_term_affine_before_clamping() -> None:
    for p in DEFAULT_PARAMS.values():
        rates = [0.1, 0.5, 1.0, 2.5, 7.0, 40.0]
        vals = [rate_target(p, r) for r in rates]
        for r, v in zip(rates, vals, strict=True):
            assert v == pytest.approx(p.a + p.b * r)
        slopes = {round((vals[i + 1] - vals[i]) / (rates[i + 1] - rates[i]), 9) for i in range(5)}
        assert slopes == {round(p.b, 9)}
    assert rate_target(BASH, 0.0) == 0.0  # the warm floor applies only while traffic flows


def test_plan_worked_bash_example() -> None:
    p = replace(BASH, max=8)
    assert _tick(p, AutoscaleState(), 10.0, rate=0.25)[0] == 1  # ceil(0.625)
    n, _ = _tick(replace(p, up_step=10), AutoscaleState(), 10.0, rate=2.5)
    assert n == 7  # ceil(6.25)


def test_min_and_max_clamp() -> None:
    p = _p(min=2, max=4)
    assert _tick(p, AutoscaleState(), 0.0, rate=100.0)[0] == 4
    assert _tick(p, AutoscaleState(), 0.0, rate=0.0)[0] == 2


# ---------------------------------------------------------------- up hysteresis


def test_up_step_and_cooldown() -> None:
    p = _p(b=1.0, up_step=2, up_cooldown_s=1.0)
    n, s = _tick(p, AutoscaleState(), 0.0, rate=9.0)  # target 10
    assert n == 2
    n, s = _tick(p, s, 0.5, rate=9.0)
    assert n == 2  # cooling down
    n, s = _tick(p, s, 1.0, rate=9.0)
    assert n == 4
    for t in (2.0, 3.0, 4.0):
        n, s = _tick(p, s, t, rate=9.0)
    assert n == 10


# ---------------------------------------------------------------- down hysteresis


def test_down_needs_hold_and_retires_one_per_hold() -> None:
    p = _p(b=1.0, down_hold_s=10.0, idle_ttl_s=1000.0)
    n, s = _tick(p, AutoscaleState(), 0.0, rate=5.0)  # target 6
    assert n == 6
    n, s = _tick(p, s, 1.0, rate=1.0)  # target 2: start the hold
    assert n == 6 and s.below_since == 1.0
    n, s = _tick(p, s, 10.9, rate=1.0)
    assert n == 6
    n, s = _tick(p, s, 11.0, rate=1.0)
    assert n == 5
    n, s = _tick(p, s, 15.0, rate=1.0)
    assert n == 5
    n, s = _tick(p, s, 21.0, rate=1.0)
    assert n == 4


def test_down_hold_resets_when_load_returns() -> None:
    p = _p(b=1.0, down_hold_s=10.0, idle_ttl_s=1000.0)
    _, s = _tick(p, AutoscaleState(), 0.0, rate=5.0)
    _, s = _tick(p, s, 1.0, rate=1.0)
    _, s = _tick(p, s, 5.0, rate=4.5)  # target 6 again (within hysteresis)
    assert s.below_since is None
    n, s = _tick(p, s, 12.0, rate=1.0)
    assert n == 6 and s.below_since == 12.0


def test_hysteresis_band_holds_steady() -> None:
    p = _p(b=1.0, hysteresis=2, down_hold_s=1.0, idle_ttl_s=1000.0)
    _, s = _tick(p, AutoscaleState(), 0.0, rate=5.0)  # 6
    for t in range(1, 50):
        n, s = _tick(p, s, float(t), rate=4.0)  # target 5 = n - 1: inside the band
        assert n == 6


def test_busy_workers_never_retired() -> None:
    p = _p(b=1.0, down_hold_s=1.0, idle_ttl_s=5.0)
    _, s = _tick(p, AutoscaleState(), 0.0, rate=5.0)  # 6
    for t in range(1, 40):
        n, s = _tick(p, s, float(t), busy=4)
    assert n == 4


def test_idle_to_min_after_ttl() -> None:
    p = _p(b=1.0, min=0, down_hold_s=1000.0, idle_ttl_s=60.0)
    n, s = _tick(p, AutoscaleState(), 0.0, rate=5.0, last_arrival=0.0)
    assert n == 6
    n, s = _tick(p, s, 59.0)
    assert n == 6
    n, s = _tick(p, s, 60.0)
    assert n == 0
    assert _tick(_p(min=1, max=3, idle_ttl_s=1.0), AutoscaleState(n=3), 5.0)[0] == 1


def test_lowered_max_applies_at_once_to_idle_workers() -> None:
    n, _ = _tick(_p(max=1), AutoscaleState(n=5), 0.0, rate=2.0, busy=0)
    assert n == 1
    n, _ = _tick(_p(max=1), AutoscaleState(n=5), 0.0, rate=2.0, busy=3)
    assert n == 3  # busy ones finish first


# ---------------------------------------------------------------- writer floor


def test_outstanding_flush_floor_for_writers() -> None:
    p = WRITER
    n, s = _tick(p, AutoscaleState(), 0.0, outstanding_flushes=1)
    assert n == 1  # no arrivals in the window, yet a flush is pending
    for t in range(1, 400, 5):
        n, s = _tick(p, s, float(t), outstanding_flushes=1)
        assert n == 1  # never idles away while flushes are outstanding
    n, s = _tick(p, s, 1000.0)
    assert n == 0
    assert _tick(p, AutoscaleState(), 0.0)[0] == 0


# ---------------------------------------------------------------- congestion (Q11)


def test_long_command_backlog_scales_on_congestion() -> None:
    """The plan's long-command case: one shell busy for minutes, a call queued behind it."""
    p = replace(BASH, max=8)
    _, s = _tick(p, AutoscaleState(), 0.0, rate=0.1)  # 1 shell
    assert s.n == 1
    n, s = _tick(p, s, 2.0, rate=0.1, busy=1, queued=1, queue_wait_s=0.2)
    assert n == 1  # waiting briefly is not congestion yet
    n, s = _tick(p, s, 3.0, rate=0.1, busy=1, queued=1, queue_wait_s=1.0)
    assert n == 2  # real congestion: one worker per waiting request


def test_no_blanket_extra_worker() -> None:
    """Q11: no 'always one more worker' - busy pools with an empty queue do not grow."""
    p = _p(b=0.1, congestion_wait_s=0.0)
    n, s = _tick(p, AutoscaleState(n=3), 0.0, rate=1.0, busy=3, queued=0, queue_wait_s=9.0)
    assert n == 3


def test_congestion_target_is_busy_plus_backlog_capped() -> None:
    p = _p(b=0.0, a=0.0, max=6, congestion_wait_s=0.5)
    n, _ = _tick(p, AutoscaleState(n=2), 0.0, rate=1.0, busy=2, queued=3, queue_wait_s=0.6)
    assert n == 5
    n, _ = _tick(p, AutoscaleState(n=2), 0.0, rate=1.0, busy=2, queued=30, queue_wait_s=0.6)
    assert n == 6


def test_recovers_after_peak() -> None:
    p = _p(a=0.0, b=0.0, max=8, down_hold_s=2.0, idle_ttl_s=1000.0)
    w = WaitWindow(p.congestion_window_s)
    w.record(0.0, 1.0)
    n, s = _tick(p, AutoscaleState(n=1), 0.0, rate=1.0, busy=1, queued=4, queue_wait_s=w.peak(0.0))
    assert n == 5
    assert w.peak(1.5) == 0.0  # the short window has cleared
    n, s = _tick(p, s, 1.5, rate=1.0, queue_wait_s=w.peak(1.5))
    assert n == 5 and s.below_since == 1.5  # shrink hold starts as soon as the peak clears
    for t in (3.5, 5.5, 7.5, 9.5, 11.5):
        n, s = _tick(p, s, t, rate=1.0)
    assert n == 0


# ---------------------------------------------------------------- windows


def test_rate_window_counts_half_open_interval() -> None:
    w = RateWindow(2.0)
    for t in (0.0, 0.5, 1.0, 2.0):
        w.record(t)
    assert w.count(2.0) == 3  # (0, 2]
    assert w.rate(2.0) == pytest.approx(1.5)
    assert w.last_arrival == 2.0
    w.record(1.5)  # out of order
    assert w.count(2.0) == 4 and w.last_arrival == 2.0
    assert w.rate(10.0) == 0.0


def test_rate_window_memory_bounded() -> None:
    w = RateWindow(1.0, max_samples=100)
    for i in range(10_000):
        w.record(i * 0.001)
    assert len(w) <= 100
    w2 = RateWindow(1.0)
    for i in range(1000):
        w2.record(float(i))
    assert len(w2) == 1


def test_wait_window_peak() -> None:
    w = WaitWindow(1.0)
    w.record(0.0, 0.3)
    w.record(0.5, 0.9)
    assert w.peak(0.5) == 0.9
    assert w.peak(1.2) == 0.9
    assert w.peak(1.6) == 0.0
    other = WaitWindow(1.0)
    other.record(2.0, 2.0)
    w.merge(other)
    assert w.peak(2.0) == 2.0


# ---------------------------------------------------------------- attach / absorb: zero arrivals


def test_attach_produces_no_arrivals_and_no_workers() -> None:
    """Attach is lifetime only: the pool sees no arrival, so it stays at zero."""
    w = RateWindow(READER.window_s)
    s = AutoscaleState()
    for t in range(0, 100):
        n, s = decide(READER, s, now=float(t), rate=w.rate(float(t)), busy=0, queued=0, last_arrival=w.last_arrival)
        assert n == 0
    assert len(w) == 0 and s.last_arrival is None


def test_absorb_sums_histories_without_new_arrivals() -> None:
    a, b = RateWindow(2.0), RateWindow(2.0)
    for t in (0.5, 1.0):
        a.record(t)
    for t in (0.7, 1.2, 1.9):
        b.record(t)
    before = a.rate(2.0) + b.rate(2.0)
    a.merge(b)
    assert a.rate(2.0) == pytest.approx(before)
    assert len(a) == 5 and a.last_arrival == 1.9

    empty = RateWindow(2.0)
    empty.merge(RateWindow(2.0))
    assert len(empty) == 0 and empty.last_arrival is None

    merged = AutoscaleState(n=0).absorb(AutoscaleState(n=0))
    n, _ = decide(READER, merged, now=5.0, rate=empty.rate(5.0), busy=0, queued=0)
    assert n == 0  # absorbing idle groups spawns nothing

    s = AutoscaleState(n=2, last_arrival=3.0, below_since=1.0).absorb(AutoscaleState(n=1, last_arrival=4.0))
    assert s == AutoscaleState(n=3, last_up=float("-inf"), below_since=None, last_arrival=4.0)


# ---------------------------------------------------------------- params and policy


def test_params_validation() -> None:
    with pytest.raises(ValueError):
        _p(min=3, max=2)
    with pytest.raises(ValueError):
        _p(window_s=0.0)
    with pytest.raises(ValueError):
        _p(up_step=0)
    with pytest.raises(ValueError):
        _p(b=math.nan)
    assert _p(max=5).with_max(None).max == 5
    assert _p(max=5).with_max(9).max == 5
    assert _p(min=3, max=5).with_max(1) == _p(min=1, max=1)


def test_policy_max_table() -> None:
    assert policy_max("reader", "HIGH_FANOUT", 16) == 8
    assert policy_max("writer", "CUSTOM_FANOUT", 16) == 4
    assert policy_max("bash", "HIGH_FANOUT", 2) == 2
    for kind in ("reader", "writer", "bash"):
        assert policy_max(kind, "NO_FANOUT", 32) == 1
        assert policy_max(kind, "bogus", 32) == 1
    assert default_params("bash", ram_policy="NO_FANOUT").max == 1
    with pytest.raises(ValueError):
        policy_max("nope", "HIGH_FANOUT", 4)  # type: ignore[arg-type]


@pytest.fixture
def _reset_adapters():
    yield
    x4_adapters.reset()


def test_override_max_mode0_clamps_bash(_reset_adapters) -> None:
    modes = {"root0": 0, "root3": 3}
    x4_adapters.install(mode=lambda sid: modes.get(sid))
    pol = AutoscalePolicy()
    assert pol.override_max("bash", "root0") == 1
    assert pol.override_max("bash", "root3") is None
    assert pol.override_max("bash", "unknown") is None  # unknown mode: no mode limits
    assert pol.override_max("reader", "root0") is None
    assert pol.override_max("writer", "root0") is None
    assert pol.effective(replace(BASH, max=8), "bash", "root0").max == 1


def test_override_max_extra_caps_compose_and_fail_open() -> None:
    def boom(kind, root):
        raise RuntimeError("x")

    pol = AutoscalePolicy(
        mode_of=lambda sid: 0,
        caps=[lambda k, r: 3 if k == "reader" else None, boom, lambda k, r: True],
    )
    assert pol.override_max("reader", "t") == 3
    assert pol.override_max("bash", "t") == 1
    assert AutoscalePolicy(mode_of=lambda sid: 1 / 0).override_max("bash", "t") is None
    with pytest.raises(ValueError):
        pol.override_max("nope", "t")  # type: ignore[arg-type]
