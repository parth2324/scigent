"""Fixtures for the wave-2 host-persistent suite (workstream A, WAVE2_INTERFACES.md §5.A).

``live_send`` drives the REAL ``ClaudeCodeProvider.send`` with ``extra["session_key"]`` (the live
path) against the mock Messages API; ``oneshot_send`` is the same call without it (the wave-1
one-shot path). ``manager`` is a fresh process-wide ``WorkerProcessManager`` that is shut down
(every CLI killed) after the test.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from support.host_persistent import HOST_KEY, MODEL, SYSTEM, allow_all
from support.mock_messages_api import MockMessagesAPI
from support.sdk_env import MOCK_API_KEY

import scigent.model.providers.claude_code as cc
from scigent.model.providers import worker_process as wp


@pytest.fixture(autouse=True)
def _fresh_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "_SESSION_LEDGER", cc._SdkSessionLedger())


@pytest.fixture
def live_env(mock_api: MockMessagesAPI, claude_cli: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "worker_claude_cfg"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_api.base_url)
    # Token auth: the worker env never forwards an API key (subscription only); the mock ignores auth.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", MOCK_API_KEY)
    monkeypatch.setenv("SCIGENT_CLAUDE_CLI_PATH", claude_cli)
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("SCIGENT_CAPACITY_MANAGER", raising=False)
    return cfg


@pytest.fixture
def manager(live_env: Path) -> Iterator[wp.WorkerProcessManager]:
    wp.shutdown_manager()
    mgr = wp.get_manager(wp.WorkerProcessConfig(sweep_interval_s=None))
    try:
        yield mgr
    finally:
        wp.shutdown_manager()
        while wp.take_user_resume(HOST_KEY):
            pass


def _payload(tmp_path: Path, **extra: Any) -> dict[str, Any]:
    from scigent.agents.capability_policy import resolve_capability

    cwd = tmp_path / "artifacts"
    cwd.mkdir(exist_ok=True)
    payload: dict[str, Any] = {
        "cwd": str(cwd),
        "capability": resolve_capability(None, policy="inspector"),
        "effort": "low",
        "can_use_tool": allow_all,
        "authoritative_session_id": HOST_KEY,
        "active_agent_id": "",
    }
    payload.update(extra)
    return payload


@pytest.fixture
def live_send(manager: wp.WorkerProcessManager, tmp_path: Path) -> Callable[..., Any]:
    """``live_send(prompt, resume=None, messages=None, **extra) -> ProviderResponse`` (live path)."""
    provider = cc.ClaudeCodeProvider(max_turns=4)

    def _send(
        prompt: str, *, resume: str | None = None, messages: list[dict[str, Any]] | None = None, **extra: Any
    ) -> Any:
        system = extra.pop("system", SYSTEM)
        payload = _payload(tmp_path, session_key=HOST_KEY, **extra)
        if resume:
            payload["resume_session_id"] = resume
        return provider.send(
            model=MODEL,
            system=system,
            messages=messages or [{"role": "user", "content": prompt}],
            extra=payload,
        )

    return _send


@pytest.fixture
def oneshot_send(live_env: Path, tmp_path: Path) -> Callable[..., Any]:
    """The wave-1 one-shot send (no ``session_key``)."""
    provider = cc.ClaudeCodeProvider(max_turns=4)

    def _send(prompt: str, *, resume: str | None = None, **extra: Any) -> Any:
        payload = _payload(tmp_path, **extra)
        if resume:
            payload["resume_session_id"] = resume
        return provider.send(model=MODEL, system=SYSTEM, messages=[{"role": "user", "content": prompt}], extra=payload)

    return _send
