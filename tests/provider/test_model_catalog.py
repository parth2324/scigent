"""Provider-reported model lists: the Claude Code CLI catalog and the API providers' ``/models``."""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx
import httpx2
import openai
import pytest

from scigent.model.cost import ZERO_PRICING, get_model_pricing
from scigent.model.providers import model_catalog
from scigent.model.providers.anthropic import AnthropicProvider
from scigent.model.providers.claude_code import _CLAUDE_CODE_EFFORTS, ClaudeCodeProvider
from scigent.model.providers.deepseek import DeepSeekProvider
from scigent.model.providers.openai import OpenAIProvider
from scigent.model.runtime_controls import runtime_controls_stored_from_row
from scigent.telemetry.logger import _context_window_for, model_max_output_tokens

SERVER_INFO: dict[str, Any] = {
    "commands": [],
    "models": [
        {
            "value": "default",
            "resolvedModel": "claude-opus-5-5",
            "displayName": "Default",
            "supportsEffort": True,
            "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"],
        },
        {
            "value": "opus",
            "resolvedModel": "claude-opus-5-6",
            "displayName": "Opus 5.6",
            "supportsEffort": True,
            "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"],
        },
        {
            "value": "sonnet",
            "resolvedModel": "claude-sonnet-5-6",
            "displayName": "Sonnet 5.6",
            "supportsEffort": True,
            "supportedEffortLevels": ["low", "medium", "high"],
        },
        {
            "value": "fable",
            "resolvedModel": "claude-fable-5-2",
            "displayName": "Fable 5.2",
            "supportsEffort": True,
            "supportedEffortLevels": ["low", "high"],
        },
        {"value": "haiku", "resolvedModel": "claude-haiku-5-5", "displayName": "Haiku 5.5", "supportsEffort": False},
    ],
}


def test_without_a_catalog_the_static_aliases_serve() -> None:
    provider = ClaudeCodeProvider()
    assert provider.list_models() == ("opus", "sonnet") and provider.default_model() == "opus"
    assert provider.accepts_model("haiku") and provider.accepts_model("claude-opus-4-8[1m]")
    assert provider.accepts_model("fable") and not provider.accepts_model("gpt-5")
    assert provider.list_efforts("opus") == _CLAUDE_CODE_EFFORTS
    assert model_catalog.resolve_model("opus[1m]") == "claude-opus-5"


def test_a_captured_catalog_is_the_vocabulary() -> None:
    model_catalog.capture_server_info(SERVER_INFO)
    provider = ClaudeCodeProvider()
    assert provider.list_models() == ("default", "opus", "sonnet", "fable", "haiku")
    assert provider.default_model() == "opus"
    assert provider.accepts_model("fable") and provider.accepts_model("claude-opus-5")
    assert provider.list_efforts("sonnet") == ("low", "medium", "high")
    assert provider.list_efforts("haiku") == () and provider.list_efforts() == _CLAUDE_CODE_EFFORTS
    assert model_catalog.resolve_model("opus") == "claude-opus-5-6"
    assert model_catalog.resolve_model("claude-sonnet-5") == "claude-sonnet-5"


def test_malformed_server_info_keeps_the_last_catalog() -> None:
    model_catalog.capture_server_info(SERVER_INFO)
    for info in (None, {}, {"models": "x"}, {"models": [{"value": ""}, 3]}):
        model_catalog.capture_server_info(info)
    assert len(model_catalog.cli_models()) == 5


async def test_capture_from_client_reads_server_info_and_never_raises() -> None:
    class Client:
        async def get_server_info(self) -> dict[str, Any]:
            return SERVER_INFO

    class Broken:
        async def get_server_info(self) -> dict[str, Any]:
            raise RuntimeError("not connected")

    await model_catalog.capture_from_client(Broken())
    await model_catalog.capture_from_client(object())
    assert model_catalog.cli_models() == ()
    await model_catalog.capture_from_client(Client())
    assert model_catalog.cli_model_values()[1] == "opus"


def test_pricing_resolves_aliases_to_concrete_ids() -> None:
    opus = get_model_pricing("claude-opus-5")
    assert get_model_pricing("opus") == opus and get_model_pricing("opus[1m]") == opus
    assert get_model_pricing("haiku") == get_model_pricing("claude-haiku-4-5-20251001")
    model_catalog.capture_server_info(SERVER_INFO)
    assert get_model_pricing("opus") == opus
    assert get_model_pricing("sonnet") == get_model_pricing("claude-sonnet-5")
    assert get_model_pricing("claude-opus-9") == ZERO_PRICING


