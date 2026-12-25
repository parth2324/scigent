"""Opt-in metered API providers, capped to what the subscription path offers.

The four API providers (anthropic, openai, grok, deepseek) are registered but never default, are
refused as the worker, serve a text role only when the user selects them in ``role_providers`` AND
their key / endpoint is present, and declare capabilities no richer than the subscription provider.
Every wire call goes through an ``httpx.MockTransport``: no network, no real model call.
"""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx
import openai
import pytest

from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.model.providers import registry
from scigent.model.providers.anthropic import AnthropicProvider
from scigent.model.providers.base import API_TEXT_ROLE_CAPABILITIES, ProviderPermanentError
from scigent.model.providers.deepseek import DeepSeekProvider
from scigent.model.providers.grok import GrokProvider
from scigent.model.providers.openai import OpenAIProvider
from scigent.model.router import ModelRouter

# The anthropic SDK pins its own httpx fork (``httpx2``) in recent releases; its client accepts only
# that package's transport, while the openai SDK uses ``httpx``.
try:
    import httpx2 as _anthropic_httpx
except ImportError:  # an SDK release that still uses httpx
    _anthropic_httpx = httpx

_API_PROVIDERS = ("anthropic", "openai", "grok", "deepseek")
_TEXT_ROLES = ("reviewer", "belief", "synth", "classifier", "extractor", "curator")
_SCHEMA_FORMAT = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}
_TOOL = {"name": "lookup", "description": "d", "input_schema": {"type": "object"}}


@pytest.fixture(autouse=True)
def _reset_active_worker():
    yield
    registry.set_active_worker_provider(registry.DEFAULT_PROVIDER)


def _cfg(**kw: Any) -> ScigentConfig:
    return ScigentConfig(telemetry_enabled=False, **kw)


