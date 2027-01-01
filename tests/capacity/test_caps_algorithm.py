"""§4.3 cap algorithm: the worked-example table reproduced exactly from its inputs."""

from __future__ import annotations

import pytest

from scigent.runtime.capacity import CapOverrides, CostModel, compute_caps

GB = 1024.0


def _caps(total_gb: float, avail_gb: float, cores: int, budget: float, **kw: object):
    return compute_caps(
        policy="custom",
        total_mb=total_gb * GB,
        avail_mb=avail_gb * GB,
        cores=cores,
        reserve_mb=2048.0,
        cli_budget_mb=budget,
        **kw,  # type: ignore[arg-type]
    )


def test_cost_model_planning_values() -> None:
    cost = CostModel()
    assert [cost.fanout_mb(n) for n in (2, 3, 4, 8, 12)] == pytest.approx([510, 540, 570, 690, 810])
    # Fresh-mode fan-outs (j=0) weigh 36 MB less each.
    assert cost.fanout_mb(8) - cost.fanout_mb(8, j_mb=0.0) == pytest.approx(36)


# (total GB, cores, cli budget MB) -> (N, F, live, small, peak CLI MB)
TABLE = [
    ((8, 4, 1198), (4, 1, 1, True, 990)),
    ((16, 8, 4065), (8, 2, 6, False, 3900)),
    ((32, 16, 8980), (8, 4, 14, False, 8640)),
]


@pytest.mark.parametrize(("inputs", "expected"), TABLE, ids=["8GB", "16GB", "32GB"])
def test_worked_example_table(inputs: tuple, expected: tuple) -> None:
    total_gb, cores, budget = inputs
    n, f, live, small, peak = expected
    caps = _caps(total_gb, total_gb / 2, cores, budget)
    assert caps.policy == "custom" and caps.reserve_mb == 2048.0
    assert caps.cli_budget_mb == budget and caps.semaphore_capacity_mb == budget
    assert caps.max_children_per_fanout == n
    assert caps.max_fanout_processes == f
    assert caps.max_live_sessions == live
    assert caps.small_machine is small
    peak_mb = f * CostModel().fanout_mb(n) + live * CostModel().h_hw
    assert round(peak_mb) == peak
    assert peak_mb <= caps.cli_budget_mb
    assert caps.max_concurrent_connects == max(2, cores // 2)
    assert caps.db_pool_size == min(20, 5 + live + 2 * f)
    assert caps.session_idle_ttl_s == 900


def test_8gb_small_branch_details() -> None:
    caps = _caps(8, 4, 4, 1198)
    assert caps.share_mb == pytest.approx(0.35 * 1198)
    assert CostModel().fanout_mb(2) > caps.share_mb  # even N=2 exceeds the share
    assert CostModel().fanout_mb(5) > 0.5 * caps.cli_budget_mb  # so N stops at 4


def test_deterministic() -> None:
    assert _caps(16, 8, 8, 4065) == _caps(16, 8, 8, 4065)


def test_n_not_tied_to_cores() -> None:
    caps = _caps(32, 16, 2, 8980)
    assert caps.max_children_per_fanout == 8
    assert caps.max_fanout_processes == 1  # F is capped by cores // 2


def test_zero_budget_degrades_to_minimums() -> None:
    caps = _caps(8, 1, 4, 0.0)
    assert (caps.max_children_per_fanout, caps.max_fanout_processes, caps.max_live_sessions) == (2, 1, 1)


def test_operator_overrides_win() -> None:
    ov = CapOverrides(max_children_per_fanout=3, max_fanout_processes=5, max_live_sessions=9, session_idle_ttl_s=42)
    caps = _caps(8, 4, 4, 5000, overrides=ov)
    assert (caps.max_children_per_fanout, caps.max_fanout_processes, caps.max_live_sessions) == (3, 5, 9)
    assert caps.session_idle_ttl_s == 42
