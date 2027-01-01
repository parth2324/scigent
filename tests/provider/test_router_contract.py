"""X1: the router adapts every request to the provider CONTRACT, never to a provider name.

A fake, no-network provider is registered under a made-up name and configured as the worker
provider; every behaviour below is driven by its declared capabilities and vocabulary.
"""

from __future__ import annotations

from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.model import runtime_controls as rc
from scigent.model.providers import registry
from scigent.model.providers.base import ProviderCapabilities, ProviderClient, ProviderResponse
from scigent.model.router import ModelRouter
from scigent.model.runtime_controls import WorkerRuntimeRoute

_BARE = ProviderCapabilities()
_GOVERNED = ProviderCapabilities(
    owns_tool_loop=True,
    accepts_governance_handles=True,
    supports_live_sessions=True,
    subscription_billed=True,
)


class FakeProvider(ProviderClient):
    """Records every send; serves ``fake-big`` / ``fake-small`` and ``fake-*`` ids."""

    name = "fakeprov"
    capabilities = _BARE

    def __init__(self, caps: ProviderCapabilities = _BARE, *, live: bool = False, cap: int | None = 1000) -> None:
        self.capabilities = caps
        self.calls: list[dict[str, Any]] = []
        self._live = live
        self._cap = cap

    def list_models(self) -> tuple[str, ...]:
        return ("fake-big", "fake-small")

    def accepts_model(self, model: str) -> bool:
        return model.startswith("fake-")

    def wire_model(self, model: str) -> str:
        return f"wire:{model}"

    def list_efforts(self) -> tuple[str, ...]:
        return ("low", "high", "xhigh")

    def wire_effort(self, effort: str) -> str:
        return f"E-{effort}"

    def max_output_tokens(self, model: str) -> int | None:
        return self._cap

    def context_window(self, model: str) -> int:
        return 4242

    def live_session_eligible(self) -> bool:
        return self._live

    def send(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        return ProviderResponse(text="ok", billing="subscription")

    def pricing(self, model: str) -> dict[str, float]:
        return {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_create": 0.0}


@pytest.fixture
def make_router(monkeypatch: pytest.MonkeyPatch):
    made: list[str] = []

    def _make(provider: FakeProvider, **config: Any) -> ModelRouter:
        registry.register_provider(provider.name, lambda _cfg: provider)
        made.append(provider.name)
        cfg = ScigentConfig(telemetry_enabled=False).model_copy(update={**config, "worker_provider": provider.name})
        return ModelRouter(cfg)

    yield _make
    for name in made:
        registry.unregister_provider(name)
    registry.set_active_worker_provider(registry.DEFAULT_PROVIDER)


def _send(router: ModelRouter, **kw: Any) -> None:
    router.send(system=kw.pop("system", "SYS"), messages=[{"role": "user", "content": "q"}], **kw)


def test_every_role_resolves_to_the_configured_provider(make_router) -> None:
    router = make_router(FakeProvider())
    for role in ("worker", "reviewer", "belief", "synth", "classifier", "extractor", "curator"):
        provider, model = router.resolve(role)
        assert provider.name == "fakeprov"
        # No config knob names a fake-* model, so every role takes the provider default.
        assert model == "wire:fake-big"
    assert router.capabilities("reviewer") is router.resolve("reviewer")[0].capabilities
    assert router.list_models() == ("fake-big", "fake-small")
    assert router.list_efforts() == ("low", "high", "xhigh")
    assert router.context_window() == 4242 and router.max_output_tokens() == 1000
    assert router.resolve_fallback("extractor") == "wire:fake-big"


def test_servable_role_knob_is_kept(make_router) -> None:
    router = make_router(FakeProvider(), classifier_model="fake-small")
    assert router.resolve("classifier")[1] == "wire:fake-small"


def test_bare_provider_gets_no_governance_handles(make_router) -> None:
    fake = FakeProvider(_BARE)
    router = make_router(fake)
    _send(router, role="worker", tool_specs=["spec"], can_use_tool=lambda *a: None, capability=object(), session_id="s")
    (call,) = fake.calls
    extra = call["extra"] or {}
    for key in ("tool_specs", "can_use_tool", "capability", "effort", "max_turns", "authoritative_session_id"):
        assert key not in extra
    assert "session_id" not in call  # no stream-abort / affinity flag declared


def test_governed_provider_gets_only_set_handles(make_router) -> None:
    fake = FakeProvider(_GOVERNED)
    router = make_router(fake)
    gate = object()
    cap = object()
    _send(router, role="worker", can_use_tool=gate, capability=cap, session_id="sid", effort="high")
    extra = fake.calls[0]["extra"]
    assert extra["can_use_tool"] is gate and extra["capability"] is cap
    assert extra["effort"] == "E-high" and extra["authoritative_session_id"] == "sid"
    assert "registry_lookup" not in extra and "tool_specs" not in extra  # unset handles never travel
    assert "text_only" not in extra  # a worker send is governed, never text-only
    assert "session_key" not in extra  # persistent sessions off by default


def test_non_worker_role_without_capability_is_declared_text_only(make_router) -> None:
    fake = FakeProvider(_GOVERNED)
    router = make_router(fake)
    _send(router, role="reviewer")
    assert fake.calls[0]["extra"]["text_only"] is True


def test_live_session_only_when_provider_says_eligible(make_router) -> None:
    fake = FakeProvider(_GOVERNED, live=True)
    router = make_router(fake, persistent_sessions=True)
    _send(router, role="worker", can_use_tool=object(), capability=object(), session_id="sid")
    assert fake.calls[0]["extra"]["session_key"] == "sid"
    fake2 = FakeProvider(_GOVERNED, live=False)
    fake2.name = "fakeprov2"
    router2 = make_router(fake2, persistent_sessions=True)
    _send(router2, role="worker", can_use_tool=object(), capability=object(), session_id="sid")
    assert "session_key" not in fake2.calls[0]["extra"]


def test_structured_output_becomes_a_system_instruction_when_unsupported(make_router) -> None:
    fake = FakeProvider(_BARE)
    router = make_router(fake)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    fmt = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema, "strict": True}}
    _send(router, role="reviewer", extra={"response_format": fmt, "keep": 1})
    call = fake.calls[0]
    assert "response_format" not in call["extra"] and call["extra"]["keep"] == 1
    assert call["system"].startswith("SYS\n\n") and '"ok"' in call["system"]


