"""X1 group 3: config, credentials, onboarding/doctor, preflight and cost tables are provider-agnostic.

No metered ``api`` worker backend, no vendor knobs, no model API key required anywhere. The worker
provider is a NAME resolved through the provider registry, and the model-readiness question goes
through the provider contract. No test here makes a model call.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.credentials import org_config
from scigent.model.providers import registry

_REMOVED_FIELDS = (
    "worker_backend",
    "api_worker_provider",
    "grok_model",
    "grok_temperature",
    "grok_reasoning_effort",
    "deepseek_model",
    "deepseek_base_url",
    "deepseek_temperature",
    "deepseek_max_completion_tokens",
    "deepseek_think_answer_split_enabled",
    "deepseek_self_verify_n",
    "deepseek_think_budget_tokens",
    "deepseek_answer_reserve_tokens",
    "deepseek_key_env",
)


@pytest.fixture
def fake_provider():
    """Register a throwaway provider whose ``check_auth`` answer the test controls."""
    state: dict[str, object] = {"problem": None}
    name = "x1_fake_provider"

    def factory(config):
        return SimpleNamespace(name=name, check_auth=lambda: state["problem"])

    registry.register_provider(name, factory)
    try:
        yield name, state
    finally:
        registry.unregister_provider(name)


# ---------- config ----------


def test_no_api_backend_or_vendor_fields_remain() -> None:
    fields = set(ScigentConfig.model_fields)
    assert not fields & set(_REMOVED_FIELDS)
    assert "worker_provider" in fields


def test_worker_provider_default_is_the_registry_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCIGENT_WORKER_PROVIDER", raising=False)
    assert ScigentConfig().worker_provider == registry.DEFAULT_PROVIDER


def test_worker_provider_env_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_WORKER_PROVIDER", "  Some_Provider ")
    assert ScigentConfig().worker_provider == "some_provider"


@pytest.mark.parametrize("bad", ["two words", "1abc", "a-b", "x" * 65])
def test_malformed_worker_provider_is_rejected(bad: str) -> None:
    with pytest.raises(ValueError, match="worker_provider"):
        ScigentConfig(worker_provider=bad)


def test_legacy_worker_backend_env_is_inert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_WORKER_BACKEND", "api")
    monkeypatch.setenv("SCIGENT_API_WORKER_PROVIDER", "grok")
    monkeypatch.delenv("SCIGENT_WORKER_PROVIDER", raising=False)
    cfg = ScigentConfig()
    # The temporary merge alias reports the provider name, so no legacy ``== "api"`` branch can fire.
    assert cfg.worker_backend == cfg.worker_provider != "api"


def test_every_role_knob_is_held_to_the_floor() -> None:
    cfg = ScigentConfig()
    for knob in ("reviewer_model", "synth_model", "extractor_model", "fallback_model"):
        assert any(tier in getattr(cfg, knob) for tier in ("sonnet", "opus")), knob
        with pytest.raises(ValueError, match="model floor"):
            ScigentConfig(**{knob: "claude-haiku-4-5"})


def test_context_window_follows_the_1m_flag_only() -> None:
    assert ScigentConfig(enable_1m_context=True).context_window_tokens == 1_000_000
    assert ScigentConfig(enable_1m_context=False).context_window_tokens == 200_000


# ---------- credentials ----------


def test_no_model_key_resolvers_are_exported() -> None:
    import scigent.credentials as creds
    from scigent.credentials import resolve

    assert creds.__all__ == ["CredentialNotFound"]
    for gone in ("resolve_anthropic_key", "resolve_openai_key", "resolve_xai_key", "resolve_deepseek_key"):
        assert not hasattr(resolve, gone), gone


def test_org_hydration_drops_metered_model_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not org_config.RETIRED_MODEL_API_KEYS & org_config.POINTER_KEYS
    monkeypatch.delenv(org_config.DISABLE_ENV_VAR, raising=False)
    monkeypatch.setenv(org_config.CONFIG_ENV_VAR, "dev")
    for key in (*org_config.RETIRED_MODEL_API_KEYS, "SCIGENT_TEST_LITERAL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        org_config,
        "fetch_ssm_config",
        lambda env: {
            "ANTHROPIC_API_KEY": "scigent/anthropic",
            "XAI_API_KEY": "literal-xai",
            "SCIGENT_TEST_LITERAL": "v",
        },
    )

    def _no_sm(*a, **k):
        raise AssertionError("a retired model key must not be dereferenced")

    monkeypatch.setattr(org_config, "make_client", _no_sm)
    org_config._reset_hydration_for_tests()
    try:
        result = org_config.hydrate_environ()
    finally:
        org_config._reset_hydration_for_tests()
    assert result.set_keys == ["SCIGENT_TEST_LITERAL"]
    assert "ANTHROPIC_API_KEY" not in os.environ and "XAI_API_KEY" not in os.environ


# ---------- onboarding / doctor ----------


def test_provider_problem_goes_through_the_contract(fake_provider) -> None:
    name, state = fake_provider
    cfg = ScigentConfig(worker_provider=name)
    assert onboarding.worker_provider_problem(cfg) == (name, None)
    assert onboarding._check_worker_provider(cfg).ok

    state["problem"] = "not signed in"
    assert onboarding.worker_provider_problem(cfg) == (name, "not signed in")
    row = onboarding._check_worker_provider(cfg)
    assert row.name == "worker_provider" and not row.ok and "not signed in" in row.detail


def test_unknown_provider_is_a_problem_not_a_crash() -> None:
    name, problem = onboarding.worker_provider_problem(ScigentConfig(worker_provider="x1_no_such_provider"))
    assert name == "x1_no_such_provider" and problem and "x1_no_such_provider" in problem


def test_provider_without_auth_hook_is_ready() -> None:
    name = "x1_hookless_provider"
    registry.register_provider(name, lambda config: SimpleNamespace(name=name))
    try:
        assert onboarding.worker_provider_problem(ScigentConfig(worker_provider=name)) == (name, None)
    finally:
        registry.unregister_provider(name)


def test_onboarding_has_no_metered_key_paths() -> None:
    for gone in (
        "test_anthropic_key",
        "test_openai_key",
        "_check_anthropic_key_env",
        "_check_xai_key_env",
        "_check_netbird_peer",
        "_run_netbird_section",
    ):
        assert not hasattr(onboarding, gone), gone


# ---------- live-test preflight ----------


def test_preflight_refuses_when_the_provider_cannot_serve(fake_provider, tmp_path) -> None:
    from scigent.livetest.preflight import PreflightError, check_credentials

    name, state = fake_provider
    cfg = ScigentConfig(worker_provider=name, scigent_home=tmp_path)
    suite = SimpleNamespace(name="smoke")
    check_credentials(suite, config=cfg)  # ready: no raise, no API key needed

    state["problem"] = "not signed in"
    with pytest.raises(PreflightError) as info:
        check_credentials(suite, config=cfg)
    message = str(info.value)
    assert name in message and "not signed in" in message and "SCIGENT_HOME" in message


# ---------- cost / telemetry tables ----------


def test_no_vendor_specific_pricing_tiers_or_rows() -> None:
    from scigent.model.cost import _load_pricing, apply_usage_pricing_tiers
    from scigent.model.providers.base import ProviderUsage

    pricing = _load_pricing()
    assert not [m for m in pricing if m.startswith(("grok", "deepseek"))]
    base = pricing["claude-opus-5"]
    big = ProviderUsage(input_tokens=900_000, output_tokens=10)
    for provider in ("grok", "claude_code", "anything"):
        rates = apply_usage_pricing_tiers(provider, big, base)
        assert rates == base and rates is not base


def test_telemetry_windows_carry_no_retired_vendor_rows() -> None:
    from scigent.telemetry.logger import _MODEL_CONTEXT_WINDOWS, _MODEL_MAX_OUTPUT_TOKENS, model_max_output_tokens

    assert not [m for m in (*_MODEL_CONTEXT_WINDOWS, *_MODEL_MAX_OUTPUT_TOKENS) if m.startswith("grok")]
    assert model_max_output_tokens("grok-4.6", default=123) == 123
