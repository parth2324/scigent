"""Vendor-neutral OpenTelemetry sink (obs2c, SOFT-1826).

Maps the obs1 span model (``AgentPre/Post``, ``LLMPre/Post``, ``ToolPre/Post``,
``EmbeddingPre/Post``) onto **OpenTelemetry GenAI semantic conventions** (≥ v1.37) and exports over
**OTLP/HTTP**, so any OTLP backend (Langfuse / Grafana / Arize / Instana / …) can consume
SCIGENT telemetry. Registered alongside the JSONL sink by the
router when ``SCIGENT_OTEL_ENDPOINT`` is set; it consumes the SAME spans off the obs0 instrument seam
(:class:`~scigent.telemetry.instrument.SinkRegistry`) with no call-site edits — the vendor-neutral
seam is the ``Span`` model.

**Off by default, zero-cost when off.** The OTLP exporter is a *lazy* import behind the ``otel``
extra and the router only constructs this sink when ``SCIGENT_OTEL_ENDPOINT`` is set, so the JSONL
telemetry path gains no deps and no import cost unless OTLP is explicitly turned on.

**Own provider, never the global (shared per process).** The sink pulls its tracer from a
module-level :class:`TracerProvider` singleton it builds ONCE per process — it never calls
``trace.set_tracer_provider``. Two reasons: (a) the Claude Code worker subprocess runs its OWN OTel
and relies on the global propagator for W3C ``traceparent`` injection (see
``model/providers/claude_code.py`` / ``worker_env.py``) — clobbering the global would break that;
(b) child agents build their own routers/sinks, so a per-*sink* provider would spawn one
``BatchSpanProcessor`` export thread + one ``atexit`` handler EACH. One shared provider ⇒ one export
thread, one bounded-timeout ``atexit`` flush, for the whole process. (Cross-process trace-context
propagation over a broker is SOFT-1783 / obs2b, out of scope here; owning a private provider does
not block it — propagation is context-based, not provider-based.)

**Parenting — explicit context, order-independent, cross-thread.** OTel fixes a span's parent at
creation from an explicit :class:`Context`. This sink keeps a ``trace_id → agent-span`` lookup and
opens each child with ``context = set_span_in_context(agent_span)``. Passing the context EXPLICITLY
(not via the implicit contextvar) is thread-safe, so a tool opened on the worker thread
(``_dispatch_tools_concurrent``) still parents under the agent. Every child hangs off the agent
span as a SIBLING regardless of whether the LLM span is still open — the fix for "the LLM span
closes before its tools run". (No per-thread contextvar to leak.)

**Cross-sink delegation parenting (obs, SOFT-2095).** The ``trace_id → agent-span`` lookup is
*in-sink*. A DELEGATED child (``delegate_task``/``delegate_parallel``) builds its OWN sink, so the
host's ``delegate_task`` span is invisible to it — the child agent span would open ``root=True``
under the inherited (obs3) ``trace_id``, producing a second root and orphaning the child's tools.
The child's ``AgentPreSpan`` carries the parent's ``delegate_task`` id in ``parent_span_id`` (the
backend-neutral obs3 signal), so :meth:`_start` resolves that span
CROSS-SINK by id (:func:`_find_open_span` peeks every live sink's map — a unique ``call_id``, still
open while the child runs) and passes ``set_span_in_context(parent)``, nesting the child agent UNDER
``delegate_task``. The child's own LLM/tool spans then parent under the child agent via the normal
in-(child-)sink lookup. One coherent tree across the delegation boundary — no per-backend carrier.

**Body capture (obs5 + S2/S3, SOFT-2068).** Metadata is always set. When ``capture_bodies=True``
(wired from ``telemetry_verbose``), the sink ALSO sets the redacted prompt/response as
``gen_ai.input.messages`` / ``gen_ai.output.messages`` (JSON-encoded v1.37 ``{role, parts:[…]}``
messages — see :func:`content_to_parts`) and tool args/result as ``gen_ai.tool.call.arguments`` /
``gen_ai.tool.call.result`` (S3 standard keys; the old ``scigent.tool.*`` keys were removed). Bodies
leave the process, so EVERY body string is run through :func:`scigent.telemetry.genai.redact_body` first — no
body reaches an attribute without passing the redactor. The router's ``identity`` denylist (SOFT-1836)
is threaded through every ``redact_body`` call (and ``_redact_error``), so SCIGENT's OWN live secrets —
incl. the shapeless ``CLAUDE_CODE_OAUTH_TOKEN`` — are scrubbed by exact value before off-box egress,
matching the JSONL sink.

**Cost.** GenAI semconv has no standardized cost or cache-token key, so SCIGENT's authoritative
``usd`` rides as ``scigent.cost_usd`` and the cache breakdown as ``scigent.usage.cache_*_tokens``. A
backend that recomputes cost naively from ``gen_ai.usage.input_tokens`` (the total prompt) will
over-price cache reads — read ``scigent.cost_usd`` for the authoritative figure.
"""

from __future__ import annotations

import atexit
import json
import logging
import threading
import weakref
from typing import Any
from urllib.parse import urlsplit

from opentelemetry.context import Context
from opentelemetry.trace import SpanKind, Status, StatusCode, set_span_in_context

from scigent.telemetry.delivery import delivery_health
from scigent.telemetry.genai import (
    AGENT_SPAN_NAME,
    MODEL_PROVIDER,
    flatten_content,
    normalized_input_tokens,
    redact_body,
)
from scigent.telemetry.instrument import (
    AgentPostSpan,
    AgentPreSpan,
    EmbeddingPostSpan,
    EmbeddingPreSpan,
    LLMPostSpan,
    LLMPreSpan,
    Span,
    ToolPostSpan,
    ToolPreSpan,
)
from scigent.telemetry.open_span_map import OpenSpanMap

