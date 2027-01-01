"""Anthropic provider — opt-in metered API, capped to what the subscription path offers.

Registered with the provider registry but never a default, and no role selects it. It declares
:data:`~scigent.model.providers.base.API_TEXT_ROLE_CAPABILITIES`: text roles only (never the worker,
which the router refuses), the same models and context windows the subscription path serves, no
effort knob, and no caller ``extra`` / ``tools`` reach the wire. Cache placement and the 1M beta
header are private internals.

Caching is applied at four boundaries: the last system block (which also covers
tools via Anthropic's render order `tools → system → messages`, TTL 1h) plus a
rolling window over the last 3 non-system messages (5-minute default TTL). Each
turn's last message becomes the next turn's penultimate cached prefix, so
multi-turn calls read from prior turns instead of being rewritten every turn.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import anthropic
from pydantic import ValidationError

from scigent.model.cost import get_model_pricing
from scigent.model.inflight import (
    StreamAborted,
    register_stream,
    stream_aborted,
    unregister_stream,
)
from scigent.model.providers import model_catalog
from scigent.model.providers.base import (
    API_TEXT_ROLE_CAPABILITIES,
    ProviderClient,
    ProviderResponse,
    ProviderUsage,
    StreamCallback,
    ThinkingCallback,
    ToolProgressCallback,
    missing_api_key_problem,
    require_api_key,
    wire_bare_model,
)

_CONTEXT_1M_BETA = "context-1m-2025-08-07"

# Capability cap: the same model vocabulary, output budget and windows as the subscription provider.
_ANTHROPIC_MODELS: tuple[str, ...] = ("claude-opus-5", "claude-sonnet-5")
_ANTHROPIC_MAX_OUTPUT_TOKENS = 64_000
_ANTHROPIC_STANDARD_WINDOW = 200_000
_ANTHROPIC_EXTENDED_WINDOW = 1_000_000

logger = logging.getLogger(__name__)

# Anthropic cache_control: omit ``ttl`` for the 5-minute default; ``ttl="1h"`` is GA
# (no beta header). 1h writes cost 2× base input vs 1.25× for 5m, so only the static
# tools+system prefix (BP1) uses 1h — rolling message breakpoints stay 5m.
_CACHE_TTL_1H = "1h"

_CACHE_MISS_COUNT = 0
_last_call_mono: dict[str, float] = {}

# What the thinking rail streams for a REDACTED thinking block (SOFT-3017). The API emits these on
# its safety path: the block carries only an encrypted ``data`` field and no deltas at all, so there
# is no prose to forward. Streaming nothing would be indistinguishable from the dead air this rail
# exists to remove, and the ciphertext is not readable — so one fixed, honest notice stands in.
REDACTED_THINKING_NOTICE = "[thinking redacted]"
# Second and later notices in one call carry a leading break so they read as distinct withheld blocks.
_NOTICE_SEP = f"\n\n{REDACTED_THINKING_NOTICE}"


def _emit(callback: Callable[[str], None] | None, chunk: str) -> None:
    """Hand one chunk to a stream/thinking callback. Empty chunk or absent callback: no-op.

    Swallows subscriber exceptions for the same reason ``Callbacks`` does at the kernel boundary —
    a broken consumer must never take the model call down with it — and centralises the guard so the
    two rails in :meth:`AnthropicProvider._send_streaming` can never drift on it.
    """
    if callback is None or not chunk:
        return
    try:
        callback(chunk)
    except Exception:  # noqa: BLE001 — never break the kernel from a callback
        pass


def _snapshot_text(stream: Any) -> str:
    """Text the SDK had accumulated when an aborted stream died. ``""`` when there is none.

    ``MessageStream`` keeps a running ``Message`` snapshot as it decodes events, so an aborted stream
    still knows what it received — the abort discards the RESPONSE, not the bytes. Nothing depends on
    this (the deltas were already forwarded to the callbacks as they arrived); it rides
    :class:`StreamAborted` so a consumer that did not subscribe can still see the partial answer.
    Fully guarded: the snapshot is an SDK internal reached through an asserting property, and a stop
    must never fail because introspecting it did.
    """
    try:
        snapshot = stream.current_message_snapshot
        return "".join(block.text for block in snapshot.content if getattr(block, "type", None) == "text")
    except Exception:  # noqa: BLE001 — best-effort diagnostics on the stop path
        return ""


def _strip_bracket_suffix(model: str) -> tuple[str, bool]:
    """Strip a ``[1m]`` suffix; return (model_id, enable_1m_via_header)."""
    if "[" in model and "]" in model:
        base, _, suffix = model.partition("[")
        return base, suffix.startswith("1m")
    return model, False


def _cache_control(*, ttl: str | None = None) -> dict[str, str]:
    """Fresh ``cache_control`` marker. Omit ``ttl`` for Anthropic's 5-minute default."""
    marker: dict[str, str] = {"type": "ephemeral"}
    if ttl is not None:
        marker["ttl"] = ttl
    return marker


