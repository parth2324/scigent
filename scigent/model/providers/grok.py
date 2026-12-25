"""Grok (xAI) provider — the OpenAI wire protocol pointed at ``api.x.ai``.

OPT-IN ONLY, and capped exactly like its base: registered but never a default, reached by a text
role only when the user names it in ``config.role_providers`` AND exports its key
(``config.xai_key_env``). Text roles only (the router refuses it as the worker), no effort knob;
the conversation-affinity header and the long-context pricing tier are private internals.

xAI serves an OpenAI-compatible ``chat.completions`` surface, so this is deliberately a thin
subclass of :class:`~scigent.model.providers.openai.OpenAIProvider` rather than a fourth from-scratch
provider. Everything that makes a provider hard — Anthropic↔OpenAI message translation, the
``tool_calls`` shape the kernel's ``_invoke_tool`` loop consumes, JSON-schema sanitising, streaming
delta accumulation, the escalating-timeout retry — is inherited unchanged and therefore cannot
drift from the OpenAI path.

Exactly five things differ, and each is here for a reason:

``name``
    Cost and telemetry attribution key on ``provider.name``. Inheriting ``"openai"`` would file
    every Grok dollar under the OpenAI budget and make an A/B against Opus 5 unreadable.
``_ensure_client``
    Different host, different credential. xAI is a separate account — reusing ``OPENAI_API_KEY``
    against ``api.x.ai`` would ship an OpenAI credential to a third party.
``_timeout_schedule_s``
    The inherited default (45/90/128s) was tuned for the reviewer's stall behaviour on
    ``gpt-5.6-sol``. The worker role generates for far longer, so a 45s first rung would abandon
    healthy turns and pay for them twice on retry.
``pricing``
    Falls back to ``grok-4.6`` rather than ``gpt-5.6-sol``, so an unrecognised xAI model reports a
    plausible xAI rate instead of an OpenAI one.
``_affinity_headers``
    xAI stores prompt-cache entries PER SERVER, so a session whose turns land on different servers
    recomputes a prefix that is already cached elsewhere. ``x-grok-conv-id`` pins them to one.

What is NOT carried over from the Anthropic path, and is a real cost of running here:

* **No stream abort.** ``supports_stream_abort`` stays ``False`` (SOFT-3118 is Anthropic-only), so
  a mid-generation stop cannot cut the stream. The router still threads ``session_id`` here — for
  cache affinity, under the separate ``supports_session_affinity`` flag — but nothing registers the
  in-flight stream, which is what an abort would need.
* **No explicit prompt-cache placement.** The Anthropic provider places cache breakpoints
  deliberately (``_apply_cache_breakpoints``); xAI caches implicitly, so we do not control WHERE the
  prefix is cut — only that the request reaches the server holding it. History is append-only
  between compressions; each compression replaces the prefix, causing a one-time full-prefix
  recompute that re-caches it on the pinned server. ``cached_prompt_text_token_price`` still applies.
"""

from __future__ import annotations

from typing import Any

import httpx
import openai

from scigent.model.cost import usage_to_usd
from scigent.model.providers.base import ProviderResponse
from scigent.model.providers.openai import _OPENAI_CONNECT_TIMEOUT_S, OpenAIProvider

#: xAI's OpenAI-compatible base URL. The ``/v1`` suffix is part of the base — the SDK appends
#: ``/chat/completions`` to it.
XAI_BASE_URL = "https://api.x.ai/v1"

#: Per-attempt read-timeout schedule (seconds), sized for WORKER-length generations rather than the
#: reviewer's short structured calls. The inherited OpenAI rungs (45/90/128) exist to cut a known
#: ``gpt-5.6-sol`` stall fast; applied to a worker turn that legitimately reasons for a minute-plus
#: they would abort a healthy call and re-run it, paying twice. Connect stays fast — a stalled READ
#: is the hazard, not dialing.
_GROK_TIMEOUT_SCHEDULE_S: tuple[float, ...] = (120.0, 240.0, 360.0)