logger = logging.getLogger(__name__)

# GenAI semantic-convention attribute keys (≥ v1.37). String literals on purpose — we do NOT depend
# on the churn-prone ``opentelemetry.semconv._incubating`` package.
_OP = "gen_ai.operation.name"
_PROVIDER = "gen_ai.provider.name"
_SYSTEM = "gen_ai.system"  # legacy (pre-1.36) — emitted alongside _PROVIDER for older backend intake
_REQ_MODEL = "gen_ai.request.model"
_REQ_MAX_TOKENS = "gen_ai.request.max_tokens"
_CONVERSATION = "gen_ai.conversation.id"
_AGENT_NAME = "gen_ai.agent.name"
_TOOL_NAME = "gen_ai.tool.name"
# S3 (SOFT-2068): tool I/O on standard GenAI keys (opt_in, type: any → SCIGENT emits JSON strings, the
# documented OTLP-scalar fallback). Note the trap: the span-attr key is ``.result`` while the S2
# message-part field is ``response`` (see ``content_to_parts``). ``gen_ai.tool.call.name`` is NOT a
# span attribute in the spec (the tool name already rides ``gen_ai.tool.name``) — do not add it.
# ``gen_ai.tool.call.id`` is deliberately NOT emitted: the ToolPreSpan carries only SCIGENT's synthetic
# ``call_id`` (a uuid4), not the provider's ``tool_use`` id, so it could never correlate with the
# ``id`` on the ``tool_call``/``tool_call_response`` parts (Anthropic ids) that ``content_to_parts``
# emits — and emitting a non-correlating id under that key would actively mislead a conformant backend.
_TOOL_CALL_ARGS = "gen_ai.tool.call.arguments"
_TOOL_CALL_RESULT = "gen_ai.tool.call.result"
_USAGE_IN = "gen_ai.usage.input_tokens"
_USAGE_OUT = "gen_ai.usage.output_tokens"
_FINISH = "gen_ai.response.finish_reasons"
_INPUT_MSGS = "gen_ai.input.messages"
_OUTPUT_MSGS = "gen_ai.output.messages"
# SOFT-2605: the turn's MACHINE narration (fold_prefix), deliberately NOT merged into
# _INPUT_MSGS — that body is labelled role="user", and machine text is not user-authored.
# Vendor-namespaced because GenAI semconv has no slot for "input the agent was handed by
# the system, distinct from the user's turn".
_FOLD_MSGS = "scigent.fold.messages"
_ERROR_TYPE = "error.type"

# The open-span pairing + FIFO cap-eviction bookkeeping lives in
# :class:`~scigent.telemetry.open_span_map.OpenSpanMap` (SOFT-1887).

# ── shared provider singleton (one export thread + one atexit flush per process) ─────────────────
_shared_lock = threading.Lock()
_shared_provider: Any = None
_shared_endpoint: str | None = None  # the endpoint the singleton was built for (mismatch guard)
_shared_atexit_registered = False

# S1 (SOFT-2059): live OtelSinks, tracked weakly so a finished child's sink is GC'd and dropped from
# the exit-flush set. The shared provider has no sink registry, so the atexit hook walks THIS to
# drain each sink's still-open spans before force-flushing (straggler force-finish).
_ACTIVE_OTEL_SINKS: weakref.WeakSet = weakref.WeakSet()


def _find_open_span(span_id: str | None) -> Any | None:
    """Find an open span by ``span_id`` (a ``call_id``) across ALL live OtelSinks (SOFT-2095).

    Cross-sink delegation-parent resolution.
    A delegated child builds its OWN sink, so its parent (the host's ``delegate_task`` span) lives in
    the HOST sink's open-span map, not the child's. The child's agent span carries that parent's id
    (the backend-neutral ``parent_span_id`` obs3 sets); we peek every live sink's map for it.
    ``call_id``s are unique, so at most one sink matches. ``None`` → not found → the child agent opens
    a clean root (pre-fix behavior)."""
    if not span_id:
        return None
    try:
        sinks = list(_ACTIVE_OTEL_SINKS)  # snapshot; a sibling child registering its sink mid-fan-out would
    except RuntimeError:  # else raise "Set changed size during iteration" — degrade to a miss (SOFT-2095 F2)
        return None
    for sink in sinks:
        span = sink._open.get(span_id)
        if span is not None:
            return span
    return None


def _end_span_with_error(span: Any, message: str) -> None:
    """End an orphaned/straggler OTLP span with ERROR status so it never exports as a phantom-green
    long span. Used by cap-eviction/displacement (via ``OpenSpanMap`` ``close``) and by the atexit
    drain. ``end()`` is guaranteed to run (``try/finally``) even if setting the status/attribute
    raises, so teardown never leaks an unended span."""
    try:
        span.set_status(Status(StatusCode.ERROR, message))
        span.set_attribute(_ERROR_TYPE, "Incomplete")
    finally:
        span.end()


def _normalize_endpoint(endpoint: str) -> str:
    """The OTLP/HTTP exporter uses ``endpoint`` VERBATIM (unlike the ``OTEL_EXPORTER_OTLP_ENDPOINT``
    env var, which auto-appends the signal path). Append ``/v1/traces`` when absent so a base-URL
    endpoint works as users expect."""
    e = (endpoint or "").rstrip("/")
    return e if e.endswith("/v1/traces") else f"{e}/v1/traces"


