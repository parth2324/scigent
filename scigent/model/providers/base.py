"""ProviderClient ABC: the provider contract every model feature talks to through the router.

Features never name a provider. They ask the :class:`~scigent.model.router.ModelRouter` for "a
model" for a role, and read what that provider can do from :class:`ProviderCapabilities` and the
vocabulary methods below (models, efforts, windows). Adding a provider is a strict extension: a new
``ProviderClient`` subclass registered in :mod:`scigent.model.providers.registry`.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field

# Re-exported (not used within this module): the seam guards in ``claude_code``, ``tools.mcp_server``
# and ``kernel.agent`` import ``_EXPAND_TOOL_NAME`` from here — see the note at its former definition site.
from scigent.tool_cache import TOOL_NAME as _EXPAND_TOOL_NAME  # noqa: F401

# Streaming callback: receives incremental text chunks. The kernel passes a
# bundle of these (see ``scigent.kernel.callbacks``); providers only need to know
# they may get a single text-delta callable.
StreamCallback = Callable[[str], None]

# Tool-progress callback: ``(tool_name, status)`` where status ∈ {"starting", "done", "error"}.
# Re-declared here (NOT imported from ``scigent.kernel.callbacks``) to keep the provider layer free of
# kernel imports — mirrors ``StreamCallback``.
ToolProgressCallback = Callable[[str, str], None]

# Thinking callback (SOFT-3017): receives incremental EXTENDED-THINKING chunks. A separate rail from
# ``StreamCallback`` on purpose — thinking is not the assistant's reply, and a consumer renders it
# differently (a collapsible reasoning section, not the answer bubble); folding the two would splice
# private reasoning into the user-visible text. Providers that do not surface thinking simply never
# call it.
ThinkingCallback = Callable[[str], None]


ProviderPermanentFailureKind = Literal["quota", "auth"]


class ProviderCapacityError(RuntimeError):
    """A retryable provider-capacity failure with a locally authored user-safe message.

    Parameters
    ----------
    message : str
        Actionable message safe to expose to the user.
    provider : str
        User-facing provider brand that reported the capacity failure.

    Notes
    -----
    ``provider`` is the user-facing brand, which may differ from the cost/telemetry attribution key
    (``ProviderClient.name``); permanent failures carry ``provider.name``.
    """

    def __init__(self, message: str, *, provider: str) -> None:
        super().__init__(message)
        self.provider = provider
        self.public_message = message


class ProviderPermanentError(RuntimeError):
    """A provider/account failure that retrying the same provider cannot repair.

    Parameters
    ----------
    message : str
        Human-readable diagnostic for logs and exception chaining.
    provider : str
        Stable provider name that classified the failure.
    kind : ProviderPermanentFailureKind
        Closed permanent-failure category understood by provider-neutral callers.
    code : str | None, optional
        Optional structured provider error code or type that triggered classification.
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        kind: ProviderPermanentFailureKind,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.kind = kind
        self.code = code


class ProviderUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_create_tokens: int = 0
    # SOFT-3385: 1-hour cache-write slice of ``cache_create_tokens``. Already INSIDE
    # ``cache_create_tokens`` (the aggregate write count), so ``usage_to_usd`` subtracts
    # it before applying the 5m ``cache_create`` rate and bills this slice at
    # ``cache_create_1h``. Defaults 0 — providers that do not split TTLs leave it
    # untouched. Analogous to ``reasoning_tokens``.
    cache_create_1h_tokens: int = 0
    # SOFT-2467: OpenAI reasoning models report a SUB-COUNT of output_tokens spent on hidden
    # reasoning (``completion_tokens_details.reasoning_tokens``). Informational only — it is
    # already INSIDE output_tokens, so it MUST NOT be billed additively. Defaults 0 (providers
    # without the concept leave it untouched).
    reasoning_tokens: int = 0


