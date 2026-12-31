"""The one delegation rule: mode 0 has no children, then the depth cap (plan 01 3.6; X3 true multi-level, Q5)."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from scigent.delegation.depth import (
    DEFAULT_MAX_DEPTH,
    DEPTH_LIMIT,
    STEP_MODE_NO_CHILDREN,
    depth_allows_child,
    max_depth,
    may_delegate,
)
from scigent.workspace.active_dir import Refusal

MODES = (None, 0, 1, 2, 3)


def _cfg(cap: int) -> SimpleNamespace:
    return SimpleNamespace(max_delegation_depth=cap)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cap", [1, 2, 3, 5])
@pytest.mark.parametrize("depth", [0, 1, 2, 3, 4, 6])
def test_may_delegate_matrix(depth, cap, mode):
    result = may_delegate(depth, _cfg(cap), mode)
    expected = STEP_MODE_NO_CHILDREN if mode == 0 else DEPTH_LIMIT if depth >= cap else None
    if expected is None:
        assert result is None
    else:
        assert isinstance(result, Refusal) and result.code == expected


def test_true_multi_level_grandchildren_and_deeper():
    """X3: children may have children up to the configured cap (no 'one level only')."""
    chain = [0]
    while may_delegate(chain[-1], _cfg(4), 3) is None:
        chain.append(chain[-1] + 1)
    assert chain == [0, 1, 2, 3, 4]
    assert may_delegate(4, _cfg(4), 3).detail == {"limit": "depth", "depth": 4, "max": 4}


@pytest.mark.parametrize("depth", [0, 1, 2, 9])
def test_mode_zero_has_no_children_at_any_depth(depth):
    ref = may_delegate(depth, _cfg(1), 0)
    assert ref.code == STEP_MODE_NO_CHILDREN and ref.detail == {"limit": "children", "mode": 0}


def test_no_substrate_argument():
    """One counter across every substrate: the rule cannot depend on which one spawns."""
    assert list(inspect.signature(may_delegate).parameters) == ["depth", "config", "mode"]


@pytest.mark.parametrize("bad", [-1, "1", 1.0, True, None])
def test_invalid_depth_refuses(bad):
    ref = may_delegate(bad, _cfg(3), 3)  # type: ignore[arg-type]
    assert ref.code == DEPTH_LIMIT and ref.detail["limit"] == "invalid_depth"


def test_unknown_mode_values_apply_no_mode_limit():
    for mode in (7, -1, True, False):
        assert may_delegate(0, _cfg(3), mode) is None


def test_the_cap_rule_is_depth_allows_child():
    for depth, cap in ((0, 1), (1, 1), (2, 3), (3, 3)):
        assert (may_delegate(depth, _cfg(cap), 3) is None) == depth_allows_child(depth, _cfg(cap))
    assert max_depth(None) == DEFAULT_MAX_DEPTH


def test_accepts_a_real_scigent_config():
    from scigent.config import ScigentConfig

    cfg = ScigentConfig(max_delegation_depth=2)
    assert may_delegate(1, cfg, 3) is None
    assert may_delegate(2, cfg, 3).code == DEPTH_LIMIT
    assert may_delegate(0, cfg, 0).code == STEP_MODE_NO_CHILDREN
