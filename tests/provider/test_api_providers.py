"""Metered API providers, capped to what the subscription path offers.

The four API providers (anthropic, openai, grok, deepseek) are registered but never default or
selected, are refused as the worker, and declare capabilities no richer than the subscription provider.
Every wire call goes through an ``httpx.MockTransport``: no network, no real model call.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import openai
import pytest

from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.model.providers import registry
from scigent.model.providers.base import API_TEXT_ROLE_CAPABILITIES, ProviderPermanentError
from scigent.model.providers.deepseek import DeepSeekProvider
from scigent.model.providers.grok import GrokProvider
from scigent.model.providers.openai import OpenAIProvider
from scigent.model.router import ModelRouter

_API_PROVIDERS = ("anthropic", "openai", "grok", "deepseek")
_TEXT_ROLES = ("reviewer", "belief", "synth", "classifier", "extractor", "curator")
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


def _recording_transport(payload: dict[str, Any], seen: list[dict[str, Any]]) -> httpx.MockTransport:
    """A mock transport that records each JSON request body."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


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
    monkeypatch.delenv("SCIGENT_WORKER_PROVIDER", raising=False)
    # Exported keys never activate an API provider.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    router = ModelRouter(_cfg())
    for role in ("worker", *_TEXT_ROLES):
        assert router.resolve(role)[0].name == "claude_code", role
    assert router.provider_names() == ("claude_code",)


# ---------- refused as worker ----------


@pytest.mark.parametrize("name", _API_PROVIDERS)
def test_api_provider_is_refused_as_worker(name: str) -> None:
    with pytest.raises(registry.ProviderRoleError, match="text roles only"):
        ModelRouter(_cfg(worker_provider=name))


def test_doctor_reports_the_refusal_instead_of_asking_for_a_key() -> None:
    name, problem = onboarding.worker_provider_problem(_cfg(worker_provider="openai"))
    assert name == "openai" and problem and "text roles only" in problem
    assert "OPENAI_API_KEY" not in problem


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
