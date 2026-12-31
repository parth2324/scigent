"""Smoke: the modules the sessions/delegation work touches import cleanly without the document stack."""

from __future__ import annotations

import importlib

import pytest

MODULES = [
    "scigent",
    "scigent.config",
    "scigent.kernel.agent",
    "scigent.gateway.runner",
    "scigent.session_host",
    "scigent.session_host.host",
    "scigent.share.export",
    "scigent.delegation.updates_hub",
    "scigent.delegation.child_sessions",
    "scigent.state.workspace_fs",
    "scigent.delegation.spawn",
    "scigent.tools.delegation",
    "scigent.model.providers.claude_code",
    "claude_agent_sdk",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name: str) -> None:
    importlib.import_module(name)


def test_sdk_exposes_fork_session() -> None:
    import claude_agent_sdk

    assert callable(claude_agent_sdk.fork_session)
    assert hasattr(claude_agent_sdk, "ClaudeSDKClient")