#: Per-1M-token USD base rates (https://docs.x.ai/docs/models, fetched 2026-08). Provider-owned:
#: the shared ``pricing.json`` carries only the subscription-path and embedding rows. Unlike current
#: Anthropic models, xAI still charges a long-context premium — every rate doubles when
#: ``input_tokens + cache_read_tokens`` exceeds :data:`_LONG_CONTEXT_PROMPT_TOKENS` — so this provider
#: reports each response's cost itself (``raw["total_cost_usd"]``, which the router honours).
#: ``cache_create`` is 0.0 because xAI caching is implicit (no write premium).
_GROK_PRICING: dict[str, dict[str, float]] = {
    "grok-4.6": {"input": 2.0, "output": 6.0, "cache_read": 0.5, "cache_create": 0.0},
    "grok-4.5": {"input": 2.0, "output": 6.0, "cache_read": 0.3, "cache_create": 0.0},
    "grok-4.3": {"input": 1.25, "output": 2.50, "cache_read": 0.2, "cache_create": 0.0},
    "grok-build-0.1": {"input": 1.0, "output": 2.0, "cache_read": 0.2, "cache_create": 0.0},
    "grok-4.20-0309-reasoning": {"input": 1.25, "output": 2.50, "cache_read": 0.2, "cache_create": 0.0},
    "grok-4.20-0309-non-reasoning": {"input": 1.25, "output": 2.50, "cache_read": 0.2, "cache_create": 0.0},
}
_GROK_DEFAULT_PRICING_MODEL = "grok-4.6"
_LONG_CONTEXT_PROMPT_TOKENS = 200_000

#: The models this provider offers in the picker vocabulary, strongest first.
_GROK_MODELS: tuple[str, ...] = ("grok-4.6", "grok-4.5", "grok-4.3")

#: Models that cannot be served through this provider at all: xAI rejects them on the
#: chat.completions surface ("Multi Agent requests are not allowed on chat completions").
#: ``is_servable`` rejects them, so the router substitutes the provider default instead of a 400 per call.
UNSUPPORTED_MODEL_PREFIXES: tuple[str, ...] = ("grok-4.20-multi-agent",)


#: Context window per xAI model (https://docs.x.ai/docs/models). These are NOT the Anthropic
#: windows: ``config.enable_1m_context`` is an Anthropic beta header flag and says nothing about
#: xAI, so a Grok-served role must size its budget from here or it will overrun the
#: provider's window long before compaction fires. Unknown models get the smallest shipped window —
#: under-compressing is a wedged session, over-compressing is only a lost turn of context.
_CONTEXT_WINDOW_TOKENS: dict[str, int] = {
    "grok-4.6": 500_000,
    "grok-4.5": 500_000,
    "grok-4.3": 1_000_000,
    "grok-build-0.1": 256_000,
    "grok-4.20-0309-reasoning": 256_000,
    "grok-4.20-0309-non-reasoning": 256_000,
}
_SMALLEST_KNOWN_WINDOW = min(_CONTEXT_WINDOW_TOKENS.values())


def context_window_tokens(model: str) -> int:
    """Context window for an xAI ``model``; the smallest known window when unrecognised."""
    return _CONTEXT_WINDOW_TOKENS.get(model, _SMALLEST_KNOWN_WINDOW)


def is_servable(model: str) -> bool:
    """Whether ``model`` can be driven through the OpenAI-compatible chat.completions surface.

    Deliberately a shape check, not an allowlist: xAI ships new model ids faster than this table,
    and an allowlist would reject a valid future model. So it catches only what is *provably*
    wrong — an empty id, a non-xAI id (e.g. an Anthropic id pasted into the wrong knob), and the
    multi-agent family that this surface cannot serve at all. A plausible-but-nonexistent id such
    as ``grok-4.7`` still passes here and fails at the API.
    """
    normalised = model.strip().lower()
    if not normalised or not normalised.startswith("grok"):
        return False
    return not normalised.startswith(UNSUPPORTED_MODEL_PREFIXES)


#: The header xAI reads to route a conversation's requests back to the server holding its cached
#: prefix ("cache entries are stored per-server, this maximizes your cache hit rate" — the
#: chat.completions equivalent of the Responses API's ``prompt_cache_key``).
CONV_ID_HEADER = "x-grok-conv-id"