def test_context_windows_resolve_aliases() -> None:
    on = ClaudeCodeProvider(enable_1m_context=True)
    assert on.context_window(on.wire_model("opus")) == 1_000_000
    assert on.context_window(on.wire_model("haiku")) == 200_000
    assert _context_window_for("opus[1m]") == 1_000_000 and _context_window_for("haiku") == 200_000
    model_catalog.capture_server_info(SERVER_INFO)
    assert _context_window_for("sonnet") == 1_000_000
    assert model_max_output_tokens("opus") == 64_000 and model_max_output_tokens("nope", default=7) == 7


def test_a_stored_pin_the_provider_still_serves_is_kept() -> None:
    stored = runtime_controls_stored_from_row(
        {"host_model_override": "claude-opus-5", "specialist_model_override": "gpt-5"}
    )
    assert stored.host_model == "claude-opus-5" and stored.specialist_model is None


def test_a_pin_from_the_live_catalog_survives_a_fresh_process() -> None:
    model_catalog.capture_server_info(SERVER_INFO)
    row = {"host_model_override": "fable"}
    assert runtime_controls_stored_from_row(row).host_model == "fable"
    model_catalog.reset()
    assert runtime_controls_stored_from_row(row).host_model == "fable"


def _models_transport(seen: list[str], body: dict[str, Any], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status, content=json.dumps(body).encode(), headers={"content-type": "application/json"})

    return httpx.MockTransport(handler)


def _openai_client(transport: httpx.MockTransport, base_url: str = "https://mock.invalid/v1") -> openai.OpenAI:
    return openai.OpenAI(api_key="k", base_url=base_url, max_retries=0, http_client=httpx.Client(transport=transport))


def test_openai_lists_its_endpoint_models_once_per_process() -> None:
    seen: list[str] = []
    ids = ["text-embedding-3-small", "gpt-6", "whisper-1", "gpt-5.5", "gpt-4o-mini-tts", "dall-e-3"]
    body = {"object": "list", "data": [{"id": i, "object": "model", "created": 0, "owned_by": "o"} for i in ids]}
    provider = OpenAIProvider(api_key="k")
    provider._client = _openai_client(_models_transport(seen, body))
    assert provider.list_models() == ("gpt-5.5", "gpt-6") and provider.list_models() == ("gpt-5.5", "gpt-6")
    assert not provider.accepts_model("text-embedding-3-small")
    assert seen == ["https://mock.invalid/v1/models"]
    assert OpenAIProvider(api_key="k").accepts_model("gpt-6") and provider.default_model() == "gpt-5.6-sol"


def test_openai_falls_back_to_its_static_models_on_error_or_without_a_key() -> None:
    seen: list[str] = []
    provider = OpenAIProvider(api_key="k")
    provider._client = _openai_client(_models_transport(seen, {"error": {"message": "boom"}}, status=500))
    assert provider.list_models() == provider.static_models and len(seen) == 1
    unkeyed = OpenAIProvider()
    unkeyed._client = _openai_client(_models_transport(seen, {}))
    model_catalog.reset()
    assert unkeyed.list_models() == unkeyed.static_models and len(seen) == 1


def test_deepseek_lists_models_from_its_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_DEEPSEEK_BASE_URL", "https://vllm.invalid/v1")
    seen: list[str] = []
    body = {"object": "list", "data": [{"id": "deepseek-v5", "object": "model", "created": 0, "owned_by": "vllm"}]}
    provider = DeepSeekProvider()
    provider._client = _openai_client(_models_transport(seen, body), base_url="https://vllm.invalid/v1")
    assert provider.list_models() == ("deepseek-v5",) and seen == ["https://vllm.invalid/v1/models"]


def _anthropic_client(seen: list[str], body: dict[str, Any], status: int = 200) -> anthropic.Anthropic:
    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(status, content=json.dumps(body).encode(), headers={"content-type": "application/json"})

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    return anthropic.Anthropic(api_key="k", base_url="https://mock.invalid", max_retries=0, http_client=client)


def test_anthropic_lists_models_and_falls_back_on_error() -> None:
    seen: list[str] = []
    body = {
        "data": [
            {"id": "claude-opus-5-6", "type": "model", "display_name": "Opus", "created_at": "2026-01-01T00:00:00Z"}
        ],
        "has_more": False,
        "first_id": "claude-opus-5-6",
        "last_id": "claude-opus-5-6",
    }
    provider = AnthropicProvider(api_key="k")
    provider._client = _anthropic_client(seen, body)
    assert provider.list_models() == ("claude-opus-5-6",) and provider.default_model() == "claude-opus-5"
    model_catalog.reset()
    provider._client = _anthropic_client(seen, {"error": {}}, status=500)
    assert provider.list_models() == ("claude-opus-5", "claude-sonnet-5") and len(seen) == 2