def _as_token_count(value: Any) -> int | None:
    """Coerce a usage field to a non-negative int; ``None`` if it is not a number.

    Rejects bool (a subclass of int) so a stray ``True`` cannot become 1 token.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        try:
            return max(0, int(value))
        except (OverflowError, ValueError):
            return None
    return None


def _usage_field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _split_cache_create(usage: Any) -> tuple[int, int]:
    """Return ``(five_m_tokens, one_h_tokens)`` from an Anthropic usage object.

    The API reports both the aggregate ``cache_creation_input_tokens`` and a
    per-TTL breakdown on ``usage.cache_creation`` (``ephemeral_5m_input_tokens``
    / ``ephemeral_1h_input_tokens``). Mixed-TTL requests cannot be billed from
    the aggregate alone. When the split is missing, fail closed: attribute the
    whole write to 1h so the ledger never under-reports.
    """
    total = _as_token_count(_usage_field(usage, "cache_creation_input_tokens")) or 0
    creation = _usage_field(usage, "cache_creation")
    five_m = _as_token_count(_usage_field(creation, "ephemeral_5m_input_tokens"))
    one_h = _as_token_count(_usage_field(creation, "ephemeral_1h_input_tokens"))
    if five_m is None and one_h is None:
        return (0, total)
    five_m = five_m or 0
    one_h = one_h or 0
    if five_m + one_h == 0 and total:
        return (0, total)
    return (five_m, one_h)


def _reset_cache_interval_for_tests() -> None:
    """Clear process-local miss accounting. Test-only hatch."""
    global _CACHE_MISS_COUNT
    _CACHE_MISS_COUNT = 0
    _last_call_mono.clear()


def _note_cache_interval(session_id: str | None, cache_read: int) -> float | None:
    """Record the inter-call gap for ``session_id`` and count a full cache miss.

    Returns the gap in seconds (``None`` on the first call of a session, or when
    no session id is supplied). A miss with a known gap is logged so TTL expiry
    is distinguishable from a prefix change in operations, not only in forensics.
    """
    global _CACHE_MISS_COUNT
    now = time.monotonic()
    gap: float | None = None
    if session_id:
        prev = _last_call_mono.get(session_id)
        if prev is not None:
            gap = now - prev
        _last_call_mono[session_id] = now
    if cache_read == 0:
        _CACHE_MISS_COUNT += 1
        if gap is not None:
            logger.info("anthropic cache miss session=%s gap_s=%.1f", session_id, gap)
    return gap


def _text_chars(content: str | list[dict[str, Any]] | None) -> int:
    """Total text-content characters in an Anthropic message ``content``.

    Counts ``len(text)`` for string content, or the summed ``text`` across
    ``type:"text"`` blocks for list content. Non-text blocks (tool_use,
    tool_result, image, document, etc.) contribute zero. Structural overhead
    that Anthropic adds for role markers/content delimiters is NOT counted —
    a per-call ratio at attribution time corrects for it to first order.
    """
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    return 0


def _apply_cache_breakpoints(
    system: str | list[dict[str, Any]],
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, int, int]]]:
    """Pure-Hermes "system_and_3" cache breakpoint placement: 4 breakpoints total.

    BP1: last `system` block, ``ttl="1h"``. Anthropic's render order is
        `tools → system → messages`, so this slot covers `tools + system`
        as one cached unit — no separate tools breakpoint needed when tool
        definitions are stable across calls. The 1h TTL is here because the
        prefix is session-static and SCIGENT's tool calls regularly exceed the
        5-minute default (SOFT-3385).
    BP2..BP4: last 3 non-system messages (rolling window), 5-minute default
        TTL. Each turn's last message becomes the next turn's penultimate
        cached prefix. These rewrite every turn, so a 1h write premium would
        be pure loss. Mixed-TTL order is legal: longer TTL (BP1) precedes
        shorter TTL (rolling).

    Returns ``(system_blocks, messages, breakpoints)`` where each breakpoint is
    a 3-tuple ``(label, chars, msg_num)``:

    - ``label``: ``"system"``, ``"msg_-3"``, ``"msg_-2"``, or ``"msg_-1"`` —
      kept for telemetry display.
    - ``chars``: cumulative character count through the block carrying the
      marker. Captured at placement so ``send()`` doesn't re-walk the prefix.
    - ``msg_num``: 0 for the system BP; otherwise the count of non-system
      messages rendered through this BP (a rolling-window msg_-1 at the end
      of a 5-message conversation has msg_num=5; msg_-3 has msg_num=3).
      Used directly by ``_attribute_breakpoint_hits`` to compute per-BP
      tolerance — no label parsing or separate count needed.
    """
    breakpoints: list[tuple[str, int, int]] = []

    # ----- System breakpoint (BP1, 1h TTL) -----
    if isinstance(system, str):
        system_blocks = [{"type": "text", "text": system, "cache_control": _cache_control(ttl=_CACHE_TTL_1H)}]
    else:
        system_blocks = list(system)
        if system_blocks:
            last = dict(system_blocks[-1])
            last["cache_control"] = _cache_control(ttl=_CACHE_TTL_1H)
            system_blocks[-1] = last
    sys_chars = _text_chars(system_blocks)
    if system_blocks:
        breakpoints.append(("system", sys_chars, 0))

    # ----- Rolling window over last 3 non-system messages (BP2..BP4) -----
    # Walk back from the end to find the last 3 non-system message indices and
    # the total count of non-system messages (used to derive msg_num per BP).
    out_msgs = [{"role": m["role"], "content": m["content"]} for m in messages]
    target_indices: list[int] = []
    for i in range(len(out_msgs) - 1, -1, -1):
        if out_msgs[i]["role"] != "system":
            target_indices.append(i)
            if len(target_indices) == 3:
                break
    target_indices.reverse()  # chronological order: msg_-3, msg_-2, msg_-1

    # Forward walk through the prefix once, capturing per-target metadata:
    #   chars_at_bp       — cumulative chars through this message
    #   msg_num_at_bp     — count of non-system messages rendered through this BP
    target_set = set(target_indices)
    target_meta: dict[int, tuple[int, int]] = {}
    cumulative_chars = sys_chars
    msgs_through = 0
    for i, m in enumerate(out_msgs):
        cumulative_chars += _text_chars(m.get("content"))
        if m.get("role") != "system":
            msgs_through += 1
        if i in target_set:
            target_meta[i] = (cumulative_chars, msgs_through)

    window_size = len(target_indices)  # 0, 1, 2, or 3
    for k, idx in enumerate(target_indices):
        label = f"msg_-{window_size - k}"
        # Attach cache_control to the last content block of this message.
        # `not content` handles None, "", and [] — all get a single text block
        # so the breakpoint label is always backed by a real cache_control marker.
        content = out_msgs[idx].get("content")
        if not content:
            out_msgs[idx]["content"] = [{"type": "text", "text": "", "cache_control": _cache_control()}]
        elif isinstance(content, str):
            out_msgs[idx]["content"] = [{"type": "text", "text": content, "cache_control": _cache_control()}]
        elif isinstance(content, list):
            new_content = [dict(b) for b in content]
            new_content[-1]["cache_control"] = _cache_control()
            out_msgs[idx]["content"] = new_content
        chars_at, msg_num_at = target_meta[idx]
        breakpoints.append((label, chars_at, msg_num_at))

    return system_blocks, out_msgs, breakpoints


# Per-role-marker structural-overhead tolerance for the attribution heuristic.
# Anthropic inserts role tags and content delimiters at every message boundary
# in the rendered prompt; these tokens don't appear in our char count, so the
# uniform-density ``(input + cache_read) / total_chars`` ratio under-estimates
# token positions in the message tail. The overhead is roughly FIXED PER ROLE
# MARKER (not per char of message content), so the tolerance scales with the
# COUNT of messages rendered before each BP — a 10-char and a 10,000-char
# message both contribute the same role-tag cost.
#
# 30 tokens / role is an empirically-safe upper bound, derived from a probe
# suite. Without this
# correction, the heuristic over-reports hits at the rolling-window BPs
# (msg_-2, msg_-3) in multi-turn scenarios by ~40-50 tokens of structural
# density that the char count misses.
_ROLE_BOUNDARY_OVERHEAD_TOKENS = 30


def _attribute_breakpoint_hits(
    breakpoints: list[tuple[str, int, int]],
    input_tokens: int,
    cache_read_tokens: int,
) -> list[dict[str, Any]]:
    """Decide which breakpoints were cache hits on THIS call.

    Each breakpoint's char position (from ``_apply_cache_breakpoints``) is
    converted to a token position using this call's ratio
    ``(input + cache_read) / total_chars`` — where ``total_chars`` is derived
    internally from the deepest breakpoint (any content past the last marker
    is small and below the cache frontier, so it's a sufficient approximation).

    A breakpoint is a hit iff
    ``(predicted_token_position + tolerance) <= cache_read_tokens``. The
    tolerance is zero for the system BP (msg_num == 0; no role markers precede
    it) and grows by ``_ROLE_BOUNDARY_OVERHEAD_TOKENS`` for each non-system
    message rendered through the BP — compensating for structural overhead the
    char count misses.

    Each ``breakpoints`` entry is a ``(label, chars, msg_num)`` tuple where
    ``msg_num`` carries the per-BP message count directly — no label parsing
    or separate ``num_non_system_messages`` argument needed.
    """
    if not breakpoints:
        return []
    total_chars = max((chars for _, chars, _ in breakpoints), default=0)
    if total_chars <= 0:
        return [{"label": lbl, "hit": False} for lbl, _, _ in breakpoints]
    total_tokens = input_tokens + cache_read_tokens
    if total_tokens <= 0:
        return [{"label": lbl, "hit": False} for lbl, _, _ in breakpoints]
    ratio = total_tokens / total_chars  # tokens per char

    results: list[dict[str, Any]] = []
    for lbl, chars, msg_num in breakpoints:
        tolerance_tokens = _ROLE_BOUNDARY_OVERHEAD_TOKENS * msg_num
        predicted_tokens = chars * ratio
        hit = chars > 0 and (predicted_tokens + tolerance_tokens) <= cache_read_tokens
        results.append({"label": lbl, "hit": hit})
    return results


class AnthropicProvider(ProviderClient):
    name = "anthropic"
    # Text roles only: tools never reach the wire, and thinking is never requested.
    supports_tools = False
    supports_thinking = False
    capabilities = API_TEXT_ROLE_CAPABILITIES
    # SOFT-3118: this provider registers its streaming HTTP read with ``scigent.model.inflight``, so a
    # stop can close it mid-generation. The router reads this flag to decide whether to forward
    # ``session_id`` at all (see ProviderClient.supports_stream_abort).
    supports_stream_abort = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        key_env: str = "ANTHROPIC_API_KEY",
        enable_1m_context: bool = False,
    ) -> None:
        self._api_key = api_key
        self._key_env = key_env
        self._enable_1m = enable_1m_context
        self._client: anthropic.Anthropic | None = None

    def _ensure_client(self) -> anthropic.Anthropic:
        if self._client is None:
            key = self._api_key or require_api_key(self._key_env, provider=self.name)
            self._client = anthropic.Anthropic(api_key=key)
        return self._client

    def check_auth(self) -> str | None:
        """``None`` when a key is available, else why this opt-in provider is inactive."""
        return None if self._api_key else missing_api_key_problem(self._key_env)

    # ---- provider contract: vocabulary (capped to the subscription path) ----
    def list_models(self) -> tuple[str, ...]:
        if self.check_auth() is not None:
            return _ANTHROPIC_MODELS
        return model_catalog.listed_models(self.name, self._fetch_models) or _ANTHROPIC_MODELS

    def default_model(self) -> str:
        return _ANTHROPIC_MODELS[0]

    def _fetch_models(self) -> list[str]:
        """The model ids ``GET /v1/models`` lists for this key."""
        return [m.id for m in self._ensure_client().models.list()]

    def accepts_model(self, model: str) -> bool:
        return wire_bare_model(model).lower().startswith("claude")

    def wire_model(self, model: str) -> str:
        bare = wire_bare_model(model)
        return f"{bare}[1m]" if self._enable_1m else bare

    def max_output_tokens(self, model: str) -> int | None:
        return _ANTHROPIC_MAX_OUTPUT_TOKENS

    def context_window(self, model: str) -> int:
        extended = self._enable_1m or model.strip().endswith("[1m]")
        return _ANTHROPIC_EXTENDED_WINDOW if extended else _ANTHROPIC_STANDARD_WINDOW

    def send(
        self,
        *,
        model: str,
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 8192,
        extra: dict[str, Any] | None = None,
        stream_callback: StreamCallback | None = None,
        thinking_callback: ThinkingCallback | None = None,
        # Accepted for interface uniformity; a text-role provider runs no tools.
        tool_progress: ToolProgressCallback | None = None,
        # SOFT-3118: whose stream this is, so a stop can reach in and close it mid-generation. The
        # router forwards it only because ``supports_stream_abort`` is set on this class. ``None``
        # (every secondary call site — compression, bg_review, the classifier) simply means the
        # stream is not registered and therefore not abortable: those calls are short and nobody
        # stops them by name.
        session_id: str | None = None,
    ) -> ProviderResponse:
        # Capability cap: a text-role completion. Caller ``extra`` (API-only request knobs) and
        # ``tools`` never reach the wire; the router already turned ``response_format`` into a
        # system-prompt instruction because this provider does not declare structured output.
        del extra, tools, tool_progress
        model_id, want_1m = _strip_bracket_suffix(model)
        system_blocks, msgs, breakpoints = _apply_cache_breakpoints(system, messages)

        kwargs: dict[str, Any] = {
            "model": model_id,
            "max_tokens": max_tokens,
            "system": system_blocks,
            "messages": msgs,
        }
        extra_headers: dict[str, str] = {}
        if self._enable_1m and want_1m:
            extra_headers["anthropic-beta"] = _CONTEXT_1M_BETA
        if extra_headers:
            kwargs["extra_headers"] = extra_headers

        # EITHER rail selects the streaming path (SOFT-3017). Keying only on ``stream_callback`` made
        # ``base.py``'s "the two rails are independent" a false advertisement: a caller that wanted
        # reasoning without token streaming got silence and no error. Both are optional and both are
        # honoured.
        if stream_callback is None and thinking_callback is None:
            # SOFT-3118: the NON-streaming path is deliberately left un-abortable. There is no
            # incremental read to cut: ``messages.create`` blocks on one response body, and closing
            # it would discard a completed generation we have already paid for while producing the
            # same exception shape. The streaming path is the one that owns the 60-90s window.
            response = self._ensure_client().messages.create(**kwargs)
        else:
            response = self._send_streaming(kwargs, stream_callback, thinking_callback, session_id=session_id)

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        thinking_blocks: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        for block in response.content:
            block_type = getattr(block, "type", None)
            if block_type == "text":
                text_parts.append(block.text)
            elif block_type == "thinking":
                thinking_parts.append(getattr(block, "thinking", ""))
                # Keep the SIGNED wire block so the kernel can re-emit it before the tool_use on the
                # next request (interleaved thinking preservation). display:"summarized" fills the text;
                # display:"omitted" leaves it empty but the signature is still required on resend.
                thinking_blocks.append(
                    {
                        "type": "thinking",
                        "thinking": getattr(block, "thinking", ""),
                        "signature": getattr(block, "signature", ""),
                    }
                )
            elif block_type == "redacted_thinking":
                thinking_blocks.append({"type": "redacted_thinking", "data": getattr(block, "data", "")})
            elif block_type == "tool_use":
                tool_calls.append(
                    {
                        "id": block.id,
                        "name": block.name,
                        "input": block.input,
                    }
                )

        try:
            five_m, one_h = _split_cache_create(response.usage)
            cache_read = getattr(response.usage, "cache_read_input_tokens", 0) or 0
            usage = ProviderUsage(
                input_tokens=getattr(response.usage, "input_tokens", 0) or 0,
                output_tokens=getattr(response.usage, "output_tokens", 0) or 0,
                cache_read_tokens=cache_read,
                cache_create_tokens=five_m + one_h,
                cache_create_1h_tokens=one_h,
            )
            # Per-BP msg_num travels in each breakpoint tuple, so the
            # attribution helper needs only the usage token counts.
            bp_hits = _attribute_breakpoint_hits(
                breakpoints,
                input_tokens=usage.input_tokens,
                cache_read_tokens=usage.cache_read_tokens,
            )
            gap_s = _note_cache_interval(session_id, usage.cache_read_tokens)
            raw: dict[str, Any] = {
                "model": getattr(response, "model", ""),
                "id": getattr(response, "id", ""),
                "cache_breakpoint_hits": bp_hits,
                # SIGNED thinking blocks (wire form, WITH ``signature``) ride the provider ``raw``
                # passthrough — the flat ``thinking`` above stays plain readable prose for display /
                # the reasoning cache, while the kernel re-emits these before tool_use for the API
                # round-trip. Empty when thinking is off / absent. ``raw`` is transient (never
                # persisted), so the base64 signatures don't bloat storage.
                "thinking_blocks": thinking_blocks,
            }
            if usage.cache_read_tokens == 0:
                raw["cache_miss_gap_s"] = gap_s
            return ProviderResponse(
                text="".join(text_parts),
                thinking="\n".join(thinking_parts) if thinking_parts else None,
                tool_calls=tool_calls,
                stop_reason=response.stop_reason,
                usage=usage,
                raw=raw,
            )
        except ValidationError:
            return ProviderResponse(text="".join(text_parts) or "[parse error]", stop_reason="error")

    def _send_streaming(
        self,
        kwargs: dict[str, Any],
        stream_callback: StreamCallback,
        thinking_callback: ThinkingCallback | None = None,
        *,
        session_id: str | None = None,
    ):
        """Streaming variant. The kernel uses this when the user wants live output.

        The Anthropic SDK's ``messages.stream`` is a context manager that yields
        incremental events; we forward text_deltas to the callback and pull the
        final message via ``get_final_message()`` so the caller path is identical.

        TWO rails, deliberately separate (SOFT-3017). ``text_delta`` is the answer; ``thinking_delta``
        is the model's extended thinking, forwarded to ``thinking_callback`` so a live surface can
        render the long pre-answer pause instead of showing nothing. This loop used to filter to
        ``text_delta`` alone, which is precisely why that pause was invisible. ``signature_delta`` is
        NOT forwarded: it is the signed block's cryptographic material for the next request's
        round-trip (see the ``thinking_blocks`` passthrough in :meth:`send`), and streaming it would
        paint a base64 blob into the user's reasoning panel. ``display:"summarized"`` (what the
        router requests) fills the SAME ``thinking_delta`` events with summary prose, so it needs no
        branch of its own.

        SOFT-3118: while this loop runs, the stream handle is registered with ``scigent.model.inflight``
        so a stop on another thread can close it. Two independent mechanisms cooperate, because
        neither alone is enough:

        * the ``stream_aborted`` check at the head of every event, which cuts within one delta
          (deltas and pings arrive continuously, so this is the case that fires in practice); and
        * the closed socket, which is what breaks the read when NOTHING is arriving — the
          pre-first-token wait, where the flag would never be consulted.

        Whichever fires, the call leaves through :class:`StreamAborted`. The socket-close path
        surfaces as an ``httpx``/SDK connection error first; that error is re-labelled here, and
        re-raised from OUTSIDE the ``except`` block so no transient-looking exception is left in the
        chain for ``ModelRouter._is_transient_send_error`` to walk into and retry.
        """
        client = self._ensure_client()
        first_notice = True
        sid = session_id or ""
        # Set only on the "the socket died and we know why" path — see the trailing raise.
        aborted_by: BaseException | None = None
        with client.messages.stream(**kwargs) as stream:
            token = register_stream(sid, stream.close) if sid else None
            try:
                # Checked BEFORE the first event: ``register_stream`` returns an already-aborted
                # token when the stop landed while this request was being built/connected.
                if stream_aborted(token):
                    raise StreamAborted(sid, partial_text=_snapshot_text(stream))
                for event in stream:
                    # The cheap half of the abort: one bool read per event, at the TOP of the loop,
                    # so a stop landing mid-generation costs at most one delta of latency.
                    if stream_aborted(token):
                        raise StreamAborted(sid, partial_text=_snapshot_text(stream))
                    event_type = getattr(event, "type", None)
                    if event_type == "content_block_start":
                        # A redacted thinking block has no deltas — see REDACTED_THINKING_NOTICE.
                        block = getattr(event, "content_block", None)
                        if getattr(block, "type", None) == "redacted_thinking":
                            # Separated, because a turn can carry SEVERAL redacted blocks and the notice is
                            # published as an ordinary delta — unseparated they rendered as one glued run
                            # ("[thinking redacted][thinking redacted]") that reads like a single garbled
                            # thought rather than two withheld ones.
                            _emit(thinking_callback, REDACTED_THINKING_NOTICE if first_notice else _NOTICE_SEP)
                            first_notice = False
                        continue
                    if event_type != "content_block_delta":
                        continue
                    delta = getattr(event, "delta", None)
                    delta_type = getattr(delta, "type", None)
                    if delta_type == "text_delta":
                        _emit(stream_callback, getattr(delta, "text", ""))
                    elif delta_type == "thinking_delta":
                        _emit(thinking_callback, getattr(delta, "thinking", ""))
                return stream.get_final_message()
            except StreamAborted:
                raise
            except Exception as exc:
                # A read that died for ANY reason while this stream stood aborted is the abort
                # landing — the socket was pulled out from under it. Everything else (a real
                # timeout, a 529, a protocol fault) propagates untouched so the router's transient
                # retry keeps working exactly as before.
                if not stream_aborted(token):
                    raise
                aborted_by = exc
            finally:
                unregister_stream(sid, token)
        # Reached ONLY via the ``aborted_by`` assignment above. Outside both the ``except`` and the
        # ``with``, so ``sys.exc_info()`` is already cleared and this exception carries neither
        # ``__cause__`` nor ``__context__`` — the router's name-based transient walk therefore cannot
        # find the ``RemoteProtocolError`` a closed stream produces and re-issue the call.
        raise StreamAborted(sid, cause=aborted_by, partial_text=_snapshot_text(stream))

    def pricing(self, model: str) -> dict[str, float]:
        base, _ = _strip_bracket_suffix(model)
        return get_model_pricing(base, fallback="claude-opus-5")
