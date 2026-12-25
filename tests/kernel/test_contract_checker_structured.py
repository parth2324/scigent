"""Contract checker: enforced structured output through the router contract (Ledger v2 follow-up).

The met/unmet call asks the router for ``structured=verdict_schema()``; the router picks the delivery
from the serving provider's capabilities (never its name): native ``response_format``, the enforced
``reply_schema`` (``output_format``) seam, or schema-in-prompt. No model calls: a real
``ModelRouter`` dispatches to a fake, no-network provider registered under a made-up name.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.kernel import contract_checker as cc
from scigent.model.providers import registry
from scigent.model.providers.base import ProviderCapabilities, ProviderClient, ProviderResponse
from scigent.model.router import ModelRouter

_PAYLOAD = {"units": [{"unit": 0, "criteria": [{"criterion": 0}, {"criterion": 1}]}]}
_SHAPE = [2]
_VERDICTS = {
    "verdicts": [
        {"unit": 0, "criterion": 0, "verdict": "met", "reason": "Shown by the tests."},
        {"unit": 0, "criterion": 1, "verdict": "unmet", "reason": "No evidence."},
    ]
}
_PARSED = {(0, 0): ("met", "Shown by the tests."), (0, 1): ("unmet", "No evidence.")}


class FakeProvider(ProviderClient):
    """Records every send and answers from a queue of ``ProviderResponse`` replies."""

    name = "fake_contract_prov"
    capabilities = ProviderCapabilities()

    def __init__(self, caps: ProviderCapabilities, *replies: ProviderResponse) -> None:
        self.capabilities = caps
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def list_models(self) -> tuple[str, ...]:
        return ("fake-small",)

    def accepts_model(self, model: str) -> bool:
        return model.startswith("fake-")

    def send(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        return self.replies.pop(0) if self.replies else ProviderResponse(text="")

    def pricing(self, model: str) -> dict[str, float]:
        return {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_create": 0.0}


@pytest.fixture
def make_router():
    made: list[str] = []

    def _make(provider: FakeProvider) -> ModelRouter:
        registry.register_provider(provider.name, lambda _cfg: provider)
        made.append(provider.name)
        cfg = ScigentConfig(telemetry_enabled=False).model_copy(update={"worker_provider": provider.name})
        return ModelRouter(cfg)

    yield _make
    for name in made:
        registry.unregister_provider(name)
    registry.set_active_worker_provider(registry.DEFAULT_PROVIDER)
    cc.shutdown_for_tests()


def _text(obj: Any) -> ProviderResponse:
    return ProviderResponse(text=json.dumps(obj), billing="subscription")


def _assert_prompt_path(call: dict[str, Any]) -> None:
    extra = call.get("extra") or {}
    assert "response_format" not in extra and "reply_schema" not in extra
    assert call["system"].startswith(cc.system_prompt())
    assert json.dumps(cc.verdict_schema(), sort_keys=True) in call["system"]


def test_enforced_output_format_path_for_a_reply_schema_capable_provider(make_router) -> None:
    fake = FakeProvider(
        ProviderCapabilities(supports_reply_schema=True),
        ProviderResponse(text="", structured_output=_VERDICTS, billing="subscription"),
    )
    router = make_router(fake)
    assert router.structured_mode("contract") == "output_format"

    assert cc._verdict_call(router, _PAYLOAD, _SHAPE) == _PARSED
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["extra"]["reply_schema"] == cc.verdict_schema()
    assert "response_format" not in call["extra"]
    assert call["system"] == cc.system_prompt()  # no schema-in-prompt instruction on the enforced path


def test_enforced_native_path_for_a_structured_output_capable_provider(make_router) -> None:
    fake = FakeProvider(ProviderCapabilities(supports_structured_output=True), _text(_VERDICTS))
    router = make_router(fake)
    assert router.structured_mode("contract") == "native"

    assert cc._verdict_call(router, _PAYLOAD, _SHAPE) == _PARSED
    call = fake.calls[0]
    assert call["extra"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "structured_output", "schema": cc.verdict_schema()},
    }
    assert "reply_schema" not in call["extra"] and call["system"] == cc.system_prompt()


def test_schema_in_prompt_fallback_for_a_non_capable_provider(make_router) -> None:
    fake = FakeProvider(ProviderCapabilities(), _text(_VERDICTS))
    router = make_router(fake)
    assert router.structured_mode("contract") == "prompt"

    assert cc._verdict_call(router, _PAYLOAD, _SHAPE) == _PARSED
    assert len(fake.calls) == 1
    _assert_prompt_path(fake.calls[0])


def test_malformed_fallback_reply_raises_without_a_second_call(make_router) -> None:
    """A bad schema-in-prompt reply raises into the checker's retry-then-skip handling."""
    fake = FakeProvider(ProviderCapabilities(), ProviderResponse(text="Sure! Everything looks met."))
    router = make_router(fake)
    with pytest.raises(ValueError):
        cc._verdict_call(router, _PAYLOAD, _SHAPE)
    assert len(fake.calls) == 1


