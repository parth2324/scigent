"""Hermetic environment + options for driving the Claude Code CLI against the mock Messages API.

``ClaudeAgentOptions.env`` is MERGED over ``os.environ`` when the SDK spawns the CLI, so every
credential/routing variable that could reach a real endpoint is set explicitly here (empty string
= unset for the CLI). The conftest also strips those variables from ``os.environ`` per test.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

#: The Claude Code CLI version the CLI-tier tests are pinned to. The suite's CLI is resolved by
#: :func:`resolve_cli_path` and its ``--version`` is compared with this at session start (a mismatch
#: is reported, and version-asserting tests compare against this constant, never a literal).
#:
#: History: the wave-1 spikes (S1c, S2, S3b, S4, S5, S10, S11) were measured on 2.1.337, which is no
#: longer installed on the reference host. The pin moved to 2.1.354 — the binary bundled with the
#: pinned ``claude-agent-sdk`` — together with the in-suite re-validation on it: the recorded-signal
#: guard (``tests/fanout_bridge/test_bridge_live_cli.py``, S2), the hook semantics record
#: (``tests/fanout_gate/test_s10_hook_semantics.py``, S10), the gate on a live coordinator
#: (``tests/fanout_gate/test_gate_live_cli.py``, S1c) and the injected-turn record
#: (``tests/host_persistent/test_s11_injected_turns.py``, S11).
PINNED_CLI_VERSION = "2.1.354"


def bundled_cli_path() -> Path | None:
    """The ``claude`` binary bundled with the installed ``claude-agent-sdk`` (a stable path that moves
    only with the SDK pin), or None."""
    try:
        import claude_agent_sdk
    except ImportError:  # pragma: no cover - the SDK is a test dependency
        return None
    bundled = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled"
    for name in ("claude.exe", "claude"):
        if (bundled / name).is_file():
            return bundled / name
    return None


def resolve_cli_path(legacy_default: str | None = None) -> Path | None:
    """The CLI the suite runs: ``SCIGENT_CLAUDE_CLI_PATH``, else the SDK-bundled binary, else
    ``legacy_default`` (an editor-extension install, which auto-updates and so is a last resort)."""
    env = os.environ.get("SCIGENT_CLAUDE_CLI_PATH")
    if env:
        return Path(env)
    bundled = bundled_cli_path()
    if bundled is not None:
        return bundled
    return Path(legacy_default) if legacy_default else None


def cli_version(path: str | os.PathLike[str]) -> str | None:
    """``claude --version`` → ``"2.1.354"`` (None when it cannot be run)."""
    import subprocess

    try:
        out = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    first = (out.stdout or "").strip().split()
    return first[0] if first else None


#: A syntactically plausible, non-functional key. The mock ignores auth headers.
MOCK_API_KEY = "sk-ant-mock-not-a-key"

#: Variables that could route a CLI/SDK to a real model. Blanked in the CLI env and deleted from
#: the test process env (see conftest ``_no_real_model_calls``).
CREDENTIAL_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_VERTEX_BASE_URL",
    "OPENAI_API_KEY",
)


def sdk_env(base_url: str, config_dir: str | os.PathLike[str], **extra: str) -> dict[str, str]:
    """Env dict for ``ClaudeAgentOptions(env=...)`` that pins the CLI to ``base_url``."""
    env = {name: "" for name in CREDENTIAL_VARS}
    env.update(
        {
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_API_KEY": MOCK_API_KEY,
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
            "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "CLAUDE_CODE_DISABLE_FEATURE_FLAGS": "1",
            "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
        }
    )
    env.update(extra)
    return env


def sdk_options(
    cli_path: str | os.PathLike[str],
    cwd: str | os.PathLike[str],
    env: dict[str, str],
    **overrides: Any,
) -> Any:
    """``ClaudeAgentOptions`` with hermetic defaults (no settings sources, strict MCP, bypass perms).

    ``overrides`` replace any default (e.g. ``tools=["Agent", "Read"]``, ``agents={...}``).
    """
    from claude_agent_sdk import ClaudeAgentOptions

    Path(cwd).mkdir(parents=True, exist_ok=True)
    base: dict[str, Any] = {
        "cli_path": str(cli_path),
        "cwd": str(cwd),
        "model": "claude-haiku-4-5",
        "env": env,
        "setting_sources": [],
        "strict_mcp_config": True,
        "permission_mode": "bypassPermissions",
        "tools": ["Read"],
        "max_turns": 6,
        "system_prompt": "HOSTMARK test host agent.",
    }
    base.update(overrides)
    return ClaudeAgentOptions(**base)
