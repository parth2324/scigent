"""OpenAI provider — opt-in metered chat.completions, capped to what the subscription path offers.

Registered with the provider registry but never a default, and no role selects it. It declares
:data:`~scigent.model.providers.base.API_TEXT_ROLE_CAPABILITIES`: text roles only (never the worker,
which the router refuses), no effort knob, no native structured output, and no caller ``extra`` /
``tools`` reach the wire. The escalating timeout schedule and message translation are private
internals; the xAI and DeepSeek providers subclass this one.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx
import openai
from pydantic import ValidationError

from scigent.model.cost import get_model_pricing
from scigent.model.providers import model_catalog
from scigent.model.providers.base import (
    API_TEXT_ROLE_CAPABILITIES,
    ProviderCapacityError,
    ProviderClient,
    ProviderPermanentError,
    ProviderPermanentFailureKind,
    ProviderResponse,
    ProviderUsage,
    StreamCallback,
    ThinkingCallback,
    ToolProgressCallback,
    missing_api_key_problem,
    require_api_key,
    wire_bare_model,
)

_PERMANENT_QUOTA_VALUES = frozenset({"insufficient_quota", "credit_balance_exhausted"})
_STRUCTURED_ERROR_FIELDS = ("code", "type")
_XAI_CAPACITY_INCIDENT_CLAUSE = "the model is currently at capacity due to high demand"
_XAI_CAPACITY_USER_MESSAGE = "xAI is currently at capacity. Your message was not answered; please retry."


def _structured_openai_error_values(exc: BaseException) -> list[tuple[str, str]]:
    """Extract structured ``(field, value)`` candidates from every supported SDK source."""
    candidates: list[tuple[str, str]] = []
    for field in _STRUCTURED_ERROR_FIELDS:
        value = getattr(exc, field, None)
        if isinstance(value, str):
            candidates.append((field, value))

    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        payloads = [body]
        nested = body.get("error")
        if isinstance(nested, dict):
            payloads.append(nested)
        for payload in payloads:
            for field in _STRUCTURED_ERROR_FIELDS:
                value = payload.get(field)
                if isinstance(value, str):
                    candidates.append((field, value))
    return candidates


def _classify_permanent_openai_error(
    exc: BaseException,
) -> tuple[ProviderPermanentFailureKind, str | None] | None:
    """Classify structured quota/auth faults, following explicit causes only."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        candidates = _structured_openai_error_values(current)
        status_code = getattr(current, "status_code", None)

        if status_code in {401, 403} or isinstance(
            current,
            (openai.AuthenticationError, openai.PermissionDeniedError),
        ):
            return "auth", candidates[0][1] if candidates else None

        if status_code == 429 or isinstance(current, openai.RateLimitError):
            for _field, value in candidates:
                if value in _PERMANENT_QUOTA_VALUES:
                    return "quota", value

        current = current.__cause__
    return None


def _is_xai_capacity_error(exc: BaseException) -> bool:
    """Return whether ``exc`` has the one observed bare xAI capacity-error shape."""
    if type(exc) is not openai.APIError:
        return False
    if isinstance(getattr(exc, "status_code", None), (int, float)):
        return False
    structured_values = {value.strip().casefold() for _field, value in _structured_openai_error_values(exc)}
    if structured_values & _PERMANENT_QUOTA_VALUES:
        return False
    normalized_message = " ".join(str(exc).casefold().split())
    return _XAI_CAPACITY_INCIDENT_CLAUSE in normalized_message


def _raise_permanent_openai_error(
    exc: Exception,
    classification: tuple[ProviderPermanentFailureKind, str | None],
    provider: str = "openai",
) -> None:
    """Raise the permanent-failure error, attributed to the provider that actually failed.

    ``provider`` is a parameter rather than the literal ``"openai"`` because this module is also
    the base class for the xAI provider (``providers/grok.py``). Hardcoding it meant a revoked
    ``XAI_API_KEY`` surfaced as ``openai permanent auth failure`` with ``provider="openai"`` while
    ``OPENAI_API_KEY`` was fine — misdirecting the operator on precisely the failure they most need
    to diagnose, and defeating the reason ``GrokProvider`` overrides ``name`` at all.
    """
    kind, code = classification
    detail = f" ({code})" if code else ""
    raise ProviderPermanentError(
        f"{provider} permanent {kind} failure{detail}",
        provider=provider,
        kind=kind,
        code=code,
    ) from exc