def test_fenced_or_wrapped_fallback_reply_is_still_parsed(make_router) -> None:
    fake = FakeProvider(
        ProviderCapabilities(), ProviderResponse(text=f"Here you go:\n```json\n{json.dumps(_VERDICTS)}\n```")
    )
    assert cc._verdict_call(make_router(fake), _PAYLOAD, _SHAPE) == _PARSED


def test_unusable_enforced_reply_is_re_asked_once_in_prompt_mode(make_router) -> None:
    fake = FakeProvider(
        ProviderCapabilities(supports_reply_schema=True),
        ProviderResponse(text="Done."),  # no validated object, no parseable text
        _text(_VERDICTS),
    )
    router = make_router(fake)
    before = cc.STATS["calls"]
    assert cc._verdict_call(router, _PAYLOAD, _SHAPE) == _PARSED
    assert len(fake.calls) == 2
    assert fake.calls[0]["extra"]["reply_schema"] == cc.verdict_schema()
    _assert_prompt_path(fake.calls[1])
    assert cc.STATS["calls"] == before + 1  # the re-ask is counted (the first call is counted by the caller)


def test_enforced_text_reply_is_used_without_a_re_ask(make_router) -> None:
    """A provider that puts the validated JSON in ``text`` (no ``structured_output``) still parses."""
    fake = FakeProvider(ProviderCapabilities(supports_reply_schema=True), _text(_VERDICTS))
    assert cc._verdict_call(make_router(fake), _PAYLOAD, _SHAPE) == _PARSED
    assert len(fake.calls) == 1


def test_both_replies_unusable_raises(make_router) -> None:
    fake = FakeProvider(
        ProviderCapabilities(supports_reply_schema=True),
        ProviderResponse(text="Done."),
        ProviderResponse(text='{"not": "verdicts"}'),
    )
    with pytest.raises(ValueError):
        cc._verdict_call(make_router(fake), _PAYLOAD, _SHAPE)
    assert len(fake.calls) == 2


def test_malformed_structured_object_entries_are_ignored(make_router) -> None:
    bad = {
        "verdicts": [
            {"unit": 0, "criterion": 0, "verdict": "MET", "reason": "ok"},
            {"unit": 0, "criterion": 9, "verdict": "met", "reason": "out of range"},
            {"unit": True, "criterion": 1, "verdict": "met", "reason": "bool index"},
            "junk",
            {"unit": 0, "criterion": 1, "verdict": "maybe", "reason": "x"},
        ]
    }
    fake = FakeProvider(
        ProviderCapabilities(supports_reply_schema=True), ProviderResponse(text="", structured_output=bad)
    )
    assert cc._verdict_call(make_router(fake), _PAYLOAD, _SHAPE) == {(0, 0): ("met", "ok"), (0, 1): ("unknown", "x")}


def test_router_copies_structured_output_and_mode(make_router) -> None:
    fake = FakeProvider(
        ProviderCapabilities(supports_reply_schema=True), ProviderResponse(text="", structured_output={"a": 1})
    )
    resp = make_router(fake).send(
        role="contract", system="S", messages=[{"role": "user", "content": "q"}], structured={"type": "object"}
    )
    assert resp.structured_mode == "output_format" and resp.structured_output == {"a": 1}


def test_router_forced_prompt_mode_and_plain_sends(make_router) -> None:
    fake = FakeProvider(
        ProviderCapabilities(supports_reply_schema=True),
        ProviderResponse(text="{}", structured_output={"a": 1}),
        ProviderResponse(text="plain", structured_output={"a": 1}),
    )
    router = make_router(fake)
    forced = router.send(
        role="contract",
        system="S",
        messages=[{"role": "user", "content": "q"}],
        structured={"type": "object"},
        structured_enforce=False,
    )
    assert forced.structured_mode == "prompt"
    assert "reply_schema" not in (fake.calls[0].get("extra") or {}) and '"type": "object"' in fake.calls[0]["system"]
    plain = router.send(role="contract", system="S", messages=[{"role": "user", "content": "q"}])
    assert plain.structured_mode == "" and plain.structured_output is None


def test_router_rejects_structured_combined_with_a_raw_schema_key(make_router) -> None:
    router = make_router(FakeProvider(ProviderCapabilities(supports_reply_schema=True)))
    with pytest.raises(ValueError, match="structured="):
        router.send(
            role="contract",
            system="S",
            messages=[{"role": "user", "content": "q"}],
            structured={"type": "object"},
            extra={"reply_schema": {"type": "object"}},
        )


def test_contract_role_on_the_subscription_provider_never_gets_1m() -> None:
    """Haiku (the contract role's default) has no 1M window: no ``[1m]`` even with 1M enabled."""
    router = ModelRouter(ScigentConfig(telemetry_enabled=False, enable_1m_context=True))
    provider, model = router.resolve("contract")
    assert "haiku" in model.lower() and "[1m]" not in model
    assert "[1m]" not in provider.wire_model(model)
