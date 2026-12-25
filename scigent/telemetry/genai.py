"""Shared GenAI telemetry primitives (obs2c, SOFT-1826).

The vendor-neutral seam is the obs0 ``Span`` model; the OTLP sink (obs2c,
:mod:`scigent.telemetry.otel_sink`) maps that model onto a backend and the JSONL logger reports the
same bodies. This module holds the backend-neutral mappings — the provider-name map, the agent
span's display name, the input-token normalization, body bounding and body redaction — so they
have a single source of truth; each sink still owns its backend-specific span lifecycle.
"""

from __future__ import annotations

import json
from typing import Any

# SCIGENT provider name → OTel provider value. The worker runs Claude through the Claude
# Code SDK, but the underlying model is still Anthropic's, so both map to ``anthropic``.
MODEL_PROVIDER: dict[str, str] = {
    "anthropic": "anthropic",
    "claude_code": "anthropic",
    "openai": "openai",
}

# The root turn span's display name across both backends.
AGENT_SPAN_NAME = "scigent-kernel"


def normalized_input_tokens(usage: dict[str, int] | None) -> int | None:
    """The TOTAL prompt-token count from a router usage dict, or ``None`` when usage is empty.

    SCIGENT's raw ``input`` is **non-cached only**; the normalized total prompt is
    ``input + cache_read + cache_create`` — the standard normalization for Anthropic usage (what
    OTel GenAI backends expect). Shipping the raw ``input`` verbatim would under-report input (and any token-derived cost)
    on cache-heavy turns, which are most worker turns.

    Parameters
    ----------
    usage
        Router usage dict with keys ``input`` / ``output`` / ``cache_read`` / ``cache_create``
        (any subset). Falsy ⇒ ``None``.
    """
    if not usage:
        return None
    return (usage.get("input") or 0) + (usage.get("cache_read") or 0) + (usage.get("cache_create") or 0)


# A reporting body must NEVER carry a full base64 image. An Anthropic image block's ``source.data``
# is multiple MB (a rendered PDF page / photo), which blows trace backends' per-value size limits
# (a backend may drop the WHOLE value) and bloats the local JSONL. Reduce any base64 image payload to a tiny prefix+suffix marker before it is serialized
# into a span/body; text and structure are preserved so the conversation still reads (SOFT-2139).
_IMG_DATA_PREFIX, _IMG_DATA_SUFFIX = 48, 16


def bound_media(obj: Any) -> Any:
    """Return a copy of Anthropic content with base64 image ``source.data`` shrunk to a small
    ``<prefix…N chars elided…suffix>`` marker. Recurses through nested ``content`` (a ``tool_result``
    block carries its own content list, where ``view_as_image`` image blocks live). Non-image
    structure is untouched; never raises (a bounding failure must not break telemetry)."""
    try:
        if isinstance(obj, list):
            return [bound_media(b) for b in obj]
        if isinstance(obj, dict):
            src = obj.get("source")
            if obj.get("type") == "image" and isinstance(src, dict) and isinstance(src.get("data"), str):
                d = src["data"]
                if len(d) > _IMG_DATA_PREFIX + _IMG_DATA_SUFFIX + 16:
                    marker = f"{d[:_IMG_DATA_PREFIX]}…[{len(d)} b64 chars elided]…{d[-_IMG_DATA_SUFFIX:]}"
                    return {**obj, "source": {**src, "data": marker}}
                return obj
            if isinstance(obj.get("content"), (list, dict)):
                return {**obj, "content": bound_media(obj["content"])}
            return obj
        return obj
    except Exception:  # noqa: BLE001 — telemetry bounding must never raise
        return obj


def flatten_content(content: Any) -> str:
    """Flatten Anthropic-format message content (str OR a list of blocks) to a single string.

    A plain string passes through. For a block list, a ``type == "text"`` block contributes its
    ``text``; any other block (tool_use, tool_result, image, …) is rendered via ``json.dumps`` so
    nothing is silently dropped — but base64 image payloads are first shrunk by :func:`bound_media`
    so a rendered-image block can't blow a span past the 5 MB reporting limit. Non-dict blocks are
    stringified defensively. Anything else falls back to ``str`` so this never raises.
    """
    if content is None:  # a message dict missing "content" — empty, not the literal "None"
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                else:
                    parts.append(json.dumps(bound_media(block), default=str))
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return str(content)


def redact_body(text: str | None, *, identity: Any = None) -> tuple[str, list[str]]:
    """Redact secrets in *text*, returning ``(cleaned, fired_finding_ids)``.

    Every body captured by a sink leaves the process, so it MUST pass through this first. The
    import is lazy (mirrors ``logger.py``): ``redact → content_guard`` pulls
    in the kernel package init, which would cycle at module-load time. ``redact_secrets`` is
    fail-closed and never raises.

    ``identity`` (SOFT-1836): the router's identity denylist — a duck-typed producer exposing
    ``.entries`` of SCIGENT's OWN live secret literals (incl. the shapeless ``CLAUDE_CODE_OAUTH_TOKEN``
    + encoded forms). Threaded through to ``redact_secrets`` so the OTLP sink scrubs SCIGENT's own
    secrets by exact value before off-box egress — the parity that keeps the off-box sink no weaker
    than the first-party JSONL sink. ``None`` ⇒ the shape + keyword-anchored layers only
    (identity is a no-op), which is what an OtelSink built without a denylist falls back to.
    """
    from scigent.telemetry.redact import redact_secrets  # lazy — avoid the kernel import cycle

    r = redact_secrets(text or "", identity=identity)
    return r.cleaned, [f.finding_id for f in r.findings]