def _log_host(endpoint: str) -> str:
    """A log-safe host label for *endpoint*. SECURITY: use ``.hostname`` (+ optional port), NEVER
    ``.netloc`` — netloc is ``user:pass@host:port`` and would write basic-auth creds embedded in the
    endpoint URL (a documented Langfuse/Grafana-Cloud auth style) straight into logs."""
    p = urlsplit(endpoint or "")
    if not p.hostname:
        return "<unparsed>"
    return f"{p.hostname}:{p.port}" if p.port else p.hostname


def _guard_transport(endpoint: str, capture_bodies: bool) -> None:
    """SECURITY: don't ship over cleartext to a non-loopback host. ``https`` and loopback (a local
    sidecar collector, the common dev setup) always pass. Otherwise, when body capture is ON, REFUSE
    (raise → the router degrades to the other sinks) — redacted bodies still carry general prompt/PII
    content, and any ``OTEL_EXPORTER_OTLP_HEADERS`` bearer token would cross the wire in the clear.
    With bodies off, only warn (metadata + the auth header still cross cleartext, but no content)."""
    p = urlsplit(endpoint or "")
    if p.scheme == "https" or (p.hostname or "") in ("localhost", "127.0.0.1", "::1"):
        return
    if capture_bodies:
        raise ValueError(
            f"OtelSink: refusing to ship captured bodies over cleartext to non-loopback host "
            f"{p.hostname!r} — use an https:// SCIGENT_OTEL_ENDPOINT or disable body capture"
        )
    logger.warning(
        "OtelSink: OTLP endpoint host %r is not TLS — span metadata and any OTEL_EXPORTER_OTLP_HEADERS "
        "auth cross the wire in cleartext",
        p.hostname or "<unparsed>",
    )


class _ExportResultLogger:
    """Duck-typed ``SpanExporter`` wrapper that feeds every OTLP export failure into the
    backend-neutral :data:`~scigent.telemetry.delivery.delivery_health` counter (SOFT-2068 / folded
    SOFT-2069). Without it, OTLP export failures reach only the vendored opentelemetry logger on the
    batch background thread, so a dead/misconfigured endpoint drops every span with no SCIGENT-side
    signal — the sink registers fine and looks alive but exports nothing.

    ``delivery_health.note_drop`` paces the WARNING (WARN_FIRST_N + every-Nth) — so, unlike the prior
    one-shot ``_warned`` latch, a later distinct outage is NOT silenced for the rest of the process.
    (Pacing is on the shared process-global drop counter, so an earlier drop-storm can advance it
    past WARN_FIRST_N and delay the *log line* for a later outage. The drop itself is always recorded
    in ``snapshot()`` and surfaced by ``scigent doctor`` — the loss is never silent, only the WARNING
    is paced.)
    Both the RETURNED-``FAILURE`` and the RAISED-exception paths report the drop (a raised export
    would otherwise be a totally silent loss now that ``note_drop`` is the sole delivery signal); a
    raise is re-raised so ``BatchSpanProcessor`` sees the failure. OTLP/HTTP ``export`` is
    all-or-nothing per batch, so ``len(spans)`` is the correct drop count; OTel only exposes
    ``SpanExportResult.FAILURE`` (no sub-reason), so ``drops_by_reason`` gets a single coarse
    ``otel`` bucket.

    **Known gap (no silent cap):** ``BatchSpanProcessor``'s ``max_queue_size`` sheds spans BEFORE
    ``export`` is ever called, so those pre-export drops are invisible here. The residual case is a
    slow-but-alive collector: ``export`` keeps returning SUCCESS while the queue silently overflows —
    those spans vanish with only OTel's own ``opentelemetry.sdk.trace.export`` logger as a signal.
    OTel SDK exposes no stable public queue-drop hook, so hooking it would be fragile; this is
    documented rather than silently absorbed.

    Duck-typed (not a ``SpanExporter`` subclass) so this module needs no SDK import at top level;
    ``BatchSpanProcessor`` only ever calls ``export``/``shutdown``/``force_flush``."""

    def __init__(self, delegate: Any, success: Any, host: str = "<unknown>") -> None:
        self._delegate = delegate
        self._success = success
        self._host = host  # named in the drop reason so ``scigent doctor`` (which reads snapshot(), not
        # the registration log) shows WHICH collector is dropping.

    def export(self, spans: Any) -> Any:
        try:
            result = self._delegate.export(spans)
        except Exception as e:  # noqa: BLE001 — exporter RAISED (not returned FAILURE): still a drop
            delivery_health.note_drop(
                f"export raised: {type(e).__name__} (host {self._host})", len(spans), source="otel"
            )
            raise
        if result is not self._success:
            delivery_health.note_drop(f"{result} (host {self._host})", len(spans), source="otel")
        return result

    def shutdown(self) -> Any:
        return self._delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> Any:
        return self._delegate.force_flush(timeout_millis)


def _flush_shared_at_exit() -> None:
    # S1 (SOFT-2059): drain in-flight (unended) spans FIRST — end each with ERROR so a turn still open
    # at abrupt process exit exports (BatchSpanProcessor exports only ended spans) instead of
    # vanishing (straggler force-finish). The shared provider has no
    # sink registry, so we walk the per-sink WeakSet. Draining precedes the provider guard so it runs
    # even in an injected-provider/None-singleton state; only force_flush/shutdown need the provider.
    for sink in list(_ACTIVE_OTEL_SINKS):
        try:
            sink._drain_open_with_error()
        except Exception:  # noqa: BLE001 — teardown must not raise
            pass
    p = _shared_provider
    if p is None:
        return
    try:
        if p.force_flush(timeout_millis=5000) is False:
            logger.debug("OtelSink: force_flush timed out at exit — some spans may not have exported")
    except Exception:  # noqa: BLE001 — teardown must not raise
        pass
    try:
        p.shutdown()
    except Exception:  # noqa: BLE001
        pass