def test_structured_output_passes_through_when_supported(make_router) -> None:
    fake = FakeProvider(ProviderCapabilities(supports_structured_output=True))
    router = make_router(fake)
    fmt = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}
    _send(router, role="reviewer", system=[{"type": "text", "text": "S"}], extra={"response_format": fmt})
    call = fake.calls[0]
    assert call["extra"]["response_format"] == fmt and call["system"] == [{"type": "text", "text": "S"}]


def test_model_override_is_substituted_when_not_servable(make_router) -> None:
    fake = FakeProvider()
    router = make_router(fake)
    _send(router, role="worker", model_override="some-other-vendor-model")
    _send(router, role="worker", model_override="fake-small")
    assert [c["model"] for c in fake.calls] == ["wire:fake-big", "wire:fake-small"]


def test_worker_runtime_resolves_through_the_provider(make_router) -> None:
    fake = FakeProvider()
    router = make_router(fake)
    _send(router, role="worker", worker_runtime=WorkerRuntimeRoute(model="fake-small", effort="xhigh"))
    assert fake.calls[0]["model"] == "wire:fake-small"
    with pytest.raises(ValueError, match="not served"):
        _send(router, role="worker", worker_runtime=WorkerRuntimeRoute(model="other-model", effort="low"))
    with pytest.raises(ValueError, match="only for role='worker'"):
        _send(router, role="reviewer", worker_runtime=WorkerRuntimeRoute(model="fake-small", effort="low"))


def test_max_tokens_are_capped_by_the_provider_output_window(make_router) -> None:
    fake = FakeProvider(cap=1000)
    router = make_router(fake)
    _send(router, role="worker", max_tokens=50_000)
    _send(router, role="worker", max_tokens=10)
    assert [c["max_tokens"] for c in fake.calls] == [1000, 10]


def test_provider_declared_status_codes_are_transient() -> None:
    class Boom(Exception):
        status_code = 503

    assert ModelRouter._classify_send_error(Boom(), transient_status_codes=frozenset({503})).transient
    assert not ModelRouter._classify_send_error(Boom()).transient


def test_unknown_provider_name_fails_loud() -> None:
    with pytest.raises(registry.UnknownProviderError):
        registry.create_provider("no_such_provider")


def test_runtime_controls_vocabulary_comes_from_the_worker_provider(make_router) -> None:
    router = make_router(FakeProvider())
    cfg = router.config
    assert rc.worker_models(cfg) == ("fake-big", "fake-small")
    assert rc.ui_efforts(cfg) == ("low", "high", "xhigh")
    # Config-less validation asks the provider of the most recently built router.
    assert rc.STORED_MODELS == frozenset({"fake-big", "fake-small"})
    assert rc.validate_runtime_controls_update({"host_model": "fake-small"}) == {"host_model": "fake-small"}
    with pytest.raises(rc.RuntimeControlError):
        rc.validate_runtime_controls_update({"host_model": "claude-opus-5"})
    initial = rc.default_initial_runtime_controls(cfg)
    assert initial["host_model"] == "fake-big" and initial["host_effort"] == "xhigh"
    assert rc.context_window_tokens_for_model("fake-big", cfg) == 4242
    assert rc.provider_for_model("fake-small", cfg) == "fakeprov"
    # A stored override the provider no longer offers reads as unset (default), never wedges.
    stored = rc.runtime_controls_stored_from_row({"host_model_override": "retired-model"})
    assert stored.host_model is None
    with pytest.raises(rc.RuntimeControlError):
        rc.worker_runtime_from_pins({"worker_model_pin": "retired-model", "worker_effort_pin": "low"})
    assert rc.worker_runtime_from_pins({"worker_model_pin": "fake-small", "worker_effort_pin": "low"}) == (
        WorkerRuntimeRoute(model="fake-small", effort="low")
    )


