"""Local fixtures for the p0-provider suite (plan Phase 0).

``provider_env`` points the REAL ``ClaudeCodeProvider`` (which builds its own ``ClaudeAgentOptions``
from ``os.environ``) at the mock Messages API: token auth with a dummy OAuth token (the worker env
never forwards an API key; subscription only), the pinned CLI, and a temp
``SCIGENT_CLAUDE_CONFIG_DIR`` (the fixed config dir the provider selects under token auth).
``os.environ`` changes are monkeypatched, so they are undone after each test.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from support.mock_messages_api import MockMessagesAPI
from support.sdk_env import MOCK_API_KEY

MODEL = "claude-haiku-4-5"


@pytest.fixture
def provider_env(
    mock_api: MockMessagesAPI, claude_cli: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Env for a mock-backed provider send; returns the worker's CLAUDE_CONFIG_DIR."""
    cfg = tmp_path / "worker_claude_cfg"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_api.base_url)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", MOCK_API_KEY)
    monkeypatch.setenv("SCIGENT_CLAUDE_CLI_PATH", claude_cli)
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(cfg))
    # fork_session/get_session_messages (in-process SDK helpers) read CLAUDE_CONFIG_DIR from here.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    return cfg


@pytest.fixture
def send(provider_env: Path, tmp_path: Path) -> Callable[..., Any]:
    """``send(system, prompt, resume=None, fork=False, cwd=None, **extra) -> ProviderResponse``."""
    from scigent.agents.capability_policy import resolve_capability
    from scigent.model.providers.claude_code import ClaudeCodeProvider

    provider = ClaudeCodeProvider(max_turns=4)
    default_cwd = tmp_path / "artifacts"
    default_cwd.mkdir()

    def _send(
        system: str,
        prompt: str,
        *,
        resume: str | None = None,
        fork: bool = False,
        cwd: Path | None = None,
        **extra: Any,
    ) -> Any:
        payload: dict[str, Any] = {
            "cwd": str(cwd or default_cwd),
            "capability": resolve_capability(None, policy="inspector"),
            "effort": "low",
            **extra,
        }
        if resume:
            payload["resume_session_id"] = resume
        if fork:
            payload["fork_session"] = True
        return provider.send(
            model=MODEL,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            extra=payload,
        )

    return _send
