"""ScigentConfig — unified configuration for SCIGENT v2.

A single source of truth for paths, model defaults, and feature flags. Read from
environment variables on first access; later iterations will layer YAML + project
overrides on top.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

# --- Model floor (hard rule) ----------------------------------------------------
# Every role that does real work must never fall below the Sonnet tier — no Haiku, no
# cheaper/local models. Fidelity-critical roles use Opus. Cost is controlled with
# iteration caps + candidate batching/ordering, NEVER by dropping below this floor.
# X1 (provider-agnostic, subscription only): every role is served by the configured
# subscription provider (``worker_provider``); the old exemption existed only because four knobs
# routed to a metered OpenAI account. The single exemption today is ``_FLOOR_EXEMPT_ROLES`` below.
# A config that points a role knob below Sonnet is a validation error, not a silent
# downgrade; the model-floor project rule is enforced here.
_MODEL_FLOOR_KNOBS = (
    "worker_model",
    "classifier_model",
    "curator_model",
    "reviewer_model",
    "synth_model",
    "extractor_model",
    "fallback_model",
)
_ACCEPTED_MODEL_TIERS = ("sonnet", "opus")  # >= Sonnet
# THE ONE EXCEPTION to the floor (owner decision 2026-12-24), and the only place it is granted:
# ``{router role: its model knob}``. The ``contract`` role runs small asynchronous acceptance-criteria /
# evidence checks for the session ledger — text-only, structured output, frequent and NON-GENERATIVE
# (it grades evidence against a criterion; it never writes the work product), so a Haiku tier is
# adequate and keeps a per-turn check cheap. Every other role keeps the floor; a test pins that this
# mapping is exactly ``{"contract": "contract_model"}`` and that no other knob can go below Sonnet.
# Never add a generative role here.
_FLOOR_EXEMPT_ROLES: dict[str, str] = {"contract": "contract_model"}

# X1: the provider that serves the worker role (and, by default, every other role). A NAME looked up
# in the model router's provider registry — features never branch on it; they ask the router for the
# provider's capabilities. Only the shape is checked here (config must not import the router); an
# unregistered name fails loudly when the router is built.
_DEFAULT_WORKER_PROVIDER = "claude_code"
_PROVIDER_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")

# Postgres identifier grammar for SCIGENT_DB_SCHEMA — closes an f-string injection
# surface in scigent.state.engine's CREATE SCHEMA / SET search_path (env values
# flow directly into DDL without SA parameterization, which does not support
# identifier binding). NAMEDATALEN default in Postgres is 64 chars → 63 usable.
_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_CANONICAL_ASCII_DECIMAL_RE = re.compile(r"(?:0|[1-9][0-9]*)")


#: Shipped default for ``ScigentConfig.context_budget_tokens`` and the floor below which a budget is
#: rejected (a budget smaller than a host's system + tools prefix would compress every turn).
DEFAULT_CONTEXT_BUDGET_TOKENS = 400_000
MIN_CONTEXT_BUDGET_TOKENS = 50_000


def _default_scigent_home() -> Path:
    return Path(os.environ.get("SCIGENT_HOME", Path.home() / ".scigent_v2"))


def _default_artifacts_root() -> Path:
    # The DURABLE root for per-session artifacts. Point this at a persistent mount so
    # sessions survive a host restart; ``scigent_home`` stays on local disk for the AF_UNIX socket
    # (a FUSE mount doesn't support Unix sockets). State lives in Postgres (SOFT-1847), so nothing DB-related follows this.
    # SOFT-2837: default cascade appends /TARASessions so unset-env local dev keeps its
    # per-session shape after retiring SCIGENT_ARTIFACT_DIR. Prod SSM value already includes
    # the segment, so its behavior is byte-identical. Stripped so a whitespace-only env value is
    # treated as unset, not a literal path.
    explicit = os.environ.get("SCIGENT_ARTIFACTS_ROOT", "").strip()
    return Path(explicit).expanduser() if explicit else _default_scigent_home() / "TARASessions"


def _default_max_result_size_chars() -> int:
    # Parse defensively: a malformed
    # SCIGENT_MAX_RESULT_SIZE_CHARS must not crash the MCP result path, which reads
    # ScigentConfig.from_env() lazily. The default is kept in sync with
    # content_guard.DEFAULT_MAX_RESULT_SIZE_CHARS (pinned by a test).
    raw = os.environ.get("SCIGENT_MAX_RESULT_SIZE_CHARS", "65000").strip()
    return int(raw) if raw.isdigit() else 65000


_DELEGATION_EVIDENCE_MIN_PAGE_BYTES = 512
_DELEGATION_EVIDENCE_RESULT_RESERVE_CHARS = 4096


def _default_delegation_manifest_page_bytes() -> int:
    return _int_env("SCIGENT_DELEGATION_MANIFEST_PAGE_BYTES", 4096)


def _default_delegation_evidence_default_page_bytes() -> int:
    return _int_env("SCIGENT_DELEGATION_EVIDENCE_DEFAULT_PAGE_BYTES", 8192)


def _default_delegation_evidence_max_page_bytes() -> int:
    return _int_env("SCIGENT_DELEGATION_EVIDENCE_MAX_PAGE_BYTES", 24576)


@dataclass(frozen=True, slots=True)
class DelegationEvidenceByteLimit:
    """Resolved operator-owned byte ceiling for one evidence-reader page."""

    ok: bool
    byte_limit: int | None
    effective_max: int
    clamped: bool
    error: str | None = None


def resolve_delegation_evidence_byte_limit(
    config: ScigentConfig,
    *,
    requested: int | None,
) -> DelegationEvidenceByteLimit:
    """Resolve a caller request without allowing it to raise the server ceiling."""
    effective_max = min(
        config.delegation_evidence_max_page_bytes,
        (config.max_result_size_chars - _DELEGATION_EVIDENCE_RESULT_RESERVE_CHARS) // 2,
    )
    if effective_max < _DELEGATION_EVIDENCE_MIN_PAGE_BYTES:
        return DelegationEvidenceByteLimit(
            ok=False,
            byte_limit=None,
            effective_max=effective_max,
            clamped=False,
            error="reader_configuration_invalid",
        )
    if requested is None:
        return DelegationEvidenceByteLimit(
            ok=True,
            byte_limit=min(config.delegation_evidence_default_page_bytes, effective_max),
            effective_max=effective_max,
            clamped=False,
        )
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < _DELEGATION_EVIDENCE_MIN_PAGE_BYTES:
        return DelegationEvidenceByteLimit(
            ok=False,
            byte_limit=None,
            effective_max=effective_max,
            clamped=False,
            error="invalid_parameter",
        )
    byte_limit = min(requested, effective_max)
    return DelegationEvidenceByteLimit(
        ok=True,
        byte_limit=byte_limit,
        effective_max=effective_max,
        clamped=byte_limit != requested,
    )


# --- epic k / SOFT-1718: tool-result-cache knobs (scaffolding; consumed in k3+) -----
# Each parses defensively via ``_int_env``: a malformed env value must not crash config
# construction (ScigentConfig.from_env() is read lazily on many paths). We use try/except int()
# rather than ``str.isdigit()`` because isdigit() is True for unicode-digit characters (e.g.
# superscripts) that int() then REFUSES to parse — an isdigit() guard would let such a value
# reach int() and raise, defeating the "must not crash" contract. Out-of-range integers are
# caught loudly later by the ``_validate_tool_cache_knobs`` model_validator.
# A small set of operator-owned ceilings opts out: they use the strict sibling ``_strict_int_env``
# because substituting a number the operator did not choose would silently change authority. Read both docstrings before adding a field here — the default for a new
# knob is still the lenient ``_int_env``.


def _int_env(name: str, default: int) -> int:
    """Parse an int env var, falling back to ``default`` on any missing/malformed value."""
    try:
        return int(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default


def _strict_int_env(name: str, default: int) -> int:
    """Parse canonical ASCII decimal STRICTLY: unset/blank ⇒ ``default``, otherwise exact grammar.

    The deliberate opposite of :func:`_int_env` for the handful of knobs whose documented
    contract is that the OPERATOR, not the runtime, picks the number. ``_int_env`` answers a
    malformed value by substituting the shipped default, which is right for the ~40 knobs that
    bound a cache, a budget or a body size — there the worst case of a wrong number is a
    slightly different resource profile, and crashing every lazy ``ScigentConfig.from_env()`` on
    the way to a download would be worse. It is wrong for a knob that IS a ceiling an operator
    chose: substituting a number they did not choose changes that ceiling silently, and the
    substitution can move it in the punishing direction (a shipped default BELOW the configured
    value tightens the ceiling rather than relaxing it).

    ``_int_env`` is left exactly as it is on purpose. Widening it to raise would change ~40
    fields' failure mode at once, including paths whose comments here promise the defensive
    behaviour; this is a per-field opt-in instead.

    A **blank or whitespace-only** value is absence, not a malformed value, and that is not
    laziness about empty strings — two real mechanisms produce it and both mean "no preference":

    * an org-config parameter under ``/scigent/<env>`` that an operator CLEARED rather than deleted
      arrives as an empty string, and
    * :func:`scigent.credentials.org_config._fill` is blank-aware in both directions — it never
      assigns an empty value into ``os.environ``, and it treats an existing blank process value
      as unset so the store's value can win. A blank therefore never carries an intent that
      could be honoured, and treating one as a hard failure would let an emptied SSM parameter
      take down every process in the deployment.

    Raises
    ------
    ValueError
        ``name`` is set to a non-empty value outside ``(?:0|[1-9][0-9]*)``. This propagates out of
        ``ScigentConfig()`` construction — see the blast-radius note on the caller below.
    """
    value = os.environ.get(name, "")
    raw = value.strip()
    if not raw:
        return default
    if _CANONICAL_ASCII_DECIMAL_RE.fullmatch(raw) is None:
        raise ValueError(
            f"{name}={value!r} is not a canonical ASCII decimal (shipped default: {default}). Rejected rather "
            f"than defaulted: substituting a number the operator did not choose changes the "
            f"ceiling they configured, silently and possibly downward, on a knob whose whole "
            f"purpose is that the operator decides the number. Set {name} to a canonical unsigned "
            f"decimal using ASCII digits with no leading zeros, sign, or separators, or unset it "
            f"(a blank value counts as unset) to accept {default}."
        )
    return int(raw)


def _default_tool_cache_max_projects() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_MAX_PROJECTS", 16)


def _default_tool_cache_max_entries() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_MAX_ENTRIES", 512)


def _default_document_wildcard_max_tokens() -> int:
    # Ceiling on ONE durable ``library/`` entry written by ``process_document``. It is a PERSISTENCE
    # gate, not a refusal: an over-ceiling result is still extracted and still returned in full, it
    # just does not earn a permanent copy on disk. Applies uniformly to ``["*"]`` and to a named
    # section, so no addressing mode can persist something oversized.
    #
    # Why a ceiling exists at all: ``library/`` has no eviction by explicit design (spec.md 2), so one
    # pathological document pins a multi-megabyte entry forever. The binding case is XLSX, not PDF:
    # ``chunk_large_table`` is lossless, so a million-row sheet renders a million markdown rows.
    # What the MODEL sees is bounded separately and unconditionally, by the k-cache top stub — the
    # k-cache is bounded by ENTRY COUNT (512/project) and not by bytes (process_document.yaml sets
    # ``max_result_size_chars: 0``), but the stub is what reaches context either way.
    #
    # 60k tokens (~240KB of markdown) clears a long report or a full paper whole, and stops only the
    # documents nobody wants inlined anyway. Tuning knob, not architecture.
    return _int_env("SCIGENT_DOCUMENT_WILDCARD_MAX_TOKENS", 60000)


def _default_tool_stub_prefix_chars() -> int:
    # Depth-0 keep-inline budget (chars) for the tool-result stub tree: a result at or under this
    # stays whole (a leaf); a larger one is tiled into a literal head + hash-addressed holes the
    # worker drills on demand. Tuned from live telemetry (776 traces / 406 real tool-result spans):
    # at the old 200 a dense cluster of compact search-result tools — pubmed_search (max 280),
    # process_document (255), chembl (200), openalex/pdb and the literature-metadata provider
    # SOFT-3143 later removed (~230) — overflowed by a
    # hair and got needlessly stubbed+drilled. 325 sits just past that cluster's tail (there's a
    # sharp elbow: the (300,512] band is nearly empty), dropping stubbing of real results 34%→~18%
    # for ~30 extra inline chars/call amortized. Genuinely large results (Read/Bash/delegate_task,
    # images) stay stubbed at any sane budget, so on-demand drilling is unaffected.
    return _int_env("SCIGENT_TOOL_STUB_PREFIX_CHARS", 325)


def _default_tool_stub_drill_history() -> bool:
    # Kill switch for the session-adaptive serve path (`scigent.tool_cache.expand.serve_view`). When a
    # session has repeatedly drilled a tool, the cache stops stubbing that tool and serves it whole —
    # which trades context for round trips, so it needs to be disableable WITHOUT a deploy if a long
    # session starts running hot. Default on: the behaviour is what this epic measured and shipped.
    return os.environ.get("SCIGENT_TOOL_STUB_DRILL_HISTORY", "1").strip().lower() in ("1", "true", "yes")


def _default_tool_cache_ttl_seconds() -> int:
    # 8h sliding window (6–9h band): long enough to span a working session so cross-session
    # dedup HITs survive normal idle gaps, short enough that stale results still age out same-day.
    return _int_env("SCIGENT_TOOL_CACHE_TTL_SECONDS", 28800)


def _default_tool_cache_hash_chars() -> int:
    # Git-style base length for stub-tree node addresses: start at this many hex chars and
    # extend only on collision (within a call's tree).
    return _int_env("SCIGENT_TOOL_CACHE_HASH_CHARS", 12)


def _default_embed_backfill_enabled() -> bool:
    # SOFT-1833 #3: opt-in boot-time re-embed of rows a TRANSIENT failure left un-vectored
    # (embed_status='failed'). OFF by default so a fresh install never spends on startup;
    # deployments with an OPENAI_API_KEY flip this on to self-heal degraded recall.
    return os.environ.get("SCIGENT_EMBED_BACKFILL", "").lower() in ("1", "true", "yes")


def _default_embed_backfill_limit() -> int:
    # Max rows the boot-time backfill re-embeds per run (one metered embed batch). Bounds the
    # startup cost + latency of a single sweep; leftover 'failed' rows are picked up next boot.
    return _int_env("SCIGENT_EMBED_BACKFILL_LIMIT", 256)


def _default_tool_cache_sweep_interval_s() -> int:
    # Seconds between daemon TTL-sweeps of the tool-result-cache (k5 / SOFT-1722). ``0`` disables
    # the periodic sweep; the sweep itself uses ``tool_cache_ttl_seconds`` as the expiry window.
    return _int_env("SCIGENT_TOOL_CACHE_SWEEP_INTERVAL_S", 3600)


def _default_telemetry_enabled() -> bool:
    return os.environ.get("SCIGENT_TELEMETRY_ENABLE", "").lower() in ("1", "true", "yes")


def _default_telemetry_log_path() -> str:
    explicit = os.environ.get("SCIGENT_TELEMETRY_LOG_PATH", "")
    if explicit:
        return explicit
    return os.environ.get("SCIGENT_HOME", str(Path.home() / ".scigent_v2"))


# Env-var prefixes of the removed Datadog LLM-Obs sink. Any such var is now inert: nothing reads it,
# org hydration skips it, and ``scigent doctor`` names (never prints) leftovers in an advisory row.
RETIRED_DATADOG_ENV_PREFIXES: tuple[str, ...] = ("DD_", "DATADOG_")


def _default_otel_endpoint() -> str:
    # obs2c (SOFT-1826): vendor-neutral OTLP export gate. When set (a non-empty OTLP/HTTP traces
    # endpoint), the router registers OtelSink alongside the JSONL sink (SOFT-1826).
    # Absent/blank ⇒ zero opentelemetry import, JSONL path byte-identical. Endpoint presence IS the
    # gate (the natural OTel opt-in).
    return os.environ.get("SCIGENT_OTEL_ENDPOINT", "").strip()


def _default_otel_body_max_bytes() -> int:
    # S4 (SOFT-2068): per-attribute cap (UTF-8 bytes) on OtelSink captured bodies + tool I/O, so a
    # backend attribute cap (e.g. Tempo's default max_attribute_bytes=2048) can't chop the one-attribute
    # JSON mid-string into an invalid/dropped body. Default ~12 KiB; raise the collector's
    # max_attribute_bytes to match. ``_int_env`` parses defensively (unicode-digit-safe) so a malformed
    # value can't break router/telemetry construction.
    return _int_env("SCIGENT_OTEL_BODY_MAX_BYTES", 12288)


def _default_telemetry_verbose() -> bool:
    # obs5 (SOFT-1710): opt-in full prompt/response/tool-result body capture. OFF by default —
    # full bodies are a PII/secret surface, so enabling requires an explicit flag AND the capture
    # path always runs through the redaction pass (scigent.telemetry.redact). Feeds the JSONL
    # logger (only when telemetry is enabled) and the OTLP sink's body capture.
    return os.environ.get("SCIGENT_TELEMETRY_VERBOSE", "").lower() in ("1", "true", "yes")


def _default_vault_path() -> Path | None:
    """j12 (SOFT-1597): the vault root the session-end exporter writes into.

    Opt-in — unset/blank ``SCIGENT_VAULT`` returns None, which disables the export
    (no note is written and session close is unaffected). A set value is expanded so a
    leading ``~`` resolves to the user's home.
    """
    raw = os.environ.get("SCIGENT_VAULT", "").strip()
    return Path(raw).expanduser() if raw else None


def _default_linear_team_id() -> str:
    """SOFT-2861: the Linear team ``linear_file_issue`` files into. Verified live: Computational
    Team (``SOFT``). Env override: ``SCIGENT_LINEAR_TEAM_ID``, for a deployment that is not Tahoe
    production."""
    return os.environ.get("SCIGENT_LINEAR_TEAM_ID", "").strip() or "656ac044-5646-4335-a481-7e5e27d61010"


def _default_linear_project_id() -> str:
    """SOFT-2861: the Linear project ``linear_file_issue`` files into. Verified live: Tarabot
    Feedback. Env override: ``SCIGENT_LINEAR_PROJECT_ID``."""
    return os.environ.get("SCIGENT_LINEAR_PROJECT_ID", "").strip() or "3de1ee56-040f-459d-a3ff-61f6b54999e1"


def _default_linear_label_id_bug() -> str:
    """SOFT-2861: the Linear ``Bug`` label id (verified live; the label's live name is capitalized
    while the tool's ``kind`` argument is lowercase — see spec §1). Env override:
    ``SCIGENT_LINEAR_LABEL_ID_BUG``."""
    return os.environ.get("SCIGENT_LINEAR_LABEL_ID_BUG", "").strip() or "5e80ccb8-69af-4db9-835d-51a8bbef92b8"


def _default_linear_label_id_feature() -> str:
    """SOFT-2861: the Linear ``Feature`` label id (verified live). Env override:
    ``SCIGENT_LINEAR_LABEL_ID_FEATURE``."""
    return os.environ.get("SCIGENT_LINEAR_LABEL_ID_FEATURE", "").strip() or "6cda5412-108f-4830-b1c1-4440cf4cb9e8"


def resolve_claude_cli_path() -> str | None:
    """Explicit Claude Code CLI for the ``claude_code`` worker (env ``SCIGENT_CLAUDE_CLI_PATH``).

    Unset → ``None`` and claude-agent-sdk's own lookup decides (its bundled CLI in per-platform
    wheels, then PATH, then fixed locations). Set it when that lookup fails: the pure
    ``py3-none-any`` wheel (e.g. Windows ARM64) bundles no CLI, and the SDK refuses ``.cmd``
    shims on Windows, so a real ``claude.exe`` path is required there. The desktop launcher
    exports it from the CLI it found. The single home for this knob: the provider and
    ``ScigentConfig.claude_cli_path`` both read it here.
    """
    value = os.environ.get("SCIGENT_CLAUDE_CLI_PATH", "").strip()
    return value or None


def _default_worker_provider() -> str:
    """Provider serving the worker role (X1). Env override: ``SCIGENT_WORKER_PROVIDER``.

    A provider NAME registered with the model router (default ``claude_code``, the subscription
    CLI). Normalized to lowercase; the shape is enforced in ``_validate_worker_provider`` and
    registry membership when the router is built. Features never branch on this value — they ask
    the router for the provider's capabilities."""
    return os.environ.get("SCIGENT_WORKER_PROVIDER", "").strip().lower() or _DEFAULT_WORKER_PROVIDER


