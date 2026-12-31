"""``ScigentConfig.context_budget_tokens`` (DECISIONS 2026-12-24, "Context window vs budget"): a
user-configurable working budget (default 400k) that compression and the context ring measure
against, capped by the model's real window; the window itself is unchanged."""

from __future__ import annotations

import pytest

from scigent import config as config_mod
from scigent.config import (
    DEFAULT_CONTEXT_BUDGET_TOKENS,
    MIN_CONTEXT_BUDGET_TOKENS,
    ScigentConfig,
    set_process_overrides,
)


@pytest.fixture(autouse=True)
def _no_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SCIGENT_CONTEXT_BUDGET_TOKENS", raising=False)
    monkeypatch.setattr(config_mod, "_PROCESS_OVERRIDES", {})
    yield


def test_default_budget_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ScigentConfig().context_budget_tokens == DEFAULT_CONTEXT_BUDGET_TOKENS == 400_000
    monkeypatch.setenv("SCIGENT_CONTEXT_BUDGET_TOKENS", "250000")
    assert ScigentConfig().context_budget_tokens == 250_000


@pytest.mark.parametrize("raw", ["0", "-5", "abc", "4e5", ""])
def test_malformed_env_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("SCIGENT_CONTEXT_BUDGET_TOKENS", raw)
    assert ScigentConfig().context_budget_tokens == DEFAULT_CONTEXT_BUDGET_TOKENS


def test_budget_below_the_floor_is_rejected() -> None:
    with pytest.raises(ValueError, match="context_budget_tokens"):
        ScigentConfig(context_budget_tokens=MIN_CONTEXT_BUDGET_TOKENS - 1)
    assert ScigentConfig(context_budget_tokens=MIN_CONTEXT_BUDGET_TOKENS).context_budget_tokens == 50_000


def test_budget_is_capped_by_the_real_window() -> None:
    cfg = ScigentConfig(context_budget_tokens=400_000)
    assert cfg.context_budget_for_window(1_000_000) == 400_000
    assert cfg.context_budget_for_window(200_000) == 200_000
    assert cfg.context_budget_for_window(0) == 400_000  # unknown window: uncapped
    # The window itself is untouched by the budget.
    assert ScigentConfig(enable_1m_context=True, context_budget_tokens=400_000).context_window_tokens == 1_000_000


def test_effective_budget_reads_the_model_window_from_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    windows = {"big": 1_000_000, "small": 200_000}
    monkeypatch.setattr(
        "scigent.model.runtime_controls.context_window_tokens_for_model", lambda model, config: windows[model]
    )
    cfg = ScigentConfig(context_budget_tokens=600_000, enable_1m_context=False)
    assert cfg.effective_context_budget("big") == 600_000
    assert cfg.effective_context_budget("small") == 200_000
    assert cfg.effective_context_budget() == 200_000  # config-level default window (200k with 1M off)

    def boom(model: str, config: object) -> int:
        raise RuntimeError("no provider")

    monkeypatch.setattr("scigent.model.runtime_controls.context_window_tokens_for_model", boom)
    assert cfg.effective_context_budget("big") == 200_000  # falls back to the config window


def test_budget_is_a_process_run_policy_override() -> None:
    cfg = set_process_overrides({"context_budget_tokens": 300_000})
    assert cfg.context_budget_tokens == 300_000
    assert ScigentConfig.from_env().context_budget_tokens == 300_000
    with pytest.raises(ValueError):
        set_process_overrides({"context_budget_tokens": 10})
    assert ScigentConfig.from_env().context_budget_tokens == 300_000  # a rejected mapping keeps the old one