def _get_shared_provider(endpoint: str, service_name: str) -> Any:
    """Lazily build the process-wide ``TracerProvider`` (BatchSpanProcessor → OTLP/HTTP exporter).

    ``shutdown_on_exit=False`` so we own teardown via a SINGLE ``atexit`` hook (else each provider
    would register its own). The exporter carries a short timeout so a dead collector can't hang
    process exit (mirrors the embed client's process-exit timeout in ``router.py``).

    The singleton is process-global: ``SCIGENT_OTEL_ENDPOINT`` is read once from the env, so every
    router in a process resolves the same endpoint. If a second, DIFFERENT endpoint is ever
    requested (e.g. a daemon rebuilding a router after the env changed — not a path today), the
    first provider is reused and a warning is logged rather than silently splitting export streams."""
    global _shared_provider, _shared_endpoint, _shared_atexit_registered
    normalized = _normalize_endpoint(endpoint)
    with _shared_lock:
        if _shared_provider is None:
            # Lazy: the heavy SDK/exporter import happens only when a real provider is built (a test
            # injecting its own provider never triggers it), so the JSONL path stays dep-free.
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExportResult

            raw = OTLPSpanExporter(endpoint=normalized, timeout=5)
            provider = TracerProvider(resource=Resource.create({"service.name": service_name}), shutdown_on_exit=False)
            provider.add_span_processor(
                BatchSpanProcessor(_ExportResultLogger(raw, SpanExportResult.SUCCESS, host=_log_host(normalized)))
            )
            _shared_provider = provider
            _shared_endpoint = normalized
            if not _shared_atexit_registered:
                atexit.register(_flush_shared_at_exit)
                _shared_atexit_registered = True
        elif normalized != _shared_endpoint:
            logger.warning(
                "OtelSink: OTLP provider already built for a different endpoint (host %r); ignoring "
                "the new endpoint (SCIGENT_OTEL_ENDPOINT is process-global, read once per process)",
                _log_host(_shared_endpoint or ""),
            )
        return _shared_provider


def _reset_shared_provider_for_tests() -> None:
    """Tear down + drop the process-wide provider so a later test builds a fresh one."""
    global _shared_provider, _shared_endpoint
    with _shared_lock:
        p = _shared_provider
        _shared_provider = None
        _shared_endpoint = None
    if p is not None:
        try:
            p.shutdown()
        except Exception:  # noqa: BLE001
            pass


