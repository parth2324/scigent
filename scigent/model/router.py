"""ModelRouter — role-based dispatch to the configured model provider.

Features ask the router for "a model" for a ROLE and never name a provider. The router owns the
provider choice (``config.worker_provider``, resolved through
:mod:`scigent.model.providers.registry`) and adapts every request to what that provider can do,
read from its :class:`~scigent.model.providers.base.ProviderCapabilities`.

Roles:

- ``worker``: interactive turn execution (the host orchestrator and every delegated specialist).
- ``reviewer``: review-gate dialogs. One role serves EVERY reviewer hook (entry gate, completion
  cycle, exit/report), so this knob moves them together. The completion cycle picks its rubric
  from the worker persona's ``completion_review_rubric`` (``reviewer`` — its analysis completion
  rubric — or ``report_reviewer``, the latter being that field's default on
  ``AgentManifest`` and the cycle's own fallback).
- ``belief``: MCTS belief evaluation (shares the worker model tier).
- ``synth``: report generation and novelty triangulation.
- ``classifier``: cheap intent classification.
- ``extractor``: bg_review / checkpoint extraction.
- ``curator``: bg_review skill synthesis and consolidation.
- ``contract``: async acceptance-criteria / evidence checks for the session ledger (text-only,
  structured output). The one role exempt from the Sonnet floor (``config._FLOOR_EXEMPT_ROLES``):
  its knob defaults to the subscription provider's ``haiku`` alias.

Every role runs on the configured (subscription) provider by default; each keeps its own model knob
(``config.<role>_model``), used when the provider can serve it, else the provider's default model.
No API key is required anywhere.

Opt-in metered API providers: a TEXT role (any role but ``worker``) moves to another registered
provider only when the user names it in ``config.role_providers`` AND that provider reports itself
ready (``check_auth()``: its key / endpoint is present); otherwise the role stays on the worker
provider. A provider whose capabilities declare ``text_roles_only`` is refused for ``worker``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from scigent.config import ScigentConfig
from scigent.model.cost import apply_usage_pricing_tiers, get_model_pricing, usage_to_usd
from scigent.model.inflight import StreamAborted
from scigent.model.providers import registry as provider_registry
from scigent.model.providers.base import (
    ProviderCapabilities,
    ProviderCapacityError,
    ProviderClient,
    ProviderPermanentError,
    ProviderResponse,
    ProviderUsage,
    StreamCallback,
    ThinkingCallback,
    ToolProgressCallback,
)
from scigent.model.runtime_controls import WorkerRuntimeRoute
from scigent.telemetry import TelemetryLogger
from scigent.telemetry.instrument import (
    EmbeddingPostSpan,
    EmbeddingPreSpan,
    LLMPostSpan,
    LLMPreSpan,
    SinkRegistry,
    TelemetryLoggerSink,
)

# The one embedding model SCIGENT uses (emb2, SOFT-1730). Defined once: the id is stored per-row for
# provenance (get_context_embeddings) and priced in pricing.json, so swapping it is a migration, not
# a config toggle — hence a module constant rather than a ScigentConfig knob.
_EMBEDDING_MODEL = "text-embedding-3-small"

# Provider raw is intentionally not a telemetry contract. Only a provider-owned compact quality
# record (the key a provider declares as ``ProviderClient.quality_raw_key``) may cross into the
# generic durable/JSONL surface, and only these scalar fields survive that second boundary. This is
# independent defense if a provider record grows later.
_PROVIDER_QUALITY_FIELDS = (
    "selection",
    "requested_candidates",
    "generated_candidates",
    "selected_index",
    "verifier_requests",
    "verifier_scores",
    "verifier_failures",
    "think_answer_split_applied",
    "split_outcome",
    "score_method",
    "thinking_cap",
    "answer_cap",
    "tool_intent_recovery_trigger",
    "tool_intent_recovery_retries",
    "tool_intent_recovery_outcome",
)


# Roles whose model knob is ``config.<role>_model``. ``belief`` shares the worker tier by design.
_ROLE_MODEL_FIELDS: dict[str, str] = {
    "worker": "worker_model",
    "reviewer": "reviewer_model",
    "belief": "worker_model",
    "synth": "synth_model",
    "classifier": "classifier_model",
    "extractor": "extractor_model",
    "curator": "curator_model",
    # Floor-exempt (``scigent.config._FLOOR_EXEMPT_ROLES``); a test pins the two mappings agree.
    "contract": "contract_model",
}

# Appended to the system prompt when a caller asks for ``response_format`` (a JSON schema) and the
# provider cannot enforce it natively. The single authored home of this instruction.
_STRUCTURED_OUTPUT_INSTRUCTION = (
    "Respond with exactly one JSON object and nothing else (no prose, no code fence). "
    "It must validate against this JSON Schema:\n{schema}"
)


#: How :meth:`ModelRouter.send` delivers a caller's ``structured=`` schema, chosen from the serving
#: provider's capabilities: ``native`` (``extra["response_format"]``, the provider's own JSON-schema
#: mode), ``output_format`` (``extra["reply_schema"]``, the provider's enforced reply-schema seam) or
#: ``prompt`` (the schema asked for in the system prompt; the caller validates the reply).
StructuredMode = Literal["native", "output_format", "prompt"]


def structured_mode_for(caps: ProviderCapabilities) -> StructuredMode:
    """The strongest structured-output delivery ``caps`` offers (see :data:`StructuredMode`)."""
    if caps.supports_structured_output:
        return "native"
    if caps.supports_reply_schema:
        return "output_format"
    return "prompt"


def _structured_output_schema(response_format: Any) -> Any:
    """The JSON schema inside a ``response_format`` value (``{"type":"json_schema","json_schema":{...}}``)."""
    if not isinstance(response_format, dict):
        return None
    spec = response_format.get("json_schema")
    if isinstance(spec, dict):
        return spec.get("schema", spec)
    return response_format.get("schema")


def _structured_object(response: Any) -> dict[str, Any] | None:
    """``response.structured_output`` when the provider returned a JSON object, else ``None``."""
    value = getattr(response, "structured_output", None)
    return dict(value) if isinstance(value, Mapping) else None


def _append_system_text(system: str | list[dict[str, Any]], text: str) -> str | list[dict[str, Any]]:
    """``system`` with ``text`` appended as a final paragraph (string or content-block form)."""
    if isinstance(system, list):
        return [*system, {"type": "text", "text": text}]
    return f"{system}\n\n{text}" if system else text


def _allowlisted_provider_quality(
    *, provider: ProviderClient, model: str, call_id: str, raw: dict[str, Any] | None
) -> dict[str, Any] | None:
    raw_key = getattr(provider, "quality_raw_key", None)
    source = (raw or {}).get(raw_key) if raw_key is not None else None
    if not isinstance(source, dict):
        return None
    quality = {key: source[key] for key in _PROVIDER_QUALITY_FIELDS if key in source}
    quality.update({"provider": provider.name, "model": model, "call_id": call_id})
    return quality


logger = logging.getLogger(__name__)


def _sum_provider_usage(*usages: ProviderUsage) -> ProviderUsage:
    return ProviderUsage(
        input_tokens=sum(usage.input_tokens for usage in usages),
        output_tokens=sum(usage.output_tokens for usage in usages),
        cache_read_tokens=sum(usage.cache_read_tokens for usage in usages),
        cache_create_tokens=sum(usage.cache_create_tokens for usage in usages),
        cache_create_1h_tokens=sum(usage.cache_create_1h_tokens for usage in usages),
        reasoning_tokens=sum(usage.reasoning_tokens for usage in usages),
    )


def _provider_usage_from_exception(exc: BaseException) -> ProviderUsage:
    usage = getattr(exc, "_scigent_provider_usage", None)
    return usage if isinstance(usage, ProviderUsage) else ProviderUsage()


def _provider_usage_dict(usage: ProviderUsage) -> dict[str, int]:
    return {
        "input": usage.input_tokens,
        "output": usage.output_tokens,
        "cache_read": usage.cache_read_tokens,
        "cache_create": usage.cache_create_tokens,
        "reasoning": usage.reasoning_tokens,
    }


@dataclass(frozen=True)
class _SendErrorClassification:
    transient: bool
    contains_api_timeout: bool
    contains_connect_timeout: bool

    @property
    def stalled_read(self) -> bool:
        return self.contains_api_timeout and not self.contains_connect_timeout


class ModelResponse(BaseModel):
    """Router-level response: provider data plus computed USD cost."""

    text: str
    thinking: str | None
    tool_calls: list[dict[str, Any]]
    stop_reason: str | None
    usd: float
    provider: str
    model: str
    role: str
    usage: dict[str, int]
    billing: str = "api"
    raw: dict[str, Any] | None = Field(default_factory=dict)
    # SOFT-3459 PR1: the provider-neutral, router-allowlisted quality decision. Never aliases
    # ``raw``; the kernel persists only this copy into reasoning_traces.
    provider_quality: dict[str, Any] | None = None
    # obs1 (SOFT-1706): the telemetry span id of THIS call (== the LLMPre/PostSpan
    # call_id), surfaced so the caller can parent the tool spans this response
    # triggers under it (tool.parent_span_id = response.call_id). ``""`` when no
    # telemetry sink is registered, except an armed provider-quality response mints one so its
    # durable reasoning row remains per-call correlatable even without a telemetry sink.
    call_id: str = ""
    # Worker-executed tool calls surfaced from ``ProviderResponse.tool_events`` (k4 / SOFT-1721);
    # the kernel consumes these (k6) since a provider that owns its tool loop returns ``tool_calls=[]``.
    tool_events: list[dict[str, Any]] = Field(default_factory=list)
    # Ledger v2: validated reply envelopes copied from ``ProviderResponse.reply_envelopes``
    # (``ReplyEnvelope.as_dict()``, in order). Empty when the send asked for none or the provider
    # lacks ``supports_reply_schema`` (the turn is then a plain reply).
    reply_envelopes: list[dict[str, Any]] = Field(default_factory=list)
    # ``send(structured=...)``: how the schema was delivered (:data:`StructuredMode`; ``""`` when the
    # send asked for none) and the provider-validated object copied from
    # ``ProviderResponse.structured_output`` (``None`` unless the provider returned one; on the
    # ``native`` and ``prompt`` paths the object is in ``text`` for the caller to parse).
    structured_mode: str = ""
    structured_output: dict[str, Any] | None = None
    # SOFT-2513: True when this response was served by the one-shot fallback (``send_with_fallback``
    # escalated to ``fallback_model`` after the primary raised or was rejected by the validator). The
    # served model id is in ``model`` as usual; this flag lets a caller / dashboard tell a hedged
    # success apart from a clean primary success. Default False (the normal single-attempt path).
    fallback_used: bool = False
    # SOFT-3071: how long ``thinking`` took, in SECONDS — the wall-clock span from this response's
    # first extended-thinking chunk to its last. NOT produced by any provider: the kernel stamps it
    # in ``_call_llm`` (see ``_ThinkingClock``), because what is being measured is the arrival
    # cadence of the thinking callback, not anything the provider reports. It rides the response for
    # exactly one reason — the response is what the kernel turns into an assistant ROW, so the
    # duration is persisted in the same insert as the prose it describes. ``None`` when nothing was
    # measured: a turn that thought nothing, or one with no live thinking consumer at all (headless,
    # delegated), where the rail is never wired up.
    thinking_duration_s: float | None = None


class EmbedResult(BaseModel):
    """One embedding batch: the per-sentence vectors plus provenance + metered cost (emb2)."""

    vectors: list[list[float]]
    model: str
    input_tokens: int
    usd: float


class ModelRouter:
    """Route by role to the configured provider (see the module docstring)."""

    def __init__(self, config: ScigentConfig | None = None) -> None:
        self.config = config or ScigentConfig.from_env()
        # One provider serves every role today; the table is keyed by name so a per-role provider
        # is a configuration change, not a refactor.
        self._worker_provider_name = provider_registry.configured_worker_provider(self.config)
        worker_provider = provider_registry.create_provider(self._worker_provider_name, self.config)
        refusal = provider_registry.role_refusal("worker", worker_provider)
        if refusal is not None:
            raise provider_registry.ProviderRoleError(refusal)
        self._providers: dict[str, ProviderClient] = {self._worker_provider_name: worker_provider}
        provider_registry.set_active_worker_provider(self._worker_provider_name)
        # Role → provider name: the worker provider, except for an opted-in text role whose
        # provider is ready (``_opt_in_role_providers``).
        role_providers = {role: self._worker_provider_name for role in _ROLE_MODEL_FIELDS}
        role_providers.update(self._opt_in_role_providers())
        # Role → (provider_name, model).
        self._role_table: dict[str, tuple[str, str]] = {
            role: (role_providers[role], self._role_model(role_providers[role], field))
            for role, field in _ROLE_MODEL_FIELDS.items()
        }
        # obs5 (SOFT-1836): build the identity denylist ONCE here — the process's OWN live
        # secret literals, masked by exact value in every verbose telemetry body regardless of
        # shape. Lazy-imported (like the redact import in the sinks) to avoid an import cycle,
        # and wrapped so a denylist failure NEVER breaks router construction (mirrors the sink-
        # init guard below). build_identity_denylist is itself no-raise; the try is belt-and-
        # braces. On any failure the sinks get identity=None ⇒ shape-only, byte-identical to before.
        self._telemetry_identity = None
        try:
            from scigent.telemetry.identity import build_identity_denylist

            self._telemetry_identity = build_identity_denylist(self.config)
        except Exception:  # noqa: BLE001 — telemetry init must never break the router
            logger.warning(
                "Identity denylist build failed; telemetry falls back to shape-only redaction.", exc_info=True
            )
            self._telemetry_identity = None
        # obs5 (SOFT-1836): the denylist above is frozen at construction, but the shapeless worker
        # OAuth token (CLAUDE_CODE_OAUTH_TOKEN) is re-read LIVE at worker spawn, so an in-process
        # rotation would leave the new token out of the denylist and able to egress. We store a
        # cheap fingerprint (opaque hash) of the env-only secret VALUES that feed the denylist and,
        # at the top of send(), recompute it — rebuilding the denylist ONLY when it changes (the
        # rare rotation case). Sinks that hold the identity are tracked so a rebuild can be pushed
        # into them via set_identity(). Reading env is free; the hash never stores/logs raw values.
        self._identity_fingerprint = self._compute_identity_fingerprint()
        self._identity_sinks: list[Any] = []
        # A lock so a concurrent send() (the daemon fans turns across threads) can't race two
        # rebuilds — one wins, the other sees the updated fingerprint and no-ops.
        self._identity_lock = threading.Lock()
        self._telemetry: TelemetryLogger | None = (
            TelemetryLogger(
                self.config.telemetry_log_path,
                verbose=self.config.telemetry_verbose,
                identity=self._telemetry_identity,
            )
            if self.config.telemetry_enabled
            else None
        )
        # One emit seam, fanning spans to registered sinks (obs0 / SOFT-1705). The
        # TelemetryLogger is the first sink; obs2a's OTLP sink registers alongside it.
        # Zero sinks registered ⇒ emit is a no-op ⇒ behavior identical to before.
        self._instrument = SinkRegistry()
        if self._telemetry is not None:
            self._instrument.register(TelemetryLoggerSink(self._telemetry))
            # The logger holds the identity denylist directly (the sink wrapper just forwards
            # spans); track it so _maybe_refresh_identity can push a rebuilt denylist into it.
            self._identity_sinks.append(self._telemetry)
        # obs2c (SOFT-1826): register the vendor-neutral OTLP sink alongside the JSONL sink
        # when SCIGENT_OTEL_ENDPOINT is set. Lazy + guarded — construction lazy-imports the OTLP
        # exporter, so an absent `otel` extra or a bad endpoint degrades to the other sinks rather
        # than breaking router construction (telemetry must never break the kernel).
        if self.config.otel_endpoint:
            try:
                from scigent.telemetry.otel_sink import OtelSink

                _otel_sink = OtelSink(
                    endpoint=self.config.otel_endpoint,
                    # obs5 (SOFT-1710): reuse the verbose opt-in — when on, the OTLP sink sets
                    # the redacted prompt/response/tool bodies as GenAI content attributes.
                    capture_bodies=self.config.telemetry_verbose,
                    # obs5 (SOFT-1836): thread the identity denylist so this off-box sink scrubs
                    # SCIGENT's OWN live secrets (incl. the shapeless OAuth token) by exact value —
                    # no weaker than the JSONL sink.
                    identity=self._telemetry_identity,
                    # S4 (SOFT-2068): bound each captured body / tool-I/O attribute so a backend
                    # attribute cap can't chop the JSON mid-string.
                    body_max_bytes=self.config.otel_body_max_bytes,
                )
                self._instrument.register(_otel_sink)
                self._identity_sinks.append(_otel_sink)  # track for rotation refresh (SOFT-1836)
                # Log that the sink is up (host-only). OTLP export is fire-and-forget on a background
                # thread, so successful registration is NOT proof spans reach the collector — the
                # sink itself warns on the first export failure. This line answers "did it turn on?".
                logger.info(
                    "OtelSink registered → OTLP host %r (export health is confirmed only at the collector)",
                    urlsplit(self.config.otel_endpoint).hostname or "<unparsed>",
                )
            except ModuleNotFoundError:
                # The `otel` extra isn't installed — this is the one case where "install scigent[otel]"
                # is the right guidance. Host-ONLY in the log (.hostname strips any basic-auth userinfo).
                host = urlsplit(self.config.otel_endpoint).hostname or "<unparsed>"
                logger.warning(
                    "OTLP (OtelSink) disabled for host %r: opentelemetry not installed — `uv sync "
                    "--extra otel`. Telemetry falls back to the other sinks.",
                    host,
                    exc_info=True,
                )
            except Exception as exc:  # noqa: BLE001 — telemetry init must never break the router
                # Any OTHER failure — e.g. the transport guard refusing cleartext body egress, or a
                # bad endpoint. Log the exception TYPE (not str(exc)) in the message: an SDK error
                # could echo the endpoint URL, which may carry basic-auth userinfo — don't reintroduce
                # the credential-in-logs leak the .hostname fix closed. Full detail rides exc_info.
                host = urlsplit(self.config.otel_endpoint).hostname or "<unparsed>"
                logger.warning(
                    "OTLP (OtelSink) disabled for host %r: %s (see traceback). Telemetry falls back "
                    "to the other sinks.",
                    host,
                    type(exc).__name__,
                    exc_info=True,
                )
        self._role_effort: dict[str, str] = self.config.role_effort
        # Lazily-built, cached OpenAI client for embeddings (emb2, SOFT-1730). Distinct from the
        # role providers: embeddings aren't a role. Lazy so no key is needed to construct a router;
        # cached so the daemon close + compression threads don't build a client per checkpoint; the
        # lock guards the one-time init those concurrent threads can race.
        self._embed_client: Any = None
        self._embed_lock = threading.Lock()

    def _opt_in_role_providers(self) -> dict[str, str]:
        """``{role: provider_name}`` for each ``config.role_providers`` entry that is active.

        An unknown role or provider name, or a provider refused for the role, fails loudly (it is a
        configuration error). A provider whose ``check_auth()`` reports a problem (no key exported)
        is INACTIVE: the role stays on the worker provider and the reason is logged.
        """
        selected: dict[str, str] = {}
        for role, name in (getattr(self.config, "role_providers", None) or {}).items():
            if role not in _ROLE_MODEL_FIELDS or role == "worker":
                raise provider_registry.ProviderRoleError(
                    f"role_providers names role {role!r}; selectable roles: "
                    f"{sorted(r for r in _ROLE_MODEL_FIELDS if r != 'worker')}"
                )
            if name == self._worker_provider_name:
                continue
            provider = self._providers.get(name) or provider_registry.create_provider(name, self.config)
            refusal = provider_registry.role_refusal(role, provider)
            if refusal is not None:
                raise provider_registry.ProviderRoleError(refusal)
            check_auth = getattr(provider, "check_auth", None)
            problem = check_auth() if callable(check_auth) else None
            if problem:
                logger.warning(
                    "router: role %r opted into provider %r, which is inactive (%s); using %r",
                    role,
                    name,
                    problem,
                    self._worker_provider_name,
                )
                continue
            self._providers[name] = provider
            selected[role] = name
        return selected

    def _role_model(self, provider_name: str, field: str) -> str:
        """The wire model for a role: its configured knob when the provider serves it, else the default."""
        provider = self._providers[provider_name]
        configured = getattr(self.config, field, None)
        if isinstance(configured, str) and configured.strip() and provider.accepts_model(configured):
            return provider.wire_model(configured)
        if configured:
            logger.info(
                "router: %s=%r is not served by provider %r; using its default model",
                field,
                configured,
                provider_name,
            )
        return provider.wire_model(provider.default_model())

    def resolve(self, role: str) -> tuple[ProviderClient, str]:
        provider_name, model = self._role_table.get(role, self._role_table["worker"])
        provider = self._providers[provider_name]
        refusal = provider_registry.role_refusal(role, provider)
        if refusal is not None:
            raise provider_registry.ProviderRoleError(refusal)
        return provider, model

    def capabilities(self, role: str = "worker") -> ProviderCapabilities:
        """What the provider serving ``role`` can do (features branch on this, never on a name)."""
        return self.resolve(role)[0].capabilities

    def structured_mode(self, role: str = "worker") -> StructuredMode:
        """How ``send(role=role, structured=...)`` would deliver its schema (see :data:`StructuredMode`)."""
        return structured_mode_for(self.capabilities(role))

    def steer(self, session_id: str, text: str, *, role: str = "worker", timeout: float = 2.0) -> bool:
        """Write ``text`` into ``session_id``'s running send on the provider serving ``role`` (plan §5).

        True only when the provider accepted it into the running send (its response will cover the
        message); False when the provider cannot steer or nothing is running. Never raises.
        """
        try:
            provider = self.resolve(role)[0]
            if not provider.capabilities.supports_mid_turn_steer:
                return False
            return bool(provider.steer(session_id, text, timeout=timeout))
        except Exception:  # noqa: BLE001 - a failed steer falls back to the caller's queue
            logger.debug("router: steer for %s failed", session_id, exc_info=True)
            return False

    def list_models(self, role: str = "worker") -> tuple[str, ...]:
        """The user-facing models the provider serving ``role`` offers."""
        return tuple(self.resolve(role)[0].list_models())

    def list_efforts(self, role: str = "worker") -> tuple[str, ...]:
        """The effort levels the provider serving ``role`` understands, lowest first."""
        return tuple(self.resolve(role)[0].list_efforts())

    def max_output_tokens(self, role: str = "worker", model: str | None = None) -> int | None:
        """Largest output for ``model`` (default: the role's model), or ``None`` when the provider owns it."""
        provider, role_model = self.resolve(role)
        return provider.max_output_tokens(model or role_model)

    def context_window(self, role: str = "worker", model: str | None = None) -> int:
        """Input context window for ``model`` (default: the role's model) in tokens; 0 when unknown."""
        provider, role_model = self.resolve(role)
        return provider.context_window(provider.wire_model(model) if model else role_model)

    def provider_names(self) -> tuple[str, ...]:
        """Names of the providers this router dispatches to."""
        return tuple(self._providers)

    def resolve_fallback(self, role: str | None = None) -> str:
        """SOFT-2513: the fallback MODEL id for the one-shot hedge (``config.fallback_model``).

        Returned as a bare model id (not a role): ``send_with_fallback`` threads it as
        ``model_override``, so the fallback rides the hedged call's OWN role provider. It is therefore
        resolved against that provider: ``config.fallback_model`` when the provider serves it, else
        the provider's default model. An overridable seam (tests stub it) rather than a fallback role.
        """
        provider = self.resolve(role or "worker")[0]
        configured = getattr(self.config, "fallback_model", None)
        if isinstance(configured, str) and configured.strip() and provider.accepts_model(configured):
            return provider.wire_model(configured)
        return provider.wire_model(provider.default_model())

    # -----------------------------------------------------------------------
    # obs5 (SOFT-1836): identity-denylist refresh on in-process secret rotation
    # -----------------------------------------------------------------------
    def _compute_identity_fingerprint(self) -> str:
        """Opaque hash of the env-only secret VALUES that feed the identity denylist.

        Reads ONLY ``os.environ`` (free, no network, no resolver/Secrets-Manager call), covering
        the env vars ``build_identity_denylist`` gathers from the environment: the Claude Code
        worker OAuth token (the shapeless value this layer exists for), the config-named
        API keys, the bio_tools keys, and the DB password env var. The raw values are NEVER stored
        or logged — only their combined SHA-256 digest, which is opaque. A change in ANY tracked
        value flips the digest, which is what triggers a rebuild in ``_maybe_refresh_identity``.

        NB: this intentionally does NOT cover resolver-only sources (AWS Secrets Manager via
        SCIGENT_DB_SECRET_ARN, or the DSN password inside SCIGENT_DATABASE_URL — though the latter is an
        env var, decoding it here would duplicate identity.py's parsing). Those are rebuilt on the
        NEXT env-tracked rotation; the seam optimizes for the common shapeless-OAuth-token case and
        the note in the ticket explicitly accepts this tradeoff (rotations are rare)."""
        c = self.config
        env = os.environ.get
        values = (
            env("CLAUDE_CODE_OAUTH_TOKEN"),
            # Redaction targets only (no provider uses these keys); getattr so a config that drops
            # a name cannot break the fingerprint.
            env(getattr(c, "anthropic_key_env", "") or "ANTHROPIC_API_KEY"),
            env(getattr(c, "openai_key_env", "") or "OPENAI_API_KEY"),
            env(getattr(c, "xai_key_env", "") or "XAI_API_KEY"),
            env(c.tavily_key_env),
            env(c.paperclip_key_env),
            env("IBM_RXN_API_KEY"),
            env("SCIGENT_DB_PASSWORD"),
            # The explicit-DSN escape hatch: its embedded password IS collected into the denylist
            # by identity._password_from_database_url, so a rotation via this var must flip the
            # fingerprint too. Hash the raw DSN string (no need to re-parse the password out).
            # (Secrets-Manager rotations via SCIGENT_DB_SECRET_ARN stay out of scope per the
            # _maybe_refresh_identity docstring tradeoff — those are network-sourced and rare.)
            env("SCIGENT_DATABASE_URL"),
        )
        return hashlib.sha256(repr(values).encode()).hexdigest()

    def _maybe_refresh_identity(self) -> None:
        """Rebuild the identity denylist iff a tracked env secret VALUE changed since the last build.

        Steady state (the overwhelmingly common case): recompute the fingerprint — one SHA-256 over
        a handful of ``os.environ`` reads — find it unchanged, and return. NO rebuild, NO network,
        NO resolver call: the frozen denylist stays wired. On an ACTUAL rotation (fingerprint flips)
        we rebuild via ``build_identity_denylist(self.config)`` and push the new denylist into every
        identity-holding sink via its ``set_identity`` setter, so the rotated value is scrubbed
        BEFORE the next egress. Fully guarded: any failure degrades to the existing denylist and can
        never break a send (telemetry-must-never-break-the-router discipline)."""
        try:
            fp = self._compute_identity_fingerprint()
            if fp == self._identity_fingerprint:
                return  # steady state — no rotation, no rebuild
            with self._identity_lock:
                # Re-check under the lock: a concurrent send() may have just rebuilt.
                if fp == self._identity_fingerprint:
                    return
                from scigent.telemetry.identity import build_identity_denylist

                new_identity = build_identity_denylist(self.config)
                # Degraded-rebuild guard: build_identity_denylist NEVER raises — it returns an
                # EMPTY denylist on internal failure — so the outer ``except`` below cannot catch
                # that path, and blindly publishing an empty rebuild would push it into every sink
                # and commit the fingerprint, silently turning identity redaction OFF forever. If a
                # rebuild comes back empty while we currently HOLD a populated denylist, treat it as
                # suspect: keep the existing denylist and DON'T publish. Commit the fingerprint so we
                # don't rebuild on every subsequent send (the resolver can hit Secrets Manager). The
                # only false-positive is an operator unsetting EVERY tracked secret mid-process, in
                # which case retaining the prior denylist merely over-masks now-stale values — fail-
                # safe, never a leak. Warn once so the (rare) genuine degradation is visible.
                old = self._telemetry_identity
                if new_identity.is_empty and old is not None and not old.is_empty:
                    logger.warning(
                        "Identity denylist rebuild returned EMPTY; keeping the existing denylist "
                        "(identity redaction stays active). A tracked secret source may be failing."
                    )
                    self._identity_fingerprint = fp
                    return
                self._telemetry_identity = new_identity
                # Publish ORDER matters: push the new denylist into the sinks FIRST, commit the
                # fingerprint LAST. The lock-free fast path (above) returns as soon as it observes
                # the committed fingerprint — so if we committed the fingerprint before updating the
                # sinks, a concurrent send() on another thread (the daemon fans turns across threads)
                # could see the new fingerprint, skip the lock, and egress THIS turn's body through
                # sinks still holding the PRE-rotation denylist — leaking the freshly-rotated
                # (shapeless, so catchable only by identity) OAuth token raw. Committing the fingerprint
                # last means any reader that sees it is guaranteed the sinks already hold the new
                # denylist (CPython store ordering under the GIL). It also keeps the fingerprint
                # mismatched until every sink is updated, so a sink whose set_identity ever raises is
                # retried on the next call rather than silently skipped.
                for sink in self._identity_sinks:
                    try:
                        sink.set_identity(new_identity)
                    except Exception:  # noqa: BLE001 — one bad sink must not block the others
                        logger.debug("identity refresh: sink set_identity failed", exc_info=True)
                self._identity_fingerprint = fp  # commit LAST — see ordering note above
        except Exception:  # noqa: BLE001 — refresh must never break a send
            logger.debug("identity refresh failed; keeping existing denylist", exc_info=True)

    def _get_embed_client(self, api_key: str) -> Any:
        """Lazy-init + cache the timeout-bounded OpenAI embeddings client (double-checked lock).

        ``timeout=3.0, max_retries=0``: each embed attempt is bounded to 3s. The close/checkpoint/
        compression call sites run this on the SYNCHRONOUS process-exit path, so an unbounded default
        (~600s x retries) would hang shutdown. SOFT-1968: the WRITE path (``embed_and_store``) wraps this
        with its own wait-the-rate-limit-window retry; the SDK's own retry stays OFF (``max_retries=0``)
        so that policy lives in one place (our loop), not two."""
        if self._embed_client is None:
            with self._embed_lock:
                if self._embed_client is None:
                    from openai import OpenAI

                    self._embed_client = OpenAI(api_key=api_key, timeout=3.0, max_retries=0)
        return self._embed_client

    def embed(self, texts: list[str]) -> EmbedResult | None:
        """Embed ``texts`` in one batch via OpenAI, metered + telemetered like any other model call.

        Returns ``None`` — a no-op — ONLY when there are no texts or ``OPENAI_API_KEY`` is unset
        (embeddings simply disabled). On any provider error it **propagates** the exception: the sole
        best-effort catch site is ``kernel.embedding.embed_and_store`` (so it can tell "no key" —
        skip, no cost — from "call failed" — warn). Vectors are returned in input/``.index`` order;
        ``usd`` is computed from ``pricing.json`` so embedding spend lands in the cost ledger."""
        if not texts:
            return None
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            return None
        client = self._get_embed_client(api_key)

        call_id = self._instrument.new_call_id()
        if self._instrument.has_sinks:
            self._instrument.emit(EmbeddingPreSpan(call_id=call_id, model=_EMBEDDING_MODEL, input_count=len(texts)))
        t0 = time.monotonic() if self._instrument.has_sinks else 0.0

        resp = client.embeddings.create(input=texts, model=_EMBEDDING_MODEL)
        vectors = [item.embedding for item in sorted(resp.data, key=lambda item: item.index)]
        input_tokens = int(getattr(getattr(resp, "usage", None), "prompt_tokens", 0) or 0)
        usd = usage_to_usd(ProviderUsage(input_tokens=input_tokens), get_model_pricing(_EMBEDDING_MODEL))

        if self._instrument.has_sinks:
            self._instrument.emit(
                EmbeddingPostSpan(
                    call_id=call_id,
                    model=_EMBEDDING_MODEL,
                    input_tokens=input_tokens,
                    usd=usd,
                    latency_ms=(time.monotonic() - t0) * 1000,
                    vector_count=len(vectors),
                )
            )
        return EmbedResult(vectors=vectors, model=_EMBEDDING_MODEL, input_tokens=input_tokens, usd=usd)

    # SOFT-2139: transient network faults the provider SDK surfaces after exhausting its own retries.
    # Matched by exception TYPE NAME (not isinstance) so the router stays decoupled from any provider
    # SDK import — every provider's connection/timeout error carries one of these names. Deliberately
    # excludes rate-limit (429) and 5xx: the SDK already backs those off, and a blind router-level retry
    # on them risks double-billing a call that actually reached the model.
    #
    # SOFT-3080: ``RemoteProtocolError`` (httpx AND httpcore share the class name) is the STREAMING
    # disconnect — "peer closed connection without sending complete message body (incomplete chunked
    # read)". The SDK's own retry wraps connection ESTABLISHMENT, not a drop mid-stream, so this escapes
    # as the raw httpx error and was previously non-transient → a whole delegated narration turn died
    # and wedged the delegate. It IS retryable: a partial stream yields no usable response, so the only
    # way to a result is to re-issue. Accepted tradeoff, unlike the 429/5xx exclusion — the dropped call
    # did reach the model, so a retry can re-bill; worth it for a fault that otherwise returns nothing.
    #
    # The observed timeout failure was a raw ``httpx.ReadTimeout`` (caused by
    # ``httpcore.ReadTimeout``) during Anthropic response-body iteration, outside the SDK request
    # path that wraps timeouts as ``APITimeoutError``. Connect/write/pool names are defensive
    # transport-family coverage, not evidence that those phases failed mid-body. The phase flags
    # below let replay-capable providers retry all four concrete names while providers that suppress
    # non-connect timeout replay retain their configured stall ceiling.
    _TRANSIENT_SEND_ERROR_NAMES = frozenset(
        {
            "APIConnectionError",
            "APITimeoutError",
            "APIConnectionTimeoutError",
            "RemoteProtocolError",
            # httpx / httpcore transport timeouts, which share these names across both packages.
            "ReadTimeout",
            "ConnectTimeout",
            "WriteTimeout",
            "PoolTimeout",
        }
    )

    @classmethod
    def _classify_send_error(
        cls,
        exc: BaseException,
        *,
        provider_name: str | None = None,
        transient_status_codes: frozenset[int] = frozenset(),
    ) -> _SendErrorClassification:
        """Classify the complete cause/context graph without trusting exception text."""
        # Eyes open: this historical name-based cause/context walk can still find an
        # APIConnectionError inside a ProviderPermanentError chain and consume the router's bounded
        # retry budget before propagating the permanent classification. That costs retries but does
        # not erase metadata; changing the walk would be a separate behavior change.
        seen: set[int] = set()
        pending: list[BaseException] = [exc]
        transient = False
        contains_api_timeout = False
        contains_connect_timeout = False
        while pending:
            cur = pending.pop()
            if id(cur) in seen:
                continue
            seen.add(id(cur))
            name = type(cur).__name__
            # Historical field name: this is the non-connect timeout-policy bucket and therefore
            # also covers raw read/write/pool transport names from httpx and httpcore.
            contains_api_timeout = contains_api_timeout or name in {
                "APITimeoutError",
                "ReadTimeout",
                "WriteTimeout",
                "PoolTimeout",
            }
            contains_connect_timeout = (
                contains_connect_timeout or name == "ConnectTimeout" or isinstance(cur, httpx.ConnectTimeout)
            )
            transient = transient or isinstance(cur, ProviderCapacityError) or name in cls._TRANSIENT_SEND_ERROR_NAMES
            if transient_status_codes and getattr(cur, "status_code", None) in transient_status_codes:
                transient = True
            if cur.__cause__ is not None:
                pending.append(cur.__cause__)
            if cur.__context__ is not None:
                pending.append(cur.__context__)
        return _SendErrorClassification(
            transient=transient,
            contains_api_timeout=contains_api_timeout,
            contains_connect_timeout=contains_connect_timeout,
        )

    @classmethod
    def _is_transient_send_error(cls, exc: BaseException) -> bool:
        """Compatibility predicate for callers that do not need timeout partitioning."""
        return cls._classify_send_error(exc).transient

    @staticmethod
    def _restart_thinking_section(restart: Callable[[], None] | None) -> None:
        """Signal the thinking consumer that a re-stream is coming, so it starts a NEW section.

        A no-op when nothing supplied one (every headless caller). Never raises: this is a display
        boundary, and a broken consumer must not convert a recoverable transient fault into a failed
        turn — the retry itself is the load-bearing behaviour here.
        """
        if restart is None:
            return
        try:
            restart()
        except Exception:  # noqa: BLE001 — a display boundary must never break a retry
            logger.debug("thinking_restart callback raised; ignoring", exc_info=True)

    @staticmethod
    def _emit_provider_status(
        callback: Callable[[str, dict[str, Any]], None] | None,
        label: str,
        metadata: dict[str, Any],
    ) -> None:
        """Best-effort provider status; a display subscriber can never break dispatch."""
        if callback is None:
            return
        try:
            callback(label, metadata)
        except Exception:  # noqa: BLE001 — a display boundary must never break dispatch
            logger.debug("provider status callback raised; ignoring", exc_info=True)

    def _send_with_transient_retry(
        self,
        provider: Any,
        *,
        thinking_restart: Callable[[], None] | None = None,
        retry_status: Callable[[str, dict[str, Any]], None] | None = None,
        **kwargs: Any,
    ) -> ProviderResponse:
        """Call ``provider.send(**kwargs)`` with a bounded retry on TRANSIENT network faults (L1).

        The provider SDK does its own retries; this catches the residual connect/timeout error that
        escapes it — the failure mode that discarded a whole delegated child's run. Retries up to
        ``config.max_model_retries`` times with exponential backoff (``model_retry_backoff_s * 2**n``),
        then lets the (final) exception propagate to :meth:`send`'s S1 guard, which emits the failed
        Post span and re-raises. Non-transient errors are never retried — they raise on the first try.

        ``thinking_restart`` and ``retry_status`` are keyword-only and deliberately NOT part of
        ``**kwargs``: those are forwarded verbatim to ``provider.send``, while both callbacks are router
        concerns. Threading them through the provider signature would break every provider and provider
        double for callbacks no provider calls.
        """
        attempts = max(0, int(self.config.max_model_retries))
        backoff = max(0.0, float(self.config.model_retry_backoff_s))
        failed_usage = ProviderUsage()
        for attempt in range(attempts + 1):
            try:
                response = provider.send(**kwargs)
                if failed_usage != ProviderUsage():
                    response = response.model_copy(update={"usage": _sum_provider_usage(failed_usage, response.usage)})
                return response
            except StreamAborted:
                # SOFT-3118: a STOP closed this call's stream. Never retryable, and the one failure
                # mode this whole wrapper must not touch: a retry re-issues the exact 60-90s
                # generation the stop just killed, and does it once per remaining budget slot. It
                # has to be caught by TYPE here rather than left to _is_transient_send_error: a
                # closed socket surfaces as httpx's RemoteProtocolError / an SDK APIConnectionError,
                # both of which that name-based walk classifies as transient by design (SOFT-3080).
                raise
            except Exception as exc:  # noqa: BLE001 — re-raised below; only transients loop
                failed_usage = _sum_provider_usage(failed_usage, _provider_usage_from_exception(exc))
                capacity_error = isinstance(exc, ProviderCapacityError)
                provider_name = getattr(provider, "name", None)
                classification = self._classify_send_error(
                    exc,
                    provider_name=provider_name,
                    transient_status_codes=getattr(provider, "transient_status_codes", frozenset()),
                )
                if classification.stalled_read and not getattr(provider, "replay_stalled_reads", True):
                    try:
                        setattr(exc, "_scigent_provider_usage", failed_usage)
                    except Exception:  # noqa: BLE001 — usage evidence must not mask the original failure
                        pass
                    raise
                if attempt >= attempts or not classification.transient:
                    try:
                        setattr(exc, "_scigent_provider_usage", failed_usage)
                    except Exception:  # noqa: BLE001 — usage evidence must not mask the original failure
                        pass
                    raise
                # SOFT-3017: the next attempt re-streams from the TOP, so whatever the dead attempt
                # already surfaced must be closed off or the two concatenate. Harmless for text (the
                # terminal message item replaces streamed deltas) but PERMANENT for thinking, which
                # has no terminal item and no `/items` projection — the panel read
                # "I should check the I should check the schema first." A timeout mid-thinking is also
                # the likeliest way to reach this branch at all: a 60-90s thinking stream is the
                # longest-lived call this retry protects.
                self._restart_thinking_section(thinking_restart)
                if capacity_error and getattr(provider, "supports_session_affinity", False) and "session_id" in kwargs:
                    # An affinity-pinned server is at capacity: let the retry land elsewhere.
                    kwargs["session_id"] = None
                retry_number = attempt + 1
                reason = "capacity" if capacity_error else "transient"
                qualifier = "at capacity" if capacity_error else "transient failure"
                self._emit_provider_status(
                    retry_status,
                    f"{provider_name} {qualifier}, retrying ({retry_number}/{attempts})",
                    {
                        "provider": provider_name,
                        "reason": reason,
                        "attempt": retry_number,
                        "max_retries": attempts,
                    },
                )
                delay = backoff * (2**attempt)
                logger.warning(
                    "router: transient send error (%s), retry %d/%d in %.2fs",
                    type(exc).__name__,
                    attempt + 1,
                    attempts,
                    delay,
                )
                if delay > 0:
                    time.sleep(delay)
        raise AssertionError("unreachable: retry loop exited without returning or raising")

    def send(
        self,
        *,
        role: str = "worker",
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_specs: list[Any] | None = None,
        can_use_tool: Callable[..., Any] | None = None,
        registry_lookup: Callable[[str], list[Any]] | None = None,
        capability: Any = None,
        on_tool_exec: Callable[..., Any] | None = None,
        tool_cache: Any = None,
        tool_cache_resolver: Callable[[], Any] | None = None,
        on_expand: Callable[[list[str]], str] | None = None,
        on_tool_invocation: Callable[[str, dict[str, Any]], None] | None = None,
        on_tool_result_capture: Callable[..., bool | None] | None = None,
        tool_cache_bypass: Callable[[str, dict[str, Any]], bool] | None = None,
        max_tokens: int | None = None,
        model_override: str | None = None,
        extra: dict[str, Any] | None = None,
        structured: Mapping[str, Any] | None = None,
        structured_enforce: bool = True,
        effort: str | None = None,
        worker_runtime: WorkerRuntimeRoute | None = None,
        stream_callback: StreamCallback | None = None,
        thinking_callback: ThinkingCallback | None = None,
        thinking_restart: Callable[[], None] | None = None,
        retry_status: Callable[[str, dict[str, Any]], None] | None = None,
        tool_progress: ToolProgressCallback | None = None,
        session_id: str | None = None,
        active_agent_id: str | None = None,
        turn_id: int | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
    ) -> ModelResponse:
        # obs1 (SOFT-1706): correlation ids for the emitted LLM spans. All optional —
        # only the worker turn (agent._call_llm) supplies them; the ~13 secondary
        # send sites (novelty/report/gates/compression/…) leave them at the defaults,
        # so their LLM spans carry no session/turn/trace and need no call-site change.
        #
        # Two sentinels differ ON PURPOSE: ``call_id``="" means "no span was emitted
        # at all" (the value is never observed by a sink — the has_sinks guard skips
        # the emit), whereas ``trace_id``=None means "a span WAS emitted but has no
        # trace correlation" — so a downstream GROUP BY trace_id filters it cleanly
        # as "no correlation" instead of collapsing every uncorrelated send into "".
        #
        # obs5 (SOFT-1836): catch an in-process secret rotation (e.g. a refreshed
        # CLAUDE_CODE_OAUTH_TOKEN) BEFORE this dispatch's telemetry egresses. Steady-state cost is
        # one SHA-256 over a few env reads (no rebuild, no network); a rebuild happens only on an
        # actual value change. Self-guarded so it can never break the send.
        self._maybe_refresh_identity()
        provider, model = self.resolve(role)
        caps = provider.capabilities
        if worker_runtime is not None:
            # A session's frozen model/effort pin (runtime controls). Resolved against the provider
            # that serves the worker, through the contract: no vendor switch here.
            if role != "worker":
                raise ValueError("worker_runtime is valid only for role='worker'")
            if not provider.accepts_model(worker_runtime.model):
                raise ValueError(
                    f"worker_runtime model {worker_runtime.model!r} is not served by provider {provider.name!r}"
                )
            model = provider.wire_model(worker_runtime.model)
            if model_override is not None and model_override.removesuffix("[1m]") != worker_runtime.model:
                logger.info(
                    "worker runtime model %r takes precedence over persona model pin %r",
                    worker_runtime.model,
                    model_override,
                )
        elif model_override is not None:
            # A per-call override (e.g. a delegated persona's manifest.model). A persona pins a model
            # for its TIER, not a vendor, so an id the provider cannot serve is substituted by the
            # role's model (logged) instead of failing the child's first send.
            if provider.accepts_model(model_override):
                model = provider.wire_model(model_override)
            else:
                logger.info(
                    "router: model pin %r is not served by provider %r; using %s",
                    model_override,
                    provider.name,
                    model,
                )
        _max_tokens = max_tokens or self.config.max_tokens_per_call
        output_cap = provider.max_output_tokens(model)
        if output_cap:
            _max_tokens = min(_max_tokens, output_cap)
        # A per-call ``effort`` overrides the role default for THIS call only (SOFT-1164
        # --yolo). NEVER mutate self._role_effort / config.role_effort — they are the
        # SAME frozen dict shared across every session on this router.
        effort = (
            effort
            if effort is not None
            else worker_runtime.effort
            if worker_runtime is not None
            else self._role_effort.get(role, "high")
        )
        if effort is not None and provider.list_efforts():
            effort = provider.wire_effort(effort)

        # ``structured=`` (a bare JSON schema): the reply is constrained to it in the strongest way the
        # provider declares (:func:`structured_mode_for`), never by provider name. ``structured_enforce
        # =False`` asks for the schema-in-prompt path regardless (a caller's retry after an enforced
        # reply it could not use). The caller validates the reply on every path.
        structured_mode: str = ""
        if structured is not None:
            if extra and ("response_format" in extra or "reply_schema" in extra):
                raise ValueError("structured= cannot be combined with extra['response_format'/'reply_schema']")
            schema = json.loads(json.dumps(dict(structured)))  # a private, JSON-clean copy
            structured_mode = structured_mode_for(caps) if structured_enforce else "prompt"
            if structured_mode == "native":
                extra = {
                    **(extra or {}),
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "structured_output", "schema": schema},
                    },
                }
            elif structured_mode == "output_format":
                extra = {**(extra or {}), "reply_schema": schema}
            else:
                system = _append_system_text(
                    system, _STRUCTURED_OUTPUT_INSTRUCTION.format(schema=json.dumps(schema, sort_keys=True))
                )

        # A caller asking for structured output (``response_format`` JSON schema) gets it on every
        # provider: natively where supported, otherwise the router strips the key (a provider that
        # forwards ``extra`` into its request would reject it) and asks for the schema in the
        # system prompt. The caller still validates the reply (e.g. ``send_with_fallback``).
        if not caps.supports_structured_output and extra and "response_format" in extra:
            extra = dict(extra)
            schema = _structured_output_schema(extra.pop("response_format"))
            if schema is not None:
                system = _append_system_text(
                    system, _STRUCTURED_OUTPUT_INSTRUCTION.format(schema=json.dumps(schema, sort_keys=True))
                )

        # Ledger v2 fallback seam: the reply-envelope schema (``extra["reply_schema"]``) reaches only a
        # provider that declares ``supports_reply_schema``; elsewhere the turn is a plain reply.
        if extra and "reply_schema" in extra and not caps.supports_reply_schema:
            extra = dict(extra)
            extra.pop("reply_schema", None)

        # Governance handles (Task 6b) and the tool-loop knobs travel in ``extra`` ONLY to a provider
        # that declares it accepts them: a provider that forwards ``extra`` into its request would
        # reject an unknown top-level key. ``effort`` / ``max_turns`` bound the provider's own tool
        # loop (``max_turns`` is ``config.worker_max_turns``, distinct from the kernel's outer
        # ``max_iterations`` budget). SOFT-2148: the authoritative SCIGENT session id is written from
        # the FORMAL ``session_id`` arg, overwriting any stale caller value; the provider normalizes a
        # missing id to "" (fail closed).
        if caps.accepts_governance_handles:
            extra = {
                **(extra or {}),
                "effort": effort,
                "max_turns": self.config.worker_max_turns,
                "authoritative_session_id": session_id,
                "active_agent_id": active_agent_id,
            }
            handles: dict[str, Any] = {
                "tool_specs": tool_specs or None,
                "can_use_tool": can_use_tool,
                "registry_lookup": registry_lookup,
                # PCAP-2 (SOFT-2400): the persona's resolved Capability (builtin allow/deny lists).
                "capability": capability,
                "on_tool_exec": on_tool_exec,
                # k4 (SOFT-1721): the kernel hands down a RESOLVER (re-resolves the shared
                # ProjectToolCache per tool call) so a mid-turn registry eviction cannot strand the
                # provider on an orphaned instance; a direct instance is accepted for simple callers.
                "tool_cache": tool_cache,
                "tool_cache_resolver": tool_cache_resolver,
                # k8 (SOFT-1725): the expand_tool_result hot wire.
                "on_expand": on_expand,
                "on_tool_invocation": on_tool_invocation,
                "on_tool_result_capture": on_tool_result_capture,
                "tool_cache_bypass": tool_cache_bypass,
            }
            # Only set handles reach the provider: a ``None`` must never reach its options.
            extra.update({key: value for key, value in handles.items() if value is not None})
            if capability is None and not tool_specs and can_use_tool is None and role != "worker":
                # A plain text completion for a non-worker role (reviewer, classifier, ...): no
                # persona, no tools. Declared explicitly so the provider runs it tool-less instead of
                # refusing a send without a capability (which a governed worker send must thread).
                extra["text_only"] = True
            # Plan 1.4 / WAVE2 §5.A: SCIGENT_PERSISTENT_SESSIONS routes an eligible send to the
            # session's persistent process. Only a GOVERNED send (one carrying the kernel's
            # ``can_use_tool``) is live; the provider decides eligibility for this thread.
            if (
                caps.supports_live_sessions
                and session_id
                and can_use_tool is not None
                and getattr(self.config, "persistent_sessions", False)
                and provider.live_session_eligible()
            ):
                extra["session_key"] = session_id
            # Plan 2.3: the one-shot capacity permit reads THIS config. Off (the default): unchanged.
            if getattr(self.config, "capacity_manager", False):
                extra["capacity_manager"] = True

        # The has_sinks guard is load-bearing: it skips building the span (and
        # minting a call_id) when no sink is registered, keeping the
        # telemetry-disabled hot path byte-identical to before the seam.
        call_id = self._instrument.new_call_id()
        if self._instrument.has_sinks:
            self._instrument.emit(
                LLMPreSpan(
                    call_id=call_id,
                    role=role,
                    provider=provider.name,
                    model=model,
                    effort=effort,
                    system=system,
                    messages=messages,
                    tools=tools,
                    max_tokens=_max_tokens,
                    session_id=session_id,
                    turn_id=turn_id,
                    trace_id=trace_id,
                    parent_span_id=parent_span_id,
                )
            )

        t0 = time.monotonic() if self._instrument.has_sinks else 0.0
        # S1 (SOFT-2059): the provider call AND the cost math run under one guard. Previously a
        # provider exception (timeout/429/5xx) or a cost-math raise skipped the LLMPostSpan below, so
        # the open telemetry span never ended → BatchSpanProcessor exports only ended spans → the
        # failed turn (the highest-value telemetry) vanished from OTLP, and the sinks silently
        # disagreed on whether it existed. Now a failed call always emits a Post with
        # ``success=False`` + a (redact-at-sink) error, so every sink ends the span with ERROR.
        response: ProviderResponse | None = None
        provider_kwargs: dict[str, Any] = {
            "model": model,
            "system": system,
            "messages": messages,
            "tools": tools,
            "max_tokens": _max_tokens,
            "extra": extra,
            "stream_callback": stream_callback,
            "thinking_callback": thinking_callback,
            "tool_progress": tool_progress,
        }
        # SOFT-3118: hand the session id to a provider that can abort its own in-flight stream, so a
        # stop reaches the read instead of waiting out the generation, or that uses it for cache
        # affinity. Gated on the provider's declared flags (see providers/base.py), NOT forwarded
        # unconditionally: a provider (or test double) that does not declare ``session_id`` would
        # raise TypeError. Deliberately NOT routed through ``extra``.
        if getattr(provider, "supports_stream_abort", False) or getattr(provider, "supports_session_affinity", False):
            provider_kwargs["session_id"] = session_id
        try:
            cold_start_timeout_s = getattr(provider, "cold_start_timeout_s", None)
            if cold_start_timeout_s is not None:
                self._emit_provider_status(
                    retry_status,
                    f"{provider.name} request started; a scaled-to-zero endpoint may take up to "
                    f"{float(cold_start_timeout_s):g}s",
                    {
                        "provider": provider.name,
                        "reason": "possible_cold_start",
                        "timeout_s": float(cold_start_timeout_s),
                    },
                )
            response = self._send_with_transient_retry(
                provider,
                thinking_restart=thinking_restart,
                retry_status=retry_status,
                **provider_kwargs,
            )

            # Cost attribution, in priority order:
            #   1. Subscription-billed calls are not metered — honor the ``billing``
            #      flag and attribute $0 regardless of any token usage reported.
            #   2. A provider-reported ``total_cost_usd`` wins over token math.
            #   3. Otherwise compute from token usage × per-1M pricing, after applying
            #      any provider usage tier.
            pricing = provider.pricing(model)
            raw_cost = (response.raw or {}).get("total_cost_usd")
            if response.billing == "subscription":
                usd = 0.0
            elif isinstance(raw_cost, (int, float)) and raw_cost > 0:
                usd = float(raw_cost)
            else:
                pricing = apply_usage_pricing_tiers(provider.name, response.usage, pricing)
                usd = usage_to_usd(response.usage, pricing)

            usage_dict = {
                "input": response.usage.input_tokens,
                "output": response.usage.output_tokens,
                "cache_read": response.usage.cache_read_tokens,
                "cache_create": response.usage.cache_create_tokens,
                # SOFT-2467: sub-count of output spent on reasoning (informational, not billed).
                # getattr-guarded so pre-field fakes / non-ProviderUsage stand-ins stay valid.
                "reasoning": getattr(response.usage, "reasoning_tokens", 0),
            }
        except Exception as exc:
            failed_provider_usage = response.usage if response is not None else _provider_usage_from_exception(exc)
            for attribute, value in (
                ("_scigent_provider_usage", failed_provider_usage),
                ("_scigent_failure_source", provider.name),
                ("_scigent_failure_model", model),
            ):
                try:
                    setattr(exc, attribute, value)
                except Exception:  # noqa: BLE001 — attribution must not mask the original failure
                    logger.debug("router: failed to annotate %s on a failed send", attribute, exc_info=True)
            # Emit a failed Post so the span ends (with ERROR), then re-raise unchanged. The build +
            # emit is itself guarded so a construction/emit error can NEVER replace the exception being
            # re-raised (which would mask the very failure S1 exists to report). The error string is
            # redacted at the sink (shape + identity denylist), exactly like a tool error.
            if self._instrument.has_sinks:
                try:
                    # If the provider call SUCCEEDED (tokens may have billed) and only the cost math
                    # raised, preserve the real usage on the failed Post — don't discard a billed
                    # call's tokens. ``usd`` stays 0.0 (pricing is what failed). On a provider raise,
                    # preserve any completed-work usage the provider attached to the exception.
                    self._instrument.emit(
                        LLMPostSpan(
                            call_id=call_id,
                            stop_reason=None,
                            tool_calls=[],
                            usage=_provider_usage_dict(failed_provider_usage),
                            usd=0.0,
                            latency_ms=(time.monotonic() - t0) * 1000,
                            text_chars=0,
                            session_id=session_id,
                            turn_id=turn_id,
                            trace_id=trace_id,
                            parent_span_id=parent_span_id,
                            success=False,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    )
                except Exception:  # noqa: BLE001 — the failed-Post emit must never mask the real error
                    logger.debug("router: failed to emit error LLMPostSpan for a failed send", exc_info=True)
            raise

        raw_quality_key = getattr(provider, "quality_raw_key", None)
        has_provider_quality = raw_quality_key is not None and isinstance(
            (response.raw or {}).get(raw_quality_key), dict
        )
        if has_provider_quality and not call_id:
            call_id = str(uuid.uuid4())
        provider_quality = _allowlisted_provider_quality(
            provider=provider,
            model=model,
            call_id=call_id,
            raw=response.raw,
        )

        if self._instrument.has_sinks:
            self._instrument.emit(
                LLMPostSpan(
                    call_id=call_id,
                    stop_reason=response.stop_reason,
                    tool_calls=response.tool_calls,
                    usage=usage_dict,
                    usd=usd,
                    latency_ms=(time.monotonic() - t0) * 1000,
                    text_chars=len(response.text),
                    cache_breakpoint_hits=(response.raw or {}).get("cache_breakpoint_hits", []),
                    provider_quality=provider_quality,
                    session_id=session_id,
                    turn_id=turn_id,
                    trace_id=trace_id,
                    parent_span_id=parent_span_id,
                    text=response.text,  # obs5: full body (by ref); sink persists it only when verbose
                )
            )

        return ModelResponse(
            text=response.text,
            thinking=response.thinking,
            tool_calls=response.tool_calls,
            stop_reason=response.stop_reason,
            usd=usd,
            provider=provider.name,
            model=model,
            role=role,
            usage=usage_dict,
            billing=response.billing,
            raw=response.raw or {},
            provider_quality=provider_quality,
            call_id=call_id,
            tool_events=response.tool_events,
            reply_envelopes=list(getattr(response, "reply_envelopes", None) or []),
            structured_mode=structured_mode,
            structured_output=_structured_object(response) if structured_mode else None,
        )

    def _fallback_model_for(self, role: str) -> str:
        """``resolve_fallback`` for ``role``, tolerating a test stub that takes no argument."""
        try:
            return self.resolve_fallback(role)
        except TypeError:
            return self.resolve_fallback()

    def send_with_fallback(
        self,
        *,
        role: str = "worker",
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_specs: list[Any] | None = None,
        can_use_tool: Callable[..., Any] | None = None,
        registry_lookup: Callable[[str], list[Any]] | None = None,
        capability: Any = None,
        on_tool_exec: Callable[..., Any] | None = None,
        tool_cache: Any = None,
        tool_cache_resolver: Callable[[], Any] | None = None,
        on_expand: Callable[[list[str]], str] | None = None,
        on_tool_invocation: Callable[[str, dict[str, Any]], None] | None = None,
        on_tool_result_capture: Callable[..., bool | None] | None = None,
        tool_cache_bypass: Callable[[str, dict[str, Any]], bool] | None = None,
        max_tokens: int | None = None,
        model_override: str | None = None,
        extra: dict[str, Any] | None = None,
        structured: Mapping[str, Any] | None = None,
        structured_enforce: bool = True,
        effort: str | None = None,
        stream_callback: StreamCallback | None = None,
        thinking_callback: ThinkingCallback | None = None,
        thinking_restart: Callable[[], None] | None = None,
        retry_status: Callable[[str, dict[str, Any]], None] | None = None,
        tool_progress: ToolProgressCallback | None = None,
        session_id: str | None = None,
        turn_id: int | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        validate: Callable[[ModelResponse], tuple[bool, Any]] | None = None,
    ) -> tuple[ModelResponse, Any]:
        """SOFT-2513: :meth:`send` with a ONE-SHOT escalation to ``fallback_model``.

        Mirrors ``send``'s signature exactly (plus ``validate``) and IS ``send`` + a fallback ``send``:
        the primary is a normal ``self.send(...)`` — same telemetry span, cost, and per-provider ``extra``
        shaping — and on failure it runs ONE more ``self.send(...)`` with ``model_override`` set to
        :meth:`resolve_fallback` for the role (which rides the role's own provider). Permanent provider/account faults bypass that same-provider fallback. Otherwise it
        escalates when the primary RAISES (e.g. a transient 529 the SDK's own retries didn't clear) OR —
        with a ``validate`` — returns a response the validator rejects. Opt-in per call: not every send
        should silently fail a stateful worker/tool-loop turn over to another model.

        ``validate`` returns ``(is_valid, result)``: ``is_valid`` drives the escalation (a structurally-
        unusable reply is a SUCCESS at the HTTP layer, so no exception fires), and ``result`` is whatever
        the validator computed while checking (e.g. the PARSED payload) — it does real work, so we hand it
        back rather than make the caller re-derive it. Returns ``(response, result)``: the served response
        (``fallback_used=True`` when the fallback served it) and the matching validator ``result`` (the last
        attempt's — even when both were rejected, so the caller can inspect it; ``None`` when no ``validate``
        was given). Raises only if BOTH attempts raise (the caller owns fail-open).
        """
        base: dict[str, Any] = {
            "role": role,
            "system": system,
            "messages": messages,
            "tools": tools,
            "tool_specs": tool_specs,
            "can_use_tool": can_use_tool,
            "registry_lookup": registry_lookup,
            "capability": capability,
            "on_tool_exec": on_tool_exec,
            "tool_cache": tool_cache,
            "tool_cache_resolver": tool_cache_resolver,
            "on_expand": on_expand,
            "on_tool_invocation": on_tool_invocation,
            "on_tool_result_capture": on_tool_result_capture,
            "tool_cache_bypass": tool_cache_bypass,
            "max_tokens": max_tokens,
            "model_override": model_override,
            "extra": extra,
            "structured": structured,
            "structured_enforce": structured_enforce,
            "effort": effort,
            "stream_callback": stream_callback,
            "thinking_callback": thinking_callback,
            "thinking_restart": thinking_restart,
            "retry_status": retry_status,
            "tool_progress": tool_progress,
            "session_id": session_id,
            "turn_id": turn_id,
            "trace_id": trace_id,
            "parent_span_id": parent_span_id,
        }
        try:
            primary = self.send(**base)
            if validate is None:
                return primary, None
            ok, result = validate(primary)
            if ok:
                return primary, result
            logger.warning(
                "send_with_fallback: primary role=%s model=%s response rejected by validator (%d chars); "
                "escalating to fallback. Echo (first 500 chars): %r",
                role,
                primary.model,
                len(primary.text or ""),
                (primary.text or "")[:500],
            )
        except ProviderPermanentError:
            raise
        except StreamAborted:
            # SOFT-3118: a stop is not a model failure to hedge around. Escalating would re-issue the
            # same request on a second model, so the user's stop would buy them one MORE generation.
            raise
        except Exception:  # noqa: BLE001 — primary failed hard; escalate to the fallback below
            logger.warning(
                "send_with_fallback: primary role=%s call raised; escalating to fallback.", role, exc_info=True
            )

        # ONE fallback send() against the role's fallback model (model_override on the same role's
        # provider). A raise here propagates → both attempts failed → the caller fail-opens.
        # SOFT-3017: a fallback is a full RE-STREAM on a different model, so close the abandoned
        # attempt's reasoning section first — same reason as the transient retry, and threading
        # `thinking_restart` through this path WITHOUT firing it was worse than not threading it: it read
        # as covered while the concatenation defect stayed live.
        self._restart_thinking_section(base.get("thinking_restart"))
        fb = self.send(**{**base, "model_override": self._fallback_model_for(role)})
        fb.fallback_used = True
        if validate is None:
            return fb, None
        ok, result = validate(fb)
        if not ok:
            logger.warning(
                "send_with_fallback: fallback model=%s response ALSO rejected by validator (%d chars). "
                "Echo (first 500 chars): %r",
                fb.model,
                len(fb.text or ""),
                (fb.text or "")[:500],
            )
        return fb, result
