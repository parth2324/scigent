"""Unified SCIGENT configuration read from environment variables."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

_DEFAULT_WORKER_PROVIDER = "claude_code"
_PROVIDER_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")

# Guards SCIGENT_DB_SCHEMA against SQL injection: it is interpolated into DDL unparameterized.
_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


DEFAULT_CONTEXT_BUDGET_TOKENS = 400_000
MIN_CONTEXT_BUDGET_TOKENS = 50_000


def _default_scigent_home() -> Path:
    return Path(os.environ.get("SCIGENT_HOME", Path.home() / ".scigent"))


def _default_max_result_size_chars() -> int:
    return _int_env("SCIGENT_MAX_RESULT_SIZE_CHARS", 64000, minimum=0)


def _int_env(name: str, default: int, *, minimum: int | None = None) -> int:
    """An int env var, or ``default`` when it is unset, malformed or below ``minimum``."""
    try:
        value = int(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return default if minimum is not None and value < minimum else value


def _optional_int_env(name: str) -> int | None:
    """An int env var, or None when it is unset or malformed."""
    try:
        return int(os.environ.get(name, "").strip())
    except ValueError:
        return None


def _float_env(name: str, default: float) -> float:
    """A float env var, or ``default`` when it is unset or malformed."""
    try:
        return float(os.environ.get(name, "").strip())
    except ValueError:
        return default


def _optional_float_env(name: str) -> float | None:
    """A float env var, or None when it is unset or malformed."""
    try:
        return float(os.environ.get(name, "").strip())
    except ValueError:
        return None


_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})


def _bool_env(name: str, default: bool) -> bool:
    """A boolean env var, or ``default`` when it is unset or not a recognised boolean word."""
    raw = os.environ.get(name, "").strip().lower()
    return True if raw in _TRUE_TOKENS else False if raw in _FALSE_TOKENS else default


def _optional_bool_env(name: str) -> bool | None:
    """A boolean env var, or None when it is unset or not a recognised boolean word."""
    raw = os.environ.get(name, "").strip().lower()
    return True if raw in _TRUE_TOKENS else False if raw in _FALSE_TOKENS else None


def _default_tool_cache_max_projects() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_MAX_PROJECTS", 4)


def _default_tool_cache_max_entries() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_MAX_ENTRIES", 512)


def _default_tool_cache_ttl_seconds() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_TTL_SECONDS", 14400)


def _default_tool_cache_hash_chars() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_HASH_CHARS", 12)


def _default_tool_cache_sweep_interval_s() -> int:
    return _int_env("SCIGENT_TOOL_CACHE_SWEEP_INTERVAL_S", 3600)


def _default_tool_stub_prefix_chars() -> int:
    return _int_env("SCIGENT_TOOL_STUB_PREFIX_CHARS", 1024)


def _default_tool_stub_drill_history() -> bool:
    return _bool_env("SCIGENT_TOOL_STUB_DRILL_HISTORY", True)


def _default_core_log_enabled() -> bool:
    return _bool_env("SCIGENT_CORE_LOG", False)


def _default_telemetry_enabled() -> bool:
    return _bool_env("SCIGENT_TELEMETRY_ENABLE", False)


def _default_telemetry_log_path() -> Path:
    explicit = os.environ.get("SCIGENT_TELEMETRY_LOG_PATH", "")
    if explicit:
        return Path(explicit)
    return _default_scigent_home() / "telemetry"


def _default_telemetry_verbose() -> bool:
    # Off by default: full bodies are a PII/secret surface.
    return _bool_env("SCIGENT_TELEMETRY_VERBOSE", False)


def _default_otel_endpoint() -> str:
    return os.environ.get("SCIGENT_OTEL_ENDPOINT", "").strip()


def _default_otel_body_max_bytes() -> int:
    return _int_env("SCIGENT_OTEL_BODY_MAX_BYTES", 8 * 1024 * 1024)


def resolve_claude_cli_path() -> str | None:
    """Return the explicit Claude Code CLI path, or None to let the SDK find it."""
    value = os.environ.get("SCIGENT_CLAUDE_CLI_PATH", "").strip()
    return value or None


CLAUDE_CLI_AUTH_MODES = ("subscription", "api_key")


def _default_claude_cli_auth(source_env: Mapping[str, str] | None = None) -> str:
    """Return how the Claude CLI worker is billed: ``subscription`` (default) or ``api_key``."""
    return _choice_env("SCIGENT_CLAUDE_CLI_AUTH", "subscription", source_env)


def _default_worker_provider() -> str:
    """Return the provider name serving the worker role."""
    return os.environ.get("SCIGENT_WORKER_PROVIDER", "").strip().lower() or _DEFAULT_WORKER_PROVIDER


def _default_reviewer_enabled() -> bool:
    """Return whether LLM review is enabled, off unless explicitly opted in."""
    return _bool_env("SCIGENT_REVIEWER_ENABLED", False)


#: Hard ceiling on children in one fan-out process, whatever the operator sets.
MAX_CHILDREN_PER_FANOUT_CEILING = 12


def _default_claude_worker_config_dir() -> Path:
    """Return the CLI worker's fixed CLAUDE_CONFIG_DIR."""
    from scigent.model.providers.worker_env import resolve_worker_config_dir

    return resolve_worker_config_dir()


