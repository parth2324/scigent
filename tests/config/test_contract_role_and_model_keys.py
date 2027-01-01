"""The ``contract`` role's Haiku default, and the doctor's report of unused model-API keys."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.credentials import org_config
from scigent.model.providers import registry
from scigent.model.providers.anthropic import AnthropicProvider
from scigent.model.providers.deepseek import DeepSeekProvider
from scigent.model.providers.grok import GrokProvider
from scigent.model.router import ModelRouter

SENTINEL = "sk-ant-test-not-a-real-key"


@pytest.fixture(autouse=True)
def _reset_active_worker() -> Iterator[None]:
    yield
    registry.set_active_worker_provider(registry.DEFAULT_PROVIDER)


# ---------- contract role ----------


def test_contract_model_defaults_to_the_haiku_alias() -> None:
    cfg = ScigentConfig()
    assert cfg.contract_model == "haiku"
    assert ScigentConfig(contract_model="claude-haiku-4-5").contract_model == "claude-haiku-4-5"


def test_router_serves_contract_on_haiku() -> None:
    router = ModelRouter(ScigentConfig(telemetry_enabled=False, enable_1m_context=False))
    provider, model = router.resolve("contract")
    assert provider.name == registry.DEFAULT_PROVIDER and model == "haiku"


def test_api_providers_are_refused_as_the_worker() -> None:
    # Decision 1: the worker gate is ProviderCapabilities.text_roles_only.
    for provider in (AnthropicProvider(api_key="k"), GrokProvider(api_key="k"), DeepSeekProvider(api_key="k")):
        assert provider.capabilities.text_roles_only
        assert registry.role_refusal("worker", provider) is not None
        assert registry.role_refusal("contract", provider) is None


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Snapshot/restore ``os.environ``; the home lives under tmp. Yields the home dir."""
    saved = dict(os.environ)
    for key in (*org_config.RETIRED_MODEL_API_KEYS, "SCIGENT_HOME"):
        os.environ.pop(key, None)
    os.environ["SCIGENT_DISABLE_ORG_HYDRATION"] = "1"
    home = tmp_path / ".scigent"
    os.environ["SCIGENT_HOME"] = str(home)
    try:
        yield home
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_doctor_names_unused_model_keys_without_their_values(clean_env: Path) -> None:
    os.environ["ANTHROPIC_API_KEY"] = SENTINEL
    check = onboarding._check_model_api_keys(ScigentConfig())
    assert check is not None and check.ok
    assert "not used by SCIGENT" in check.detail and "ANTHROPIC_API_KEY" in check.detail
    assert SENTINEL not in check.detail


def test_doctor_is_silent_when_no_model_key_is_set(clean_env: Path) -> None:
    assert onboarding._check_model_api_keys(ScigentConfig()) is None
