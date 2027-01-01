"""USD cost calculation from provider usage + pricing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from scigent.model.providers.base import ProviderUsage
from scigent.model.providers.model_catalog import family_lookup, resolve_model

_PRICING_FILE = Path(__file__).parent / "pricing.json"

ZERO_PRICING: dict[str, float] = {
    "input": 0.0,
    "output": 0.0,
    "cache_read": 0.0,
    "cache_create": 0.0,
    "cache_create_1h": 0.0,
}

# Anthropic deliberately has no long-context pricing tier here. Its
# 1M-context beta (context-1m-2025-08-07) once charged a >200K-token surcharge,
# but that premium was retired on 2026-03-13 when the 1M window went GA for
# Claude 4.6+ models — every context size now bills at the flat standard rate.
# Callers pass the bare model id; the ``[1m]`` suffix (which still requests the
# extended *window*) is stripped by the provider before it reaches pricing.


@lru_cache(maxsize=1)
def _load_pricing() -> dict[str, dict[str, float]]:
    with _PRICING_FILE.open() as f:
        data = json.load(f)
    # Strip metadata keys (leading "_") and per-entry "_comment" strings so callers
    # always receive clean ``{str: float}`` pricing dicts.
    result: dict[str, dict[str, float]] = {}
    for k, v in data.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict):
            result[k] = {ek: ev for ek, ev in v.items() if not ek.startswith("_")}
    return result


def _dated_alias(pricing: Mapping[str, dict[str, float]], model: str) -> dict[str, float] | None:
    """An undated id (``claude-haiku-4-5``, as the Claude Code CLI reports it) resolves to its
    UNIQUE dated snapshot entry (``claude-haiku-4-5-20251001``); ambiguous or absent -> ``None``."""
    dated = [k for k in pricing if k.startswith(model + "-") and k[len(model) + 1 :].isdigit() and len(k) - len(model) == 9]
    return pricing[dated[0]] if len(dated) == 1 else None


def get_model_pricing(model: str, fallback: str | None = None) -> dict[str, float]:
    """Return per-1M-token pricing for ``model``.

    Parameters
    ----------
    model:
        Model id or Claude Code CLI alias (resolved through ``model_catalog``).  A
        ``[1m]`` suffix selects the extended context *window*, not a rate.
    fallback:
        Secondary lookup key when ``model`` is not found.  If neither is found,
        returns ``ZERO_PRICING``.

    Returns
    -------
    dict[str, float]
        ``{input, output, cache_read, cache_create, cache_create_1h?}`` per-1M-token rates.
        Anthropic entries carry ``cache_create_1h`` (2× base input). Other providers omit it.
    """
    pricing = _load_pricing()
    model = resolve_model(model)
    result = pricing.get(model) or _dated_alias(pricing, model) or family_lookup(pricing, model)
    if result:
        return result
    if fallback is not None:
        return pricing.get(fallback, ZERO_PRICING)
    return ZERO_PRICING


def apply_usage_pricing_tiers(
    provider: str,
    usage: ProviderUsage,
    pricing: Mapping[str, float],
) -> dict[str, float]:
    """Return rates adjusted for usage-dependent provider pricing.

    The seam for a provider whose rate depends on the size of one call. No registered provider has
    such a tier today, so this returns the base rates unchanged. Always a fresh dict, so a caller
    that adjusts the result can never mutate the cached base-rate table used by later calls.
    """
    del provider, usage
    return dict(pricing)


def usage_to_usd(usage: ProviderUsage, pricing: dict[str, float]) -> float:
    """Convert ``ProviderUsage`` to USD using per-1M-token rates.

    Parameters
    ----------
    usage:
        Token counts from the provider response.
    pricing:
        Per-1M-token rate dict (``input``, ``output``, ``cache_read``,
        ``cache_create``, optional ``cache_create_1h``).  Obtain via
        :func:`get_model_pricing`.
    """
    scale = 1_000_000
    one_h = max(0, getattr(usage, "cache_create_1h_tokens", 0) or 0)
    five_m = max(0, usage.cache_create_tokens - one_h)
    rate_1h = pricing.get("cache_create_1h")
    if not rate_1h and one_h:
        # Fail closed: a 1h write with no table row still bills at 2× input, never 0.
        rate_1h = 2.0 * pricing.get("input", 0)
    return (
        usage.input_tokens * pricing.get("input", 0) / scale
        + usage.output_tokens * pricing.get("output", 0) / scale
        + usage.cache_read_tokens * pricing.get("cache_read", 0) / scale
        + five_m * pricing.get("cache_create", 0) / scale
        + one_h * (rate_1h or 0) / scale
    )


# Claude Code ``ResultMessage.model_usage`` (camelCase, passed through verbatim from the CLI's
# ``modelUsage``) is CUMULATIVE over an SDK session, across ``--resume`` processes and across
# queries on one client (claude_process_internals.md §4 "Token accounting"). These two helpers
# turn two snapshots into one turn's share without knowing the provider.
_MODEL_USAGE_FIELDS: tuple[str, ...] = (
    "inputTokens",
    "outputTokens",
    "cacheReadInputTokens",
    "cacheCreationInputTokens",
    "webSearchRequests",
    "costUSD",
)


def model_usage_delta(
    current: Mapping[str, Mapping[str, float]] | None,
    previous: Mapping[str, Mapping[str, float]] | None,
) -> dict[str, dict[str, float]]:
    """Per-model ``current - previous`` of cumulative ``model_usage`` snapshots.

    A model absent from ``previous`` counts from zero. A field that went DOWN (the CLI reset its
    cumulative state, e.g. after compaction) contributes its current value, never a negative.
    Models whose delta is all-zero are dropped.
    """
    out: dict[str, dict[str, float]] = {}
    for model, cur in (current or {}).items():
        if not isinstance(cur, Mapping):
            continue
        prev = (previous or {}).get(model)
        if not isinstance(prev, Mapping):
            prev = {}
        delta: dict[str, float] = {}
        for key in _MODEL_USAGE_FIELDS:
            c = cur.get(key) or 0
            p = prev.get(key) or 0
            d = c - p if c >= p else c
            if d:
                delta[key] = d
        if delta:
            out[model] = delta
    return out


def model_usage_to_provider_usage(model_usage: Mapping[str, Mapping[str, float]] | None) -> ProviderUsage:
    """Sum a (delta) ``model_usage`` mapping across models into a :class:`ProviderUsage`."""
    totals = dict.fromkeys(("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"), 0)
    for entry in (model_usage or {}).values():
        if isinstance(entry, Mapping):
            for key in totals:
                totals[key] += int(entry.get(key) or 0)
    return ProviderUsage(
        input_tokens=totals["inputTokens"],
        output_tokens=totals["outputTokens"],
        cache_read_tokens=totals["cacheReadInputTokens"],
        cache_create_tokens=totals["cacheCreationInputTokens"],
    )