def _flatten_content(content: Any) -> str:
    """Flatten Anthropic-flavored content blocks to plain text for OpenAI.

    Anthropic content can be a string or a list of {type:text|tool_use|tool_result}
    blocks. OpenAI's chat.completions takes plain strings for user/assistant/
    system content (tool_calls live separately on the assistant message).
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(block.get("text", ""))
            elif btype == "tool_use":
                # On the OpenAI side, this becomes an assistant tool_call; we
                # handle that in _translate_messages, not here.
                parts.append("")
            elif btype == "tool_result":
                # Likewise — emitted as a separate "tool" role message.
                parts.append("")
        return "".join(parts).strip()
    return str(content)


def _translate_user_content(content: Any) -> str | list[dict[str, Any]]:
    """Translate a user message's content to OpenAI shape.

    Text (or text-only blocks) → a plain string (the existing behavior). If any image
    block is present, return OpenAI's multimodal content list: the text as one
    {"type":"text",...} block plus one {"type":"image_url",...} per Anthropic image block
    {"type":"image","source":{"type":"base64","media_type","data"}}. Backward-compatible:
    only triggers when an image block is present.
    """
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "image" for b in content):
        text_parts: list[str] = []
        parts: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                text_parts.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "image":
                src = block.get("source", {})
                if isinstance(src, dict) and src.get("type") == "base64":
                    mime = src.get("media_type", "image/png")
                    data = src.get("data", "")
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
        text = "".join(text_parts).strip()
        if text:
            parts.insert(0, {"type": "text", "text": text})
        if not parts:  # image block(s) present but none translatable + no text → fall back, never emit []
            return _flatten_content(content)
        return parts
    return _flatten_content(content)


def _translate_tool_result_content(content: Any) -> str:
    """Flatten a ``tool_result`` payload to the text an OpenAI ``{role:"tool"}`` message takes.

    A bare ``str(content)`` was fine while this provider served only the tool-less ``reviewer`` /
    ``extractor`` roles, but the api worker returns tool results whose content is a BLOCK LIST —
    ``view_as_image`` yields ``[{"type":"text",...},{"type":"image","source":{...base64...}}]``
    (see ``agent._is_image_block_list``). ``str()`` on that emits a Python repr with the raw base64
    inline: the model sees an unusable literal, and because the api worker resends full history
    every turn, a ~200KB payload is re-billed on every subsequent turn of the session.

    The OpenAI ``tool`` role takes text only — images cannot ride it — so an image block is
    replaced by an explicit placeholder rather than silently dropped or dumped verbatim.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(block.get("text", ""))
            elif btype == "image":
                src = block.get("source", {})
                mime = src.get("media_type", "image") if isinstance(src, dict) else "image"
                parts.append(f"[{mime} omitted: the tool-result channel is text-only]")
            else:
                parts.append(str(block))
        return "\n".join(p for p in parts if p)
    return str(content)


