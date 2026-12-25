"""The ``[1m]`` suffix reaches the Claude Code CLI ``--model`` option (DECISIONS 2026-12-24, "Context
window vs budget"): the CLI then really runs at 1M where ``enable_1m_context`` asks for it, never for
Haiku (``_supports_extended_context`` is the one rule). ``context_window()`` stays the real window.

No CLI is started: only the options builder and the provider's vocabulary hooks are exercised.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("claude_agent_sdk")

from scigent.model.providers import claude_code as cc  # noqa: E402


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-sonnet-5[1m]", "claude-sonnet-5[1m]"),
        ("claude-opus-5[1M]", "claude-opus-5[1m]"),
        ("opus[1m]", "opus[1m]"),
        ("claude-sonnet-5", "claude-sonnet-5"),
        ("claude-haiku-4-5[1m]", "claude-haiku-4-5"),  # no 1M window: the suffix is dropped
        ("haiku[1m]", "haiku"),
        ("default[1m]", "default"),  # the alias names no family
        ("claude-sonnet-5[other]", "claude-sonnet-5"),  # any other suffix never reaches the CLI
    ],
)
def test_cli_model_passes_1m_through_only_where_supported(model: str, expected: str) -> None:
    assert cc._cli_model(model) == expected


def test_wire_model_to_cli_option_round_trip(tmp_path: Path) -> None:
    from scigent.agents.capability_policy import resolve_capability

    def options_model(provider: cc.ClaudeCodeProvider, model: str) -> str:
        return cc._build_worker_options(
            system_text="S",
            workdir=str(tmp_path),
            max_turns=2,
            model=provider.wire_model(model),
            effort="low",
            capability=resolve_capability(None, policy="inspector"),
        ).model

    on = cc.ClaudeCodeProvider(enable_1m_context=True)
    assert options_model(on, "claude-sonnet-5") == "claude-sonnet-5[1m]"
    assert options_model(on, "claude-haiku-4-5") == "claude-haiku-4-5"
    off = cc.ClaudeCodeProvider(enable_1m_context=False)
    assert options_model(off, "claude-sonnet-5") == "claude-sonnet-5"


def test_context_window_is_the_real_window() -> None:
    on = cc.ClaudeCodeProvider(enable_1m_context=True)
    assert on.context_window(on.wire_model("claude-opus-5")) == cc._CLAUDE_CODE_EXTENDED_WINDOW == 1_000_000
    assert on.context_window(on.wire_model("haiku")) == cc._CLAUDE_CODE_STANDARD_WINDOW == 200_000
    assert on.context_window("default") == cc._CLAUDE_CODE_STANDARD_WINDOW
    off = cc.ClaudeCodeProvider(enable_1m_context=False)
    assert off.context_window(off.wire_model("claude-opus-5")) == cc._CLAUDE_CODE_STANDARD_WINDOW


def test_both_cli_model_sites_use_the_one_rule() -> None:
    import inspect

    source = inspect.getsource(cc)
    assert "_strip_bracket_suffix" not in source
    assert source.count("model=_cli_model(model),") == 2  # one-shot options and the live run_turn