class ToolEvent(TypedDict, total=False):
    """One worker-executed tool call, buffered at the claude_code handler seam and
    surfaced to the kernel via :attr:`ProviderResponse.tool_events` (k4 / SOFT-1721).

    The kernel can't otherwise see worker-run tools — the claude_code provider returns
    ``tool_calls=[]`` because the SDK runs them in its own loop. k6 consumes these into
    the recorded transcript; obs1 reads the cache fields for dedup measurement.
    """

    key: str  # partition-scoped cache key; "" when uncacheable (volatile / internal / no partition)
    name: str
    args: dict[str, Any]
    result: str  # EXACTLY the text returned to the model (1:1): the served stub when cached, the raw when
    # volatile/uncacheable — "live == recorded", so k6 records what the worker actually saw. The full raw
    # lives only in the cache (drillable via expand), never on this event.
    raw_len: int  # byte length of the whole raw (from the cache entry) — the ONLY thing obs1 needs off the
    # raw, for the ``tokens_saved`` metric on a hit. 0 when uncacheable (no saving to measure).
    is_error: bool
    cache_hit: bool  # served from cache (execution skipped)
    internal: bool  # the expand_tool_result drill wire — never cached/stubbed. Shapes the obs span as a
    # drill (tokens_revealed, cache_hit=None; see drain_worker_events); it is NOT a transcript gate — the
    # drill IS recorded as an a/u pair on BOTH backends (k6 _synthesize_worker_tool_messages has no internal
    # check), matching the api path, so the two worker backends do not diverge.


# The name of the internal expand-drill wire (k8's ``expand_tool_result``). Recognized at EVERY
# tool-execution seam (kernel ``_invoke_tool`` + both worker seams) as a never-cached internal route:
# an expand result is a raw sub-tree slice, not a fresh tool call, so it bypasses get/put/stub and is
# buffered as a ToolEvent with ``internal=True`` (the flag drives obs-span shaping, not transcript gating —
# the drill is still recorded as an a/u pair, same as any tool call). The name is imported from
# ``scigent.tool_cache`` (``TOOL_NAME`` — the tool's own canonical identity) rather than re-declared here, so
# the seam guards and the tool itself share ONE source of truth and can never drift (SOFT-1721).


def make_tool_event(
    *,
    name: str,
    args: dict[str, Any],
    result: str,
    key: str = "",
    raw_len: int = 0,
    is_error: bool = False,
    cache_hit: bool = False,
    cache_active: bool = False,
    internal: bool = False,
) -> ToolEvent:
    """Build a :class:`ToolEvent` with the k4 defaults, so both execution seams emit an
    identical shape (k6 / obs1 consume it by fixed keys). ``result`` is the text returned to the model
    1:1; ``raw_len`` (from the cache entry) is set only when it matters — a cache hit.

    ``cache_active`` records whether the call was actually cache-consulted (cache present, not volatile,
    not internal). The drain uses it to emit ``cache_hit=None`` for uncacheable tools (parity with the
    kernel seam) instead of mislabeling them as a miss (C4#1). Default False keeps back-compat."""
    return {
        "key": key,
        "name": name,
        "args": args,
        "result": result,
        "raw_len": raw_len,
        "is_error": is_error,
        "cache_hit": cache_hit,
        "cache_active": cache_active,
        "internal": internal,
    }