def _translate_assistant_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Translate one Anthropic-shaped assistant history row with generic semantics."""
    content = msg.get("content", "")
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            "arguments": _json_dumps_safe(block.get("input", {})),
                        },
                    }
                )
    entry: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        entry["tool_calls"] = tool_calls
    return entry


def _translate_messages(
    system: str | list[dict[str, Any]],
    messages: list[dict[str, Any]],
    *,
    assistant_message_translator: Callable[[dict[str, Any]], dict[str, Any]] = _translate_assistant_message,
) -> list[dict[str, Any]]:
    """Translate Anthropic-flavored messages to OpenAI chat.completions format.

    Differences this function handles:
    - Anthropic uses a top-level ``system`` arg; OpenAI uses a {role: 'system'}
      message at the head of the list.
    - Anthropic's assistant message has ``content: [{type:tool_use, id, name, input}]``;
      OpenAI's has a separate ``tool_calls: [{id, function:{name, arguments}}]`` field.
    - Anthropic's user message with tool_result blocks becomes one OpenAI
      ``{role: 'tool', tool_call_id, content}`` message per result.
    """
    out: list[dict[str, Any]] = []

    # 1. System
    if isinstance(system, str) and system:
        out.append({"role": "system", "content": system})
    elif isinstance(system, list):
        text = "".join(b.get("text", "") for b in system if isinstance(b, dict))
        if text:
            out.append({"role": "system", "content": text})

    # 2. Conversation messages
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "user":
            # Tool-result blocks become separate {role:'tool'} messages.
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        out.append(
                            {
                                "role": "tool",
                                "tool_call_id": block.get("tool_use_id", ""),
                                "content": _translate_tool_result_content(block.get("content", "")),
                            }
                        )
            else:
                out.append({"role": "user", "content": _translate_user_content(content)})
        elif role == "assistant":
            out.append(assistant_message_translator(msg))
        else:
            # system or anything else — flatten content as-is
            out.append({"role": role, "content": _flatten_content(content)})

    return out


def _sanitize_openai_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a JSON Schema fragment into a form the OpenAI tools API accepts.

    OpenAI's strict-mode tool surface (and Moonshot's tool surface) rejects
    properties that carry ``enum`` without a ``type``. ``_annotation_to_schema``
    in ``scigent.tools.wrap`` emits this shape for mixed-type literals
    (e.g. ``Literal["a", 1]``). This helper defaults a typeless ``enum`` schema
    to ``"type": "string"``.
    """
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if "enum" in out and "type" not in out:
        out["type"] = "string"
    if "properties" in out and isinstance(out["properties"], dict):
        out["properties"] = {k: _sanitize_openai_schema(v) for k, v in out["properties"].items()}
    if "anyOf" in out and isinstance(out["anyOf"], list):
        out["anyOf"] = [_sanitize_openai_schema(b) for b in out["anyOf"]]
    if "items" in out and isinstance(out["items"], dict):
        out["items"] = _sanitize_openai_schema(out["items"])
    if "additionalProperties" in out and isinstance(out["additionalProperties"], dict):
        out["additionalProperties"] = _sanitize_openai_schema(out["additionalProperties"])
    if "$defs" in out and isinstance(out["$defs"], dict):
        out["$defs"] = {k: _sanitize_openai_schema(v) for k, v in out["$defs"].items()}
    return out