def test_default_provider_capabilities_and_vocabulary() -> None:
    from scigent.model.providers.claude_code import ClaudeCodeProvider, _text_only_capability

    provider = registry.create_provider(registry.DEFAULT_PROVIDER, ScigentConfig(telemetry_enabled=False))
    assert isinstance(provider, ClaudeCodeProvider)
    caps = provider.capabilities
    assert caps.owns_tool_loop and caps.accepts_governance_handles and caps.subscription_billed
    assert not caps.supports_structured_output
    assert provider.default_model() in provider.list_models()
    assert provider.accepts_model("claude-sonnet-5[1m]") and not provider.accepts_model("gpt-5")
    assert _text_only_capability().profile == "inert"


def test_claude_code_strips_a_metered_key_from_worker_options() -> None:
    from types import SimpleNamespace

    from scigent.model.providers.claude_code import _strip_worker_api_key

    opts = SimpleNamespace(env={"ANTHROPIC_API_KEY": "sk-x", "PATH": "p"})
    assert _strip_worker_api_key(opts).env == {"ANTHROPIC_API_KEY": "", "PATH": "p"}


def test_claude_code_keeps_the_key_under_api_key_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from scigent.model.providers.claude_code import _strip_worker_api_key

    monkeypatch.setenv("SCIGENT_CLAUDE_CLI_AUTH", "api_key")
    opts = SimpleNamespace(env={"ANTHROPIC_API_KEY": "sk-x"})
    assert _strip_worker_api_key(opts).env == {"ANTHROPIC_API_KEY": "sk-x"}


class _EnvelopeProvider(FakeProvider):
    """Returns one reply envelope on every send."""

    def send(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        return ProviderResponse(
            text="hi",
            billing="subscription",
            reply_envelopes=[{"kind": "result", "msg": "hi", "info": ["a.py"]}],
        )


def test_reply_schema_is_stripped_for_a_provider_without_the_flag(make_router) -> None:
    fake = FakeProvider(_GOVERNED)
    router = make_router(fake)
    _send(router, role="worker", capability=object(), extra={"reply_schema": {"type": "object"}, "keep": 1})
    call = fake.calls[0]
    assert "reply_schema" not in call["extra"] and call["extra"]["keep"] == 1


def test_reply_schema_is_kept_and_envelopes_copied_when_supported(make_router) -> None:
    from dataclasses import replace

    fake = _EnvelopeProvider(replace(_GOVERNED, supports_reply_schema=True))
    router = make_router(fake)
    schema = {"type": "object"}
    response = router.send(
        system="SYS",
        messages=[{"role": "user", "content": "q"}],
        role="worker",
        capability=object(),
        extra={"reply_schema": schema},
    )
    assert fake.calls[0]["extra"]["reply_schema"] == schema
    assert response.reply_envelopes == [{"kind": "result", "msg": "hi", "info": ["a.py"]}]


def test_model_response_reply_envelopes_default_empty(make_router) -> None:
    fake = FakeProvider(_BARE)
    router = make_router(fake)
    response = router.send(system="SYS", messages=[{"role": "user", "content": "q"}], role="reviewer")
    assert response.reply_envelopes == []


def test_claude_code_declares_reply_schema_support() -> None:
    from scigent.model.providers.claude_code import ClaudeCodeProvider

    assert ClaudeCodeProvider.capabilities.supports_reply_schema
    assert not ProviderCapabilities().supports_reply_schema


def test_claude_code_never_extends_haiku_context() -> None:
    from scigent.model.providers.claude_code import (
        _CLAUDE_CODE_EXTENDED_WINDOW,
        _CLAUDE_CODE_STANDARD_WINDOW,
        ClaudeCodeProvider,
    )

    on = ClaudeCodeProvider(enable_1m_context=True)
    assert on.wire_model("haiku") == "haiku"
    assert on.wire_model("claude-haiku-4-5") == "claude-haiku-4-5"
    assert on.wire_model("claude-sonnet-5") == "claude-sonnet-5[1m]"
    assert on.context_window("haiku") == _CLAUDE_CODE_STANDARD_WINDOW
    assert on.context_window("claude-haiku-4-5[1m]") == _CLAUDE_CODE_STANDARD_WINDOW
    assert on.context_window("claude-sonnet-5") == _CLAUDE_CODE_EXTENDED_WINDOW
    off = ClaudeCodeProvider(enable_1m_context=False)
    assert off.wire_model("claude-sonnet-5") == "claude-sonnet-5"
    assert off.context_window("claude-sonnet-5[1m]") == _CLAUDE_CODE_EXTENDED_WINDOW
