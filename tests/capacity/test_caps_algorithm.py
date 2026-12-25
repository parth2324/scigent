"""§4.3 cap algorithm: the worked-example table reproduced exactly from its inputs."""

from __future__ import annotations

import pytest

from scigent.runtime.capacity import CapOverrides, CostModel, compute_caps, static_caps

GB = 1024.0


def test_cost_model_planning_values() -> None:
    cost = CostModel()
    assert [cost.fanout_mb(n) for n in (2, 3, 4, 8, 12)] == pytest.approx([510, 540, 570, 690, 810])
    # Fresh-mode fan-outs (j=0) weigh 36 MB less each.
    assert cost.fanout_mb(8) - cost.fanout_mb(8, j_mb=0.0) == pytest.approx(36)
    assert cost.ephemeral_mb == pytest.approx(360)
    assert cost.core + cost.pg == 850


# (total GB, avail fraction, cores, profile) -> (reserve, cli_budget, N, F, live, small, peak CLI MB)
TABLE = [
    ((8, 0.5, 4, "desktop"), (2048, 1198, 4, 1, 1, True, 990)),
    ((16, 0.5, 8, "desktop"), (3277, 4065, 8, 2, 6, False, 3900)),
    ((32, 0.5, 16, "desktop"), (6554, 8980, 8, 4, 14, False, 8640)),
    ((32, 0.8, 16, "server"), (3277, 22087, 12, 8, 37, False, 22020)),
]


@pytest.mark.parametrize(("inputs", "expected"), TABLE, ids=["8GB-desktop", "16GB-desktop", "32GB-desktop", "32GB-server"])
def test_worked_example_table(inputs: tuple, expected: tuple) -> None:
    total_gb, avail_frac, cores, profile = inputs
    reserve, budget, n, f, live, small, peak = expected
    total = total_gb * GB
    caps = compute_caps(total_mb=total, avail_mb=avail_frac * total, cores=cores, profile=profile)
    assert round(caps.reserve_mb) == reserve
    assert int(caps.cli_budget_mb) == budget
    assert caps.semaphore_capacity_mb == budget
    assert caps.max_children_per_fanout == n
    assert caps.max_fanout_processes == f
    assert caps.max_live_sessions == live
    assert caps.small_machine is small
    peak_mb = f * CostModel().fanout_mb(n) + live * CostModel().h_hw
    assert round(peak_mb) == peak
    assert peak_mb <= caps.cli_budget_mb
    assert caps.max_concurrent_connects == max(2, cores // 2)
    assert caps.db_pool_size == min(20, 5 + live + 2 * f)
    assert caps.session_idle_ttl_s == (900 if profile == "desktop" else 1800)
    assert caps.static is False


def test_8gb_small_branch_details() -> None:
    caps = compute_caps(total_mb=8 * GB, avail_mb=4 * GB, cores=4, profile="desktop")
    assert caps.share_mb == pytest.approx(0.35 * 1198)
    assert CostModel().fanout_mb(2) > caps.share_mb  # even N=2 exceeds the share
    assert CostModel().fanout_mb(5) > 0.5 * caps.cli_budget_mb  # so N stops at 4


def test_deterministic() -> None:
    a = compute_caps(total_mb=16 * GB, avail_mb=8 * GB, cores=8, profile="desktop")
    b = compute_caps(total_mb=16 * GB, avail_mb=8 * GB, cores=8, profile="desktop")
    assert a == b


def test_n_not_tied_to_cores() -> None:
    caps = compute_caps(total_mb=32 * GB, avail_mb=16 * GB, cores=2, profile="desktop")
    assert caps.max_children_per_fanout == 8
    assert caps.max_fanout_processes == 1  # F is capped by cores // 2


def test_zero_budget_degrades_to_minimums() -> None:
    caps = compute_caps(total_mb=8 * GB, avail_mb=1 * GB, cores=4, profile="desktop")
    assert caps.cli_budget_mb == 0
    assert (caps.max_children_per_fanout, caps.max_fanout_processes, caps.max_live_sessions) == (2, 1, 1)


def test_operator_overrides_win() -> None:
    ov = CapOverrides(
        max_children_per_fanout=3,
        max_fanout_processes=5,
        max_live_sessions=9,
        cli_memory_budget_mb=5000,
        memory_reserve_mb=100,
        session_idle_ttl_s=42,
    )
    caps = compute_caps(total_mb=8 * GB, avail_mb=4 * GB, cores=4, profile="desktop", overrides=ov)
    assert (caps.max_children_per_fanout, caps.max_fanout_processes, caps.max_live_sessions) == (3, 5, 9)
    assert caps.cli_budget_mb == 5000 and caps.semaphore_capacity_mb == 5000
    assert caps.reserve_mb == 100
    assert caps.session_idle_ttl_s == 42


def test_appetite_override_feeds_budget() -> None:
    caps = compute_caps(
        total_mb=16 * GB, avail_mb=16 * GB, cores=8, profile="desktop", overrides=CapOverrides(capacity_appetite_pct=10)
    )
    assert caps.cli_budget_mb == pytest.approx(0.10 * 16 * GB - 850)


def test_static_caps_when_manager_off() -> None:
    caps = static_caps(total_mb=8 * GB, avail_mb=4 * GB, cores=4, profile="desktop")
    assert (caps.max_live_sessions, caps.max_fanout_processes, caps.max_children_per_fanout) == (4, 1, 4)
    assert caps.static and caps.db_pool_size is None
    over = static_caps(
        total_mb=8 * GB, avail_mb=4 * GB, cores=4, profile="desktop", overrides=CapOverrides(max_live_sessions=2)
    )
    assert over.max_live_sessions == 2
