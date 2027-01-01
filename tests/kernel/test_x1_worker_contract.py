"""X1: the kernel reads the worker provider only through the router contract (``WorkerContract``).

No model calls: routers and providers are small doubles. Agents are attribute shells (``__new__``) so
no DB or registry is needed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from scigent.kernel import agent as agent_mod
from scigent.kernel.agent import ScigentAgent, WorkerContract, resolve_worker_contract
from scigent.model.providers.base import ProviderCapabilities


class _Provider:
    name = "fake"
    capabilities = ProviderCapabilities(owns_tool_loop=True, accepts_workdir=True)

    def __init__(self, models: tuple[str, ...] = ("m-1",), out: int | None = None, window: int = 0) -> None:
        self._models, self._out, self._window = models, out, window

    def list_models(self) -> tuple[str, ...]:
        return self._models

    def max_output_tokens(self, model: str) -> int | None:
        return self._out

    def context_window(self, model: str) -> int:
        return self._window

    def compose_system_prompt(self, stable: str, volatile: str) -> str:
        return f"{stable}|{volatile}"


class _Router:
    def __init__(self, provider: Any, caps: Any = None) -> None:
        self._provider, self._caps = provider, caps

    def resolve(self, role: str) -> tuple[Any, str]:
        return self._provider, "m-1"


# -- resolve_worker_contract --------------------------------------------------------------------------


def test_router_capabilities_win_over_the_provider_attribute() -> None:
    router = _Router(_Provider())
    router.capabilities = lambda role: ProviderCapabilities(supports_session_resume=True)  # type: ignore[attr-defined]
    contract = resolve_worker_contract(router)
    assert contract.supports_session_resume is True
    assert contract.owns_tool_loop is False and contract.accepts_workdir is False


def test_provider_capabilities_and_hooks_are_read_when_the_router_publishes_none() -> None:
    contract = resolve_worker_contract(_Router(_Provider()))
    assert contract.owns_tool_loop is True and contract.accepts_workdir is True
    assert contract.supports_session_resume is False and contract.accepts_governance_handles is False
    assert contract.compose_system_prompt is not None and contract.compose_system_prompt("a", "b") == "a|b"
    assert contract.list_models is not None and contract.list_models() == ("m-1",)


def test_a_bare_router_gets_the_conservative_defaults() -> None:
    contract = resolve_worker_contract(SimpleNamespace())
    assert contract == WorkerContract()


def test_mock_truthiness_never_turns_a_flag_on() -> None:
    contract = resolve_worker_contract(MagicMock())
    assert not any(
        (
            contract.owns_tool_loop,
            contract.supports_session_resume,
            contract.accepts_workdir,
            contract.accepts_governance_handles,
        )
    )


def test_the_kernel_never_names_a_backend() -> None:
    import inspect

    src = inspect.getsource(agent_mod)
    for needle in ("worker_backend", '== "claude_code"', '!= "claude_code"', '== "api"', '!= "api"'):
        assert needle not in src, needle


# -- kernel decisions driven by the contract ----------------------------------------------------------


def _shell(contract: WorkerContract, router: Any = None, **cfg: Any) -> ScigentAgent:
    agent = ScigentAgent.__new__(ScigentAgent)
    agent._worker_contract = contract
    agent.router = router or _Router(_Provider())
    agent.config = SimpleNamespace(max_tokens_per_call=8192, **cfg)
    agent._turn_worker_runtime = None
    agent._turn_runtime_active = False
    agent.session_home = Path("C:/work/session")
    return agent


def test_workdir_rides_extra_only_when_the_provider_accepts_one() -> None:
    assert _shell(WorkerContract(accepts_workdir=True))._worker_extra() == {
        "cwd": str(Path("C:/work/session/scratchpad")),
        "artifacts_dir": str(Path("C:/work/session/artifacts")),
    }
    assert _shell(WorkerContract())._worker_extra() == {}


@pytest.mark.parametrize(
    ("hook", "expected"),
    [(None, 8192), (lambda m: None, 8192), (lambda m: 0, 8192), (lambda m: 64_000, 64_000), (lambda m: 4096, 4096)],
)
def test_output_budget_comes_from_the_provider_or_the_config(hook: Any, expected: int) -> None:
    assert _shell(WorkerContract(max_output_tokens=hook))._worker_max_tokens("worker") == expected


def test_runtime_controls_follow_the_provider_vocabulary() -> None:
    assert _shell(WorkerContract())._worker_serves_runtime_controls() is False
    assert _shell(WorkerContract(list_models=lambda: ()))._worker_serves_runtime_controls() is False
    assert _shell(WorkerContract(list_models=lambda: ("m-1",)))._worker_serves_runtime_controls() is True


def test_runtime_controls_off_keeps_the_configured_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_mod, "context_window_tokens_for_model", lambda model, config: 200_000)
    agent = _shell(WorkerContract(), worker_model="m-1", context_budget=lambda window: window)
    agent._snapshot_worker_runtime(activate=True)
    assert agent._turn_worker_runtime is None
    assert agent._turn_context_window_tokens == 200_000


def test_context_window_prefers_the_provider_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_mod, "context_window_tokens_for_model", lambda model, config: 111)
    assert _shell(WorkerContract(context_window=lambda m: 500_000))._worker_context_window("m-1") == 500_000
    assert _shell(WorkerContract(context_window=lambda m: 0))._worker_context_window("m-1") == 111
    assert _shell(WorkerContract())._worker_context_window("m-1") == 111