def _chat_completion(prompt_tokens: int = 10, completion_tokens: int = 5, model: str = "m") -> dict[str, Any]:
    return {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _recording_transport(payload: dict[str, Any], seen: list[dict[str, Any]], http: Any = httpx) -> Any:
    """A mock transport (of the ``http`` package) that records each JSON request body."""

    def handler(request: Any) -> Any:
        seen.append(json.loads(request.content))
        return http.Response(200, json=payload)

    return http.MockTransport(handler)


def _openai_client(payload: dict[str, Any], seen: list[dict[str, Any]]) -> openai.OpenAI:
    return openai.OpenAI(
        api_key="test-key",
        base_url="https://mock.invalid/v1",
        max_retries=0,
        http_client=httpx.Client(transport=_recording_transport(payload, seen)),
    )


# ---------- not default ----------


def test_api_providers_are_registered_but_never_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(_API_PROVIDERS) <= set(registry.provider_names())
    assert registry.DEFAULT_PROVIDER == "claude_code"
    monkeypatch.delenv("SCIGENT_ROLE_PROVIDERS", raising=False)
    monkeypatch.delenv("SCIGENT_WORKER_PROVIDER", raising=False)
    # Exported keys alone never activate an API provider: selection is explicit.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    cfg = _cfg()
    assert cfg.role_providers == {}
    router = ModelRouter(cfg)
    for role in ("worker", *_TEXT_ROLES):
        assert router.resolve(role)[0].name == "claude_code", role
    assert router.provider_names() == ("claude_code",)


def test_role_providers_env_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_ROLE_PROVIDERS", " Reviewer=OpenAI , synth=anthropic,")
    assert ScigentConfig().role_providers == {"reviewer": "openai", "synth": "anthropic"}


@pytest.mark.parametrize("bad", ["reviewer", "reviewer=", "two words=openai"])
def test_malformed_role_providers_env_fails_loud(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("SCIGENT_ROLE_PROVIDERS", bad)
    with pytest.raises(ValueError, match="role_providers"):
        ScigentConfig()


# ---------- refused as worker ----------


@pytest.mark.parametrize("name", _API_PROVIDERS)
def test_api_provider_is_refused_as_worker(name: str) -> None:
    with pytest.raises(registry.ProviderRoleError, match="text roles only"):
        ModelRouter(_cfg(worker_provider=name))


def test_worker_is_not_selectable_in_role_providers() -> None:
    with pytest.raises(ValueError, match="'worker' role"):
        _cfg(role_providers={"worker": "openai"})


def test_doctor_reports_the_refusal_instead_of_asking_for_a_key() -> None:
    name, problem = onboarding.worker_provider_problem(_cfg(worker_provider="openai"))
    assert name == "openai" and problem and "text roles only" in problem
    assert "OPENAI_API_KEY" not in problem


def test_unknown_role_or_provider_in_role_providers_fails_loud() -> None:
    with pytest.raises(registry.ProviderRoleError, match="no_such_role"):
        ModelRouter(_cfg(role_providers={"no_such_role": "openai"}))
    with pytest.raises(registry.UnknownProviderError):
        ModelRouter(_cfg(role_providers={"reviewer": "no_such_provider"}))


# ---------- opt-in selection ----------


def test_opt_in_without_key_stays_on_the_subscription(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with caplog.at_level("WARNING", logger="scigent.model.router"):
        router = ModelRouter(_cfg(role_providers={"reviewer": "openai"}))
    assert router.resolve("reviewer")[0].name == "claude_code"
    assert "inactive" in caplog.text and "OPENAI_API_KEY is not set" in caplog.text


def test_opt_in_with_key_serves_only_that_text_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    router = ModelRouter(_cfg(role_providers={"reviewer": "openai"}))
    provider, model = router.resolve("reviewer")
    assert isinstance(provider, OpenAIProvider) and model == "gpt-5.6-sol"  # claude knob -> provider default
    for role in ("worker", "synth", "classifier"):
        assert router.resolve(role)[0].name == "claude_code"
    assert router.capabilities("reviewer") == API_TEXT_ROLE_CAPABILITIES

    seen: list[dict[str, Any]] = []
    provider._client = _openai_client(_chat_completion(model="gpt-5.6-sol"), seen)
    response = router.send(
        role="reviewer",
        system="SYS",
        messages=[{"role": "user", "content": "review this"}],
        tools=[_TOOL],
        extra={"response_format": _SCHEMA_FORMAT, "reasoning_effort": "high", "temperature": 0.1},
        effort="xhigh",
    )
    assert response.provider == "openai" and response.text == "ok" and response.billing == "api"
    (body,) = seen
    # Capped: no API-only knob, native structured output or tools reach the wire.
    for key in ("response_format", "reasoning_effort", "temperature", "tools"):
        assert key not in body, key
    system_message = body["messages"][0]
    assert system_message["role"] == "system" and "JSON Schema" in system_message["content"]


def test_opt_in_anthropic_text_role_uses_the_subscription_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    router = ModelRouter(
        _cfg(role_providers={"synth": "anthropic"}, synth_model="claude-sonnet-5", enable_1m_context=True)
    )
    provider, model = router.resolve("synth")
    assert isinstance(provider, AnthropicProvider) and model == "claude-sonnet-5[1m]"  # same 1M flag as subscription

    seen: list[dict[str, Any]] = []
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    provider._client = anthropic.Anthropic(
        api_key="test-key",
        base_url="https://mock.invalid",
        max_retries=0,
        http_client=_anthropic_httpx.Client(transport=_recording_transport(message, seen, _anthropic_httpx)),
    )
    response = router.send(
        role="synth",
        system="SYS",
        messages=[{"role": "user", "content": "q"}],
        tools=[_TOOL],
        extra={"thinking": {"type": "enabled", "budget_tokens": 1024}},
    )
    assert response.text == "ok" and response.usd > 0
    (body,) = seen
    assert body["model"] == "claude-sonnet-5"
    assert "tools" not in body and "thinking" not in body


# ---------- capability cap ----------


@pytest.mark.parametrize("name", _API_PROVIDERS)
def test_api_provider_capabilities_are_capped(name: str) -> None:
    provider = registry.create_provider(name, _cfg())
    caps = provider.capabilities
    assert caps == API_TEXT_ROLE_CAPABILITIES and caps.text_roles_only
    assert not caps.owns_tool_loop and not caps.accepts_governance_handles
    assert not caps.supports_structured_output and not caps.supports_live_sessions
    assert not caps.supports_session_resume and not caps.supports_mid_turn_steer
    assert not caps.subscription_billed and not provider.supports_tools
    assert provider.list_efforts() == ()  # no provider-specific effort / reasoning knob
    assert provider.default_model() in provider.list_models()
    assert registry.role_refusal("worker", provider) and registry.role_refusal("reviewer", provider) is None
    subscription = registry.create_provider(registry.DEFAULT_PROVIDER, _cfg()).capabilities
    richer = [f for f in vars(caps) if f != "text_roles_only" and getattr(caps, f) and not getattr(subscription, f)]
    assert richer == []


def test_missing_key_is_a_permanent_auth_failure_without_the_key_value() -> None:
    provider = OpenAIProvider()
    assert provider.check_auth() == "OPENAI_API_KEY is not set"
    with pytest.raises(ProviderPermanentError) as info:
        provider.send(model="gpt-5.6-sol", system="s", messages=[{"role": "user", "content": "q"}])
    assert info.value.kind == "auth" and info.value.provider == "openai"


def test_grok_reports_the_long_context_tier_itself() -> None:
    provider = GrokProvider(api_key="test-key")
    seen: list[dict[str, Any]] = []
    provider._client = _openai_client(_chat_completion(prompt_tokens=250_000, completion_tokens=0), seen)
    response = provider.send(model="grok-4.6", system="s", messages=[{"role": "user", "content": "q"}])
    # 250K prompt tokens at grok-4.6's $2/M, doubled above 200K.
    assert response.raw["total_cost_usd"] == pytest.approx(1.0)
    short = GrokProvider(api_key="test-key")
    short._client = _openai_client(_chat_completion(prompt_tokens=100_000, completion_tokens=0), seen)
    assert short.send(model="grok-4.6", system="s", messages=[{"role": "user", "content": "q"}]).raw[
        "total_cost_usd"
    ] == pytest.approx(0.2)
    assert "x-grok-conv-id" not in json.dumps(seen)  # affinity is a header, never a body knob


def test_deepseek_needs_an_explicit_endpoint_and_keeps_thinking_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCIGENT_DEEPSEEK_BASE_URL", raising=False)
    provider = DeepSeekProvider()
    assert provider.check_auth() == "SCIGENT_DEEPSEEK_BASE_URL is not set"
    assert provider.pricing("anything") == {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_create": 0.0}

    monkeypatch.setenv("SCIGENT_DEEPSEEK_BASE_URL", "https://mock.invalid/v1")
    assert DeepSeekProvider().check_auth() is None
    seen: list[dict[str, Any]] = []
    provider._client = _openai_client(_chat_completion(), seen)
    response = provider.send(
        model="deepseek-v4-flash-0731",
        system="s",
        messages=[{"role": "user", "content": "q"}],
        tools=[_TOOL],
        extra={"reasoning_effort": "max", "self_verify_n": 5},
    )
    assert response.text == "ok"
    (body,) = seen
    assert "tools" not in body and "reasoning_effort" not in body and "self_verify_n" not in body
    assert body["thinking"] == {"type": "disabled"}