class ProviderResponse(BaseModel):
    text: str
    thinking: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    stop_reason: str | None = None
    usage: ProviderUsage = Field(default_factory=ProviderUsage)
    raw: dict[str, Any] | None = None
    # ``billing`` distinguishes metered calls (``"api"``) from subscription-paid calls
    # (``"subscription"``). The cost ledger uses this to skip USD computation on subscription rows.
    billing: str = "api"
    # Worker-executed tool calls buffered at the claude_code handler seam (k4 / SOFT-1721).
    # Empty on the kernel-direct path — there the kernel already sees the calls it dispatched
    # (provider returns them in ``tool_calls``); only the SDK-internal worker loop is opaque.
    tool_events: list[dict[str, Any]] = Field(default_factory=list)
    # Ledger v2: the validated reply envelopes of the turn (``ReplyEnvelope.as_dict()``, in order).
    # Empty unless the provider ``supports_reply_schema`` and the send carried ``extra["reply_schema"]``.
    reply_envelopes: list[dict[str, Any]] = Field(default_factory=list)
    # The schema-validated JSON object of a send the router constrained to a caller's schema through
    # ``extra["reply_schema"]`` (``ModelRouter.send(structured=...)``) when that object is not a reply
    # envelope. ``None`` when the send carried no schema or the provider returned no valid object.
    structured_output: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProviderCapabilities:
    """What a provider can do, read by features instead of checking a provider's name.

    Every flag defaults to the conservative answer, so a new provider opts in explicitly.

    Attributes
    ----------
    owns_tool_loop : bool
        The provider runs the tool-use loop itself (tools execute inside its process) and returns
        ``tool_calls=[]`` with the executed calls in ``ProviderResponse.tool_events``. When False the
        caller must dispatch ``ProviderResponse.tool_calls`` itself.
    supports_session_resume : bool
        The provider can continue a prior conversation from a resume handle
        (``extra["resume_session_id"]``), so the caller sends only the new user delta.
    accepts_workdir : bool
        The provider honours ``extra["cwd"]`` as the working directory of its tool loop.
    accepts_governance_handles : bool
        The provider accepts the kernel's governance handles in ``extra``: ``tool_specs``,
        ``can_use_tool``, ``registry_lookup``, ``capability``, the tool-cache handles and the
        ``on_*`` tool callbacks, plus ``effort`` / ``max_turns`` / ``authoritative_session_id``.
    can_deliver_tool_text : bool
        Text appended to a tool result (advisories, skill manuals) reaches the model.
    supports_structured_output : bool
        The provider enforces ``extra["response_format"]`` (a JSON schema) natively. When False the
        router strips it and asks for the schema in the system prompt instead.
    supports_live_sessions : bool
        The provider can route a governed send to a persistent per-session process
        (``extra["session_key"]``); see :meth:`ProviderClient.live_session_eligible`.
    subscription_billed : bool
        Calls are paid by a subscription plan, not metered per token.
    supports_mid_turn_steer : bool
        A user message can be written into a send that is still running (see
        :meth:`ProviderClient.steer`): the model reads it at its next step and the running send's
        response covers it. When False a caller holds the message for a later send.
    text_roles_only : bool
        The provider serves plain or structured text completions only (reviewer, classifier,
        extractor, synth, curator, belief) and never the ``worker`` role: the router refuses to
        resolve it for ``worker``. Set by the opt-in API providers (see
        :data:`API_TEXT_ROLE_CAPABILITIES`).
    supports_reply_schema : bool
        Each governed worker turn can be constrained to the reply-envelope JSON schema passed as
        ``extra['reply_schema']``; the provider returns the validated envelopes in
        ``ProviderResponse.reply_envelopes``, sets ``text`` to their ``msg``, and streams the ``msg``
        field live through ``stream_callback``. When False the router strips ``reply_schema`` and the
        turn is a plain reply. The same seam enforces any caller schema the router passes as
        ``extra['reply_schema']`` for ``ModelRouter.send(structured=...)`` (the CLI's ``output_format``
        JSON schema): the validated object is returned in ``ProviderResponse.structured_output``.
    """

    owns_tool_loop: bool = False
    supports_session_resume: bool = False
    accepts_workdir: bool = False
    accepts_governance_handles: bool = False
    can_deliver_tool_text: bool = False
    supports_structured_output: bool = False
    supports_live_sessions: bool = False
    subscription_billed: bool = False
    supports_mid_turn_steer: bool = False
    text_roles_only: bool = False
    supports_reply_schema: bool = False


#: The capability ceiling of every opt-in, metered API provider: no richer than the subscription
#: path. No tool loop (so never the worker), no native structured output (the router asks for the
#: schema in the system prompt, as it does for the subscription provider), no session resume, live
#: sessions, governance handles or mid-turn steer.
API_TEXT_ROLE_CAPABILITIES = ProviderCapabilities(text_roles_only=True)


def missing_api_key_problem(env_name: str) -> str | None:
    """``check_auth`` answer for an opt-in API provider: ``None`` when ``env_name`` holds a key."""
    return None if os.environ.get(env_name, "").strip() else f"{env_name} is not set"