def _translate_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Anthropic tool def → OpenAI tool def.

    Anthropic: {name, description, input_schema}
    OpenAI: {type:'function', function:{name, description, parameters}}
    """
    if not tools:
        return None
    out = []
    for t in tools:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": _sanitize_openai_schema(t.get("input_schema", {"type": "object"})),
                },
            }
        )
    return out


def _json_dumps_safe(obj: Any) -> str:
    import json

    try:
        return json.dumps(obj, default=str)
    except (TypeError, ValueError):
        return "{}"


# SOFT-2467: ESCALATING per-attempt read-timeout schedule (seconds). The gpt-5.6-sol endpoint
# intermittently accepts a heavy reviewer request and then emits ZERO bytes for minutes —
# confirmed server-side (a stall reproduces on FRESH connections, so it is not stale keepalive,
# and it is not the response_format/max_tokens shape: the identical request stalls in one window
# and is clean in another, tracking endpoint load). A stalled attempt never recovers, but an
# immediate retry almost always succeeds fast. So we bail a stalled attempt EARLY and grow the
# budget across attempts, designing around "the first attempt may hang":
#   * The first rung (45s) sits comfortably above a HEALTHY call (~13-27s observed, ~65% of first
#     attempts succeed there) so it never aborts a real review, yet cuts a stall at 45s not 180s.
#   * The first two rungs preserve fast zero-byte-stall cutoffs; the final rung allows a slow-but-alive
#     heavy reasoning call up to 360s without adding another attempt.
# Left to the SDK default (600s read) a single stall blocked a review gate for a full 10 minutes.
# Connect stays fast (5s): a stalled READ is the hazard, not dialing. We own the retry loop
# (max_retries=0 on the client) so each attempt gets its own growing timeout via with_options.
_OPENAI_TIMEOUT_SCHEDULE_S: tuple[float, ...] = (45.0, 90.0, 360.0)
_OPENAI_CONNECT_TIMEOUT_S = 5.0
# Backoff (seconds) before retrying a fast-returning transient error (429/5xx/transport) at the
# next rung — a timeout does not back off (it already consumed its rung). Indexed by attempt.
_OPENAI_RETRY_BACKOFF_S: tuple[float, ...] = (0.5, 1.0)
# Transient classes our loop retries — mirrors the SDK's default _should_retry (429, 409, >=500,
# connection/timeout) which max_retries=0 would otherwise disable. BadRequest/Auth/NotFound etc.
# are NOT here: they are deterministic and must surface immediately.
_OPENAI_RETRYABLE: tuple[type[Exception], ...] = (
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.RateLimitError,
    openai.ConflictError,
    openai.InternalServerError,
)


#: The models this provider offers (capability cap: flagship tier only, like the subscription path).
_OPENAI_MODELS: tuple[str, ...] = ("gpt-5.6-sol", "gpt-5.5")
_OPENAI_CONTEXT_WINDOW = 400_000
_OPENAI_MAX_OUTPUT_TOKENS = 128_000
_NON_CHAT_MARKERS = ("embed", "tts", "whisper", "dall-e", "image", "moderation", "audio", "realtime", "transcribe")


class OpenAIProvider(ProviderClient):
    name = "openai"
    # Text roles only: tools never reach the wire. A reasoning model's ``reasoning`` text is still
    # surfaced as ``thinking`` when the API returns it; it is never requested.
    supports_tools = False
    supports_thinking = True
    capabilities = API_TEXT_ROLE_CAPABILITIES
    #: Env var holding this provider's key by default (the registry passes the configured name).
    default_key_env = "OPENAI_API_KEY"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        key_env: str | None = None,
        timeout_schedule_s: tuple[float, ...] | None = None,
    ) -> None:
        self._api_key = api_key
        self._key_env = key_env or self.default_key_env
        self._timeout_schedule_s = timeout_schedule_s or _OPENAI_TIMEOUT_SCHEDULE_S
        self._client: openai.OpenAI | None = None

    def check_auth(self) -> str | None:
        """``None`` when a key is available, else why this opt-in provider is inactive."""
        return None if self._api_key else missing_api_key_problem(self._key_env)

    def _resolve_key(self) -> str:
        return self._api_key or require_api_key(self._key_env, provider=self.name)

    # ---- provider contract: vocabulary (subclasses set ``static_models``) ----
    static_models: tuple[str, ...] = _OPENAI_MODELS

    def list_models(self) -> tuple[str, ...]:
        if self.check_auth() is not None:
            return self.static_models
        return model_catalog.listed_models(self._models_key(), self._fetch_models) or self.static_models

    def default_model(self) -> str:
        return self.static_models[0]

    def accepts_model(self, model: str) -> bool:
        bare = wire_bare_model(model)
        return bare in self.static_models or bare in model_catalog.listed_models(self._models_key())

    def _models_key(self) -> str:
        """The process cache key of this provider's ``/models`` list."""
        return f"{self.name}:{getattr(self, '_base_url', None) or ''}"

    def _fetch_models(self) -> list[str]:
        """The chat ids ``GET /models`` lists in a ``static_models`` family, the static ones first."""
        families = {m.split("-")[0] for m in self.static_models}
        ids = [
            m.id
            for m in self._ensure_client().models.list()
            if m.id.split("-")[0] in families and not any(marker in m.id for marker in _NON_CHAT_MARKERS)
        ]
        return [m for m in self.static_models if m in ids] + [m for m in ids if m not in self.static_models]

    def max_output_tokens(self, model: str) -> int | None:
        return _OPENAI_MAX_OUTPUT_TOKENS

    def context_window(self, model: str) -> int:
        return _OPENAI_CONTEXT_WINDOW

    def _ensure_client(self) -> openai.OpenAI:
        if self._client is None:
            key = self._resolve_key()
            # Base client carries the LAST (largest) rung + connect=5s; per-attempt timeouts are
            # applied in send() via with_options. max_retries=0: we own the escalating retry so
            # the SDK's fixed-timeout retry doesn't fight our schedule (see _OPENAI_TIMEOUT_SCHEDULE_S).
            timeout = httpx.Timeout(self._timeout_schedule_s[-1], connect=_OPENAI_CONNECT_TIMEOUT_S)
            self._client = openai.OpenAI(api_key=key, timeout=timeout, max_retries=0)
        return self._client

    def _translate_request_messages(
        self,
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Translate history at the provider-selectable request boundary."""
        return _translate_messages(system, messages)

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
        tool_progress: ToolProgressCallback | None = None,
        session_id: str | None = None,
    ) -> ProviderResponse:
        """The public contract entry: a text-role completion.

        Capability cap: caller ``extra`` (API-only request knobs) and ``tools`` never reach the
        wire; the router already turned ``response_format`` into a system-prompt instruction
        because this provider does not declare structured output. Request-shaping internals of a
        subclass travel through :meth:`_send_wire` instead.
        """
        del extra, tools, tool_progress
        return self._send_wire(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            stream_callback=stream_callback,
            thinking_callback=thinking_callback,
            session_id=session_id,
        )

    def _send_wire(
        self,
        *,
        model: str,
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 8192,
        extra: dict[str, Any] | None = None,
        stream_callback: StreamCallback | None = None,
        # SOFT-3017 rail #2, live on this surface for the Grok worker: xAI streams reasoning as an
        # extra field on the ordinary content delta rather than as a typed event (see
        # _send_streaming). The OpenAI roles (reviewer/extractor) never stream, so in practice this
        # is the xAI path — but it is keyed on the SURFACE, not the vendor, so any OpenAI-compatible
        # endpoint that emits reasoning deltas gets the rail for free.
        thinking_callback: ThinkingCallback | None = None,
        # Accepted for interface uniformity (the router forwards it to every provider). OpenAI surfaces
        # tool calls via ProviderResponse.tool_calls -> kernel _invoke_tool, which already emits
        # tool_progress; only the Claude Code worker taps it at the provider boundary.
        tool_progress: ToolProgressCallback | None = None,
        # Whose call this is. Declared here (the base signature has always had it) so a subclass can
        # use it for cache/routing affinity via _affinity_headers; this class itself ignores it, and
        # the router forwards it only to a provider that declares a capability flag for it.
        session_id: str | None = None,
    ) -> ProviderResponse:
        openai_messages = self._translate_request_messages(system, messages)
        openai_tools = _translate_tools(tools)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": openai_messages,
            "max_completion_tokens": max_tokens,
        }
        if openai_tools:
            kwargs["tools"] = openai_tools
        if extra:
            kwargs.update(extra)
        # AFTER ``extra``: these are transport headers, not model parameters, and a caller's model
        # knobs have no business overwriting the cache routing. In ``kwargs`` rather than at either
        # call site so the STREAMING path carries them too — the Grok worker is the only role that
        # streams here, so a header attached to the non-streaming call alone would miss on every
        # live turn.
        headers = self._affinity_headers(session_id)
        if headers:
            kwargs["extra_headers"] = headers

        client = self._ensure_client()

        # SOFT-2467: escalating per-attempt timeout + our own retry (max_retries=0 on the client).
        # A stalled attempt emits nothing and never recovers, so we abandon it at the current rung
        # and retry with a larger budget; a healthy call returns on the first (45s) rung.
        # We ALSO retry the same transient classes the SDK's default retry would have (setting
        # max_retries=0 to own the timeout schedule otherwise silently dropped them): rate limits,
        # 5xx/409, and transport/connection errors — a transient 429 must not fail the review gate
        # open on first occurrence (rate limits on a shared account are more common than the stall).
        # A timeout already consumed its rung, so it escalates immediately; a fast-returning
        # 429/5xx/transport error backs off briefly first. Streaming does NOT retry (a retry would
        # re-emit already-streamed text); the OpenAI roles never stream, so this costs only the Grok
        # worker, which reaches the router's own transient retry instead.
        #
        # EITHER rail selects the streaming path: base.py advertises them as independent, so a
        # caller that wants reasoning without token streaming must not be answered with silence
        # (the Anthropic provider gates the same way).
        streaming = stream_callback is not None or thinking_callback is not None
        last_exc: Exception | None = None
        for i, rung in enumerate(self._timeout_schedule_s):
            scoped = client.with_options(timeout=httpx.Timeout(rung, connect=_OPENAI_CONNECT_TIMEOUT_S))
            try:
                if not streaming:
                    response = scoped.chat.completions.create(**kwargs)
                    return self._parse_response(response, model)
                return self._send_streaming(
                    kwargs, stream_callback, model, client=scoped, thinking_callback=thinking_callback
                )
            except _OPENAI_RETRYABLE as exc:
                permanent = _classify_permanent_openai_error(exc)
                if permanent is not None:
                    _raise_permanent_openai_error(exc, permanent, self.name)
                last_exc = exc
                if streaming or i == len(self._timeout_schedule_s) - 1:
                    raise
                # A 429/5xx/transport error returns fast (unlike a timeout that ate the rung), so
                # back off before retrying to avoid hammering a rate-limited endpoint.
                if not isinstance(exc, openai.APITimeoutError):
                    time.sleep(_OPENAI_RETRY_BACKOFF_S[min(i, len(_OPENAI_RETRY_BACKOFF_S) - 1)])
                continue
            except openai.APIStatusError as exc:
                permanent = _classify_permanent_openai_error(exc)
                if permanent is not None:
                    _raise_permanent_openai_error(exc, permanent, self.name)
                raise
            except openai.APIError as exc:
                if self.name == "grok" and _is_xai_capacity_error(exc):
                    raise ProviderCapacityError(_XAI_CAPACITY_USER_MESSAGE, provider="xAI") from exc
                raise
        raise last_exc if last_exc else RuntimeError("openai send: empty timeout schedule")

    def _affinity_headers(self, session_id: str | None) -> dict[str, str] | None:
        """HTTP headers pinning this call to a server that already holds its cached prefix.

        Empty here: OpenAI's prompt cache needs no routing hint from the client. Overridden by the
        xAI subclass, whose cache is stored PER SERVER (see providers/grok.py). A hook rather than a
        field so the header can be derived from the call's ``session_id`` rather than the client's
        construction — the client is built once and serves every session in the process.
        """
        return None

    def _parse_response(self, response: Any, model: str) -> ProviderResponse:
        choice = response.choices[0]
        msg = choice.message
        text = msg.content or ""
        # OpenAI's reasoning model emits .reasoning (gpt-5) or
        # .reasoning_content (Codex) — both flow into our `thinking` field.
        thinking = getattr(msg, "reasoning", None) or getattr(msg, "reasoning_content", None)

        tool_calls = []
        for tc in msg.tool_calls or []:
            tool_calls.append(
                {
                    "id": tc.id,
                    "name": tc.function.name,
                    "input": _parse_json_args(tc.function.arguments),
                }
            )

        # Usage shape: input_tokens/output_tokens/prompt_tokens_details.cached_tokens
        usage = response.usage
        cache_read = 0
        if usage and getattr(usage, "prompt_tokens_details", None):
            cache_read = getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0
        # SOFT-2467: reasoning models report reasoning_tokens as a SUB-COUNT of completion_tokens
        # (already inside output_tokens — informational, never billed additively). Same getattr
        # guards as cache_read: ``usage`` may be None, ``completion_tokens_details`` may be absent.
        reasoning = 0
        if usage and getattr(usage, "completion_tokens_details", None):
            reasoning = getattr(usage.completion_tokens_details, "reasoning_tokens", 0) or 0
        try:
            prov_usage = ProviderUsage(
                input_tokens=(getattr(usage, "prompt_tokens", 0) or 0) - cache_read,
                output_tokens=(getattr(usage, "completion_tokens", 0) or 0),
                cache_read_tokens=cache_read,
                cache_create_tokens=0,
                reasoning_tokens=reasoning,
            )
            return ProviderResponse(
                text=text,
                thinking=thinking,
                tool_calls=tool_calls,
                stop_reason=choice.finish_reason,
                usage=prov_usage,
                raw={"model": getattr(response, "model", model), "id": getattr(response, "id", "")},
                billing="api",
            )
        except ValidationError:
            return ProviderResponse(text=text or "[parse error]", stop_reason="error")

    def _send_streaming(
        self,
        kwargs: dict[str, Any],
        stream_callback: StreamCallback | None,
        model: str,
        client: openai.OpenAI | None = None,
        thinking_callback: ThinkingCallback | None = None,
    ) -> ProviderResponse:
        """Streaming variant, with the reasoning rail alongside the text one.

        TWO rails, same split as the Anthropic provider (SOFT-3017) but a different wire shape.
        There is no typed reasoning EVENT on chat.completions: a reasoning model puts its thinking
        on an EXTRA field of the ordinary content delta — ``reasoning_content`` (xAI, Codex) or
        ``reasoning`` (gpt-5) — which the SDK's ``extra="allow"`` models expose via ``getattr``.
        Both names are read here, matching ``_parse_response``'s non-streaming pair exactly, because
        a single-name read silently works on one model family and goes dark on another.

        This used to filter to ``delta.content`` alone and hardcode ``thinking=None`` on the
        response, which is precisely why a live Grok worker turn (the only role that streams on this
        surface) showed dead air during reasoning AND wrote an empty ``thinking`` to the trace.
        """
        kwargs = {**kwargs, "stream": True, "stream_options": {"include_usage": True}}
        client = client or self._ensure_client()

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_call_acc: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage = None

        for chunk in client.chat.completions.create(**kwargs):
            if not chunk.choices:
                # Final chunk may carry only usage
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                continue
            delta = chunk.choices[0].delta
            # Reasoning first: it precedes the answer on every reasoning model, and emitting it
            # before this chunk's text keeps the two rails in the order the model produced them.
            reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
            if reasoning:
                thinking_parts.append(reasoning)
                if thinking_callback is not None:
                    try:
                        thinking_callback(reasoning)
                    except Exception:  # noqa: BLE001
                        pass
            if delta.content:
                text_parts.append(delta.content)
                if stream_callback is not None:
                    try:
                        stream_callback(delta.content)
                    except Exception:  # noqa: BLE001
                        pass
            # Stream-mode tool_calls arrive in pieces — accumulate by index
            for tc in delta.tool_calls or []:
                idx = tc.index
                slot = tool_call_acc.setdefault(idx, {"id": "", "name": "", "arg_str": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        slot["name"] = tc.function.name
                    if tc.function.arguments:
                        slot["arg_str"] += tc.function.arguments
            if chunk.choices[0].finish_reason:
                finish_reason = chunk.choices[0].finish_reason

        # Materialize the accumulated tool calls
        tool_calls = [
            {"id": v["id"], "name": v["name"], "input": _parse_json_args(v["arg_str"])}
            for v in sorted(tool_call_acc.values(), key=lambda x: x.get("id", ""))
        ]

        cache_read = 0
        if usage and getattr(usage, "prompt_tokens_details", None):
            cache_read = getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0
        reasoning = 0
        if usage and getattr(usage, "completion_tokens_details", None):
            reasoning = getattr(usage.completion_tokens_details, "reasoning_tokens", 0) or 0
        try:
            prov_usage = ProviderUsage(
                input_tokens=(getattr(usage, "prompt_tokens", 0) or 0) - cache_read if usage else 0,
                output_tokens=(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
                cache_read_tokens=cache_read,
                cache_create_tokens=0,
                reasoning_tokens=reasoning,
            )
            return ProviderResponse(
                text="".join(text_parts),
                # Consolidated prose, the same field the non-streaming path fills — base.py's
                # contract is that ``thinking`` carries it "either way", and downstream
                # (``capture_thinking``'s trace row, the assistant row's ``thinking``) reads only
                # this, never the rail.
                thinking="".join(thinking_parts) or None,
                tool_calls=tool_calls,
                stop_reason=finish_reason,
                usage=prov_usage,
                raw={"model": model},
                billing="api",
            )
        except ValidationError:
            return ProviderResponse(text="".join(text_parts) or "[parse error]", stop_reason="error")

    def pricing(self, model: str) -> dict[str, float]:
        return get_model_pricing(model, fallback="gpt-5.6-sol")


def _parse_json_args(s: str | None) -> dict[str, Any]:
    if not s:
        return {}
    import json

    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else {"_value": v}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {"_raw": s}