class GrokProvider(OpenAIProvider):
    name = "grok"
    supports_thinking = True  # grok-4.x reports reasoning_tokens in completion_tokens_details
    supports_session_affinity = True  # ...and uses the session id as the cache-routing key, below
    default_key_env = "XAI_API_KEY"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        key_env: str | None = None,
        timeout_schedule_s: tuple[float, ...] | None = None,
        base_url: str = XAI_BASE_URL,
    ) -> None:
        super().__init__(
            api_key=api_key, key_env=key_env, timeout_schedule_s=timeout_schedule_s or _GROK_TIMEOUT_SCHEDULE_S
        )
        self._base_url = base_url

    # ---- provider contract: vocabulary ----
    def list_models(self) -> tuple[str, ...]:
        return _GROK_MODELS

    def accepts_model(self, model: str) -> bool:
        return is_servable(model)

    def max_output_tokens(self, model: str) -> int | None:
        return None

    def context_window(self, model: str) -> int:
        return context_window_tokens(model)

    def _ensure_client(self) -> openai.OpenAI:
        if self._client is None:
            key = self._resolve_key()
            # Mirrors OpenAIProvider: base client carries the LAST (largest) rung; per-attempt
            # timeouts are applied in the inherited send() via with_options, and max_retries=0
            # because that send() owns the escalating retry itself.
            timeout = httpx.Timeout(self._timeout_schedule_s[-1], connect=_OPENAI_CONNECT_TIMEOUT_S)
            self._client = openai.OpenAI(
                api_key=key,
                base_url=self._base_url,
                timeout=timeout,
                max_retries=0,
            )
        return self._client

    def _affinity_headers(self, session_id: str | None) -> dict[str, str] | None:
        """Pin this session's requests to one xAI server so its cached prefix is reachable.

        xAI's cache is automatic and exact-prefix — it matches from the START of the messages array
        and holds everything up to and including the last tool result — but the entries live on the
        server that computed them. Without this header the load balancer is free to move each turn
        somewhere new, and a session that appends correctly still re-pays for its whole prefix.

        Keyed on ``session_id`` because that is exactly the scope over which our history is
        append-only between compressions: every turn and every tool-loop iteration of one session
        extends one prefix. Each compression replaces earlier history, causing a one-time
        full-prefix recompute that re-caches the new prefix on the pinned server. A delegated child
        (its own session) has a genuinely different prefix and would gain nothing but contention
        from sharing the parent's server. ``None`` sends no header at all — an empty value is a
        malformed header, not a neutral one, and pinning every anonymous call to a single server is
        worse than pinning none of them.

        Not a guarantee: xAI evicts under memory pressure and may still reroute. ``cached_tokens``
        (already carved out of ``input_tokens`` in ``_parse_response``) is the measurement.
        """
        return {CONV_ID_HEADER: session_id} if session_id else None

    def send(self, **kwargs: Any) -> ProviderResponse:
        response = super().send(**kwargs)
        return _with_reported_cost(response, self.pricing(kwargs["model"]))

    def pricing(self, model: str) -> dict[str, float]:
        """Immutable base rates for ``model`` (a fresh dict); unknown xAI ids get grok-4.6's rate."""
        return dict(_GROK_PRICING.get(model) or _GROK_PRICING[_GROK_DEFAULT_PRICING_MODEL])


def _with_reported_cost(response: ProviderResponse, base_rates: dict[str, float]) -> ProviderResponse:
    """``response`` carrying its USD cost in ``raw["total_cost_usd"]``, long-context tier applied.

    Cached prompt tokens are carved out of ``input_tokens`` by the shared OpenAI parser, so both
    buckets are recombined to select the tier. A zero-cost response is left as is (the router then
    computes $0 from usage itself).
    """
    usage = response.usage
    rates = base_rates
    if usage.input_tokens + usage.cache_read_tokens > _LONG_CONTEXT_PROMPT_TOKENS:
        rates = {bucket: rate * 2 for bucket, rate in base_rates.items()}
    usd = usage_to_usd(usage, rates)
    if usd <= 0:
        return response
    return response.model_copy(update={"raw": {**(response.raw or {}), "total_cost_usd": usd}})