def require_api_key(env_name: str, *, provider: str) -> str:
    """The key an opt-in API provider reads from ``env_name``; a permanent auth failure when unset.

    Read at first use from the process environment only. Nothing prompts for, stores or resolves
    the key elsewhere: an API provider is opt-in and the subscription provider needs no key.
    """
    key = os.environ.get(env_name, "").strip()
    if not key:
        raise ProviderPermanentError(f"{provider}: {env_name} is not set", provider=provider, kind="auth")
    return key


class ProviderClient(ABC):
    """Uniform provider interface.

    Subclasses translate ``send`` into provider-specific HTTP/SDK calls and
    return a normalized ``ProviderResponse``. Streaming and reasoning extraction
    are provider-specific but uniform from the caller's perspective.
    """

    name: str = "abstract"
    supports_tools: bool = True
    supports_thinking: bool = False
    # SOFT-3118: True when this provider registers its in-flight stream with ``scigent.model.inflight``
    # so a stop on another thread can close it mid-generation — and therefore accepts the
    # ``session_id`` keyword below. A CAPABILITY FLAG rather than an unconditional forward, because
    # the router must not hand ``session_id`` to a provider whose ``send`` does not declare it
    # (``openai`` / ``claude_code`` today: both would raise TypeError, and so would every provider
    # double in the test suite). Providers that opt in own the register/unregister pair themselves.
    supports_stream_abort: bool = False
    # True when this provider uses ``session_id`` for CACHE/ROUTING AFFINITY — pinning a session's
    # requests to one server so its prompt-cache prefix is found again. A SECOND flag rather than a
    # reuse of ``supports_stream_abort``: the two are unrelated capabilities that happen to want the
    # same argument, and a provider may have affinity WITHOUT abort. Collapsing them would make
    # declaring one silently promise the other — including the "MUST raise StreamAborted" contract
    # above. Same forwarding rule: the router hands ``session_id`` only to providers that declare a
    # flag, because a provider (or test double) that does not accept the keyword would raise
    # TypeError. On a capacity retry the router drops the affinity id so the retry may land elsewhere.
    supports_session_affinity: bool = False
    # Router replay policy for non-connect timeout events. False suppresses replay when a chain has
    # APITimeoutError or a raw Read/Write/PoolTimeout name but no httpx/httpcore ConnectTimeout: the
    # provider window may have been consumed, while a connect timeout remains worth retrying.
    replay_stalled_reads: bool = True
    # Optional operator-facing hint for a provider whose scaled-to-zero endpoint may need a long
    # first read. Data-only: neither capability changes the ProviderClient.send signature.
    cold_start_timeout_s: float | None = None
    # What this provider can do (see :class:`ProviderCapabilities`). Class-level default: nothing.
    capabilities: ProviderCapabilities = ProviderCapabilities()
    # Key in ``ProviderResponse.raw`` holding a provider-owned compact quality record the router may
    # allowlist into ``ModelResponse.provider_quality``. ``None``: the provider emits none.
    quality_raw_key: str | None = None
    # Exception ``status_code`` values the router treats as transient for this provider (on top of
    # the transport-level names it always retries).
    transient_status_codes: frozenset[int] = frozenset()

    # ------------------------------------------------------------------
    # Vocabulary: the models and efforts this provider serves
    # ------------------------------------------------------------------
    def list_models(self) -> tuple[str, ...]:
        """Model ids a user may pick for this provider (picker + stored-pin vocabulary)."""
        return ()

    def default_model(self) -> str:
        """The model used when nothing (config, pin, persona) selects a servable one."""
        models = self.list_models()
        if not models:
            raise NotImplementedError(f"provider {self.name!r} lists no models")
        return models[0]

    def accepts_model(self, model: str) -> bool:
        """True when ``model`` (possibly carrying a provider suffix) can be served here."""
        return wire_bare_model(model) in self.list_models()

    def wire_model(self, model: str) -> str:
        """The exact id to send for a user-facing ``model`` (e.g. add a context-window suffix)."""
        return model

    def list_efforts(self, model: str | None = None) -> tuple[str, ...]:
        """Effort levels this provider understands for ``model`` (any if omitted), lowest first; empty: no knob."""
        return ()

    def wire_effort(self, effort: str) -> str:
        """Map a user-facing effort to this provider's request vocabulary."""
        return effort

    def max_output_tokens(self, model: str) -> int | None:
        """Largest output the model may emit, or ``None`` when the provider owns the budget."""
        return None

    def context_window(self, model: str) -> int:
        """The model's input context window in tokens (0 when unknown)."""
        return 0

    # ------------------------------------------------------------------
    # Optional hooks (defaults are provider-neutral no-ops)
    # ------------------------------------------------------------------
    def compose_system_prompt(self, stable: str, volatile: str) -> str:
        """Join the stable system layers and the per-session tail into one system prompt.

        The default is the plain join the kernel builds; a provider with a prompt-cache boundary
        marker overrides it. An empty ``volatile`` returns ``stable`` unchanged.
        """
        return f"{stable}\n{volatile}" if volatile else stable

    def register_forked_session(self, fork_session_id: str, parent_session_id: str | None) -> None:
        """Tell the provider a session was forked from ``parent_session_id`` (resume bookkeeping)."""
        return None

    def live_session_eligible(self) -> bool:
        """True when the current send may use a persistent per-session process."""
        return False

    def live_session_manager(self) -> Any | None:
        """The provider's persistent-session manager, or ``None`` when it has none."""
        return None

    def steer(self, session_id: str, text: str, *, timeout: float = 2.0) -> bool:
        """Write ``text`` as a user message into ``session_id``'s RUNNING send (plan §5).

        True only when the message reached the running send and that send's response will cover
        it (the send does not return before the model has seen it). False when nothing is running
        for the session, the send is closing, or the provider cannot steer; the caller then keeps
        the message for a later send. Never raises. Only providers that set
        :attr:`ProviderCapabilities.supports_mid_turn_steer` override this.
        """
        return False

    @abstractmethod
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
        tool_progress: ToolProgressCallback | None = None,
        thinking_callback: ThinkingCallback | None = None,
        session_id: str | None = None,
    ) -> ProviderResponse:
        """Send a single request and return a ``ProviderResponse``.

        If ``stream_callback`` is provided, the call streams and invokes the
        callback with each text delta as it arrives. The returned
        ``ProviderResponse`` is the consolidated final message either way.

        ``thinking_callback`` (SOFT-3017, when provided) receives extended-thinking chunks as they
        arrive, so a live surface can show WHAT the model is doing during the long pre-answer pause
        instead of dead air. Independent of ``stream_callback``'s text rail; only providers that
        stream thinking call it, and ``ProviderResponse.thinking`` still carries the consolidated
        prose either way.

        ``tool_progress`` (when provided) receives ``(tool_name, status)`` as in-call tools
        start/finish. Only a provider that owns its tool loop emits it from the provider boundary;
        others surface tool calls via ``ProviderResponse.tool_calls`` → kernel ``_invoke_tool``.

        ``session_id`` identifies the session for providers that use it either to reach and close an
        in-flight stream (SOFT-3118) or for cache/routing affinity. The router forwards it ONLY to
        providers that set :attr:`supports_stream_abort` or :attr:`supports_session_affinity` — do
        not read it without declaring the relevant flag, and do not set either flag without
        accepting the keyword. ``None`` means no session-scoped behaviour. Only providers that opt
        into :attr:`supports_stream_abort` MUST raise ``scigent.model.inflight.StreamAborted`` when
        their stream is aborted, and nothing else; affinity-only providers have no abort-exception
        contract.
        """

    @abstractmethod
    def pricing(self, model: str) -> dict[str, float]:
        """Return per-1M-token pricing for the given model.

        Keys: ``input``, ``output``, ``cache_read``, ``cache_create``; optionally
        ``cache_create_1h``.
        """


def wire_bare_model(model: str) -> str:
    """``model`` without a trailing bracketed provider suffix (``claude-opus-5[1m]`` -> ``claude-opus-5``)."""
    bare = model.strip()
    if bare.endswith("]") and "[" in bare:
        bare = bare[: bare.index("[")]
    return bare