def _clean(d: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None``/empty values — OTel drops-with-warning on a ``None`` attribute value."""
    return {k: v for k, v in d.items() if v is not None and v != ""}


def content_to_parts(content: Any, *, identity: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Map Anthropic message content (str OR a list of blocks) onto v1.37 GenAI **typed parts**,
    redacting each text value individually (S2, SOFT-2068). Returns ``(parts, fired_finding_ids)``.

    This CANNOT reuse
    :func:`flatten_content` for the top-level mapping — that collapses ``tool_use``/``tool_result``
    blocks into JSON strings, destroying the structure v1.37 needs; it is reused only for the nested
    text of a ``tool_result``. Block dicts are read with ``.get`` (the stream delivers dicts).

    - ``str`` → one ``text`` part (empty/falsy → no parts, so the caller can skip the message).
    - ``text`` block → ``{"type":"text","content": <redacted>}``.
    - ``tool_use`` block → ``{"type":"tool_call","id","name","arguments": <redacted JSON string>}``
      (``arguments`` is the OTLP-scalar JSON-string fallback — a consumer parsing the blob gets a
      string, not a nested object).
    - ``tool_result`` block → ``{"type":"tool_call_response","id","response": <redacted>}``. The
      part field is ``response`` — NOT ``result`` (contrast the S3 span-attr key ``gen_ai.tool.call.result``).
    - any other/unknown block → a ``text`` part carrying the block's redacted JSON (never dropped).

    Raises are the CALLER's to swallow (via ``_capture_failed``) — this never returns a partial,
    possibly-unredacted body: it either returns fully-redacted parts or propagates.
    """
    parts: list[dict[str, Any]] = []
    fired: list[str] = []

    def _redact(s: str) -> str:
        cleaned, ids = redact_body(s, identity=identity)
        fired.extend(ids)
        return cleaned

    def _text(s: str) -> None:
        parts.append({"type": "text", "content": _redact(s)})

    if content is None or content == "":
        return parts, fired
    if isinstance(content, str):
        _text(content)
        return parts, fired
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                _text(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                _text(str(block.get("text", "")))
            elif btype == "tool_use":
                parts.append(
                    {
                        "type": "tool_call",
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "arguments": _redact(json.dumps(block.get("input"), default=str)),
                    }
                )
            elif btype == "tool_result":
                parts.append(
                    {
                        "type": "tool_call_response",
                        "id": block.get("tool_use_id"),
                        "response": _redact(flatten_content(block.get("content"))),
                    }
                )
            else:
                _text(json.dumps(block, default=str))
        return parts, fired
    # A non-str/list/None scalar — stringify defensively so nothing is dropped.
    _text(str(content))
    return parts, fired


# S4 (SOFT-2068): bounded body size. A backend attribute cap (e.g. Tempo's default 2048) chops the
# one-attribute JSON mid-string → invalid JSON / a dropped body. We cap AFTER redaction (never
# cap-then-redact — a secret split across the cut would evade the redactor). ``_BODY_STRUCTURAL_RESERVE``
# leaves room for JSON scaffolding + the marker so a single oversized body survives truncated-with-marker
# rather than falling to the sentinel.
_BODY_STRUCTURAL_RESERVE = 512


def _truncate_utf8(s: str, max_bytes: int) -> str:
    """Return ``s`` if it fits in ``max_bytes`` UTF-8 bytes; else cut at a UTF-8 **char boundary**
    ≤ ``max_bytes`` (``decode(errors="ignore")`` drops any partial trailing code point) and append a
    ``… [truncated N bytes]`` marker (N = dropped bytes). The returned string may exceed ``max_bytes``
    by the marker length — that overhead is accounted for by the caller's reserve."""
    raw = s.encode("utf-8")
    if len(raw) <= max_bytes:
        return s
    cut = raw[:max_bytes].decode("utf-8", errors="ignore")
    dropped = len(raw) - len(cut.encode("utf-8"))
    return f"{cut} … [truncated {dropped} bytes]"


def _bounded_messages_json(messages: list[dict[str, Any]], cap: int) -> str:
    """Serialize a redacted message list to a JSON string bounded by ``cap`` UTF-8 bytes (S4).

    Two-tier: (1) fast path — if the serialized list already fits, return it unchanged. (2) else
    shrink each part's redacted string field to a per-part budget (``cap - reserve``) and re-serialize;
    if it now fits, that truncated body ships. (3) if it STILL exceeds ``cap`` (many parts, each under
    budget, summing over) replace the whole attribute with a compact **valid-JSON** sentinel. Mutates
    the freshly-built local list in place.

    Text fields (``content``/``response``) are truncated with a human ``… [truncated N bytes]`` marker
    (a useful prefix survives). The ``arguments`` field is a JSON *string* (the documented OTLP-scalar
    fallback), so it gets the valid-JSON sentinel instead — a marker-truncated JSON string would fail a
    consumer that parses it, and this keeps it parseable, matching :func:`_bounded_str` on the S3 attr."""
    blob = json.dumps(messages, ensure_ascii=False)
    if len(blob.encode("utf-8")) <= cap:
        return blob
    budget = max(256, cap - _BODY_STRUCTURAL_RESERVE)
    for m in messages:
        for part in m.get("parts", []):
            for field in ("content", "response"):
                v = part.get(field)
                if isinstance(v, str) and len(v.encode("utf-8")) > budget:
                    part[field] = _truncate_utf8(v, budget)
            if isinstance(part.get("arguments"), str):
                part["arguments"] = _bounded_str(part["arguments"], budget)  # keep JSON parseable
    blob = json.dumps(messages, ensure_ascii=False)
    if len(blob.encode("utf-8")) <= cap:
        return blob
    return json.dumps([{"type": "truncated", "reason": f"body exceeded {cap} bytes"}])


def _bounded_str(s: str | None, cap: int) -> str | None:
    """Bound a single redacted JSON-string attribute (tool arguments/result, S3 keys) to ``cap``
    UTF-8 bytes — over cap, replace it with a compact valid-JSON sentinel (truncating a JSON string
    mid-value would make it un-parseable). ``None`` passes through (``_clean`` drops it)."""
    if s is None or len(s.encode("utf-8")) <= cap:
        return s
    return json.dumps({"truncated": True, "reason": f"value exceeded {cap} bytes"})


class OtelSink:
    """Adapts the instrument-seam spans to OTLP GenAI semconv (:class:`~scigent.telemetry.instrument.Sink`).

    Construct only when ``SCIGENT_OTEL_ENDPOINT`` is set — building it pulls the process-wide provider,
    which lazy-imports the OTLP exporter, so construction IS the opt-in. Tests may inject their own
    ``provider`` (e.g. an ``InMemorySpanExporter``-backed one) to bypass the singleton.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        service_name: str = AGENT_SPAN_NAME,
        capture_bodies: bool = False,
        identity: Any = None,
        provider: Any = None,
        body_max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self._capture_bodies = capture_bodies
        # S4 (SOFT-2068): per-attribute body cap (UTF-8 bytes). The collector's max_attribute_bytes
        # must be raised to match, or it re-chops our already-bounded body (documented). Default 8 MiB.
        # Floor at 1 KiB so a degenerate ``SCIGENT_OTEL_BODY_MAX_BYTES`` (0/negative/absurdly small) can't
        # invert the S4 invariant: the valid-JSON sentinel (~60 B) and the ``_BODY_STRUCTURAL_RESERVE``
        # (512 B) must both fit UNDER the cap, or ``_bounded_*`` would emit an over-cap "bounded" body
        # (defeating the backend-chop protection) and ``budget = max(256, cap - 512)`` would exceed cap.
        self._body_max_bytes = max(1024, body_max_bytes)
        self._capture_warned = False  # one WARNING max if body capture is on but failing (F2)
        # obs5 (SOFT-1836): the router's identity denylist of SCIGENT's OWN live secrets, threaded into
        # every redact_body(...) call so this off-box sink scrubs them by exact value (esp. the
        # shapeless CLAUDE_CODE_OAUTH_TOKEN) — parity with the JSONL sink. Mutable so the
        # router can push a rebuilt denylist on in-process rotation via set_identity().
        self._identity = identity
        # Refuse cleartext body egress to a non-loopback host (raises → router degrades). Runs before
        # any provider work so a misconfigured endpoint never even opens an exporter.
        _guard_transport(endpoint, capture_bodies)
        prov = provider if provider is not None else _get_shared_provider(endpoint, service_name)
        self._tracer = prov.get_tracer("scigent.telemetry.otel")
        # Open-span bookkeeping (SOFT-1887): call_id (llm/tool/embedding) OR trace_id (agent, whose
        # call_id IS its trace_id) → live span, with never-evict-agent FIFO cap-eviction. An evicted
        # or displaced span is an orphan (a Pre whose Post never came), so it ends with ERROR status
        # (S1 / SOFT-2059) — never force-ended green with the eviction timestamp.
        self._open: OpenSpanMap[Any] = OpenSpanMap(
            close=lambda s: _end_span_with_error(s, "evicted: unpaired span (pre/post pairing bug)"),
            label="OtelSink",
        )
        # S1 (SOFT-2059): register for the atexit straggler drain (see ``_flush_shared_at_exit``).
        _ACTIVE_OTEL_SINKS.add(self)

    def set_identity(self, identity: Any) -> None:
        """Swap in a rebuilt identity denylist (SOFT-1836 rotation refresh). The router calls this
        via ``_maybe_refresh_identity`` when a tracked secret env-value changes; ``handle`` reads
        ``self._identity`` at redaction time, so the next captured body uses the new denylist. Plain
        assignment — an atomic reference rebind under CPython, no lock needed."""
        self._identity = identity

    # ── Sink protocol ────────────────────────────────────────────────────────────────────────
    def handle(self, span: Span) -> None:
        try:
            self._dispatch(span)
        except Exception:  # noqa: BLE001 — instrumentation must never break the kernel
            logger.exception("OtelSink failed handling %s", type(span).__name__)

    def _dispatch(self, span: Span) -> None:
        if isinstance(span, AgentPreSpan):
            msgs, fired = self._single_message_body(span.input_text, role="user")
            # SOFT-2605: machine narration gets its OWN attribute, never appended to the
            # role="user" body above — folding it in would re-attribute machine text as
            # user-authored, the exact merge SOFT-2370 removed from the kernel. Same
            # capture gate + redaction + size bound as every other body.
            fold_msgs, fold_fired = self._single_message_body(span.fold_prefix, role="system")
            fired = [*fired, *fold_fired]
            self._start(
                span.call_id,
                span.trace_id,
                f"invoke_agent {AGENT_SPAN_NAME}",
                SpanKind.INTERNAL,
                {
                    _OP: "invoke_agent",
                    _AGENT_NAME: AGENT_SPAN_NAME,
                    _CONVERSATION: span.session_id,
                    "scigent.turn_id": span.turn_id,
                    _INPUT_MSGS: msgs,
                    _FOLD_MSGS: fold_msgs,
                    "scigent.redaction_findings": _findings(fired),
                },
                root=True,
                agent=True,
                # SOFT-2095: a delegated child carries the parent's delegate_task id (obs3); _start
                # resolves it CROSS-SINK and nests the child agent under delegate_task instead of
                # opening a second root under the shared trace_id. None on the host → true root.
                parent_span_id=span.parent_span_id,
            )
        elif isinstance(span, AgentPostSpan):
            # AgentPostSpan carries no stop_reason → a sane default so the REQUIRED output
            # finish_reason isn't omitted (S2, SOFT-2068).
            msgs, fired = self._single_message_body(span.output_text, role="assistant", finish_reason="stop")
            self._finish(
                span.call_id,
                attrs={
                    _OUTPUT_MSGS: msgs,
                    "scigent.iterations_used": span.iterations_used,
                    "scigent.exit_reason": span.exit_reason,
                    "scigent.redaction_findings": _findings(fired),
                },
            )
        elif isinstance(span, LLMPreSpan):
            msgs, fired = self._llm_input(span.system, span.messages)
            self._start(
                span.call_id,
                span.trace_id,
                f"chat {span.model or 'unknown'}",
                SpanKind.CLIENT,
                {
                    _OP: "chat",
                    _PROVIDER: MODEL_PROVIDER.get(span.provider, span.provider),
                    _SYSTEM: MODEL_PROVIDER.get(span.provider, span.provider),
                    _REQ_MODEL: span.model or "unknown",
                    _REQ_MAX_TOKENS: span.max_tokens,
                    _CONVERSATION: span.session_id,
                    "scigent.turn_id": span.turn_id,
                    "scigent.effort": span.effort,
                    _INPUT_MSGS: msgs,
                    "scigent.redaction_findings": _findings(fired),
                },
            )
        elif isinstance(span, LLMPostSpan):
            # Output OutputMessage requires finish_reason; fall back to "stop" when the provider
            # returned no stop_reason but there is text (S2, SOFT-2068).
            msgs, fired = self._single_message_body(
                span.text, role="assistant", finish_reason=(span.stop_reason or "stop")
            )
            usage = span.usage or {}
            self._finish(
                span.call_id,
                attrs={
                    _USAGE_IN: normalized_input_tokens(usage),
                    _USAGE_OUT: usage.get("output"),
                    _FINISH: [span.stop_reason] if span.stop_reason else None,
                    "scigent.cost_usd": span.usd,
                    "scigent.usage.cache_read_tokens": usage.get("cache_read") or None,
                    "scigent.usage.cache_write_tokens": usage.get("cache_create") or None,
                    # SOFT-2467: reasoning is a SUB-COUNT of output_tokens (informational; already
                    # inside output — no standard GenAI key, so it rides the scigent.usage.* namespace).
                    # ``or None`` drops it when zero/absent, matching the cache fields above.
                    "scigent.usage.reasoning_tokens": usage.get("reasoning") or None,
                    _OUTPUT_MSGS: msgs,
                    "scigent.redaction_findings": _findings(fired),
                },
                # S1 (SOFT-2059): a failed LLM call (provider raise / cost-math raise at the router)
                # ends the span with ERROR + error.type=LLMError. Redacted like a tool error — the
                # provider exception can embed an echoed auth header / API key, and it rides the span
                # status off-box even with body capture off.
                status_error=None if span.success else (self._redact_error(span.error) or "llm call failed"),
                error_type="LLMError",
                latency_ms=span.latency_ms,
            )
        elif isinstance(span, ToolPreSpan):
            args, fired = self._tool_arguments(span.args)
            self._start(
                span.call_id,
                span.trace_id,
                f"execute_tool {span.tool_name}",
                SpanKind.INTERNAL,
                {
                    _OP: "execute_tool",
                    _TOOL_NAME: span.tool_name,
                    _CONVERSATION: span.session_id,
                    "scigent.turn_id": span.turn_id,
                    _TOOL_CALL_ARGS: args,
                    "scigent.redaction_findings": _findings(fired),
                },
            )
        elif isinstance(span, ToolPostSpan):
            result, fired = self._tool_result(span.result)
            self._finish(
                span.call_id,
                attrs={
                    _TOOL_CALL_RESULT: result,
                    "scigent.redaction_findings": _findings(fired),
                },
                status_error=None if span.success else (self._redact_error(span.error) or "tool call failed"),
                latency_ms=span.latency_ms,
            )
        elif isinstance(span, EmbeddingPreSpan):
            self._start(
                span.call_id,
                span.trace_id,  # None for embeddings — out-of-band memory ops, so a root span
                f"embeddings {span.model or 'unknown'}",
                SpanKind.CLIENT,
                {
                    _OP: "embeddings",
                    _PROVIDER: "openai",
                    _REQ_MODEL: span.model or "unknown",
                },
                root=True,
            )
        elif isinstance(span, EmbeddingPostSpan):
            self._finish(
                span.call_id,
                attrs={
                    _USAGE_IN: span.input_tokens,
                    "scigent.cost_usd": span.usd,
                    "scigent.vector_count": span.vector_count,
                },
                latency_ms=span.latency_ms,
            )
        # Any other span type (none today) is silently ignored — a sink handles only what it maps.

    def _redact_error(self, error: str | None) -> str | None:
        """Redact a tool-error string before it becomes the OTLP span status description.

        SECURITY: this is NOT gated on ``capture_bodies`` — the error rides the span *status* on
        every failed tool call (even with body capture off), and tool errors routinely embed the
        offending request (``Authorization: Bearer …``, a DSN password, a key echoed in a
        traceback). Since this sink egresses off-box, the raw error must never leave unredacted.
        Applies the identity denylist (SOFT-1836).
        Defensive — never raises."""
        if not error:
            return error
        try:
            cleaned, _ = redact_body(error, identity=self._identity)
            return cleaned
        except Exception:  # noqa: BLE001 — telemetry must never break the kernel
            logger.debug("OtelSink: tool-error redaction failed", exc_info=True)
            return "[REDACTION_ERROR]"

    # ── body capture (obs5) ──────────────────────────────────────────────────────────────────
    def _capture_failed(self, what: str) -> tuple[None, list[str]]:
        """Uniform swallow for a body-capture helper: always ``(None, [])`` (never a partial body),
        DEBUG the traceback, and — because verbose capture is an EXPLICIT opt-in — emit ONE
        process-visible WARNING the first time capture fails while it's on, so the user learns their
        requested bodies are being dropped instead of the failure hiding at DEBUG (F2)."""
        logger.debug("OtelSink: %s capture failed", what, exc_info=True)
        if self._capture_bodies and not self._capture_warned:
            self._capture_warned = True
            logger.warning(
                "OtelSink: verbose body capture is on but failing (%s) — bodies will be omitted from spans",
                what,
            )
        return None, []

    def _single_message_body(
        self, text: str | None, *, role: str, finish_reason: str | None = None
    ) -> tuple[str | None, list[str]]:
        """A one-message ``input``/``output.messages`` JSON blob from a bare string (agent turn or an
        LLM response), or ``(None, [])`` when capture is off / no text. v1.37 shape: ``{role, parts}``,
        plus ``finish_reason`` for OUTPUT messages only (``finish_reason`` non-None) — input
        ``ChatMessage`` = ``[role, parts]`` and must not carry it (S2, SOFT-2068)."""
        if not self._capture_bodies or not text:
            return None, []
        try:
            parts, fired = content_to_parts(text, identity=self._identity)
            msg: dict[str, Any] = {"role": role, "parts": parts}
            if finish_reason is not None:
                msg["finish_reason"] = finish_reason
            return _bounded_messages_json([msg], self._body_max_bytes), fired
        except Exception:  # noqa: BLE001 — telemetry must never break the kernel
            return self._capture_failed(f"{role} message")

    def _llm_input(
        self, system: str | list[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> tuple[str | None, list[str]]:
        """Redacted structured ``input.messages`` for an LLM span: a system message (when non-empty)
        followed by one message per turn message, each mapped to typed v1.37 ``parts`` via
        :func:`content_to_parts` (so an assistant ``tool_use`` / a user ``tool_result`` become typed
        parts, not flattened strings). Input messages carry NO ``finish_reason``. Messages that yield
        no parts (empty content) are skipped so no empty-``parts`` ChatMessage is emitted."""
        if not self._capture_bodies:
            return None, []
        try:
            out: list[dict[str, Any]] = []
            fired: list[str] = []

            def _add(role: str, raw: Any) -> None:
                # Skip a message that yields no parts (empty content) so no empty-``parts`` ChatMessage
                # is emitted — keeping that invariant in one place for both the system + turn messages.
                parts, ids = content_to_parts(raw, identity=self._identity)
                if parts:
                    out.append({"role": role, "parts": parts})
                    fired.extend(ids)

            system_text = flatten_content(system)
            if system_text:
                _add("system", system_text)
            for m in messages or []:
                role = m.get("role", "user") if isinstance(m, dict) else "user"
                _add(role, m.get("content") if isinstance(m, dict) else m)
            return (_bounded_messages_json(out, self._body_max_bytes) if out else None), fired
        except Exception:  # noqa: BLE001
            return self._capture_failed("LLM input")

    def _tool_arguments(self, args: dict[str, Any]) -> tuple[str | None, list[str]]:
        if not self._capture_bodies:
            return None, []
        try:
            cleaned, fired = redact_body(json.dumps(args, default=str), identity=self._identity)
            return _bounded_str(cleaned, self._body_max_bytes), fired  # cap AFTER redaction (S4)
        except Exception:  # noqa: BLE001
            return self._capture_failed("tool arguments")

    def _tool_result(self, result: str | None) -> tuple[str | None, list[str]]:
        if not self._capture_bodies or not result:
            return None, []
        try:
            cleaned, fired = redact_body(result, identity=self._identity)
            return _bounded_str(cleaned, self._body_max_bytes), fired  # cap AFTER redaction (S4)
        except Exception:  # noqa: BLE001
            return self._capture_failed("tool result")

    # ── span lifecycle ───────────────────────────────────────────────────────────────────────
    def _start(
        self,
        key: str,
        trace_id: str | None,
        name: str,
        kind: SpanKind,
        attrs: dict[str, Any],
        *,
        root: bool = False,
        agent: bool = False,
        parent_span_id: str | None = None,
    ) -> None:
        # Look up the parent under the map's lock; create OUTSIDE it (start_span is a pure factory
        # here — explicit context, no shared state — so holding a lock across it would needlessly
        # serialize span creation across every session sharing this sink).
        if root and parent_span_id:
            # SOFT-2095: a delegated child's agent span (root=True by kind, but carrying a delegation
            # parent). The parent's delegate_task span lives in the HOST sink's map — unreachable from
            # this child's own sink — so resolve it CROSS-SINK by id and nest the child agent span
            # UNDER delegate_task instead of opening a second root under the shared trace_id. A miss →
            # clean root (empty Context below), the pre-fix behavior.
            parent = _find_open_span(parent_span_id)
        else:
            parent = None if root else self._open.parent(trace_id)
        # A root/uncorrelated span passes an EMPTY Context (not None): start_span(context=None) reads
        # the AMBIENT contextvar, so it would silently nest under any in-process OTel span active on
        # the thread (e.g. httpx auto-instrumentation) — an empty Context forces a true root.
        ctx = set_span_in_context(parent) if parent is not None else Context()
        span = self._tracer.start_span(name, context=ctx, kind=kind, attributes=_clean(attrs))
        # Register after creation (SOFT-1887): open() ends any displaced duplicate-key span and
        # enforces the never-evict-agent FIFO cap, warning on a cap hit.
        self._open.open(key, span, agent=agent)

    def _finish(
        self,
        key: str,
        *,
        attrs: dict[str, Any] | None = None,
        status_error: str | None = None,
        error_type: str = "ToolError",
        latency_ms: float | None = None,
    ) -> None:
        span = self._open.pop(key)
        if span is None:
            # Normal for a sink registered mid-turn; a systematic keying bug would also drop every
            # Post here — debug so a break is surfaceable without normal-case noise.
            logger.debug("OtelSink: unpaired post for key %r (no open span)", key)
            return
        for k, v in _clean(attrs or {}).items():
            span.set_attribute(k, v)
        if status_error:
            # ``error_type`` distinguishes the failing operation on standards GenAI error views
            # ("ToolError" for a failed tool, "LLMError" for a failed LLM call — S1/SOFT-2059).
            span.set_status(Status(StatusCode.ERROR, status_error))
            span.set_attribute(_ERROR_TYPE, error_type)
        # D2 (SOFT-2068): make the exported duration reflect the authoritative measured latency rather
        # than the emit-order-skewed seam observation. ``span.start_time`` is the SDK's own epoch-ns
        # start (co-located on the span — no parallel dict to desync on eviction), so start+latency
        # yields a duration exactly equal to ``latency_ms``. Truthy check: a 0.0 (the S1 failed-post
        # sentinel — no real measurement) or None falls to the natural ``end()``. ``getattr`` guards a
        # NonRecordingSpan (sampled-out / non-SDK provider), which has no ``start_time`` — fall to
        # natural ``end()`` rather than raising (which the sink's swallow would turn into a lost span).
        start_ns = getattr(span, "start_time", None)
        if latency_ms and start_ns is not None:
            span.end(end_time=start_ns + int(latency_ms * 1_000_000))
        else:
            span.end()
        # (SOFT-2068) one span handed to the BatchSpanProcessor = one delivery-denominator unit. Bumped
        # ONLY on this paired-Post path — NOT on the unpaired-None early return above, and NOT in
        # ``_end_span_with_error`` (evicted/drained stragglers), so force-finished stragglers are
        # excluded from the denominator.
        delivery_health.note_finish()

    def _drain_open_with_error(self) -> None:
        """End every still-open span with ERROR — a turn cut short at process exit would otherwise be
        dropped (BatchSpanProcessor exports only ended spans) (S1 / SOFT-2059). Called from the atexit hook; ``drain`` clears the
        map so it is safe to call repeatedly. One bad span can't abort the loop."""
        for span in self._open.drain():
            try:
                _end_span_with_error(span, "process exit: span never completed")
            except Exception:  # noqa: BLE001 — teardown must not raise
                pass


def _findings(fired: list[str]) -> list[str] | None:
    """Dedup + sort fired redaction-class ids for the ``scigent.redaction_findings`` attribute (parity
    with the JSONL sink); ``None`` when nothing fired so ``_clean`` omits it."""
    return sorted(set(fired)) or None
