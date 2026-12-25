"""Compression triggers measure against the working context budget, not the raw window
(DECISIONS 2026-12-24, "Context window vs budget"): ``min(config.context_budget_tokens, window)``.

Agents are attribute shells (``__new__``); no DB, router or model call.
"""

from __future__ import annotations

from types import SimpleNamespace

from scigent.config import ScigentConfig
from scigent.kernel import compression
from scigent.kernel.agent import ScigentAgent, WorkerContract


def _shell(config: object) -> ScigentAgent:
    agent = ScigentAgent.__new__(ScigentAgent)
    agent._worker_contract = WorkerContract()  # no model vocabulary: the configured window applies
    agent.config = config
    agent._prefix_est_tokens = 32_000
    return agent


def test_snapshot_keeps_the_real_window_and_compresses_at_the_budget() -> None:
    cfg = ScigentConfig(enable_1m_context=True, context_budget_tokens=400_000)
    agent = _shell(cfg)
    agent._snapshot_worker_runtime(activate=True)
    assert agent._turn_context_window_tokens == 1_000_000
    assert agent._active_context_budget_tokens == 400_000
    assert agent._compression_threshold_tokens == compression.compression_threshold_tokens(400_000, 32_000)
    assert agent._turn_impossible_limit_tokens == int(400_000 * cfg.impossible_limit_ratio)


def test_budget_above_the_window_is_capped() -> None:
    cfg = ScigentConfig(enable_1m_context=False, context_budget_tokens=600_000)
    agent = _shell(cfg)
    agent._snapshot_worker_runtime(activate=True)
    assert agent._turn_context_window_tokens == 200_000
    assert agent._active_context_budget_tokens == 200_000
    assert agent._compression_threshold_tokens == compression.compression_threshold_tokens(200_000, 32_000)


def test_a_config_shell_without_the_budget_uses_the_window() -> None:
    agent = _shell(SimpleNamespace(context_window_tokens=200_000, impossible_limit_ratio=0.3))
    agent._snapshot_worker_runtime(activate=True)
    assert agent._active_context_budget_tokens == 200_000
