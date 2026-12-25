"""Instrument seam: one emit point, fan-out to telemetry sinks (obs0 / SOFT-1705).

A :class:`SinkRegistry` holds zero or more sinks; :meth:`SinkRegistry.emit`
fans a frozen span to each. **Zero sinks registered ⇒ emit is a no-op**, so the
kernel's behavior with telemetry disabled is byte-identical to before this seam
existed. :class:`TelemetryLogger` becomes the first sink (:class:`TelemetryLoggerSink`);
a future OTLP sink (obs2a / SOFT-1707) registers alongside it and receives the
same spans with no call-site edits.

Spans hold their dict/list fields **by reference (no copy)** — the hot path
passes the same message/args/tool payloads the logger reads today; pre/post
spans correlate by ``call_id`` (the existing join key).

Scope (obs0): the *telemetry* channel only. The live ``Callbacks`` bus is
per-agent and stays at its call sites; routing it through an observer seam is
obs0.5 (SOFT-1715).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class Span:
    """Marker base for instrument spans (frozen; code-shape rule 4).

    obs1 (SOFT-1706): every span carries the correlation ids a sink needs to
    reconstruct the trace tree.

    - ``trace_id`` — the per-user-request root, minted once at the top of
      ``ScigentAgent.run_conversation`` and shared by every span of that request
      (LLM calls + their tool calls). **Transient**: it lives on the agent only
      for the request and is never persisted as cross-turn state (L0 invariant).
    - ``parent_span_id`` — the span that caused this one. A tool span's parent is
      the LLM call that requested it; the worker LLM span itself is the request
      root (``None``).
    - ``span_id`` is deliberately NOT a field: each span's ``call_id`` **is** its
      span id (the issue's "span_id is its alias"), so a pre/post pair shares one
      id — exactly one OTLP span, opened at pre and closed at post.

    Both fields default to None so the ~13 context-less ``router.send`` sites and
    the embedding path construct spans unchanged (no trace ⇒ ``None`` — a span WAS
    emitted but carries no correlation, so a downstream GROUP BY trace_id filters it
    cleanly rather than collapsing every uncorrelated send into one ``""`` bucket).
    ``kw_only`` so subclasses can add their own (some already defaulted) fields
    without tripping dataclass field-ordering — all emit sites already build
    spans by keyword.
    """

    trace_id: str | None = None
    parent_span_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class AgentPreSpan(Span):
    """The per-user-request turn root (obs2a, SOFT-1707).

    Opened at the top of the kernel loop and closed when the turn's final text is ready, it
    ENVELOPS every LLM + tool span of the request so a trace backend (OTLP) renders
    one ``agent → [llm, tool, llm, …]`` tree rather than the N disjoint LLM roots obs1 emits on
    its own. The LLM call correctly *ends* when the model returns its tool request; the tool then
    runs as a **sibling** under this agent span — resolving the "LLM span closes before its tools"
    incoherence without over-reporting LLM latency.

    Its ``call_id`` **is** the request ``trace_id`` (one agent span per trace). ``session_id``
    groups the turn into a backend session. ``parent_span_id`` is ``None`` on the host root — but a
    DELEGATED child carries the parent's ``delegate_task`` span id here (SOFT-2095): the live-SDK
    sinks resolve it cross-sink (a delegated child builds its own sink; the parent span lives in the
    HOST sink's open-span map) and nest the child agent span UNDER ``delegate_task`` instead of
    opening a second root under the shared ``trace_id``. This is the SAME backend-neutral
    ``parent_span_id`` obs3 already sets — no backend-specific field is needed.

    ``input_text`` (obs polish, SOFT-1868): the turn's user message, carried by reference so the sink
    can annotate the root span's ``input_data`` when body capture is on — otherwise the trace list
    reads "No content" at the root because the real I/O lives on child LLM spans. Redacted + gated on
    ``capture_bodies`` in the sink, exactly like ``LLMPostSpan.text``; ``None`` keeps every existing
    call site byte-identical.

    ``fold_prefix`` (SOFT-2605): the MACHINE narration this turn relays — a ``[supervisor: …]`` job
    notice or a ``[background task …]`` child notice. It rides BESIDE ``input_text``, never inside
    it, for the same reason SOFT-2370 split the two channels in the kernel: machine narration is not
    something the user said. A machine-only wake (``inject_turn`` / ``inject_child_turn``) carries
    ``user_message=""``, so before this field such a turn traced with no input at all while the
    worker received the whole block.

    Sinks MUST render it as its own message/attribute rather than folding it into the user-role
    body — OTel's ``_single_message_body`` hardcodes
    ``role="user"``, so concatenating would re-attribute machine text as user-authored in the trace,
    which is exactly the merge SOFT-2370 exists to prevent. Same redaction and ``capture_bodies``
    gate as ``input_text``; ``""`` keeps every existing span byte-identical.

    EGRESS ONLY: no gate, classifier, or decision ever reads a span back — ``SinkRegistry.emit``
    discards sink return values. So unlike ``user_message``, this field is not part of the
    SOFT-2370 clean channel; ``soul_check`` and ``dispatch`` keep reading ``user_message`` alone.
    """

    call_id: str
    session_id: str
    turn_id: int
    input_text: str | None = None
    fold_prefix: str = ""


@dataclass(frozen=True, kw_only=True)
class AgentPostSpan(Span):
    call_id: str
    session_id: str
    turn_id: int
    iterations_used: int
    exit_reason: str | None = None
    # obs polish (SOFT-1868): the turn's final response text → the root span's output_data (redacted,
    # gated on capture_bodies). None keeps existing call sites byte-identical.
    output_text: str | None = None


@dataclass(frozen=True, kw_only=True)
class LLMPreSpan(Span):
    call_id: str
    role: str
    provider: str
    model: str
    effort: str
    system: str | list[dict[str, Any]]
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    max_tokens: int
    # obs1: LLM events now carry session/turn (tool events already did) so a turn's
    # LLM call stitches to its tool calls. Optional — only the worker turn supplies
    # them; secondary calls (novelty/report/gates/compression/…) leave them None.
    session_id: str | None = None
    turn_id: int | None = None


@dataclass(frozen=True, kw_only=True)
class LLMPostSpan(Span):
    call_id: str
    stop_reason: str | None
    tool_calls: list[dict[str, Any]]
    usage: dict[str, int]
    usd: float
    latency_ms: float
    text_chars: int
    session_id: str | None = None
    turn_id: int | None = None
    cache_breakpoint_hits: list[dict[str, Any]] | None = None
    # SOFT-3459 PR1: provider-neutral quality decision, already allowlisted by the router. None keeps
    # unarmed calls and unrelated providers absent from persisted JSONL rather than writing null.
    provider_quality: dict[str, Any] | None = None
    # obs5 (SOFT-1710): the FULL response text, carried by reference for verbose capture. The
    # sink only persists it when verbose is on, always redacted; None/ignored otherwise. Default
    # keeps every existing call site byte-identical.
    text: str | None = None
    # S1 (SOFT-2059): a failed LLM call. The router guarantees a Post even when provider.send (or
    # the cost math) raises, with success=False + a redact-at-sink error string, so the open span
    # ends with ERROR instead of leaking + vanishing from OTLP. Mirrors ToolPostSpan.success/error.
    # Defaults keep the single construction site (router.send) and every sink byte-identical on the
    # success path.
    success: bool = True
    error: str | None = None


@dataclass(frozen=True, kw_only=True)
class EmbeddingPreSpan(Span):
    """A per-sentence embedding batch is about to be sent (emb2, SOFT-1730). Dedicated — NOT an
    LLMPreSpan — because embeddings carry no role/effort/system/messages/tools/stop_reason, and
    reusing the LLM span would pollute those aggregations with meaningless fields."""

    call_id: str
    model: str
    input_count: int


@dataclass(frozen=True, kw_only=True)
class EmbeddingPostSpan(Span):
    call_id: str
    model: str
    input_tokens: int
    usd: float
    latency_ms: float
    vector_count: int


@dataclass(frozen=True, kw_only=True)
class ToolPreSpan(Span):
    call_id: str
    tool_name: str
    args: dict[str, Any]
    session_id: str
    turn_id: int


@dataclass(frozen=True, kw_only=True)
class ToolPostSpan(Span):
    call_id: str
    tool_name: str
    success: bool
    latency_ms: int
    result_chars: int
    error: str | None
    # obs5 (SOFT-1710): the FULL tool-result text, carried by reference for verbose capture. The
    # sink only persists it when verbose is on, always redacted; None/ignored otherwise. Default
    # keeps every existing call site byte-identical.
    result: str | None = None
    # k4/k8 (SOFT-1721/1725): tool-result-cache facts ride the tool's own Post span instead of a separate
    # ToolCacheSpan — the cache event IS an attribute of the tool call, so it folds into the one span the
    # sink already stitches from Pre+Post (no sidecar, no fold-by-call_id). ``cache_hit`` is None when the
    # cache wasn't consulted (uncacheable / volatile / no partition / cache fault), True on a served hit,
    # False on a miss. ``tokens_saved`` ≈ raw chars kept out of context / 4 on a hit (else 0);
    # ``tokens_revealed`` ≈ revealed chars / 4 on an expand drill (the counterpart — a drill ADDS to
    # context). ``cache_key`` is the partition-scoped key (hit/put), else "". All default so every
    # non-cache Post call site is byte-identical.
    cache_hit: bool | None = None
    tokens_saved: int = 0
    tokens_revealed: int = 0
    cache_key: str = ""
    # D10 (SOFT-2164): the kernel caps an over-size result with a LOSSY ``text[:max_chars]`` before caching.
    # ``result_truncated`` is True when that cap actually fired for this call; ``result_chars_original`` is the
    # pre-cap character count (0 when not truncated). Both default so every existing (non-truncated) Post call
    # site stays byte-identical, and both sinks emit them ONLY when ``result_truncated`` — visibility only, the
    # cap behavior is unchanged.
    result_truncated: bool = False
    result_chars_original: int = 0


@runtime_checkable
class Sink(Protocol):
    """Anything that consumes spans. Sinks handle only the span types they care
    about and ignore the rest."""

    def handle(self, span: Span) -> None: ...


class SinkRegistry:
    """Fan-out of spans to registered sinks.

    Same fan-out shape as the codebase's other observer buses (e.g.
    ``scigent/delegation/child_events.py``): a list
    of subscribers, ``register``/``deregister``, and ``emit`` iterating a snapshot
    with a per-subscriber swallow. Distinct from those (which carry ``Callable``
    subscribers and live as module singletons) because this one carries typed
    ``Sink`` objects and is **instance-scoped on the router** — so it needs no
    ``_reset_for_tests`` hatch.

    Best-effort: a raising sink never breaks the kernel hot path and never blocks
    later sinks (rule 10). Registration happens at construction time (router
    __init__), so ``emit`` iterates a snapshot and needs no lock; the only sink
    today — :class:`TelemetryLoggerSink` — wraps a TelemetryLogger that is itself
    internally thread-safe.
    """

    def __init__(self) -> None:
        self._sinks: list[Sink] = []

    def register(self, sink: Sink) -> None:
        self._sinks.append(sink)

    def deregister(self, sink: Sink) -> None:
        try:
            self._sinks.remove(sink)
        except ValueError:
            pass

    @property
    def has_sinks(self) -> bool:
        return bool(self._sinks)

    def new_call_id(self) -> str:
        """A correlation id, minted only when a sink will consume it — so the
        telemetry-disabled path stays id-free (``""``), byte-identical to before."""
        return str(uuid.uuid4()) if self._sinks else ""

    def new_trace_id(self) -> str:
        """The per-user-request trace root (obs1 / SOFT-1706). Same mint-only-when-
        consumed discipline as :meth:`new_call_id`: ``""`` when no sink is registered,
        so the telemetry-disabled turn boundary allocates nothing."""
        return str(uuid.uuid4()) if self._sinks else ""

    def emit(self, span: Span) -> None:
        for sink in tuple(self._sinks):  # snapshot; registration is construction-time
            try:
                sink.handle(span)
            except Exception:  # noqa: BLE001 — instrumentation must never break the kernel
                # Swallow per rule 10 (a telemetry/OTLP failure must never break a
                # turn), but stay observable — mirror EventBus (events.py:79) so a
                # dead sink is discoverable instead of silently dropping spans.
                logger.exception("instrument sink %r raised handling %s", sink, type(span).__name__)


class TelemetryLoggerSink:
    """Adapts the existing :class:`TelemetryLogger` to the :class:`Sink` protocol:
    each span maps to the logger's matching ``log_*`` method with identical fields
    (so JSONL output is byte-identical to the pre-seam direct calls)."""

    def __init__(self, logger: Any) -> None:  # TelemetryLogger (Any avoids an import cycle risk)
        self._logger = logger

    def handle(self, span: Span) -> None:
        if isinstance(span, ToolPreSpan):
            self._logger.log_tool_pre_call(
                call_id=span.call_id,
                tool_name=span.tool_name,
                args=span.args,
                session_id=span.session_id,
                turn_id=span.turn_id,
                trace_id=span.trace_id,
                parent_span_id=span.parent_span_id,
            )
        elif isinstance(span, ToolPostSpan):
            self._logger.log_tool_post_call(
                call_id=span.call_id,
                success=span.success,
                latency_ms=span.latency_ms,
                result_chars=span.result_chars,
                error=span.error,
                trace_id=span.trace_id,
                parent_span_id=span.parent_span_id,
                result=span.result,
                # k4/k8 (SOFT-1721/1725): forward the cache facts so the JSONL trace records them too (the DD
                # sink already maps them). The logger only writes each when meaningful, so non-cache Post lines
                # stay byte-identical.
                cache_hit=span.cache_hit,
                tokens_saved=span.tokens_saved,
                tokens_revealed=span.tokens_revealed,
                cache_key=span.cache_key,
                # D10 (SOFT-2164): forward the lossy-cap facts so the JSONL trace records a truncated
                # tool result; the logger writes them only when result_truncated (byte-identical otherwise).
                result_truncated=span.result_truncated,
                result_chars_original=span.result_chars_original,
            )
        elif isinstance(span, LLMPreSpan):
            self._logger.log_pre_call(
                call_id=span.call_id,
                role=span.role,
                provider=span.provider,
                model=span.model,
                effort=span.effort,
                system=span.system,
                messages=span.messages,
                tools=span.tools,
                max_tokens=span.max_tokens,
                session_id=span.session_id,
                turn_id=span.turn_id,
                trace_id=span.trace_id,
                parent_span_id=span.parent_span_id,
            )
        elif isinstance(span, LLMPostSpan):
            self._logger.log_post_call(
                call_id=span.call_id,
                stop_reason=span.stop_reason,
                tool_calls=span.tool_calls,
                usage=span.usage,
                usd=span.usd,
                latency_ms=span.latency_ms,
                text_chars=span.text_chars,
                cache_breakpoint_hits=span.cache_breakpoint_hits,
                provider_quality=span.provider_quality,
                session_id=span.session_id,
                turn_id=span.turn_id,
                trace_id=span.trace_id,
                parent_span_id=span.parent_span_id,
                text=span.text,
                success=span.success,
                error=span.error,
            )
        elif isinstance(span, EmbeddingPreSpan):
            self._logger.log_embedding_pre_call(
                call_id=span.call_id,
                model=span.model,
                input_count=span.input_count,
            )
        elif isinstance(span, EmbeddingPostSpan):
            self._logger.log_embedding_post_call(
                call_id=span.call_id,
                model=span.model,
                input_tokens=span.input_tokens,
                usd=span.usd,
                latency_ms=span.latency_ms,
                vector_count=span.vector_count,
            )
