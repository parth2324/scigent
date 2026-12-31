"""Review #8 (Q6): the kernel reports every turn end to the workspace so sticky edit leases drop at once."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from scigent.kernel import agent as agent_mod
from scigent.kernel.agent import ScigentAgent
from scigent.workspace import integration


def _stub(inner: Any) -> SimpleNamespace:
    return SimpleNamespace(
        session_id="s-code",
        _session_is_delegate=False,
        active_agent_id="scigent_host",
        _turn_id=3,
        spawn_kind=None,
        _skill_scope=None,
        _snapshot_worker_runtime=lambda: None,
        _run_conversation_inner=inner,
        _turn_failure_recovery_eligible=False,
        _turn_failure_recovery_active=False,
        _recover_turn_failure=lambda exc: None,
    )


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(integration, "end_turn", calls.append)
    return calls


def test_a_completed_turn_releases_the_sessions_leases(ended: list[str]) -> None:
    stub = _stub(lambda *a, **k: {"text": "done"})
    assert ScigentAgent.run_conversation(stub, "hi") == {"text": "done"}
    assert ended == ["s-code"]


def test_a_failed_turn_still_releases_the_sessions_leases(ended: list[str]) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("turn failed")

    with pytest.raises(RuntimeError, match="turn failed"):
        ScigentAgent.run_conversation(_stub(boom), "hi")
    assert ended == ["s-code"]


def test_a_release_fault_never_masks_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_sid: str) -> None:
        raise OSError("backend gone")

    monkeypatch.setattr(integration, "end_turn", broken)
    agent_mod._end_workspace_turn("s-code")  # must not raise
    stub = _stub(lambda *a, **k: {"text": "ok"})
    assert ScigentAgent.run_conversation(stub, "hi") == {"text": "ok"}