ROLE_PROVIDERS_ENV = "SCIGENT_ROLE_PROVIDERS"


def _default_role_providers() -> dict[str, str]:
    """Opt-in per-role provider selection. Env override: ``SCIGENT_ROLE_PROVIDERS``.

    A comma-separated ``role=provider`` list (e.g. ``reviewer=openai,synth=anthropic``), lowercased.
    Empty by default: every role runs on ``worker_provider``. A malformed entry is kept as written so
    ``_validate_role_providers`` fails loudly instead of silently dropping the user's choice."""
    return parse_role_providers(os.environ.get(ROLE_PROVIDERS_ENV, ""))


def parse_role_providers(raw: str) -> dict[str, str]:
    """Parse a ``SCIGENT_ROLE_PROVIDERS`` value (see ``_default_role_providers``); also used by
    onboarding on an env FILE's value, before it reaches ``os.environ``."""
    raw = (raw or "").strip()
    selections: dict[str, str] = {}
    for item in raw.split(","):
        if not item.strip():
            continue
        role, sep, provider = item.partition("=")
        selections[role.strip().lower() if sep else item.strip()] = provider.strip().lower()
    return selections


def _float_env(name: str, default: float) -> float:
    """Parse a float env var, falling back to ``default`` on any missing/malformed value.

    The float twin of :func:`_int_env`, defensive for the same reason: ``ScigentConfig.from_env()`` is
    read lazily on many paths, so a malformed value must not crash config construction.
    """
    try:
        return float(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default


def _default_reviewer_enabled() -> bool:
    """Return the operator-owned LLM-review policy.

    Default is off. Only an explicit true value (``1``/``true``/``yes``/``on``)
    enables the reviewer. Unset, blank, falsey, or malformed values stay off so
    every entrypoint ships without the reviewer unless an operator opts in.
    """
    raw = os.environ.get("SCIGENT_REVIEWER_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _strict_positive_int_env(name: str, default: int) -> int:
    """Read an operator-owned positive integer without silently raising its ceiling.

    Missing values use the shipped default. Any explicitly supplied non-canonical,
    malformed, zero, or negative value is a configuration error.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    if not raw or not raw.isascii() or not raw.isdecimal():
        raise ValueError(f"{name} must be a canonical positive ASCII integer; got {raw!r}")
    value = int(raw)
    if value < 1:
        raise ValueError(f"{name} must be >= 1; got {value!r}")
    return value


def _default_local_script_cgroup_root() -> Path | None:
    raw = os.environ.get("SCIGENT_LOCAL_SCRIPT_CGROUP_ROOT")
    return Path(raw) if raw else None


# ---------- persistent sessions / capacity manager / fan-out process B ----------
#
# Kill switches and knobs for the persistent-session, capacity-manager and fan-out work. Every
# default is OFF / legacy, so an unconfigured process behaves exactly as before. These are
# operator-owned: an explicitly set but malformed or out-of-range value RAISES (never clamps,
# never defaults) — a typo in a kill switch must not silently flip it. "Derived" knobs are
# ``None`` here; the memoized ``scigent.runtime.capacity.CapacityManager`` derives them from the
# system profile, because ``from_env()`` is ``cls()`` and a ``default_factory`` must stay cheap.

#: ``SCIGENT_FANOUT_MODE``: ``legacy`` = kernel child per brief (today); ``auto`` = fresh B unless
#: a brief asks for inherited context; ``fresh`` = always fresh B; ``fork`` = always fork A into B.
_FANOUT_MODES = ("legacy", "auto", "fresh", "fork")
#: ``SCIGENT_CAPACITY_PROFILE``: ``auto`` resolves to ``desktop`` unless the operator says ``server``.
_CAPACITY_PROFILES = ("auto", "desktop", "server")
#: Hard ceiling on children in one fan-out process, whatever the operator sets.
MAX_CHILDREN_PER_FANOUT_CEILING = 12
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})


def _strict_bool_env(name: str, default: bool) -> bool:
    """Read an operator kill switch: unset/blank ⇒ ``default``; anything outside the boolean
    vocabulary raises, so ``SCIGENT_PERSISTENT_SESSIONS=ture`` is a config error, not "off"."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_TOKENS:
        return True
    if raw in _FALSE_TOKENS:
        return False
    raise ValueError(
        f"{name}={os.environ.get(name)!r} is not a boolean; use one of "
        f"{sorted(_TRUE_TOKENS | _FALSE_TOKENS)} or unset it (shipped default: {int(default)})."
    )


def _strict_optional_int_env(name: str) -> int | None:
    """Unset/blank ⇒ ``None`` (derive from the system profile); otherwise a canonical decimal or raise."""
    if not os.environ.get(name, "").strip():
        return None
    return _strict_int_env(name, 0)


def _default_claude_worker_config_dir() -> Path:
    """The CLI worker's fixed ``CLAUDE_CONFIG_DIR``; the logic lives in ``worker_env`` (lazy import)."""
    from scigent.model.providers.worker_env import resolve_worker_config_dir

    return resolve_worker_config_dir()


def _choice_env(name: str, default: str) -> str:
    """Lowercased string knob; membership is enforced by ``_validate_runtime_capacity_knobs``."""
    return os.environ.get(name, default).strip().lower() or default


def _strict_float_env(name: str, default: float) -> float:
    """Operator float knob: unset/blank ⇒ ``default``; malformed raises (never substitutes)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number (shipped default: {default}).") from None


def _strict_optional_float_env(name: str) -> float | None:
    """Unset/blank ⇒ ``None`` (the consumer's own default); malformed raises."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number (unset it for the default).") from None


def _strict_optional_bool_env(name: str) -> bool | None:
    """Unset/blank ⇒ ``None`` (the consumer's own default); outside the boolean vocabulary raises."""
    if not os.environ.get(name, "").strip():
        return None
    return _strict_bool_env(name, False)


#: ``fanout_policy`` (the RAM governor's one policy knob) as the devd autoscaler names it.
_DEVD_RAM_POLICY = {"high": "HIGH_FANOUT", "custom": "CUSTOM_FANOUT", "none": "NO_FANOUT"}


class ScigentConfig(BaseModel):
    """Process-wide configuration.

    Frozen on purpose — change config by constructing a new instance, not by
    mutating a shared one. Tests instantiate with overrides; production reads
    ``ScigentConfig.from_env()``.
    """

    model_config = ConfigDict(frozen=True)

    scigent_home: Path = Field(default_factory=_default_scigent_home)
    # Durable root for session artifacts. Defaults to ``scigent_home/TARASessions``;
    # override with SCIGENT_ARTIFACTS_ROOT to a mount that survives a cluster restart. State lives
    # in Postgres (SOFT-1847), not on this root.
    artifacts_root: Path = Field(default_factory=_default_artifacts_root)
    # X1: the provider serving the worker role — the ``scigent_host`` orchestrator and every delegated
    # specialist persona, since all of them run at ``role="worker"`` — and, by default, every other
    # role too. A provider NAME from the model router's registry (``_default_worker_provider``); the
    # router owns the contract, so nothing outside it may branch on this value.
    worker_provider: str = Field(default_factory=_default_worker_provider)
    # OPT-IN per-role provider overrides, ``{role: provider_name}`` (``_default_role_providers``). Empty
    # by default, so every role runs on ``worker_provider`` (the subscription). Naming a metered API
    # provider here (``anthropic`` / ``openai`` / ``grok`` / ``deepseek``) moves only that TEXT role,
    # and only while its key is exported; without the key the role stays on ``worker_provider``. The
    # ``worker`` role is never selectable here, and the router refuses a text-only provider as worker.
    role_providers: dict[str, str] = Field(default_factory=_default_role_providers)
    # Per-role model knobs. Every role is served by the configured subscription provider (X1), so each
    # names one of that provider's models (validated by the router against ``list_models``) and each is
    # held to the Sonnet floor (``_MODEL_FLOOR_KNOBS``) — except ``contract_model`` (``_FLOOR_EXEMPT_ROLES``).
    worker_model: str = "claude-opus-5"  # worker tier (Opus)
    reviewer_model: str = "claude-opus-5"  # review-gate dialogs
    # LLM review is OFF by default. Opt in with SCIGENT_REVIEWER_ENABLED=1 (or true/yes/on).
    # Unset, blank, or malformed values stay off.
    reviewer_enabled: bool = Field(default_factory=_default_reviewer_enabled)
    classifier_model: str = "claude-opus-5"
    # SOFT-2513: dedicated extraction role — powers bg_review's checkpoint extraction, which
    # previously overloaded the ``classifier`` role. Its own knob so it can be tuned/observed
    # independently. ``role_effort`` gives it "high" effort; the one-shot retry escalates to
    # ``fallback_model`` on failure.
    extractor_model: str = "claude-sonnet-5"  # primary, high effort; retry → fallback_model
    synth_model: str = "claude-opus-5"  # report synthesis / novelty triangulation
    # f6/f7: the curator role — bg_review skill synthesis (f6) + LLM consolidation (f7).
    # Fidelity-critical (a bad recipe pollutes every future prompt) -> Opus; configurable; >= floor.
    curator_model: str = "claude-opus-5"
    # The ``contract`` role: async acceptance-criteria / evidence checks for the session ledger (text-only,
    # structured output). EXEMPT from the Sonnet floor (``_FLOOR_EXEMPT_ROLES``): defaults to the subscription
    # provider's ``haiku`` alias. Not in ``role_effort`` — a grading check buys nothing from thinking.
    contract_model: str = "haiku"
    # f6: bg_review synthesizes a draft skill every Nth completed turn (cadence cost-lever).
    skill_synth_interval: int = 10
    # f7 (SOFT-1325): per-project curator snapshot/rollback safety net (pre-run
    # tar.gz of the project skill tree). Default ON — the whole point is safety.
    curator_backup_enabled: bool = True
    curator_backup_keep: int = 5
    # f7 PR3 (SOFT-1325): wall-clock cadence (days) for the no-daemon post-turn curator
    # consolidation trigger. Independent of skill_synth_interval (which is per-completion).
    # The trigger runs a read-only preview every Nth day; manual `scigent skills curator run`
    # bypasses this gate. 0 would make should_run_now always eligible (not recommended).
    curator_interval_days: int = 7
    # SOFT-2513: retry fallback model, on the same provider as the primary. Consumed via
    # ModelRouter.resolve_fallback() by the retry path (D3).
    fallback_model: str = "claude-opus-5"
    # Request the 1M context window where the provider's model offers one (the provider maps it to its
    # own model suffix / header); the window size itself is read from ``context_window_tokens``.
    enable_1m_context: bool = True
    # The working context budget in tokens: what compression triggers and the context ring measure
    # against. Capped by the model's real window (:meth:`effective_context_budget`), which stays the
    # provider's figure (1M / 200K). A run-policy setting: persisted by the desktop Settings run policy
    # and applied through :func:`set_process_overrides`, like ``max_delegation_depth``.
    context_budget_tokens: int = Field(
        default_factory=lambda: _strict_positive_int_env("SCIGENT_CONTEXT_BUDGET_TOKENS", DEFAULT_CONTEXT_BUDGET_TOKENS)
    )
    max_iterations: int = 90
    max_tokens_per_call: int = 8192
    # SOFT-2139 (agent resilience): bounded retry in ModelRouter.send on a TRANSIENT network fault
    # (APIConnectionError / APITimeoutError) that escaped the provider SDK's own retries. Scoped to
    # connection/timeout only — NOT 429/5xx (the SDK already backs those off; a blind retry there
    # risks double-billing). The motivating failure was a delegated scout whose whole run was
    # discarded when one child LLM call hit APIConnectionError. 0 disables (no extra retry beyond the
    # SDK's). Backoff is exponential: ``model_retry_backoff_s * 2**attempt``.
    max_model_retries: int = 2
    model_retry_backoff_s: float = 0.5
    # j10 (lifecycle-state): the SINGLE "loaded context is impossibly large" limit, as a fraction
    # of the context window (``context_window_tokens``) — one knob, not a separate load threshold
    # and fold ratio. The raw token limit (``ratio * window``) is recomputed from the effective
    # model's turn-scoped context window. Used by load_session_context (collapse a loaded chain that
    # would exceed it before injecting) and, later, by j8 path 3 (fold the in-memory loaded layer
    # when it exceeds it). 0.30 → 300K at a 1M window, 150K at 500K, and 60K at 200K. 0 disables
    # (no collapse / no fold).
    impossible_limit_ratio: float = 0.30
    # d7.B (SOFT-1361): disk-quota cap (MB) on the per-session artifact dir — where the worker
    # cwd's and writes — checked by the ResourceGovernor at the kernel loop head. Generous (a
    # backstop against disk-fill, not a throttle); 0 disables it.
    max_artifact_dir_mb: int = 2048
    # SOFT-3576: driver-local authored-script policy. Every numeric value is a
    # positive operator-owned ceiling; omission is restrictive and malformed
    # deployment input fails construction instead of falling back upward.
    local_script_timeout_s: int = Field(
        default_factory=lambda: _strict_positive_int_env("SCIGENT_LOCAL_SCRIPT_TIMEOUT_S", 1800)
    )
    local_script_max_rss_mb: int = Field(
        default_factory=lambda: _strict_positive_int_env("SCIGENT_LOCAL_SCRIPT_MAX_RSS_MB", 4096)
    )
    local_script_max_per_session: int = Field(
        default_factory=lambda: _strict_positive_int_env("SCIGENT_LOCAL_SCRIPT_MAX_PER_SESSION", 1)
    )
    local_script_max_global: int = Field(
        default_factory=lambda: _strict_positive_int_env("SCIGENT_LOCAL_SCRIPT_MAX_GLOBAL", 2)
    )
    local_script_stop_grace_s: int = Field(
        default_factory=lambda: _strict_positive_int_env("SCIGENT_LOCAL_SCRIPT_STOP_GRACE_S", 3)
    )
    local_script_cgroup_root: Path | None = Field(default_factory=_default_local_script_cgroup_root)
    # d7.C (SOFT-1361): per-call cap on the worker provider's own tool loop (for the Claude Code CLI,
    # ClaudeAgentOptions.max_turns), threaded by the ModelRouter to providers that own the tool loop
    # (beside ``effort``). Generous backstop, well above the provider's silent ctor default of 30.
    # DISTINCT from ``max_iterations`` (the OUTER kernel-loop budget): this bounds a SINGLE worker
    # call's turns. NOT a "0 disables" knob — the provider coerces a falsy value to its ctor default —
    # so it must be >= 1 (enforced in _validate_resource_limits). SOFT-2792: this IS the live per-call
    # step budget on a stock install.
    worker_max_turns: int = 120
    # Explicit Claude Code CLI path for the claude_code worker; see resolve_claude_cli_path().
    claude_cli_path: str | None = Field(default_factory=resolve_claude_cli_path)
    # SOFT-2792: operator-owned CEILING on a delegated child's kernel-loop iteration budget — the
    # ``max_iterations`` argument of delegate_task / delegate_parallel, clamped to
    # [``spawn._CHILD_ITERATION_FLOOR`` (8), this] at the single ``_run_one_brief`` site all three
    # delegation routes funnel through (foreground, background, fan-out). The outer-loop twin of
    # ``worker_max_turns`` above.
    # It is a CEILING, not a target or a grant: a caller passing a larger ``max_iterations`` clamps
    # DOWN to this value and there is no argument, brief key or env var by which a caller raises it.
    # Sized 120 for ONE full specialist arc, from the arithmetic that sizes ``delegate_child_timeout_s``
    # (3600 s): ~30 s per iteration (model latency + one tool call; declared tool latencies run
    # 5-30 s typical, 60 s for the pseudobulk/DESeq2 pipelines) x 120 = 3600 s. The previous shipped
    # ceiling of 60 could spend at most ~1800 s, so doubling only the wall-clock bound would leave the
    # step cap binding first. 120 also equals
    # ``worker_max_turns``, so both budgets grant the same step count at the ceiling.
    # Honest scope: a BACKGROUND delegate_task (the host default at depth 0) and each child launched
    # by the handle-returning delegate_parallel path can actually spend this. A FOREGROUND
    # delegate_task is itself a tool on the host dispatch path and is abandoned at
    # ``tool_dispatch_timeout_s`` (300 s), so the model's view is cut around ~10 iterations there.
    # That disagreement is pre-existing (SOFT-2795 named it) and reconciling it is SOFT-2820 — this
    # ceiling does not pretend to fix it.
    # NOT a "0 disables" knob: 0 would silently pin every child to the floor rather than un-cap it.
    # Must be >= 8 (enforced in _validate_resource_limits).
    max_delegate_iterations: int = 120
    # SOFT-1171: max reviewer-denial rounds for a single tool within one turn before the gate
    # returns a forced terminal verdict (and stops calling the reviewer). Bounds the emergent
    # worker⇄reviewer revise loop.
    max_revise_rounds: int = 3
    # d7.C (SOFT-1361): recursion-depth cap on delegate_task child-Mind chains, sourced by
    # scigent.delegation.spawn in place of the bare ``_DEPTH_CAP`` literal. Default 3 mirrors
    # spawn._DEPTH_CAP and the byte-stable redteam refusal-dict hint ("depth 3"); the redteam suite
    # pins that the two agree. Must be >= 1 (a depth of 0 would disable delegation entirely).
    max_delegation_depth: int = 3
    # h4 (SOFT-1514): was a PROCESS-WIDE cap on concurrently-running delegate_parallel fan-out children.
    #
    # RETIRED by SOFT-2871 and now governs NOTHING. `delegate_parallel` no longer runs a thread pool of
    # its own: it launches every brief on the same PER-SESSION background rail `delegate_task` uses, so
    # `max_background_delegates` (below) is the one delegation concurrency pool, and a fan-out wider
    # than it queues instead of drawing on a second, differently-sized, process-wide budget.
    #
    # The field is kept — not deleted — purely so an existing install carrying
    # SCIGENT_MAX_INFLIGHT_DELEGATES / a persisted config does not hard-fail on an unknown key at load.
    # Its validator stays for the same reason. Delete it in a release that can take the break.
    max_inflight_delegates: int = 7
    # SOFT-2793: sized for ONE full-funnel specialist arc, not for a single tool call. When the
    # provider owns the tool loop a child's outer kernel loop runs once, so the work happens inside a single
    # opaque worker call whose in-SDK tool loop is bounded by ``worker_max_turns`` (120): 120 turns x
    # ~30 s per turn (model latency + a tool call; declared tool latencies run 5-30 s typical, 60 s
    # for the pseudobulk/DESeq2 pipelines, 120 s worst) ~= 3600 s. The previous 600 s reaped a
    # delegated brief mid-arc — several tool calls, then authoring a script, dry-running it and
    # running it. Be honest about what that arithmetic buys: 3600 s is the arc's cost at the ASSUMED
    # MEAN with no headroom, so a child that genuinely spends its full 120-turn budget at ~30 s/turn is
    # still reaped near the finish line, and an above-mean arc is still reaped mid-arc. It is a 6x
    # improvement on 600, not a guarantee; if reaping persists, the turn budget and this ceiling have to
    # move together (SOFT-2792 owns the former).
    # NOT a "0 disables" knob: an unbounded child has no reaper.
    delegate_child_timeout_s: int = 3600
    # h6 (SOFT-1514): per-TREE wall-clock ceiling bounding a whole delegation (cooperative, checked at
    # the child kernel loop head). 0 DISABLES (unlike delegate_child_timeout_s); generous default.
    # SOFT-2793: kept at AT LEAST 3x the child ceiling (the pinned floor; 10800/3600 is exactly 3x).
    #
    # SOFT-2871 removed this knob's SECOND job. It used to also clamp every per-future wait in
    # delegate_parallel's join, which is what made it a bound on host LOCK-HOLD time: the fan-out ran
    # inside the host turn, and run_turn holds the per-session lock for the turn's whole duration. There
    # is no join now — the fan-out returns handles immediately — so this is purely what it says on the
    # tin: the cooperative wall-clock ceiling a delegation TREE's children check at their own kernel loop
    # heads, shared by all siblings of one fan-out. No host thread waits on it, and a fan-out contributes
    # essentially nothing to lock-hold time any more.
    max_delegation_tree_s: int = 10800
    # h8 (SOFT-1514): cap on concurrently-running BACKGROUND delegations (delegate_task at depth 0).
    # SOFT-2871: also delegate_parallel's fan-out children — this is now the ONE delegation concurrency
    # pool, per session. Over capacity a launch QUEUES (bounded, see spawn._BG_MAX_QUEUED_PER_SESSION)
    # rather than being refused, so a fan-out wider than this still launches every brief. Bounds
    # something that needs >= 1 unit (not "0 disables").
    #
    # SOFT-2844 (D4): PER SESSION, and raised 2 -> 4. It was PROCESS-WIDE, which made it the wrong unit
    # twice over: on a shared box one session's fan-out could exhaust the pool for every other user,
    # and a single host delegating three sub-tasks took a hard `background_capacity_full` refusal on the
    # third. Per-session makes the cap mean what its name implies — how much work ONE host may have in
    # flight — and 4 is the smallest number that lets a host hold a typical multi-track investigation
    # without refusals.
    #
    # SOFT-2793 had deliberately left this at 2 because it is COUPLED to delegate_child_timeout_s: the
    # background join waits ``worker.join(...)`` and releases the slot only after it returns, and a full
    # pool REFUSES rather than queueing — so with every slot wedged, delegations are refused for up to
    # the child ceiling (a window that tripled at 10 -> 30 min). That coupling is now much weaker: the
    # blast radius of a wedged slot is one session rather than the whole process, so the same wedge
    # cannot deny service to anyone else.
    max_background_delegates: int = 4
    # SOFT-2871 review (Q2): PROCESS-WIDE ceiling on concurrently-RUNNING background children, layered
    # OVER the per-session ``max_background_delegates`` pool. When the per-session pool went from a
    # process-wide cap to per-session, the last global bound disappeared — on a busy box
    # a handful of sessions each fanning out could start an unbounded number of child kernels at once. A
    # child takes a session slot first (fair, queued per session) then this global slot (blocks until the
    # box has capacity), so total running children never exceeds this. Sized for the box, not the session:
    # roughly (typical concurrent sessions) × (a small per-session working set), not N × the full cap.
    max_total_background_delegates: int = 12
    # SOFT-2795: HOST-side per-tool-call bound for the kernel's own dispatch
    # (``ScigentAgent._dispatch_tools_concurrent``, used only when the provider does not own the tool loop).
    # It bounds how long the dispatch waits for ONE tool before abandoning it, feeding the model an
    # is_error result and RETURNING THE HOST THREAD. That last clause is the point: ``run_turn`` holds
    # the per-session lock for the whole turn, so an unbounded wait here makes the session
    # unresponsive for as long as the tool runs — which is what this replaced (a `with`-block executor
    # whose ``__exit__`` ran ``shutdown(wait=True)``, so the old hard-coded 300 decided only what text
    # the model saw while the host blocked anyway). An already-started abandoned tool is NOT cancelled:
    # it finishes on its own thread (Python cannot cancel an arbitrary callable, SOFT-1368). SOFT-2821
    # may cancel a locally queued future before it starts, because there is then no execution to abandon.
    #
    # Relationship to delegate_child_timeout_s (3600) / max_delegation_tree_s (10800): this is the HOST
    # side, those bound the CHILD side, and they are deliberately INDEPENDENT — today this one is
    # LOWER. ``delegate_parallel`` and foreground ``delegate_task`` are themselves tools on this path,
    # so on the default backend such a delegation is abandoned here at 300 s while its children run on
    # orphaned, making those ceilings unreachable above 300 s. That is not new — the literal this field
    # replaces already reaped the model's view at 300 s — so SOFT-2795 keeps 300 to preserve the shipped
    # model-visible behaviour exactly, and NAMES the disagreement rather than silently retiming
    # delegation. Reconciling the two is a design decision, tracked as SOFT-2820.
    # This remains each ordinary tool's cap. SOFT-2821 also gives each batch one shared deadline set
    # by the maximum per-tool cap among its dispatched calls, so co-batched wedges cannot stack it.
    # NOT a "0 disables" knob: an unbounded dispatch is the defect this bound exists to close.
    tool_dispatch_timeout_s: int = 300
    # obs3 (SOFT-1708): delegated children forward their live activity to the parent's ActivityBus
    # emitter AND nest their trace spans under the parent's trace (shared trace_id, LLM spans parent
    # under the delegate_task span) by default — "un-muted". Set True to restore the pre-obs3 muted
    # child: it mints its own orphan trace and gets NOOP_EMITTER (no live beats). Muting is opt-in,
    # NOT the default (SOFT-1708 acceptance) — e.g. to cut telemetry volume on deep fan-outs. Plain
    # bool; no "0 disables" validation needed.
    mute_delegated_children: bool = False
    # L3 findings_digest (SOFT-1204) — quality-first selection knobs. Generous by
    # design (SOFT-1312): the digest is frozen into the cached system prefix at session
    # start, so a larger digest costs marginal always-loaded budget but does NOT break
    # prompt-cache warmth (its bytes are identical across the session). Every finding
    # clearing the confidence floor earns a slot; ``findings_digest_char_cap`` is a
    # total-length backstop, not a quality gate.
    findings_digest_min_confidence: float = 0.6
    findings_digest_days: int = 90
    findings_digest_limit: int = 7
    findings_digest_char_cap: int = 4000
    # X1 (subscription only): no model role needs an API key. These names are redaction targets —
    # telemetry identity (``scigent.telemetry.identity``) and the router's identity fingerprint scrub any
    # value they hold, so a key can never leak into a trace — and the env vars an OPT-IN API provider
    # reads when the user selects it for a text role in ``role_providers``. Nothing prompts for,
    # resolves or requires them.
    anthropic_key_env: str = "ANTHROPIC_API_KEY"
    xai_key_env: str = "XAI_API_KEY"
    # Embeddings (``ModelRouter.embed``) still read this key; owned by the embedding work, not a model role.
    openai_key_env: str = "OPENAI_API_KEY"
    tavily_key_env: str = "TAVILY_API_KEY"
    paperclip_key_env: str = "PAPERCLIP_API_KEY"
    paperclip_timeout_s: int = Field(default_factory=lambda: _int_env("SCIGENT_PAPERCLIP_TIMEOUT_S", 180))
    # SOFT-2861: in-chat Linear ticket filing. The four id fields below are a CEILING on
    # where linear_file_issue may file a ticket, not a grant — there is no tool argument,
    # or delegation parameter by which a caller selects or raises them (same
    # authority-by-construction property as max_delegate_iterations above). Defaults are the verified Tahoe-production ids
    # (Computational Team / Tarabot Feedback / Bug / Feature); a deployment that is not
    # Tahoe production must set the SCIGENT_LINEAR_* env fields below, and a stale id fails
    # loudly at call time (issueCreate rejects it) rather than silently misrouting.
    linear_key_env: str = "LINEAR_API_KEY"
    linear_team_id: str = Field(default_factory=_default_linear_team_id)
    linear_project_id: str = Field(default_factory=_default_linear_project_id)
    linear_label_id_bug: str = Field(default_factory=_default_linear_label_id_bug)
    linear_label_id_feature: str = Field(default_factory=_default_linear_label_id_feature)
    # Env var consulted by ``scigent.profile.role.resolve_role`` for the developer/user
    # boundary (d6). Takes precedence over the ``role_marker_path`` file.
    scigent_role_env: str = "SCIGENT_ROLE"
    # Env var that re-enables user/project-authored persona manifests (SOFT-2399).
    # The NAME lives here — like ``scigent_role_env`` — so the loader, the operator-facing
    # docs and the opt-in tripwire all read it from one place. The VALUE is parsed by
    # the ``authored_personas_enabled`` property below.
    #
    # OWNER: Aiden (aiden@tahoebio.ai). Re-enabling authored personas re-opens a trust
    # boundary — an authored manifest is an authorization object (tool_scope,
    # tool_reachable, skill_scope, is_review_agent) — so switching this on
    # is his call, not a per-developer convenience. SOFT-2399 is the traceability ref;
    # the owner above is who authorizes the override and who removes this flag when the
    # gated authoring lane (SOFT-2380/2381/2382) is built.
    agents_authoring_env: str = "SCIGENT_ENABLE_AUTHORED_PERSONAS"
    telemetry_enabled: bool = Field(default_factory=_default_telemetry_enabled)
    telemetry_log_path: str = Field(default_factory=_default_telemetry_log_path)
    # Vendor-neutral OTLP sink (obs2c, SOFT-1826). Endpoint presence is the gate; the OTLP exporter
    # reads any OTEL_EXPORTER_OTLP_HEADERS itself, so no secret is stored on this frozen config.
    otel_endpoint: str = Field(default_factory=_default_otel_endpoint)
    # S4 (SOFT-2068): per-attribute cap (UTF-8 bytes) on OtelSink captured bodies + tool I/O.
    otel_body_max_bytes: int = Field(default_factory=_default_otel_body_max_bytes)
    # obs5 (SOFT-1710): opt-in verbose capture of full prompt/response/tool-result bodies on the
    # telemetry sink (default previews only). OFF by default; the capture path always redacts.
    telemetry_verbose: bool = Field(default_factory=_default_telemetry_verbose)
    # j12 (SOFT-1597): opt-in vault root. When set (via SCIGENT_VAULT), a session-summary note is
    # pushed to ``<vault>/<session_id>.md`` at session end. None disables the export entirely; the
    # export is best-effort either way and never blocks session close.
    vault_path: Path | None = Field(default_factory=_default_vault_path)
    # d3 (SOFT-1308): cap on untrusted tool-output size in chars, enforced at the MCP
    # boundary by content_guard. Shared with the SOFT-1258 circuit breaker. This is the
    # default applied when a ToolManifest/ToolSpec sets no per-tool override.
    max_result_size_chars: int = Field(default_factory=_default_max_result_size_chars)
    # SOFT-3573: server-owned byte bounds for child artifact manifests and the
    # lineage-gated evidence reader. Callers may request less, never more.
    delegation_manifest_page_bytes: int = Field(default_factory=_default_delegation_manifest_page_bytes)
    delegation_evidence_default_page_bytes: int = Field(default_factory=_default_delegation_evidence_default_page_bytes)
    delegation_evidence_max_page_bytes: int = Field(default_factory=_default_delegation_evidence_max_page_bytes)
    # epic k / SOFT-1718: tool-result-cache knobs (scaffolding; consumed in k3+)
    tool_cache_max_projects: int = Field(
        default_factory=_default_tool_cache_max_projects
    )  # process-wide registry cap (mirrors the agent LRU)
    tool_cache_max_entries: int = Field(default_factory=_default_tool_cache_max_entries)  # per-project LRU cap
    tool_stub_prefix_chars: int = Field(default_factory=_default_tool_stub_prefix_chars)  # stub text bound (chars)
    document_wildcard_max_tokens: int = Field(default_factory=_default_document_wildcard_max_tokens)
    tool_cache_ttl_seconds: int = Field(default_factory=_default_tool_cache_ttl_seconds)  # sliding TTL window (seconds)
    tool_stub_drill_history: bool = Field(
        default_factory=_default_tool_stub_drill_history
    )  # session-adaptive serve-whole
    tool_cache_hash_chars: int = Field(
        default_factory=_default_tool_cache_hash_chars
    )  # git-style node-address base length (hex chars; extend on collision)
    # SOFT-1833 #3: boot-time embed backfill — re-embed rows a transient failure left un-vectored.
    embed_backfill_enabled: bool = Field(
        default_factory=_default_embed_backfill_enabled
    )  # opt-in (SCIGENT_EMBED_BACKFILL)
    embed_backfill_limit: int = Field(default_factory=_default_embed_backfill_limit)  # rows re-embedded per boot sweep
    tool_cache_sweep_interval_s: int = Field(
        default_factory=_default_tool_cache_sweep_interval_s
    )  # seconds between daemon TTL-sweeps (k5 / SOFT-1722); 0 disables the periodic sweep
    # Per-role thinking effort, in the router's neutral vocabulary; the router maps it onto whatever its
    # provider accepts (effort / reasoning knob) and drops it for a provider that has none. Membership is
    # what marks a role as a reasoning role: the ``worker`` agent loop (host + scout + delegated personas),
    # MCTS ``belief`` eval, the completion-review ``synth``, the ``extractor`` (checkpoint extraction) and
    # the ``reviewer`` (SOFT-2469 item 4 — membership is what forwards it to the wire so the LLMPreSpan
    # effort="high" is honest instead of a resolved-but-dropped lie). The ``classifier`` is deliberately
    # absent — it emits a one-word intent label, so thinking would buy nothing and it runs on every turn.
    # To give a new role thinking, add it here.
    role_effort: dict[str, str] = Field(
        default_factory=lambda: {
            "worker": "high",
            "belief": "high",
            "synth": "high",
            "extractor": "high",
            "reviewer": "high",
        }
    )

    # ---- persistent sessions / capacity manager / fan-out process B (all OFF / legacy by default) ----
    # Kill switches; each is independent of the others (CI matrix persistent × fanout_mode × capacity).
    # Phase 1: one long-lived Claude Code CLI per active session instead of one process per send.
    persistent_sessions: bool = Field(default_factory=lambda: _strict_bool_env("SCIGENT_PERSISTENT_SESSIONS", False))
    # Phase 2: system-profile caps + the global weighted process semaphore (off = static caps,
    # semaphore disabled; see scigent.runtime.capacity).
    capacity_manager: bool = Field(default_factory=lambda: _strict_bool_env("SCIGENT_CAPACITY_MANAGER", False))
    capacity_profile: str = Field(default_factory=lambda: _choice_env("SCIGENT_CAPACITY_PROFILE", "auto"))
    # RAM governor (throttling plan A): ``high`` keeps 256 MB free, ``custom`` keeps
    # ``fanout_reserve_gb`` free, ``none`` runs every delegation tree sequentially, depth-first.
    # Blank = no policy (profile caps). Setting a policy turns ``capacity_manager`` on unless
    # SCIGENT_CAPACITY_MANAGER / ``capacity_manager`` is set explicitly (the kill switch wins).
    fanout_policy: str = Field(default_factory=lambda: _choice_env("SCIGENT_FANOUT_POLICY", ""))
    fanout_reserve_gb: float = Field(default_factory=lambda: _strict_float_env("SCIGENT_FANOUT_RESERVE_GB", 2.0))
    # Phase 4: where delegate_parallel briefs run (legacy | auto | fresh | fork).
    fanout_mode: str = Field(default_factory=lambda: _choice_env("SCIGENT_FANOUT_MODE", "legacy"))
    # Phase 5 routing lifts (R2/R3) and single background delegate_task routing.
    fanout_review: bool = Field(default_factory=lambda: _strict_bool_env("SCIGENT_FANOUT_REVIEW", False))
    fanout_park: bool = Field(default_factory=lambda: _strict_bool_env("SCIGENT_FANOUT_PARK", False))
    fanout_single: bool = Field(default_factory=lambda: _strict_bool_env("SCIGENT_FANOUT_SINGLE", False))
    # User-facing ``branch`` fork of a session at any message (fork primitive, branch mode).
    session_fork: bool = Field(default_factory=lambda: _strict_bool_env("SCIGENT_SESSION_FORK", False))
    # Q-8: after a restart a host may be reattached via --resume, only when the USER resumes it.
    session_resume_after_restart: bool = Field(
        default_factory=lambda: _strict_bool_env("SCIGENT_SESSION_RESUME_AFTER_RESTART", False)
    )
    # Operator overrides of derived caps. ``None`` = derive from the system profile (or the static
    # caps when capacity_manager is off). The operator always wins over the derivation.
    max_live_sessions: int | None = Field(default_factory=lambda: _strict_optional_int_env("SCIGENT_MAX_LIVE_SESSIONS"))
    max_fanout_processes: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_MAX_FANOUT_PROCESSES")
    )
    max_children_per_fanout: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_MAX_CHILDREN_PER_FANOUT")
    )
    cli_memory_budget_mb: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_CLI_MEMORY_BUDGET_MB")
    )
    memory_reserve_mb: int | None = Field(default_factory=lambda: _strict_optional_int_env("SCIGENT_MEMORY_RESERVE_MB"))
    # Share of total RAM the CLI fleet may plan for, in percent (None = profile: desktop 40, server 75).
    capacity_appetite_pct: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_CAPACITY_APPETITE_PCT")
    )
    # Idle live host eviction (None = profile: desktop 900 s, server 1800 s).
    session_idle_ttl_s: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_SESSION_IDLE_TTL_S")
    )
    session_recycle_turns: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_SESSION_RECYCLE_TURNS", 150))
    session_recycle_mb: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_SESSION_RECYCLE_MB", 200))
    turn_stall_s: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_TURN_STALL_S", 300))
    child_stall_s: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_CHILD_STALL_S", 900))
    host_loop_shards: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_HOST_LOOP_SHARDS", 1))
    max_resident_agents: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_MAX_RESIDENT_AGENTS", 64))
    # Deadline for a wait in the process semaphore before capacity_busy / fanout_capacity_full.
    capacity_admission_wait_s: int = Field(
        default_factory=lambda: _strict_int_env("SCIGENT_CAPACITY_ADMISSION_WAIT_S", 120)
    )
    # Fan-out admission queue bounds (FIFO); over the limit → fanout_capacity_full.
    fanout_queue_per_session: int = Field(
        default_factory=lambda: _strict_int_env("SCIGENT_FANOUT_QUEUE_PER_SESSION", 4)
    )
    fanout_queue_global: int = Field(default_factory=lambda: _strict_int_env("SCIGENT_FANOUT_QUEUE_GLOBAL", 16))
    # Fixed CLI config dir used under token / API-key auth (env SCIGENT_CLAUDE_CONFIG_DIR, else
    # <SCIGENT_HOME>/claude_config); read by the capacity manager's disk probe.
    claude_worker_config_dir: Path = Field(default_factory=_default_claude_worker_config_dir)

    # ---- code-dev runtime (plan 3.3 / 3.7; integration item I5) ----
    # Every knob is optional: ``None`` keeps the default owned by its consumer
    # (``code_dev.devd.settings.DevdSettings`` for ``devd_*``, ``code_dev.workspace.step_policy
    # .STEP_LIMITS`` for ``code_dev_step_*``), so no default is restated here. The devd RAM policy is
    # not a knob of its own: it is ``fanout_policy`` (:attr:`devd_ram_policy`).
    devd_tick_s: float | None = Field(default_factory=lambda: _strict_optional_float_env("SCIGENT_DEVD_TICK_S"))
    devd_group_idle_ttl_s: float | None = Field(
        default_factory=lambda: _strict_optional_float_env("SCIGENT_DEVD_GROUP_IDLE_TTL_S")
    )
    devd_io_max_workers: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_IO_MAX_WORKERS")
    )
    devd_shutdown_drain_s: float | None = Field(
        default_factory=lambda: _strict_optional_float_env("SCIGENT_DEVD_SHUTDOWN_DRAIN_S")
    )
    devd_barrier_timeout_s: float | None = Field(
        default_factory=lambda: _strict_optional_float_env("SCIGENT_DEVD_BARRIER_TIMEOUT_S")
    )
    devd_bash_output_chars: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_BASH_OUTPUT_CHARS")
    )
    devd_bash_recycle_calls: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_BASH_RECYCLE_CALLS")
    )
    devd_flush_fsync: bool | None = Field(default_factory=lambda: _strict_optional_bool_env("SCIGENT_DEVD_FLUSH_FSYNC"))
    devd_cores: int | None = Field(default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_CORES"))
    # Extra per-group worker ceilings per daemon kind (they only ever lower the policy cap).
    devd_reader_max: int | None = Field(default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_READER_MAX"))
    devd_writer_max: int | None = Field(default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_WRITER_MAX"))
    devd_bash_max: int | None = Field(default_factory=lambda: _strict_optional_int_env("SCIGENT_DEVD_BASH_MAX"))
    # Step-by-step mode (autonomy 0) per-turn caps (Q5): distinct files, buffered writes, tree bash pool.
    code_dev_step_files: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_CODE_DEV_STEP_FILES")
    )
    code_dev_step_writes: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_CODE_DEV_STEP_WRITES")
    )
    code_dev_step_bash_pool: int | None = Field(
        default_factory=lambda: _strict_optional_int_env("SCIGENT_CODE_DEV_STEP_BASH_POOL")
    )

    @model_validator(mode="after")
    def _validate_code_dev_knobs(self) -> ScigentConfig:
        """Reject a bad ``devd_*`` / ``code_dev_step_*`` value at load. The rules have one home each
        (``DevdSettings.from_config``, ``step_limits``); they run only when a knob is actually set."""
        names = type(self).model_fields
        if any(getattr(self, n) is not None for n in names if n.startswith("devd_")):
            from scigent.code_dev.devd.settings import DevdSettings

            DevdSettings.from_config(self)
        if any(getattr(self, n) is not None for n in names if n.startswith("code_dev_step_")):
            from scigent.code_dev.workspace.step_policy import step_limits

            step_limits(0, self)
        return self

    @model_validator(mode="after")
    def _enforce_model_floor(self) -> ScigentConfig:
        """Reject any role model knob below the Sonnet floor.

        Every knob in ``_MODEL_FLOOR_KNOBS`` names a model on the configured subscription provider
        (``worker``/``belief`` share ``worker_model``). Each must name a tier at or above Sonnet —
        i.e. contain ``sonnet`` or ``opus``. A Haiku tier (or any unrecognized, presumably cheaper,
        model) is a configuration error. Adding a new >= Sonnet tier means extending
        ``_ACCEPTED_MODEL_TIERS``. The knobs of ``_FLOOR_EXEMPT_ROLES`` (only ``contract_model``) are
        deliberately not in ``_MODEL_FLOOR_KNOBS``; the two sets must never overlap.
        """
        exempt_knobs = set(_FLOOR_EXEMPT_ROLES.values())
        if exempt_knobs & set(_MODEL_FLOOR_KNOBS):  # pragma: no cover — a source edit, pinned by a test
            raise ValueError(f"floor-exempt knobs {sorted(exempt_knobs)} overlap _MODEL_FLOOR_KNOBS")
        for knob in _MODEL_FLOOR_KNOBS:
            value = getattr(self, knob)
            if not any(tier in value.lower() for tier in _ACCEPTED_MODEL_TIERS):
                raise ValueError(
                    f"model floor violated: {knob}={value!r} is below the Sonnet floor. "
                    f"Every role must be >= Sonnet (a 'sonnet' or 'opus' tier); "
                    f"Haiku/cheaper tiers are rejected. Control cost with "
                    f"iteration caps + batching, not a cheaper model."
                )
        return self

    @model_validator(mode="after")
    def _validate_worker_provider(self) -> ScigentConfig:
        """X1: ``worker_provider`` must be a well-formed provider name. Fail loud on a malformed value
        rather than silently falling back to a default. Registry membership is the router's check
        (config must not import the router), so an unknown but well-formed name fails at router build."""
        if _PROVIDER_NAME_RE.fullmatch(self.worker_provider) is None:
            raise ValueError(
                f"worker_provider={self.worker_provider!r} is not a provider name (env SCIGENT_WORKER_PROVIDER); "
                f"use a model-router provider name such as {_DEFAULT_WORKER_PROVIDER!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_role_providers(self) -> ScigentConfig:
        """Opt-in role overrides must be well-formed names, and never re-route the worker. Role and
        provider membership are the router's check (config must not import the router)."""
        for role, provider in self.role_providers.items():
            if role == "worker":
                raise ValueError(
                    "role_providers may not select the 'worker' role (env SCIGENT_ROLE_PROVIDERS); the worker "
                    "is worker_provider, and API providers serve text roles only."
                )
            if _PROVIDER_NAME_RE.fullmatch(role) is None or _PROVIDER_NAME_RE.fullmatch(provider) is None:
                raise ValueError(
                    f"role_providers entry {role!r}={provider!r} is malformed (env SCIGENT_ROLE_PROVIDERS); "
                    f"use comma-separated role=provider pairs such as 'reviewer=openai'."
                )
        return self

    @model_validator(mode="after")
    def _validate_resource_limits(self) -> ScigentConfig:
        """Reject invalid resource limits rather than silently weakening their behavior."""
        delegation_limits = {
            "delegation_manifest_page_bytes": self.delegation_manifest_page_bytes,
            "delegation_evidence_default_page_bytes": self.delegation_evidence_default_page_bytes,
            "delegation_evidence_max_page_bytes": self.delegation_evidence_max_page_bytes,
        }
        for name, value in delegation_limits.items():
            if value < _DELEGATION_EVIDENCE_MIN_PAGE_BYTES:
                raise ValueError(f"{name}={value!r} must be >= {_DELEGATION_EVIDENCE_MIN_PAGE_BYTES}")
        if self.delegation_manifest_page_bytes > self.delegation_evidence_max_page_bytes:
            raise ValueError("delegation_manifest_page_bytes must not exceed delegation_evidence_max_page_bytes")
        if self.delegation_evidence_default_page_bytes > self.delegation_evidence_max_page_bytes:
            raise ValueError(
                "delegation_evidence_default_page_bytes must not exceed delegation_evidence_max_page_bytes"
            )
        if self.paperclip_timeout_s < 1:
            raise ValueError(
                f"paperclip_timeout_s={self.paperclip_timeout_s!r} must be >= 1 "
                "(the operator-owned PaperClip transport timeout); 0 would time out every call instantly."
            )
        if self.max_artifact_dir_mb < 0:
            raise ValueError(
                f"max_artifact_dir_mb={self.max_artifact_dir_mb!r} is negative; use 0 to "
                f"disable the artifact-dir disk quota or a positive MB value to enforce it."
            )
        for field_name in (
            "local_script_timeout_s",
            "local_script_max_rss_mb",
            "local_script_max_per_session",
            "local_script_max_global",
            "local_script_stop_grace_s",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name}={value!r} must be a positive integer")
        if self.local_script_max_global < self.local_script_max_per_session:
            raise ValueError(
                f"local_script_max_global={self.local_script_max_global!r} must be >= "
                f"local_script_max_per_session={self.local_script_max_per_session!r}"
            )
        if self.max_delegation_tree_s < 0:  # h6 (SOFT-1514): 0 disables the per-tree wall-clock ceiling
            raise ValueError(
                f"max_delegation_tree_s={self.max_delegation_tree_s!r} is negative; use 0 to "
                f"disable the per-tree wall-clock ceiling or a positive seconds value to enforce it."
            )
        # d7.C: worker_max_turns / max_delegation_depth are NOT "0 disables" knobs (unlike the
        # cost + disk caps above) — each bounds something that needs at least one unit, so require
        # >= 1 and fail loud. A falsy worker_max_turns is silently coerced to the provider default;
        # a 0 delegation depth would refuse the first delegate_task. Neither is a valid opt-out.
        if self.worker_max_turns < 1:
            raise ValueError(
                f"worker_max_turns={self.worker_max_turns!r} must be >= 1 (a positive per-call turn "
                f"budget for the Claude Code worker). This is NOT a '0 disables' knob — the provider "
                f"coerces a falsy value to its ctor default, so 0 would silently un-cap toward 30."
            )
        # SOFT-2792: the delegated-child iteration ceiling. 8 is the clamp's floor
        # (``scigent.delegation.spawn._CHILD_ITERATION_FLOOR``); the two must stay equal, which
        # tests/test_delegation_stamp.py pins. Rejected rather than clamped for the reason the knobs
        # above are: a ceiling below the floor is a config error, and 0 is not an opt-out — it would
        # silently pin every delegated child to the floor.
        if self.max_delegate_iterations < 8:
            raise ValueError(
                f"max_delegate_iterations={self.max_delegate_iterations!r} must be >= 8 (the clamp's "
                f"floor, spawn._CHILD_ITERATION_FLOOR); a ceiling below the floor cannot be requested "
                f"under, and 0 would pin every delegated child to 8 rather than un-cap it."
            )
        if self.context_budget_tokens < MIN_CONTEXT_BUDGET_TOKENS:
            raise ValueError(
                f"context_budget_tokens={self.context_budget_tokens!r} must be >= {MIN_CONTEXT_BUDGET_TOKENS} "
                f"(SCIGENT_CONTEXT_BUDGET_TOKENS); a smaller budget would compress on every turn."
            )
        if self.max_delegation_depth < 1:
            raise ValueError(
                f"max_delegation_depth={self.max_delegation_depth!r} must be >= 1 (delegate_task needs "
                f"at least one level of nesting); a depth of 0 disables delegation and negatives are invalid."
            )
        # h4: both fan-out knobs bound something that needs >= 1 unit — fail loud on < 1 (0 is not an opt-out).
        if self.max_inflight_delegates < 1:
            raise ValueError(
                f"max_inflight_delegates={self.max_inflight_delegates!r} must be >= 1 (the process-wide "
                f"cap on concurrent fan-out children); 0 would refuse every delegate_parallel child."
            )
        if self.delegate_child_timeout_s < 1:
            raise ValueError(
                f"delegate_child_timeout_s={self.delegate_child_timeout_s!r} must be >= 1 (the per-child "
                f"wall-clock ceiling for a fan-out child); 0 would time out every child instantly."
            )
        # SOFT-2793: a POSITIVE per-tree ceiling must be STRICTLY greater than the per-child ceiling.
        # The fan-out join clamps every per-future wait to the shared tree deadline, so at
        # tree <= child not even the FIRST sibling's full per-child budget is reachable — the child
        # ceiling becomes decorative. Checked after the >= 1 guard above so a 0 child ceiling reports
        # its own error. ``max_delegation_tree_s == 0`` is exempt: that is the documented disable
        # (h6/SOFT-1514), and with no tree deadline the per-child ceiling governs alone.
        if 0 < self.max_delegation_tree_s <= self.delegate_child_timeout_s:
            raise ValueError(
                f"max_delegation_tree_s={self.max_delegation_tree_s!r} must be strictly greater than "
                f"delegate_child_timeout_s={self.delegate_child_timeout_s!r} (or 0 to disable the "
                f"per-tree ceiling). The tree deadline is the shared cooperative ceiling handed to every "
                f"sibling of a fan-out (SOFT-2871 removed the old inline join it used to clamp), so a tree "
                f"ceiling at or below the per-child ceiling makes the child ceiling unreachable rather "
                f"than merely tighter."
            )
        # SOFT-2795: the host-side per-tool dispatch bound. Rejected rather than clamped, matching the
        # knobs above: 0 would abandon every tool the instant it started, and substituting a default for
        # an operator's 0 would silently RAISE the bound they configured.
        if self.tool_dispatch_timeout_s < 1:
            raise ValueError(
                f"tool_dispatch_timeout_s={self.tool_dispatch_timeout_s!r} must be >= 1 (the host-side "
                f"wall-clock bound for one kernel tool dispatch); 0 would abandon every tool instantly."
            )
        if self.max_background_delegates < 1:
            raise ValueError(
                f"max_background_delegates={self.max_background_delegates!r} must be >= 1 (the PER-SESSION "
                f"cap on concurrent background delegations); 0 would refuse every background delegate_task."
            )
        if self.max_total_background_delegates < self.max_background_delegates:
            raise ValueError(
                f"max_total_background_delegates={self.max_total_background_delegates!r} must be >= "
                f"max_background_delegates={self.max_background_delegates!r}: a process-wide ceiling below the "
                f"per-session cap would make a single session unable to fill its own pool (SOFT-2871)."
            )
        # j10: the impossibly-large-context limit is a fraction of the window; 0 disables it (no
        # collapse-on-load / no fold). Outside [0, 1] is a config error — a negative is meaningless
        # and a value > 1 would never trigger (loaded context can't exceed the whole window).
        if not 0.0 <= self.impossible_limit_ratio <= 1.0:
            raise ValueError(
                f"impossible_limit_ratio={self.impossible_limit_ratio!r} must be in [0.0, 1.0] "
                f"(a fraction of the context window); 0 disables the limit."
            )
        return self

    @model_validator(mode="after")
    def _validate_tool_cache_knobs(self) -> ScigentConfig:
        """Validate the tool-result-cache knobs (epic k / SOFT-1718, k3 / SOFT-1720).

        None of these is a "0 disables" knob: each bounds something that needs at least
        one unit — a process-wide registry cap, a per-project LRU cap, a stub char bound,
        a sliding TTL window, and the git-style node-address base length (a hash still
        needs >= 1 base char; the driver extends the key on collision). A value < 1 (zero
        or negative) is a config error, not an opt-out, so fail loud rather than un-cap.

        ``tool_cache_hash_chars`` no longer needs a marker-collision safety floor: the
        driver's stub-tree markers are now an ESCAPED-SENTINEL encoding (a RECORD SEPARATOR
        bracketing the key, with interior literals doubling any sentinel), so a literal in
        the tool output can NEVER be mistaken for a child marker regardless of hash length.
        The collision concern is handled structurally in the driver, so no floor is applied
        here — just the same >= 1 sanity check as the other knobs.
        """
        if self.tool_cache_max_projects < 1:
            raise ValueError(
                f"tool_cache_max_projects={self.tool_cache_max_projects!r} must be >= 1 (the "
                f"process-wide tool-result-cache registry cap); 0/negative is not an opt-out."
            )
        if self.tool_cache_max_entries < 1:
            raise ValueError(
                f"tool_cache_max_entries={self.tool_cache_max_entries!r} must be >= 1 (the "
                f"per-project tool-result-cache LRU cap); 0/negative is not an opt-out."
            )
        if self.tool_stub_prefix_chars < 1:
            raise ValueError(
                f"tool_stub_prefix_chars={self.tool_stub_prefix_chars!r} must be >= 1 (the "
                f"tool-result-stub char bound); 0/negative would leave no stub text."
            )
        if self.tool_cache_ttl_seconds < 1:
            raise ValueError(
                f"tool_cache_ttl_seconds={self.tool_cache_ttl_seconds!r} must be >= 1 (the "
                f"sliding TTL window in seconds); 0/negative would expire every entry instantly."
            )
        if self.tool_cache_hash_chars < 1:
            raise ValueError(
                f"tool_cache_hash_chars={self.tool_cache_hash_chars!r} must be >= 1 (the git-style "
                f"node-address base length; a hash needs at least one base char, and the driver "
                f"extends the key on collision); 0/negative is not an opt-out."
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def _fanout_policy_turns_capacity_on(cls, data: object) -> object:
        """A fan-out policy turns the capacity manager on, unless the kill switch is set explicitly."""
        if not isinstance(data, dict) or "capacity_manager" in data:
            return data
        if os.environ.get("SCIGENT_CAPACITY_MANAGER", "").strip():
            return data
        policy = data["fanout_policy"] if "fanout_policy" in data else os.environ.get("SCIGENT_FANOUT_POLICY", "")
        if str(policy or "").strip():
            return {**data, "capacity_manager": True}
        return data

    @model_validator(mode="after")
    def _validate_runtime_capacity_knobs(self) -> ScigentConfig:
        """Persistent-session / capacity / fan-out knobs: reject, never clamp (operator always wins).

        An unknown mode or profile would otherwise route work down a path nobody chose; a zero cap
        or budget would wedge every admission behind a semaphore that can never grant.
        """
        if self.fanout_mode not in _FANOUT_MODES:
            raise ValueError(
                f"fanout_mode={self.fanout_mode!r} is not supported; use one of {_FANOUT_MODES} "
                f"(env SCIGENT_FANOUT_MODE). 'legacy' = kernel child per brief (default)."
            )
        if self.capacity_profile not in _CAPACITY_PROFILES:
            raise ValueError(
                f"capacity_profile={self.capacity_profile!r} is not supported; use one of "
                f"{_CAPACITY_PROFILES} (env SCIGENT_CAPACITY_PROFILE)."
            )
        from scigent.runtime.ram_governor import parse_fanout_policy

        parse_fanout_policy(self.fanout_policy)  # raises on an unknown policy
        if not (0 <= self.fanout_reserve_gb < float("inf")):  # NaN fails too
            raise ValueError(
                f"fanout_reserve_gb={self.fanout_reserve_gb!r} must be a finite number >= 0 "
                "(env SCIGENT_FANOUT_RESERVE_GB)."
            )
        at_least_one = {
            "max_live_sessions": self.max_live_sessions,
            "max_fanout_processes": self.max_fanout_processes,
            "max_children_per_fanout": self.max_children_per_fanout,
            "cli_memory_budget_mb": self.cli_memory_budget_mb,
            "capacity_appetite_pct": self.capacity_appetite_pct,
            "session_idle_ttl_s": self.session_idle_ttl_s,
            "session_recycle_turns": self.session_recycle_turns,
            "session_recycle_mb": self.session_recycle_mb,
            "turn_stall_s": self.turn_stall_s,
            "child_stall_s": self.child_stall_s,
            "host_loop_shards": self.host_loop_shards,
            "max_resident_agents": self.max_resident_agents,
            "capacity_admission_wait_s": self.capacity_admission_wait_s,
            "fanout_queue_per_session": self.fanout_queue_per_session,
            "fanout_queue_global": self.fanout_queue_global,
        }
        for name, value in at_least_one.items():
            if value is not None and value < 1:
                raise ValueError(f"{name}={value!r} must be >= 1 (0/negative is not an opt-out); unset it to derive.")
        if self.memory_reserve_mb is not None and self.memory_reserve_mb < 0:
            raise ValueError(f"memory_reserve_mb={self.memory_reserve_mb!r} must be >= 0")
        if self.max_children_per_fanout is not None and self.max_children_per_fanout > MAX_CHILDREN_PER_FANOUT_CEILING:
            raise ValueError(
                f"max_children_per_fanout={self.max_children_per_fanout!r} must be <= "
                f"{MAX_CHILDREN_PER_FANOUT_CEILING} (env SCIGENT_MAX_CHILDREN_PER_FANOUT)."
            )
        if self.capacity_appetite_pct is not None and self.capacity_appetite_pct > 100:
            raise ValueError(
                f"capacity_appetite_pct={self.capacity_appetite_pct!r} must be in [1, 100] (percent of total RAM)."
            )
        if self.fanout_queue_per_session > self.fanout_queue_global:
            raise ValueError("fanout_queue_per_session must not exceed fanout_queue_global")
        return self

    @model_validator(mode="after")
    def _reject_sqlite_dialect(self) -> ScigentConfig:
        """Reject any attempt to configure a non-Postgres backend (SOFT-1847).

        SCIGENT is Postgres-only. Two env knobs used to pick a dialect; both are
        now hard-errors when they'd select anything other than Postgres:

        * ``SCIGENT_DB_DIALECT=sqlite`` (or anything not ``postgresql``) — silently
          ignoring it would hide a bad config (a stale ``export`` in a shell
          rc pointing the app at nothing).
        * ``SCIGENT_DATABASE_URL=sqlite:///...`` — same reasoning; the escape hatch
          still exists for ``postgresql+psycopg://...`` URLs (per-connection SSL
          overrides, alt drivers), but sqlite URLs are not allowed.
        """
        dialect = os.environ.get("SCIGENT_DB_DIALECT", "").strip().lower()
        if dialect and dialect != "postgresql":
            raise ValueError(
                f"SCIGENT_DB_DIALECT={dialect!r} is not supported — SCIGENT is Postgres-only. "
                f"Unset SCIGENT_DB_DIALECT (or set it to 'postgresql') and point SCIGENT_DB_HOST "
                f"at a Postgres instance (local cluster from `scigent init` or the launcher, or dev/prod RDS)."
            )
        url = os.environ.get("SCIGENT_DATABASE_URL", "").strip()
        if url:
            scheme = url.split("://", 1)[0].split("+", 1)[0].lower()
            if scheme and scheme not in ("postgresql", "postgres"):
                raise ValueError(
                    f"SCIGENT_DATABASE_URL scheme {scheme!r} is not supported — SCIGENT is Postgres-only. "
                    f"Use a postgresql+psycopg://... URL, or unset SCIGENT_DATABASE_URL and use the "
                    f"SCIGENT_DB_HOST/PORT/NAME/USER component knobs."
                )
        return self

    @classmethod
    def from_env(cls) -> ScigentConfig:
        """The environment's config with the process's run-policy overrides applied.

        Every enforcing path (delegation depth, fan-out gate, capacity manager) builds its config here,
        so an override installed by :func:`set_process_overrides` (the desktop Settings run policy)
        reaches them all, not only the config object handed to the core."""
        return cls(**_PROCESS_OVERRIDES)

    @property
    def devd_ram_policy(self) -> str | None:
        """The devd autoscaler's RAM policy (``HIGH_FANOUT`` / ``CUSTOM_FANOUT`` / ``NO_FANOUT``), read
        from ``fanout_policy`` so one knob governs both; ``None`` when no policy is set."""
        from scigent.runtime.ram_governor import parse_fanout_policy

        policy = parse_fanout_policy(self.fanout_policy)
        return None if policy is None else _DEVD_RAM_POLICY[policy]

    @property
    def context_window_tokens(self) -> int:
        """The default worker model's context window in tokens — 1M when ``enable_1m_context`` asks for
        the extended window, else the 200K standard window. The reference size for window-relative
        thresholds (j10's ``impossible_limit_ratio``). A per-session model pin resolves its own window
        through the provider contract; this is only the config-level default.
        """
        return 1_000_000 if self.enable_1m_context else 200_000

    def context_budget_for_window(self, window_tokens: int) -> int:
        """The working context budget for a model whose real window is ``window_tokens``.

        ``min(context_budget_tokens, window)``: the one capping rule. A window that is unknown
        (``<= 0``) leaves the budget uncapped."""
        window = int(window_tokens or 0)
        return self.context_budget_tokens if window <= 0 else min(self.context_budget_tokens, window)

    def effective_context_budget(self, model: str | None = None) -> int:
        """The working context budget for ``model`` (the default worker model when omitted): the
        configured budget capped by that model's real window from the worker provider. This is the
        denominator for compression triggers and the context ring; the window itself is unchanged.
        """
        window = self.context_window_tokens
        if model:
            try:
                from scigent.model.runtime_controls import context_window_tokens_for_model

                window = int(context_window_tokens_for_model(model, self) or 0) or window
            except Exception:  # noqa: BLE001 - an unreadable provider window falls back to the config default
                window = self.context_window_tokens
        return self.context_budget_for_window(window)

    @property
    def worker_backend(self) -> str:
        """TEMPORARY X1 merge shim — DELETE once nothing reads it (grep for ``.worker_backend``).

        X1 removed the metered ``api`` worker backend. Readers in files other builders are migrating
        land in parallel; this read-only alias keeps them working meanwhile. It reports the provider
        NAME, so every legacy ``worker_backend == "api"`` branch is dead. Not a field: it cannot be
        set and is not serialized. New code asks the router for the provider's capabilities instead.
        """
        return self.worker_provider

    @property
    def db_host(self) -> str:
        return os.environ.get("SCIGENT_DB_HOST", "localhost").strip() or "localhost"

    @property
    def db_port(self) -> int:
        raw = os.environ.get("SCIGENT_DB_PORT", "5432").strip()
        return int(raw) if raw.isdigit() else 5432

    @property
    def db_name(self) -> str:
        """DB name. Defaults to ``scigent_{SCIGENT_ENV}`` (e.g. ``scigent_dev``,
        ``scigent_prod``) which matches the RDS instances we've provisioned.
        Explicit ``SCIGENT_DB_NAME`` overrides.
        """
        raw = os.environ.get("SCIGENT_DB_NAME", "").strip()
        if raw:
            return raw
        env = self.scigent_env.lower()
        return f"scigent_{env}" if env in ("dev", "prod") else "scigent_dev"

    @property
    def db_user(self) -> str:
        """DB user. Defaults to ``postgres`` (the RDS master-user convention
        we follow). Explicit ``SCIGENT_DB_USER`` overrides.
        """
        raw = os.environ.get("SCIGENT_DB_USER", "").strip()
        if raw:
            return raw
        return "postgres"

    @property
    def db_password(self) -> str | None:
        """Postgres password from env. ``None`` if unset — production should use
        ``db_secret_arn`` instead so the credential never lives in env space."""
        return os.environ.get("SCIGENT_DB_PASSWORD", "").strip() or None

    @property
    def db_secret_arn(self) -> str | None:
        """AWS Secrets Manager ARN holding the Postgres password. When set, the
        engine factory fetches from that ARN at engine-build time and embeds
        the result in the SA URL. Rotation requires a process restart (or
        ``engine.dispose()`` + rebuild via ``_reset_engine_for_tests()``).

        Unset means the org config store must supply it (set ``SCIGENT_CONFIG_SSM_ENV``
        so :func:`scigent.credentials.org_config.hydrate_environ` populates it), else
        :func:`scigent.state.credentials.resolve_db_password` returns ``None`` — a loud
        psycopg ``fe_sendauth``. The hardcoded env-defaulted dev/prod RDS ARN fallback
        was retired in SOFT-2190.
        """
        return os.environ.get("SCIGENT_DB_SECRET_ARN", "").strip() or None

    @property
    def scigent_env(self) -> str:
        """Deployment environment name (``local`` | ``dev`` | ``prod``, default ``dev``).

        Selects the ``db_name`` default and the ``/scigent/<env>`` org-config namespace.
        Since SOFT-2190 it NO LONGER selects an RDS secret ARN — that comes from
        ``SCIGENT_DB_SECRET_ARN`` (served by the org store), not from this name.
        """
        return os.environ.get("SCIGENT_ENV", "dev").strip().lower() or "dev"

    @property
    def database_url(self) -> str:
        """SQLAlchemy database URL — always ``postgresql+psycopg://``.

        Resolution order:
        1. If ``SCIGENT_DATABASE_URL`` is explicitly set, return it verbatim (escape hatch).
        2. Else assemble via ``URL.create()`` from the component knobs — WITHOUT
           embedding the password. The engine factory supplies the password
           per-connection via a ``creator=`` callable (see
           :func:`scigent.state.engine.make_engine`).
        """
        explicit = os.environ.get("SCIGENT_DATABASE_URL", "").strip()
        if explicit:
            return explicit
        from sqlalchemy.engine import URL

        url = URL.create(
            drivername="postgresql+psycopg",
            username=self.db_user,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
            # password intentionally omitted — supplied by engine factory
        )
        return str(url)

    @property
    def db_schema(self) -> str:
        """Postgres schema name for SCIGENT v2 tables — isolates from legacy SCIGENT v1
        which lives in ``public`` on the same DB. Default ``scigent``; override with
        ``SCIGENT_DB_SCHEMA``.

        Validated as a Postgres identifier: ``^[A-Za-z_][A-Za-z0-9_]{0,62}$``.
        A malformed value raises ``ValueError`` — this closes an f-string
        injection surface in the engine factory's CREATE SCHEMA / SET search_path.
        """
        raw = os.environ.get("SCIGENT_DB_SCHEMA", "").strip() or "scigent"
        if not _PG_IDENTIFIER_RE.fullmatch(raw):
            raise ValueError(f"invalid SCIGENT_DB_SCHEMA: {raw!r} — must match {_PG_IDENTIFIER_RE.pattern}")
        return raw

    @property
    def db_migrate_on_init(self) -> bool:
        """Whether ``StateDB.__init__`` should run ``alembic upgrade head`` at startup.

        **Default: host-dependent.** For a local Postgres (``SCIGENT_DB_HOST`` in
        ``localhost``/``127.0.0.1``/``::1``) the default is ``True`` — the
        ergonomic dev flow where the app owns its schema against a fresh cluster.
        For any other host — dev RDS, prod RDS, a shared cluster — the default is
        ``False``: startup only VERIFIES the DB is at ``alembic heads`` and refuses
        to start otherwise. This gets you least-privilege on the app's DB role
        (no DDL), atomic deploy ordering (schema change lands before the new code
        serves traffic), and no startup race across workers when N devs all boot
        against the same shared cluster.

        Migrations against a shared cluster run out-of-band (a CI/CD deploy step
        or a one-off job) — never from a running app.

        **Explicit override:** ``SCIGENT_DB_MIGRATE_ON_INIT`` in env wins over the
        host-based default. This is the escape hatch for a dev who deliberately
        wants to migrate a shared cluster from their workstation, or CI's
        migration step which explicitly sets it to ``1``.

        Strict parse: unrecognised values raise ``ValueError`` rather than silently
        falling back to the default. A prod deploy that means to set
        ``SCIGENT_DB_MIGRATE_ON_INIT=0`` but types ``"disable"`` or ``"false "``
        (trailing space is stripped, so that one still works) would otherwise
        stealth-migrate on startup and can lock the DB behind the app boot.
        """
        raw = os.environ.get("SCIGENT_DB_MIGRATE_ON_INIT", "").strip().lower()
        _TRUE = ("1", "true", "yes", "on")
        _FALSE = ("0", "false", "no", "off")
        if raw == "":
            # Host-based default: local hosts opt into migrate-on-init; anything
            # else (dev/prod RDS, shared clusters) is verify-only. Reduces the
            # DDL-on-shared-cluster surface documented above.
            return self.db_host.lower() in ("localhost", "127.0.0.1", "::1")
        if raw in _TRUE:
            return True
        if raw in _FALSE:
            return False
        raise ValueError(
            f"SCIGENT_DB_MIGRATE_ON_INIT={raw!r} is not a recognised bool. "
            f"Use one of {_TRUE + _FALSE}, or unset to accept the host-based default."
        )

    @property
    def authored_personas_enabled(self) -> bool:
        """Whether ``AgentsRegistry`` may load user/project-authored persona manifests (SOFT-2399).

        **Default: ``False``.** The registry loads bundled personas only. An authored
        ``AGENT.yaml`` is refused before it is read, because a persona manifest IS an
        authorization object — ``tool_scope`` / ``tool_reachable`` / ``skill_scope`` /
        ``is_review_agent`` — and the authoring lane that would vet one
        was never built. Setting this to true re-opens SOFT-2380 / SOFT-2381 / SOFT-2382.

        Owner: see :attr:`agents_authoring_env`.

        **A ``@property``, deliberately — not a ``Field(default_factory=...)``.** None of
        this module's ``_default_*`` factories raises, and ``run_doctor``'s first statement
        is an unguarded ``ScigentConfig.from_env()``, so a raising factory would let one bad
        token brick every CLI entry point *including the only diagnostic that could explain
        it*. As a property, construction always succeeds and the strict parse fires where
        the flag is actually consulted (``AgentsRegistry._reload``), whose caller in
        ``run_doctor`` already renders an exception as a red row.

        **Strict parse: an unrecognised value raises** rather than silently reading as
        "off". A typo meant to ENABLE authoring that quietly resolved to disabled would
        strand an operator with no signal. This is safe from being an attacker-triggered
        denial of service only because the flag cannot come from a ``.env`` file — see
        ``scigent.onboarding.ENV_FILE_DENYLIST``, which is what keeps that true. If that
        denylist is ever removed, revisit this raise.
        """
        raw = os.environ.get(self.agents_authoring_env, "").strip().lower()
        _TRUE = ("1", "true", "yes", "on")
        _FALSE = ("0", "false", "no", "off")
        if raw == "" or raw in _FALSE:
            return False
        if raw in _TRUE:
            return True
        raise ValueError(
            f"{self.agents_authoring_env}={raw!r} is not a recognised bool. "
            f"Use one of {_TRUE + _FALSE}, or unset it to keep authored personas refused."
        )

    @property
    def role_marker_path(self) -> Path:
        """Persistent install-role marker (``developer``/``user``) read by ``resolve_role`` (d6)."""
        return self.scigent_home / "role"

    @property
    def quarantine_dir(self) -> Path:
        """Where ``extension_guard.quarantine`` parks a critical authored extension (d2)."""
        return self.scigent_home / "quarantine"

    # Per-user / per-project home dirs. These are id-parameterized so the gateway can key
    # them per caller; the CLI passes the defaults (``local`` / ``default``). Anchored at
    # ``scigent_home`` — NOT bundled package assets (those are the *_bundled_dir properties
    # below). (L4 user prefs and L5 project memory are DB-canonical, no file.)
    def user_dir(self, user_id: str) -> Path:
        return self.scigent_home / "users" / user_id

    def project_dir(self, project_id: str) -> Path:
        return self.scigent_home / "projects" / project_id

    # Per-user / per-project skill roots (f1, SOFT-1319). The runtime-writable
    # skill lanes the SkillsIndex unions alongside the read-only package
    # ``_bundled/`` below. Same home-anchored roots as user_dir / project_dir, and
    # exactly the ``base/'skills'`` paths ``WritePolicy.for_session`` sanctions.
    def skills_user_dir(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "skills"

    def skills_project_dir(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "skills"

    # Per-user / per-project tool + agent roots (d2.4, SOFT-1307).
    #
    # ``tools``: symmetric with the skill roots above and with the ``base/'tools'`` path
    # ``WritePolicy.for_session`` sanctions; the tools registry unions this non-bundled lane
    # and LOAD-scans every artifact found under it.
    #
    # ``agents``: SOFT-2399 made this root READ-ONLY-and-refused. ``WritePolicy.for_session``
    # no longer sanctions ``base/'agents'``, and ``AgentsRegistry._reload`` refuses a manifest
    # found here *before* reading it — so the accessor still exists (the registry needs the
    # path to know what to refuse, and the opt-in lane still loads from it) but nothing under
    # it is written by a sanctioned writer or scanned on a default install. A persona manifest
    # is an authorization object, and the lane that would vet an authored one was never built.
    def tools_user_dir(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "tools"

    def tools_project_dir(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "tools"

    def agents_user_dir(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "agents"

    def agents_project_dir(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "agents"

    # ``dev_worktree_root(project_id)`` lived here (d6.B, SOFT-1360): the sanctioned, isolated
    # location a ``developer``-role session could write to for self-modification. Removed with the
    # ``developer`` role itself (SOFT-2372 step 2) — its sole consumer was
    # ``WritePolicy.for_session``'s ``role == 'developer'`` branch, which no session could reach.
    # A self-development lane returns alongside a trusted authority, not by restoring this helper.

    @property
    def reference_cards_dir(self) -> Path:
        return Path(__file__).parent / "memory" / "_bundled" / "reference_cards"

    @property
    def skills_bundled_dir(self) -> Path:
        return Path(__file__).parent / "skills" / "_bundled"

    @property
    def tools_bundled_dir(self) -> Path:
        return Path(__file__).parent / "tools" / "_bundled"

    @property
    def agents_bundled_dir(self) -> Path:
        return Path(__file__).parent / "agents" / "_bundled"

    @property
    def soul_md_path(self) -> Path:
        return Path(__file__).parent / "soul.md"

    def ensure_home(self) -> Path:
        self.scigent_home.mkdir(parents=True, exist_ok=True)
        return self.scigent_home

    def ensure_artifacts_root(self) -> Path:
        """Create + return the durable artifacts root (the parent of ``sessions/``).

        Defaults to ``scigent_home/TARASessions``; an operator may point it at a persistent
        mount where session artifacts/reports survive a host restart. State (SOFT-1847) lives in Postgres, not on this root.
        """
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        return self.artifacts_root


# --- Process run-policy overrides ------------------------------------------------
# Field values layered over the environment by ``ScigentConfig.from_env`` for the whole process (the
# desktop app's persisted Settings run policy: max delegation depth, RAM fan-out policy, context
# budget). Replaced atomically; never mutated in place.
_PROCESS_OVERRIDES: dict[str, object] = {}


def set_process_overrides(overrides: dict[str, object] | None) -> ScigentConfig:
    """Install ``overrides`` for every later ``ScigentConfig.from_env()``; return the resulting config.

    Validated first: a rejected mapping raises and leaves the previous overrides in place. ``None`` or
    an empty mapping clears them."""
    global _PROCESS_OVERRIDES
    clean = dict(overrides or {})
    unknown = sorted(set(clean) - set(ScigentConfig.model_fields))
    if unknown:
        raise ValueError(f"unknown ScigentConfig fields in process overrides: {unknown}")
    config = ScigentConfig(**clean)
    _PROCESS_OVERRIDES = clean
    return config


def process_overrides() -> dict[str, object]:
    """A copy of the installed process overrides (empty when none)."""
    return dict(_PROCESS_OVERRIDES)