def _choice_env(name: str, default: str, source_env: Mapping[str, str] | None = None) -> str:
    """Read a lowercased string choice knob from ``source_env`` (default ``os.environ``)."""
    src = os.environ if source_env is None else source_env
    return (src.get(name) or "").strip().lower() or default


_WORKSPACE_RAM_POLICY = {"high": "HIGH_FANOUT", "custom": "CUSTOM_FANOUT", "none": "NO_FANOUT"}


class ScigentConfig(BaseModel):
    """Frozen process-wide configuration."""

    model_config = ConfigDict(frozen=True)

    scigent_home: Path = Field(default_factory=_default_scigent_home)
    # Only the router may branch on the provider name.
    worker_provider: str = Field(default_factory=_default_worker_provider)
    # Claude Code CLI aliases: the CLI resolves each to its newest model (see ``model_catalog``).
    worker_model: str = "opus"  # worker tier (Opus)
    reviewer_model: str = "opus"  # review-gate dialogs
    reviewer_enabled: bool = Field(default_factory=_default_reviewer_enabled)
    classifier_model: str = "opus"
    extractor_model: str = "sonnet"  # primary, high effort; retry → fallback_model
    synth_model: str = "opus"  # report synthesis / novelty triangulation
    curator_model: str = "opus"
    contract_model: str = "haiku"
    skill_synth_interval: int = 10
    curator_interval_days: int = 7
    fallback_model: str = "opus"
    enable_1m_context: bool = True
    context_budget_tokens: int = Field(
        default_factory=lambda: _int_env("SCIGENT_CONTEXT_BUDGET_TOKENS", DEFAULT_CONTEXT_BUDGET_TOKENS, minimum=MIN_CONTEXT_BUDGET_TOKENS)
    )
    max_iterations: int = 90
    max_tokens_per_call: int = 8192
    # Retries connection/timeout faults only, never 429/5xx, to avoid double-billing.
    max_model_retries: int = 2
    model_retry_backoff_s: float = 0.5
    impossible_limit_ratio: float = 0.30
    max_artifact_dir_mb: int = 2048
    # Must be >= 1: the provider coerces a falsy value to its own default.
    worker_max_turns: int = 120
    # A ceiling callers can only lower; 0 would pin every child to the floor.
    max_delegate_iterations: int = 120
    max_revise_rounds: int = 3
    max_delegation_depth: int = 3
    # Not "0 disables": an unbounded child has no reaper.
    delegate_child_timeout_s: int = 3600
    max_delegation_tree_s: int = 10800
    max_background_delegates: int = 4
    # Not "0 disables": an unbounded dispatch holds the session lock indefinitely.
    tool_dispatch_timeout_s: int = 300
    mute_delegated_children: bool = False
    findings_digest_min_confidence: float = 0.6
    findings_digest_days: int = 90
    findings_digest_limit: int = 7
    findings_digest_char_cap: int = 4000
    # Key env names double as redaction targets so a key never leaks into a trace.
    anthropic_key_env: str = "ANTHROPIC_API_KEY"
    xai_key_env: str = "XAI_API_KEY"
    openai_key_env: str = "OPENAI_API_KEY"
    tavily_key_env: str = "TAVILY_API_KEY"
    paperclip_key_env: str = "PAPERCLIP_API_KEY"
    paperclip_timeout_s: int = Field(default_factory=lambda: _int_env("SCIGENT_PAPERCLIP_TIMEOUT_S", 180))
    telemetry_enabled: bool = Field(default_factory=_default_telemetry_enabled)
    core_log_enabled: bool = Field(default_factory=_default_core_log_enabled)
    telemetry_log_path: Path = Field(default_factory=_default_telemetry_log_path)
    otel_endpoint: str = Field(default_factory=_default_otel_endpoint)
    otel_body_max_bytes: int = Field(default_factory=_default_otel_body_max_bytes)
    telemetry_verbose: bool = Field(default_factory=_default_telemetry_verbose)
    max_result_size_chars: int = Field(default_factory=_default_max_result_size_chars)
    # Callers may request less than these byte bounds, never more.
    tool_cache_max_projects: int = Field(
        default_factory=_default_tool_cache_max_projects
    )  # process-wide registry cap (mirrors the agent LRU)
    tool_cache_max_entries: int = Field(default_factory=_default_tool_cache_max_entries)  # per-project LRU cap
    tool_stub_prefix_chars: int = Field(default_factory=_default_tool_stub_prefix_chars)  # stub text bound (chars)
    tool_cache_ttl_seconds: int = Field(default_factory=_default_tool_cache_ttl_seconds)  # sliding TTL window (seconds)
    tool_stub_drill_history: bool = Field(
        default_factory=_default_tool_stub_drill_history
    )  # session-adaptive serve-whole
    tool_cache_hash_chars: int = Field(
        default_factory=_default_tool_cache_hash_chars
    )  # git-style node-address base length (hex chars; extend on collision)
    tool_cache_sweep_interval_s: int = Field(
        default_factory=_default_tool_cache_sweep_interval_s
    )  # seconds between daemon TTL-sweeps; 0 disables the periodic sweep
    # Membership marks a role as a reasoning role.
    role_effort: dict[str, str] = Field(
        default_factory=lambda: {
            "worker": "high",
            "belief": "high",
            "synth": "high",
            "extractor": "high",
            "reviewer": "high",
        }
    )

    persistent_sessions: bool = Field(default_factory=lambda: _bool_env("SCIGENT_PERSISTENT_SESSIONS", True))
    fanout_policy: str = Field(default_factory=lambda: _choice_env("SCIGENT_FANOUT_POLICY", "custom"))
    fanout_reserve_gb: float = Field(default_factory=lambda: _float_env("SCIGENT_FANOUT_RESERVE_GB", 2.0))
    session_fork: bool = Field(default_factory=lambda: _bool_env("SCIGENT_SESSION_FORK", False))
    session_resume_after_restart: bool = Field(
        default_factory=lambda: _bool_env("SCIGENT_SESSION_RESUME_AFTER_RESTART", False)
    )
    # None means derive from the RAM policy.
    max_live_sessions: int | None = Field(default_factory=lambda: _optional_int_env("SCIGENT_MAX_LIVE_SESSIONS"))
    max_fanout_processes: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_MAX_FANOUT_PROCESSES")
    )
    max_children_per_fanout: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_MAX_CHILDREN_PER_FANOUT")
    )
    cli_memory_budget_mb: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_CLI_MEMORY_BUDGET_MB")
    )
    session_idle_ttl_s: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_SESSION_IDLE_TTL_S")
    )
    session_recycle_turns: int = Field(default_factory=lambda: _int_env("SCIGENT_SESSION_RECYCLE_TURNS", 150))
    session_recycle_mb: int = Field(default_factory=lambda: _int_env("SCIGENT_SESSION_RECYCLE_MB", 200))
    turn_stall_s: int = Field(default_factory=lambda: _int_env("SCIGENT_TURN_STALL_S", 300))
    child_stall_s: int = Field(default_factory=lambda: _int_env("SCIGENT_CHILD_STALL_S", 900))
    host_loop_shards: int = Field(default_factory=lambda: _int_env("SCIGENT_HOST_LOOP_SHARDS", 1))
    max_resident_agents: int = Field(default_factory=lambda: _int_env("SCIGENT_MAX_RESIDENT_AGENTS", 64))
    capacity_admission_wait_s: int = Field(
        default_factory=lambda: _int_env("SCIGENT_CAPACITY_ADMISSION_WAIT_S", 120)
    )
    fanout_queue_per_session: int = Field(
        default_factory=lambda: _int_env("SCIGENT_FANOUT_QUEUE_PER_SESSION", 4)
    )
    fanout_queue_global: int = Field(default_factory=lambda: _int_env("SCIGENT_FANOUT_QUEUE_GLOBAL", 16))
    claude_worker_config_dir: Path = Field(default_factory=_default_claude_worker_config_dir)
    claude_cli_auth: str = Field(default_factory=_default_claude_cli_auth)

    # None keeps the default owned by the consumer.
    workspace_tick_s: float | None = Field(
        default_factory=lambda: _optional_float_env("SCIGENT_WORKSPACE_TICK_S")
    )
    workspace_group_idle_ttl_s: float | None = Field(
        default_factory=lambda: _optional_float_env("SCIGENT_WORKSPACE_GROUP_IDLE_TTL_S")
    )
    workspace_io_max_workers: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_IO_MAX_WORKERS")
    )
    workspace_shutdown_drain_s: float | None = Field(
        default_factory=lambda: _optional_float_env("SCIGENT_WORKSPACE_SHUTDOWN_DRAIN_S")
    )
    workspace_barrier_timeout_s: float | None = Field(
        default_factory=lambda: _optional_float_env("SCIGENT_WORKSPACE_BARRIER_TIMEOUT_S")
    )
    workspace_bash_output_chars: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_BASH_OUTPUT_CHARS")
    )
    workspace_bash_recycle_calls: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_BASH_RECYCLE_CALLS")
    )
    workspace_flush_fsync: bool | None = Field(
        default_factory=lambda: _optional_bool_env("SCIGENT_WORKSPACE_FLUSH_FSYNC")
    )
    workspace_cores: int | None = Field(default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_CORES"))
    workspace_reader_max: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_READER_MAX")
    )
    workspace_writer_max: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_WRITER_MAX")
    )
    workspace_bash_max: int | None = Field(
        default_factory=lambda: _optional_int_env("SCIGENT_WORKSPACE_BASH_MAX")
    )
    step_files: int | None = Field(default_factory=lambda: _optional_int_env("SCIGENT_STEP_FILES"))
    step_writes: int | None = Field(default_factory=lambda: _optional_int_env("SCIGENT_STEP_WRITES"))
    step_bash_pool: int | None = Field(default_factory=lambda: _optional_int_env("SCIGENT_STEP_BASH_POOL"))

    @model_validator(mode="after")
    def _validate_workspace_knobs(self) -> ScigentConfig:
        """Reject a bad workspace or step-mode value at load."""
        names = type(self).model_fields
        if any(getattr(self, n) is not None for n in names if n.startswith("workspace_")):
            from scigent.workspace.daemons.settings import DaemonSettings

            DaemonSettings.from_config(self)
        if any(getattr(self, n) is not None for n in names if n.startswith("step_")):
            from scigent.workspace.step_mode import step_limits

            step_limits(0, self)
        return self

    @model_validator(mode="after")
    def _validate_worker_provider(self) -> ScigentConfig:
        """Reject a malformed worker provider name."""
        if _PROVIDER_NAME_RE.fullmatch(self.worker_provider) is None:
            raise ValueError(
                f"worker_provider={self.worker_provider!r} is not a provider name (env SCIGENT_WORKER_PROVIDER); "
                f"use a model-router provider name such as {_DEFAULT_WORKER_PROVIDER!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_claude_cli_auth(self) -> ScigentConfig:
        """Reject an unknown Claude CLI auth mode."""
        if self.claude_cli_auth not in CLAUDE_CLI_AUTH_MODES:
            raise ValueError(
                f"claude_cli_auth={self.claude_cli_auth!r} is not supported (env SCIGENT_CLAUDE_CLI_AUTH); "
                f"use one of {CLAUDE_CLI_AUTH_MODES}."
            )
        return self

    @model_validator(mode="after")
    def _validate_resource_limits(self) -> ScigentConfig:
        """Reject invalid resource limits rather than silently weakening their behavior."""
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
        if self.max_delegation_tree_s < 0:  # 0 disables the per-tree wall-clock ceiling
            raise ValueError(
                f"max_delegation_tree_s={self.max_delegation_tree_s!r} is negative; use 0 to "
                f"disable the per-tree wall-clock ceiling or a positive seconds value to enforce it."
            )
        if self.worker_max_turns < 1:
            raise ValueError(
                f"worker_max_turns={self.worker_max_turns!r} must be >= 1 (a positive per-call turn "
                f"budget for the Claude Code worker). This is NOT a '0 disables' knob — the provider "
                f"coerces a falsy value to its ctor default, so 0 would silently un-cap toward 30."
            )
        # 8 must equal spawn._CHILD_ITERATION_FLOOR.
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
        if self.delegate_child_timeout_s < 1:
            raise ValueError(
                f"delegate_child_timeout_s={self.delegate_child_timeout_s!r} must be >= 1 (the per-child "
                f"wall-clock ceiling for a fan-out child); 0 would time out every child instantly."
            )
        # A tree ceiling at or below the child ceiling would make the child ceiling unreachable.
        if 0 < self.max_delegation_tree_s <= self.delegate_child_timeout_s:
            raise ValueError(
                f"max_delegation_tree_s={self.max_delegation_tree_s!r} must be strictly greater than "
                f"delegate_child_timeout_s={self.delegate_child_timeout_s!r} (or 0 to disable the "
                f"per-tree ceiling). The tree deadline is the shared cooperative ceiling handed to every "
                f"sibling of a fan-out (SOFT-2871 removed the old inline join it used to clamp), so a tree "
                f"ceiling at or below the per-child ceiling makes the child ceiling unreachable rather "
                f"than merely tighter."
            )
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
        if not 0.0 <= self.impossible_limit_ratio <= 1.0:
            raise ValueError(
                f"impossible_limit_ratio={self.impossible_limit_ratio!r} must be in [0.0, 1.0] "
                f"(a fraction of the context window); 0 disables the limit."
            )
        return self

    @model_validator(mode="after")
    def _validate_tool_cache_knobs(self) -> ScigentConfig:
        """Require every tool-result-cache knob to be at least 1."""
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

    @model_validator(mode="after")
    def _validate_runtime_capacity_knobs(self) -> ScigentConfig:
        """Reject, never clamp, invalid session, capacity and fan-out knobs."""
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
        if self.max_children_per_fanout is not None and self.max_children_per_fanout > MAX_CHILDREN_PER_FANOUT_CEILING:
            raise ValueError(
                f"max_children_per_fanout={self.max_children_per_fanout!r} must be <= "
                f"{MAX_CHILDREN_PER_FANOUT_CEILING} (env SCIGENT_MAX_CHILDREN_PER_FANOUT)."
            )
        if self.fanout_queue_per_session > self.fanout_queue_global:
            raise ValueError("fanout_queue_per_session must not exceed fanout_queue_global")
        return self

    @classmethod
    def from_env(cls) -> ScigentConfig:
        """Build the environment's config with process run-policy overrides applied."""
        return cls(**_PROCESS_OVERRIDES)

    @property
    def workspace_ram_policy(self) -> str:
        """Return the workspace daemon RAM policy derived from fanout_policy."""
        from scigent.runtime.ram_governor import parse_fanout_policy

        return _WORKSPACE_RAM_POLICY[parse_fanout_policy(self.fanout_policy)]

    def context_budget(self, window_tokens: int) -> int:
        """Return the context budget capped by a model's window, uncapped when the window is unknown."""
        window = int(window_tokens or 0)
        return self.context_budget_tokens if window <= 0 else min(self.context_budget_tokens, window)

    @property
    def worker_backend(self) -> str:
        """Return the worker provider name as a temporary legacy alias."""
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
        """Return the database name, defaulting to scigent_<env>."""
        raw = os.environ.get("SCIGENT_DB_NAME", "").strip()
        if raw:
            return raw
        env = self.scigent_env.lower()
        return f"scigent_{env}" if env in ("dev", "prod") else "scigent_dev"

    @property
    def db_user(self) -> str:
        """Return the database user, defaulting to postgres."""
        raw = os.environ.get("SCIGENT_DB_USER", "").strip()
        if raw:
            return raw
        return "postgres"

    @property
    def db_password(self) -> str | None:
        """Return the Postgres password from the environment, or None."""
        return os.environ.get("SCIGENT_DB_PASSWORD", "").strip() or None

    @property
    def db_secret_arn(self) -> str | None:
        """Return the Secrets Manager ARN holding the Postgres password, or None."""
        return os.environ.get("SCIGENT_DB_SECRET_ARN", "").strip() or None

    @property
    def scigent_env(self) -> str:
        """Return the deployment environment name, default dev."""
        return os.environ.get("SCIGENT_ENV", "dev").strip().lower() or "dev"

    @property
    def database_url(self) -> str:
        """Return the SQLAlchemy Postgres URL without an embedded password."""
        explicit = os.environ.get("SCIGENT_DATABASE_URL", "").strip()
        if explicit:
            scheme = explicit.split("://", 1)[0].split("+", 1)[0].lower()
            if scheme not in ("postgresql", "postgres"):
                raise ValueError(
                    f"SCIGENT_DATABASE_URL scheme {scheme!r} is not supported; SCIGENT is Postgres-only. "
                    "Use a postgresql+psycopg://... URL, or unset it and use SCIGENT_DB_HOST/PORT/NAME/USER."
                )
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
        """Return the validated Postgres schema name, default scigent."""
        raw = os.environ.get("SCIGENT_DB_SCHEMA", "").strip() or "scigent"
        if not _PG_IDENTIFIER_RE.fullmatch(raw):
            raise ValueError(f"invalid SCIGENT_DB_SCHEMA: {raw!r} — must match {_PG_IDENTIFIER_RE.pattern}")
        return raw

    @property
    def db_migrate_on_init(self) -> bool:
        """Return whether startup runs migrations, defaulting to true only for a local host."""
        raw = os.environ.get("SCIGENT_DB_MIGRATE_ON_INIT", "").strip().lower()
        _TRUE = ("1", "true", "yes", "on")
        _FALSE = ("0", "false", "no", "off")
        if raw == "":
            # Shared clusters are verify-only so a running app never applies DDL to them.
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
    def logs_dir(self) -> Path:
        return self.scigent_home / "logs"

    @property
    def quarantine_dir(self) -> Path:
        """Return the directory where quarantined extensions are parked."""
        return self.scigent_home / "quarantine"

    def user_dir(self, user_id: str) -> Path:
        return self.scigent_home / "users" / user_id

    def project_dir(self, user_id: str, project_id: str) -> Path:
        return self.user_dir(user_id) / "projects" / project_id

    def skills_user_dir(self, user_id: str) -> Path:
        return self.user_dir(user_id) / "skills"

    def skills_project_dir(self, user_id: str, project_id: str) -> Path:
        return self.project_dir(user_id, project_id) / "skills"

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
        return self.scigent_home / "agents"

    @property
    def agents_package_dir(self) -> Path:
        return Path(__file__).parent / "agents" / "_bundled"

    @property
    def soul_md_path(self) -> Path:
        return Path(__file__).parent / "soul.md"

    def ensure_home(self) -> Path:
        self.scigent_home.mkdir(parents=True, exist_ok=True)
        return self.scigent_home

    @property
    def sessions_root(self) -> Path:
        """Where every session home lives: ``<scigent_home>/sessions``."""
        return self.scigent_home / "sessions"

    @property
    def library_root(self) -> Path:
        """The durable document library: ``<scigent_home>/library``."""
        return self.scigent_home / "library"

    @property
    def gather_root(self) -> Path:
        """The durable gather corpora: ``<scigent_home>/gather``."""
        return self.scigent_home / "gather"


# Replaced atomically; never mutated in place.
_PROCESS_OVERRIDES: dict[str, object] = {}


def set_process_overrides(overrides: dict[str, object] | None) -> ScigentConfig:
    """Validate and install process run-policy overrides, returning the resulting config."""
    global _PROCESS_OVERRIDES
    clean = dict(overrides or {})
    unknown = sorted(set(clean) - set(ScigentConfig.model_fields))
    if unknown:
        raise ValueError(f"unknown ScigentConfig fields in process overrides: {unknown}")
    config = ScigentConfig(**clean)
    _PROCESS_OVERRIDES = clean
    return config


def process_overrides() -> dict[str, object]:
    """Return a copy of the installed process overrides."""
    return dict(_PROCESS_OVERRIDES)
