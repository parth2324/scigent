"""WS2: the delegation depth rule (plan 01 3.6; owner decisions X3 true multi-level, Q5)."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from scigent.code_dev.interfaces import DEPTH_LIMIT, ERROR_CODES, STEP_MODE_NO_CHILDREN
from scigent.code_dev.workspace.depth import (
    DEFAULT_MAX_DELEGATION_DEPTH,
    child_lineage_depth,
    lineage_depth,
    max_depth,
    may_delegate,
)
from scigent.code_dev.workspace.step_policy import Refusal

MODES = (None, 0, 1, 2, 3)


def _cfg(cap: int) -> SimpleNamespace:
    return SimpleNamespace(max_delegation_depth=cap)


def _expected(depth: int, cap: int, mode: int | None) -> str | None:
    if mode == 0:
        return STEP_MODE_NO_CHILDREN
    if depth >= cap:
        return DEPTH_LIMIT
    return None


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cap", [1, 2, 3, 5])
@pytest.mark.parametrize("depth", [0, 1, 2, 3, 4, 6])
def test_may_delegate_matrix(depth, cap, mode):
    """Full (depth x cap x mode) matrix; the row is a mapping as read from the sessions table."""
    result = may_delegate({"lineage_depth": depth}, _cfg(cap), mode)
    expected = _expected(depth, cap, mode)
    if expected is None:
        assert result is None
    else:
        assert isinstance(result, Refusal) and result.code == expected


def test_true_multi_level_grandchildren_and_deeper():
    """X3: children may have children up to the configured cap (no 'one level only')."""
    cfg = _cfg(4)
    row = {"lineage_depth": 0}
    chain = [0]
    while may_delegate(row, cfg, 3) is None:
        row = {"lineage_depth": child_lineage_depth(row)}
        chain.append(row["lineage_depth"])
    assert chain == [0, 1, 2, 3, 4]
    ref = may_delegate(row, cfg, 3)
    assert ref.code == DEPTH_LIMIT and ref.detail == {"limit": "depth", "depth": 4, "max": 4}


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_mode_zero_has_no_children_at_any_depth(depth):
    ref = may_delegate({"lineage_depth": depth}, _cfg(10), 0)
    assert ref.code == STEP_MODE_NO_CHILDREN and ref.detail == {"limit": "children", "mode": 0}


def test_mode_zero_wins_over_depth_limit():
    assert may_delegate({"lineage_depth": 9}, _cfg(1), 0).code == STEP_MODE_NO_CHILDREN


def test_no_substrate_argument():
    """One counter across every substrate: the rule cannot depend on which one spawns."""
    params = inspect.signature(may_delegate).parameters
    assert list(params)[:3] == ["row", "config", "mode"]
    assert "substrate" not in params


def test_row_as_object_and_missing_column():
    assert may_delegate(SimpleNamespace(lineage_depth=2), _cfg(2), 3).code == DEPTH_LIMIT
    assert lineage_depth({}) == 0  # pre-migration row reads as a root
    assert lineage_depth(SimpleNamespace()) == 0
    assert lineage_depth({"lineage_depth": None}) == 0


def test_observed_depth_cross_check_takes_the_larger():
    assert lineage_depth({"lineage_depth": 0}, observed_depth=2) == 2
    assert lineage_depth({"lineage_depth": 3}, observed_depth=1) == 3
    assert may_delegate({}, _cfg(2), 3, observed_depth=2).code == DEPTH_LIMIT
    assert may_delegate({}, _cfg(2), 3, observed_depth=1) is None
    assert child_lineage_depth({}, observed_depth=1) == 2


@pytest.mark.parametrize("bad", [-1, "1", 1.0, True])
def test_invalid_stored_depth_refuses(bad):
    ref = may_delegate({"lineage_depth": bad}, _cfg(3), 3)
    assert ref.code == DEPTH_LIMIT and ref.detail["limit"] == "invalid_depth"
    with pytest.raises(ValueError):
        child_lineage_depth({"lineage_depth": bad})


def test_invalid_observed_depth_refuses():
    assert may_delegate({}, _cfg(3), 3, observed_depth=-2).detail["limit"] == "invalid_depth"


def test_max_depth_sources():
    assert max_depth(None) == DEFAULT_MAX_DELEGATION_DEPTH == 3
    assert max_depth(SimpleNamespace()) == 3
    assert max_depth({"max_delegation_depth": 5}) == 5
    for bad in (0, -1, True, "3"):  # one home (delegation.depth): an invalid cap reads as the default
        assert max_depth({"max_delegation_depth": bad}) == DEFAULT_MAX_DELEGATION_DEPTH


def test_cap_rule_has_one_home():
    """Finding 25: the reader and the comparison are delegation.depth's, not re-implemented here."""
    import scigent.code_dev.workspace.depth as wsdepth
    import scigent.delegation.fanout_gate as fanout_gate
    from scigent.delegation import depth as delegation_depth

    assert wsdepth.max_depth is delegation_depth.max_depth
    for module in (wsdepth, fanout_gate):
        src = inspect.getsource(module)
        assert ">= cap" not in src and ">= self._max_depth" not in src
    for depth, cap in ((0, 1), (1, 1), (2, 3), (3, 3)):
        assert (may_delegate({"lineage_depth": depth}, _cfg(cap), 3) is None) == delegation_depth.depth_allows_child(
            depth, _cfg(cap)
        )


def test_default_matches_scigent_config():
    from scigent.config import ScigentConfig

    assert ScigentConfig.model_fields["max_delegation_depth"].default == DEFAULT_MAX_DELEGATION_DEPTH


def test_unknown_mode_values_apply_no_mode_limit():
    for mode in (7, -1, True):
        assert may_delegate({"lineage_depth": 0}, _cfg(3), mode) is None


def test_step_config_override_does_not_enable_children_in_mode_zero():
    cfg = SimpleNamespace(max_delegation_depth=3, code_dev_step_files=9)
    assert may_delegate({"lineage_depth": 0}, cfg, 0).code == STEP_MODE_NO_CHILDREN


def test_codes_are_pinned():
    assert {DEPTH_LIMIT, STEP_MODE_NO_CHILDREN} <= ERROR_CODES


def test_accepts_a_real_scigent_config():
    from scigent.config import ScigentConfig

    cfg = ScigentConfig(max_delegation_depth=2)
    assert may_delegate({"lineage_depth": 1}, cfg, 3) is None
    assert may_delegate({"lineage_depth": 2}, cfg, 3).code == DEPTH_LIMIT
    assert may_delegate({"lineage_depth": 0}, cfg, 0).code == STEP_MODE_NO_CHILDREN
