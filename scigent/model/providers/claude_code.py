"""Claude Code provider — subprocess SDK with MCP attach.

This is the ``worker`` role provider. The kernel sends a system prompt +
conversation + tools; we marshal those into a ``claude-agent-sdk`` query, let
Claude Code do its own kernel loop (Read/Write/Edit/Bash/Glob/Grep + attached
MCP tools), and return a consolidated ``ProviderResponse``.

Provider contract:

- **Option B**: Claude Code is the AGENT SHELL, not a thin LLM client. Its
  built-in tools run inside its own process; we attach our bio_tools via MCP.
- **Tools resolved inside Claude Code don't surface to our kernel's
  ``_invoke_tool``.** That's intentional — Claude Code's own dispatcher
  handles them. The ``ProviderResponse.tool_calls`` returned from this provider
  is empty for worker turns.
- **Cost is subscription-based.** The worker env always shadows
  ``ANTHROPIC_API_KEY`` (subscription only), and every response carries
  ``billing="subscription"`` so the cost ledger does not attribute USD to it.
- **Async↔sync bridging**: ``send()`` is a thin caller. It builds the base
  ``ClaudeAgentOptions`` and hands them to a ``WorkerSession``, which owns the
  single async message-handling loop (driving the SDK's ``ClaudeSDKClient``,
  seeding the scigent_tools MCP server, and gating tool use via ``can_use_tool``).
  ``WorkerSession.run()`` wraps that loop in ``asyncio.run()`` so our sync kernel
  can call ``send()`` like any other provider — the kernel doesn't run an event
  loop, so there's no conflict.

Port source: ``SCIGENT/discovery/execution/cas_backend.py`` (~692 lines). We keep
only what's needed to satisfy ``ProviderClient.send()`` — the rest of cas_backend's
orchestration (artifact dir, sandbox state, multi-experiment loops) belongs in
the kernel, not the provider.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import functools
import hashlib
import logging
import os
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scigent.agents.capability_policy import READ_BUILTINS, Capability, resolve_capability
from scigent.model.cost import (
    ZERO_PRICING,
    get_model_pricing,
    model_usage_delta,
    model_usage_to_provider_usage,
    usage_to_usd,
)
from scigent.model.providers.base import (
    _EXPAND_TOOL_NAME,
    ProviderCapabilities,
    ProviderClient,
    ProviderResponse,
    ProviderUsage,
    StreamCallback,
    ThinkingCallback,
    ToolProgressCallback,
    wire_bare_model,
)
from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL, MsgFieldExtractor
from scigent.model.reply_envelope import output_format as reply_envelope_output_format
from scigent.model.reply_envelope import parse_envelope
from scigent.reasoning.query import failure_detail, tool_payload_failed

# Module-scope SDK import so WorkerSession can reference these as module globals
# and tests can ``monkeypatch.setattr(cc, "ClaudeSDKClient", ...)`` (monkeypatch
# requires the attribute to already exist). Guarded so the module still imports
# if the SDK is ever absent. The lazy ``query`` import inside send() is kept.
try:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeSDKClient,
        ResultMessage,
        TextBlock,  # noqa: F401
    )
except ImportError:  # pragma: no cover
    AssistantMessage = ClaudeSDKClient = ResultMessage = TextBlock = None  # type: ignore[assignment,misc]

# PCAP-2 (SOFT-2400, Task 5): the read-only auto-allow set used to be a fixed module-level list
# here (``_ALLOWED_BUILTIN_TOOLS = ["Read", "Glob", "Grep"]``). It is now derived per-persona in
# ``_build_worker_options`` as ``capability.builtins & set(READ_BUILTINS)`` — deleted rather than
# kept alongside, so ``READ_BUILTINS`` (``scigent.agents.capability_policy``) is the ONE place that
# set is spelled; a second copy here would agree with it only by coincidence, and could silently
# diverge the day either one changes (this issue's own "exactly one copy of the logic" AC).
# Bash/Write/Edit are deliberately never auto-allowed (d1, SOFT-1306): the SDK resolves
# allowed_tools BEFORE consulting can_use_tool, so listing a mutating builtin there would bypass
# the Layer-0 containment gate. Omitting a GRANTED-but-not-allowlisted builtin (without also
# disallowing it) leaves it available but routes every call through can_use_tool -> gates Layer 0.

# Claude Code's built-in tools we explicitly BLOCK. These are harness tools
# the user-facing CLI uses (plan mode, todo list, web search) — not appropriate
# for an automated worker. Without disallowing them, the SDK treats them as
# available and the worker can invoke them, which surfaces confusing failures.
_DISALLOWED_BUILTIN_TOOLS = [
    "Agent",
    "AskUserQuestion",
    "EnterPlanMode",
    "ExitPlanMode",
    "TodoWrite",
    "ToolSearch",
    "NotebookEdit",
    "WebSearch",
]

# The in-process bio_tools MCP server surfaces tools to the worker as ``mcp__scigent_tools__<name>``
# (= f"mcp__{SERVER_NAME}__"). Strip that prefix for readable tool_progress lines, mirroring
# ``scigent.kernel.gates._normalize_tool_name`` (str.removeprefix → same semantics). We do NOT import the
# kernel from a provider (see ``WorkerSession``'s docstring) — this one-line strip is duplicated
# deliberately. Built-ins (Read/Glob/Grep) and any other ``mcp__<server>__`` names pass through unchanged.
logger = logging.getLogger(__name__)

_MCP_TOOLS_PREFIX = "mcp__scigent_tools__"
#: MD-1: the denial of any tool call on a stopped / timed-out turn (direct or batched).
_TURN_STOPPED_DENIAL = "scigent: this turn was stopped"

# TL-1: the CLI settles ``allowed_tools`` (Read/Glob/Grep) BEFORE it would call ``can_use_tool``, so
# the gate's secret-read layer never sees those calls. A PreToolUse hook runs for EVERY call, allowed
# or not, so the secret-path check is wired here as a hook. The check itself (and its model-facing
# refusal) has one home, ``scigent.kernel.secret_paths.secret_read_denial``; this only adapts it.
_SECRET_READ_HOOK_MATCHER = "Read|Glob|Grep"


async def _secret_read_hook(hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
    """PreToolUse: deny a Read/Glob/Grep aimed at a protected secret location; else no opinion.

    Answers only "deny" or ``{}`` (never "ask"), so it adds no permission prompts. ``cwd`` is the
    WORKER's cwd from the hook input, so a relative or omitted ``path`` resolves where the CLI tool
    would resolve it. Registered with ``on_failure="block"``: a raising hook fails closed.
    """
    # Lazy: a leaf module (stdlib-only at import), imported here so this provider module keeps its
    # no-kernel-at-import rule.
    from scigent.kernel.secret_paths import secret_read_denial

    data = hook_input if isinstance(hook_input, Mapping) else {}
    tool_name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    reason = secret_read_denial(
        tool_name,
        dict(tool_input) if isinstance(tool_input, Mapping) else {},
        cwd=data.get("cwd") or None,
    )
    if reason is None:
        return {}
    logger.warning("worker %s call refused by the secret-read hook (TL-1)", tool_name)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _secret_read_hooks(session_id: str | None = None) -> dict[str, list[Any]]:
    """The worker's PreToolUse wiring: the UNIVERSAL hook (every tool, fail closed) that never allows
    (review G3 / X4: an ``allow`` would bypass ``can_use_tool`` and the permission broker). The secret-read
    check (TL-1, ``secret_paths.secret_read_denial``) is its first check; see
    ``scigent.permissions.pre_tool_use``."""
    from scigent.permissions.pre_tool_use import universal_hooks

    return universal_hooks(session_id)


def _build_worker_options(
    *,
    system_text: str,
    workdir: str | None,
    max_turns: int,
    model: str,
    effort: str,
    capability: Capability,
    resume_session_id: str | None = None,
    fork_session: bool = False,
    system_prompt_snapshot_off: bool = False,
    reply_schema: dict[str, Any] | None = None,
    session_id: str | None = None,
):
    """Construct the worker's ``ClaudeAgentOptions`` (the security-critical config).

    Containment invariants (d1/d4, SOFT-1306/1309; PCAP-2/SOFT-2400, Task 5), pinned by
    ``tests/test_provider_wiring.py``:

    - ``capability`` (this persona's resolved :class:`~scigent.agents.capability_policy.Capability`)
      is REQUIRED — a keyword-only param with NO default. Omitting it is a ``TypeError``: a
      persona's builtin surface must never silently fall back to "maximum capability" (the
      classic insecure default). Callers resolve one ``Capability`` and pass it explicitly.
    - ``tools`` (the SDK's positive allowlist, ``ClaudeAgentOptions.tools``) is set to
      ``sorted(capability.builtins)`` — the base set of built-ins available AT ALL. ``[]`` for a
      no-builtin profile (``retrieval``/``inert``) genuinely disables every
      built-in tool; a 9-name denylist over an open set could never express that, and silently
      decayed as the CLI added tools (every new built-in landed available-but-gated by default).
    - ``allowed_tools`` carries only the read-only builtins THIS persona is granted
      (``capability.builtins & READ_BUILTINS``) — never ``Bash``/``Write``/``Edit``: the SDK
      resolves ``allowed_tools`` BEFORE consulting ``can_use_tool``, so listing a mutating
      builtin here would bypass the Layer-0 containment gate. Because the read builtins skip
      ``can_use_tool``, ``hooks`` carries a PreToolUse secret-read hook for them (TL-1,
      :func:`_secret_read_hook`); hooks run before allow rules, so it sees every call.
    - ``disallowed_tools`` is ``_DISALLOWED_BUILTIN_TOOLS`` (harness tools, belt-and-braces) union
      ``capability.denied_builtins`` (``ALL_BUILTINS - capability.builtins``) union
      ``capability.denied_sdk``. For a profile that DENIES a builtin (e.g. ``orchestrator``
      denies ``Write``/``Edit``/``Bash``) that name lands here — truly disallowed, not merely
      gated. For a profile that GRANTS all six (``analyst``, ``denied_builtins`` empty) the three
      mutating builtins land in NEITHER ``allowed_tools`` NOR ``disallowed_tools`` — omitted, so
      each still routes through ``can_use_tool`` (gates Layer 0). This is the d1 invariant
      (SOFT-1306) ``tests/redteam/test_d1_write_gate.py`` pins: WorkerSession adds the MCP
      scigent_tools only when no gate is wired (SOFT-1286).
    - ``permission_mode="default"`` (NOT ``acceptEdits``): the SDK then consults
      ``can_use_tool`` for non-allowlisted tools instead of auto-accepting edits.
    - ``env`` is built via ``build_claude_worker_env`` (``build_worker_env`` + the hermetic CLI
      layer) — it forwards the OAuth token and **shadows ``ANTHROPIC_API_KEY`` (and every other
      ambient secret, and every inherited ``CLAUDE_*`` var) to ``''``** so the worker bills the
      Claude Code OAuth subscription, with the per-session artifact dir merged in. Shadowing (not
      omission) is required because the SDK merges this env OVER ``os.environ``
      (``subprocess_cli``), so an omitted key would still leak in. It also carries the
      ``CLAUDE_CONFIG_DIR`` policy (fixed dir only under token / API-key auth; plan 0.5).
    - ``strict_mcp_config=True`` (plan 0.3): only the ``--mcp-config`` servers scigent passes are
      connected — never a cwd ``.mcp.json`` (Agent SDK sessions otherwise auto-connect it without
      approval) nor any user/project-scope server. ``ENABLE_CLAUDEAI_MCP_SERVERS=false`` in the env
      keeps the account's claude.ai connectors out as well.
    - ``system_prompt_snapshot_off`` passes ``--system-prompt-snapshot off``. The CLI otherwise
      records the system prompt on a conversation's first request and replays that record on every
      ``--resume``, ignoring a changed prompt file. :class:`_SdkSessionLedger` sets it for a resume
      whose prompt differs from the recorded one (and keeps it set for that session).
    - ``reply_schema`` (ledger v2, root sessions only): when set, the turn is constrained to that
      JSON schema via ``output_format`` (the CLI's ``--json-schema``), ``include_partial_messages``
      is on so the envelope's ``msg`` streams live, and the CLI's ``StructuredOutput`` tool is added
      to ``tools`` (the positive allowlist would otherwise hide it) and to ``allowed_tools`` (so the
      kernel's ``can_use_tool`` gate never sees it). It is never in ``disallowed_tools``.
    """
    from claude_agent_sdk import ClaudeAgentOptions  # type: ignore[import-not-found]

    from scigent.model.providers.worker_env import build_claude_worker_env

    if capability is None:
        # Explicit, loud raise rather than the AttributeError `capability.builtins` below would
        # produce — an omitted keyword already raises TypeError before the function body ever
        # runs, so this only fires for a caller that passed `capability=None` explicitly.
        raise TypeError(
            "_build_worker_options() requires a resolved `capability` (Capability), not None: "
            "omitting a persona's kernel capability must never fall back to maximum builtin "
            "access — the classic insecure default. Resolve one via "
            "scigent.agents.capability_policy.resolve_capability and pass it explicitly."
        )

    allowed_tools = sorted(capability.builtins & set(READ_BUILTINS))
    disallowed_tools = sorted(set(_DISALLOWED_BUILTIN_TOOLS) | capability.denied_builtins | capability.denied_sdk)
    tools = sorted(capability.builtins)
    reply_options: dict[str, Any] = {}
    if reply_schema:
        tools.append(STRUCTURED_OUTPUT_TOOL)
        allowed_tools.append(STRUCTURED_OUTPUT_TOOL)
        disallowed_tools = [t for t in disallowed_tools if t != STRUCTURED_OUTPUT_TOOL]
        reply_options = {
            "output_format": reply_envelope_output_format(reply_schema),
            "include_partial_messages": True,
        }

    from scigent.config import resolve_claude_cli_path

    env = build_claude_worker_env(
        overrides={
            # SOFT-2643/2837: ``ARTIFACT_DIR`` is the RESOLVED LEAF (task-param key /
            # sandbox var / bash env for user code). Which ambient vars reach the worker (the
            # artifact ROOT included) is decided by worker_env.py's allowlist + shadow policy,
            # its one home — not restated here.
            "ARTIFACT_DIR": workdir or "",
            "OTEL_SERVICE_NAME": "scigent-claude-worker",
        }
    )
    if env.get("CLAUDE_CONFIG_DIR"):
        Path(env["CLAUDE_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
    extra_args: dict[str, str | None] = {"disable-slash-commands": None}
    if system_prompt_snapshot_off:
        extra_args["system-prompt-snapshot"] = "off"

    options = ClaudeAgentOptions(
        # None → the SDK's own CLI lookup; set SCIGENT_CLAUDE_CLI_PATH where that fails (Windows ARM64).
        cli_path=resolve_claude_cli_path(),
        system_prompt=_system_prompt_as_file(system_text, workdir),
        tools=tools,
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        permission_mode="default",
        cwd=workdir or ".",
        max_turns=max_turns,
        model=_cli_model(model),
        thinking={"type": "adaptive"},
        effort=effort,
        # h3 PR2 (SOFT-1514): resume the worker's prior on-disk SDK session instead of re-flattening
        # the transcript. resume=None on the seed/first call; a UUID on resumed turns (the CLI loads
        # history from ~/.claude/projects/<slugified-cwd>/<sid>.jsonl via --resume). fork_session is plumbed but
        # unused by PR2 (reserved for a future user-facing "branch conversation").
        resume=resume_session_id,
        fork_session=fork_session,
        # Isolation: don't pick up the user's personal Claude Code config
        # (plugins, CLAUDE.md, slash commands).
        setting_sources=["project"],
        plugins=[],
        strict_mcp_config=True,
        extra_args=extra_args,
        hooks=_secret_read_hooks(session_id),
        # obs2b (SOFT-1716): OTEL_SERVICE_NAME is a harmless span/service LABEL only — it does
        # NOT turn on any telemetry export by itself (that needs CLAUDE_CODE_ENABLE_TELEMETRY=1
        # PLUS an OTLP endpoint). We DELIBERATELY do not inject the export-enablers
        # (CLAUDE_CODE_ENABLE_TELEMETRY / OTEL_EXPORTER_OTLP_ENDPOINT / OTEL_RESOURCE_ATTRIBUTES):
        # the worker CLI's own OTel would emit a second, separately-shaped span stream outside the
        # harness's redaction + identity-denylist sinks. Worker-tool visibility is instead
        # guaranteed in-kernel by the _audit_worker_call span (obs2b). We also must NOT set
        # `traceparent` ourselves — the claude-agent-sdk auto-injects a W3C traceparent into the
        # worker env via opentelemetry.propagate.inject() (subprocess_cli.py:438-462), and explicit
        # env entries WIN over that auto-inject. Injected via overrides= (NOT _ALLOWED_PREFIXES) so
        # no ambient OTEL_* family leaks in — see worker_env.py.
        env=env,
        **reply_options,
    )
    return _strip_worker_api_key(options)


def _system_prompt_as_file(prompt: str, workdir: str | None = None) -> dict[str, str]:
    """Write the system prompt to a file and return the SDK file reference.

    The Linux kernel limits individual CLI argv entries to ~128 KB (MAX_ARG_STRLEN), and Windows
    caps the whole command line at 32 K chars. SCIGENT's 10-layer system prompt (~25K tokens × 4
    bytes ≈ 100KB) does not fit — so it is always a file, never ``{type: custom}`` (plan 0.2).
    The per-session file is rewritten only when its bytes change, so a byte-stable prompt keeps a
    byte-stable file across turns.
    """
    data = prompt.encode("utf-8")
    if workdir:
        path = Path(workdir) / ".scigent_system_prompt.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            unchanged = path.read_bytes() == data
        except OSError:
            unchanged = False
        if not unchanged:
            path.write_bytes(data)
    else:
        fd, tmp = tempfile.mkstemp(prefix="scigent_prompt_", suffix=".md")
        os.close(fd)
        path = Path(tmp)
        path.write_bytes(data)
    return {"type": "file", "path": str(path.resolve())}


# Plan 0.2: a line holding only this marker in ``--system-prompt-file`` splits the prompt into a
# static and a dynamic system block, each with its own cache breakpoint (CLI >= 2.1.275; the CLI
# drops the marker line). It does NOT make a live or resumed session re-read the prompt — see the
# snapshot handling in :class:`_SdkSessionLedger`. The single home of the marker spelling.
SYSTEM_PROMPT_DYNAMIC_BOUNDARY = "__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__"


def compose_worker_system_prompt(static: str, dynamic: str) -> str:
    """Join the static layers and the per-session tail around :data:`SYSTEM_PROMPT_DYNAMIC_BOUNDARY`.

    ``static`` should be byte-identical across every session of the same persona/user/project so
    its cache block can be shared; whatever differs per session goes in ``dynamic``. Whatever
    differs per TURN belongs in neither: it rides the user delta (the CLI replays the recorded
    prompt on resume). An empty ``dynamic`` returns ``static`` unchanged (no marker).
    """
    if not dynamic:
        return static
    return f"{static}\n{SYSTEM_PROMPT_DYNAMIC_BOUNDARY}\n{dynamic}"


def _prompt_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


@dataclass
class _SdkSessionState:
    """What scigent knows about one CLI (SDK) session id."""

    cumulative_cost_usd: float = 0.0
    cumulative_model_usage: dict[str, Any] | None = None
    # sha256 of the system prompt the CLI recorded on this conversation's first request (None:
    # unknown — e.g. a session first seen on a resume). Forks inherit their parent's record.
    recorded_prompt_digest: str | None = None
    # Sticky: once a resume ran with ``--system-prompt-snapshot off`` the record is stale for good
    # (``off`` never re-records), so every later resume of this session keeps it off.
    snapshot_off: bool = False


class _SdkSessionLedger:
    """Process-wide per-SDK-session state for the per-turn CLI path (plan 0.1 / 0.2).

    **Cost (0.1).** ``ResultMessage.total_cost_usd`` and ``model_usage`` are CUMULATIVE over a CLI
    session — across ``--resume`` processes (restored from the JSONL ``cost-state`` record) and
    across queries on one client. Recording them as a turn's cost double-counts every resumed turn.
    The ledger keeps the last cumulative pair per session id; a turn's cost is
    ``current - last``. A new id (seed turn, or a fork's new id) starts from zero. A cumulative
    value that went down (the CLI reset its state) counts in full, never negative.

    **System-prompt snapshot (0.2).** The CLI records the prompt on a conversation's first request
    and replays the record on every resume, ignoring a rewritten prompt file. The ledger keeps the
    digest of the recorded prompt; a resume whose prompt digest differs gets
    ``--system-prompt-snapshot off`` (sticky for that session), so a changed static layer reaches
    the model instead of being silently dropped. An unknown session (never seen by this process)
    keeps the CLI default.

    Bounded LRU; thread-safe (sends for different sessions run on different kernel threads).
    """

    def __init__(self, max_sessions: int = 4096) -> None:
        self._lock = threading.Lock()
        self._max = max_sessions
        self._states: OrderedDict[str, _SdkSessionState] = OrderedDict()

    def get(self, sdk_session_id: str | None) -> _SdkSessionState | None:
        if not sdk_session_id:
            return None
        with self._lock:
            state = self._states.get(sdk_session_id)
            if state is not None:
                self._states.move_to_end(sdk_session_id)
                return _SdkSessionState(**vars(state))
            return None

    def _put(self, sdk_session_id: str, state: _SdkSessionState) -> None:
        with self._lock:
            self._states[sdk_session_id] = state
            self._states.move_to_end(sdk_session_id)
            while len(self._states) > self._max:
                self._states.popitem(last=False)

    def snapshot_off_for(self, resume_session_id: str | None, prompt_digest: str) -> bool:
        """Whether a send resuming ``resume_session_id`` with this prompt must disable the snapshot."""
        state = self.get(resume_session_id)
        if state is None:
            return False
        if state.snapshot_off:
            return True
        if state.recorded_prompt_digest is not None and state.recorded_prompt_digest != prompt_digest:
            logger.info(
                "claude_code: static system prompt changed for resumed SDK session %s; "
                "sending it with --system-prompt-snapshot off (the recorded prompt would be replayed)",
                resume_session_id,
            )
            return True
        return False

    def record_turn(
        self,
        *,
        sdk_session_id: str,
        resumed_from: str | None,
        prompt_digest: str | None,
        snapshot_off: bool,
        cumulative_cost_usd: float,
        cumulative_model_usage: dict[str, Any] | None,
    ) -> tuple[float, dict[str, dict[str, float]], bool]:
        """Store this turn's cumulative values; return ``(turn_cost, turn_model_usage, baseline_known)``.

        ``baseline_known`` is False when the turn resumed a session this ledger never saw (its
        cumulative values include turns this process did not account for). A live fork
        (``resume=A, fork_session=True``) reports a NEW id whose cumulative cost restarts at zero
        [verified on CLI 2.1.337 against the mock], so it starts from a zero baseline.
        """
        own = self.get(sdk_session_id)
        forked = bool(resumed_from) and resumed_from != sdk_session_id
        parent = self.get(resumed_from) if forked else None
        baseline_known = own is not None or not resumed_from or forked
        prev_cost = own.cumulative_cost_usd if own is not None else 0.0
        prev_usage = own.cumulative_model_usage if own is not None else None
        turn_cost = cumulative_cost_usd - prev_cost if cumulative_cost_usd >= prev_cost else cumulative_cost_usd
        turn_usage = model_usage_delta(cumulative_model_usage, prev_usage)
        # The prompt record: a session keeps its own; a fork inherits its parent's; a seed records
        # the prompt it was started with; a session first seen on a resume stays unknown.
        lineage = own or parent
        if lineage is not None:
            recorded = lineage.recorded_prompt_digest
            sticky_off = lineage.snapshot_off or snapshot_off
        else:
            recorded = None if resumed_from else prompt_digest
            sticky_off = snapshot_off
        self._put(
            sdk_session_id,
            _SdkSessionState(
                cumulative_cost_usd=cumulative_cost_usd,
                cumulative_model_usage=dict(cumulative_model_usage or {}),
                recorded_prompt_digest=recorded,
                snapshot_off=sticky_off,
            ),
        )
        return turn_cost, turn_usage, baseline_known

    def register_fork(self, fork_session_id: str, parent_session_id: str | None) -> None:
        """Seed an OFFLINE fork (``claude_agent_sdk.fork_session``) before its first resume.

        The fork's cumulative cost restarts at zero, and its transcript carries the parent's recorded
        system prompt, so it inherits the parent's prompt record and snapshot flag. Without this the
        fork's first resume is treated as an unknown session (no snapshot check, cost from usage).
        """
        parent = self.get(parent_session_id)
        self._put(
            fork_session_id,
            _SdkSessionState(
                recorded_prompt_digest=parent.recorded_prompt_digest if parent else None,
                snapshot_off=parent.snapshot_off if parent else False,
            ),
        )


_SESSION_LEDGER = _SdkSessionLedger()


def register_forked_sdk_session(fork_session_id: str, parent_session_id: str | None) -> None:
    """Public seam for the fork primitive: see :meth:`_SdkSessionLedger.register_fork`."""
    _SESSION_LEDGER.register_fork(fork_session_id, parent_session_id)


# CLI versions already logged at INFO by this process (init is re-emitted on every query).
_LOGGED_CLI_VERSIONS: set[str] = set()
_ABORTED_TERMINAL_REASONS = frozenset({"aborted_streaming", "aborted_tools"})


def _note_cli_init(data: Mapping[str, Any]) -> dict[str, Any]:
    """Log ``claude_code_version`` from a ``system/init`` frame (plan 0.4); return a safe summary.

    Only non-identifying fields are kept: version, model, cwd-free MCP server names/status and the
    credential SOURCE label (``apiKeySource``). Never the account (``get_server_info`` carries it;
    init does not, and nothing here reads it).
    """
    version = str(data.get("claude_code_version") or "")
    servers = [
        {"name": str(s.get("name", "")), "status": str(s.get("status", ""))}
        for s in (data.get("mcp_servers") or [])
        if isinstance(s, Mapping)
    ]
    if version and version not in _LOGGED_CLI_VERSIONS:
        _LOGGED_CLI_VERSIONS.add(version)
        logger.info("claude_code worker CLI: claude_code_version=%s model=%s", version, data.get("model"))
    else:
        logger.debug("claude_code worker init: claude_code_version=%s", version)
    return {
        "claude_code_version": version or None,
        "model": data.get("model"),
        "api_key_source": data.get("apiKeySource"),
        "mcp_servers": servers,
    }


def _flatten_messages_to_prompt(messages: list[dict[str, Any]]) -> str:
    """Flatten the conversation to a single user prompt for Claude Code.

    Claude Code's ``query()`` takes a single prompt string, not a multi-turn
    message array. We translate by concatenating the conversation into a
    user-style prompt with role markers.

    On a SEED turn (resume not set) the kernel hands us the full transcript and this flattens all
    of it. On a RESUMED turn (h3 PR2, SOFT-1514) the kernel hands us a single-element list — just the
    new user message — and the CLI loads prior history from its on-disk session JSONL via ``--resume``,
    so we never re-feed the transcript. Either way we just flatten whatever list we were handed.
    """
    if not messages:
        return ""
    # Find the last user message and render the conversation leading to it.
    parts: list[str] = []
    for msg in messages:
        role = msg.get("role", "?")
        content = msg.get("content", "")
        text = _flatten_content(content)
        if text:
            parts.append(f"[{role}]\n{text}")
    return "\n\n".join(parts)


def _flatten_content(content: Any) -> str:
    """Flatten Anthropic-flavored content blocks to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                chunks.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                chunks.append(block.get("text", ""))
            elif btype == "tool_use":
                chunks.append(
                    f"<previously-called-tool name={block.get('name', '')!r} input={block.get('input', '')!r}/>"
                )
            elif btype == "tool_result":
                chunks.append(
                    f"<previous-tool-result tool_use_id={block.get('tool_use_id', '')!r}>"
                    f"{str(block.get('content', ''))[:2000]}"
                    f"</previous-tool-result>"
                )
        return "\n".join(c for c in chunks if c)
    return str(content)


def _build_mcp_servers(
    tool_specs: list[Any] | None,
    workdir: str | None = None,
    extra_tools: list[Any] | None = None,
    authoritative_session_id: str | None = None,
    active_agent_id: str | None = None,
    tool_cache: Any = None,
    tool_cache_resolver: Any = None,
    tool_events: Any = None,
    on_tool_invocation: Any = None,
    on_tool_result_capture: Any = None,
    tool_cache_bypass: Any = None,
    decide_tool: Any = None,
    tool_progress: Any = None,
) -> dict[str, Any]:
    """Build the MCP server config Claude Code will spawn.

    Attaches the in-process ``scigent_tools`` MCP server (``scigent.bio_tools.mcp_server``)
    exposing the kernel-selected bio_tools, so the worker can actually call
    ``run_script``, ``web_search``, etc. Without this the worker launches with
    built-in tools only and correctly reports that the toolset isn't wired in.

    The tools come from the kernel via ``extra["tool_specs"]`` (routed there only
    for this provider — see ``ModelRouter.send``). With no specs we return ``{}``
    and Claude Code runs with built-in tools only.

    Tools surface to the worker as ``mcp__scigent_tools__<name>``. When a gate is wired they are
    governed by ``can_use_tool`` (NOT auto-allowlisted — see ``_with_session_wiring``, SOFT-1286).

    ``tool_cache`` + ``tool_events`` (k4, SOFT-1721; both optional/None) are threaded to the
    bio_tool handlers so worker-run tool calls are cache-deduped and buffered as ToolEvents.
    ``tool_cache_resolver`` (optional) supersedes ``tool_cache`` at each handler invocation so the worker
    re-resolves the live cache per call rather than pinning a handle that a mid-turn eviction could orphan.
    """
    if not tool_specs and not extra_tools:
        return {}
    from scigent.bio_tools.mcp_server import SERVER_NAME, build_bio_mcp_server

    return {
        SERVER_NAME: build_bio_mcp_server(
            tool_specs or [],
            extra_tools=extra_tools,
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
            tool_cache=tool_cache,
            tool_cache_resolver=tool_cache_resolver,
            tool_events=tool_events,
            on_invocation=on_tool_invocation,
            on_result_capture=on_tool_result_capture,
            tool_cache_bypass=tool_cache_bypass,
            decide_tool=decide_tool,
            tool_progress=tool_progress,
        )
    }


def _empty_usage() -> ProviderUsage:
    return ProviderUsage()


def _sum_usage(a: ProviderUsage, b: ProviderUsage) -> ProviderUsage:
    """Field-wise sum of two per-result usages (plan §5: one turn, two results)."""
    return ProviderUsage(**{name: getattr(a, name) + getattr(b, name) for name in ProviderUsage.model_fields})


def _usage_from_result(msg: Any) -> ProviderUsage:
    """Sniff ResultMessage.usage into ProviderUsage (shared by send() and WorkerSession).

    Preserve the SDK->ProviderUsage key mapping: cache_read_input_tokens->cache_read_tokens,
    cache_creation_input_tokens->cache_create_tokens.
    """
    usage = getattr(msg, "usage", None)
    if isinstance(usage, dict):
        return ProviderUsage(
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            cache_read_tokens=usage.get("cache_read_input_tokens", 0),
            cache_create_tokens=usage.get("cache_creation_input_tokens", 0),
        )
    return _empty_usage()


def _worker_env_has_api_key(options: Any) -> bool:
    """True if the worker subprocess env carries a non-empty ``ANTHROPIC_API_KEY``.

    ``build_worker_env`` always shadows the key to ``''`` (subscription only), so this is a guard:
    :func:`_strip_worker_api_key` blanks the key if anything ever put one back, so the CLI can
    never bill a metered API key.
    """
    env = getattr(options, "env", None)
    try:
        return bool(env.get("ANTHROPIC_API_KEY"))
    except AttributeError:
        return False


def _strip_worker_api_key(options: Any) -> Any:
    """Blank a metered ``ANTHROPIC_API_KEY`` in the worker env (subscription only), logging once."""
    if _worker_env_has_api_key(options):
        logger.warning("claude_code: worker env carried ANTHROPIC_API_KEY; blanked (subscription only)")
        options.env["ANTHROPIC_API_KEY"] = ""
    return options


# The models this provider offers in the picker, strongest first. Any ``claude*`` id (or a CLI
# alias) is also servable; this list is the user-facing vocabulary and the stored-pin set.
_CLAUDE_CODE_MODELS: tuple[str, ...] = ("claude-opus-5", "claude-sonnet-5")
_CLAUDE_CODE_MODEL_ALIASES = frozenset({"opus", "sonnet", "haiku", "default"})
# The CLI's ``--effort`` vocabulary (claude_agent_sdk ``EffortLevel``), lowest first.
_CLAUDE_CODE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_CODE_MAX_OUTPUT_TOKENS = 64_000
_CLAUDE_CODE_STANDARD_WINDOW = 200_000
_CLAUDE_CODE_EXTENDED_WINDOW = 1_000_000


def _text_only_capability() -> Capability:
    """The capability of a text-only send (no tools at all): the ``inert`` profile."""
    return resolve_capability(None, policy="inert")


class ClaudeCodeProvider(ProviderClient):
    """Worker provider — delegates to Claude Code via the SDK subprocess.

    Per-turn lifecycle:
    1. Build the base ``ClaudeAgentOptions`` (system prompt → file,
       allowed/disallowed tools, cwd, model, effort). MCP servers and the
       ``can_use_tool`` gate are wired in by ``WorkerSession``, not here.
    2. Flatten the conversation to a single prompt string.
    3. Hand off to ``WorkerSession.run()`` — it drives the SDK
       ``ClaudeSDKClient`` loop (under ``asyncio.run``) and accumulates text,
       thinking, cost/billing, and stream deltas into a ``WorkerResult``.
    4. Map the ``WorkerResult`` into a ``ProviderResponse`` matching what the
       kernel expects from any provider. ``tool_calls`` will be empty (tools
       resolved inside Claude Code); ``billing="subscription"`` when OAuth-backed.
    """

    name = "claude_code"
    supports_tools = True
    supports_thinking = True
    capabilities = ProviderCapabilities(
        owns_tool_loop=True,
        supports_session_resume=True,
        accepts_workdir=True,
        accepts_governance_handles=True,
        can_deliver_tool_text=False,
        supports_structured_output=False,
        supports_live_sessions=True,
        subscription_billed=True,
        supports_mid_turn_steer=True,
        supports_reply_schema=True,
    )

    def __init__(
        self,
        *,
        default_effort: str = "high",
        default_workdir: str | None = None,
        max_turns: int = 30,
        enable_1m_context: bool = False,
    ) -> None:
        # Lazy SDK import — raises a clear error at first send() if missing.
        self._sdk_available: bool | None = None
        self._default_effort = default_effort
        self._default_workdir = default_workdir
        self._max_turns = max_turns
        self._enable_1m_context = enable_1m_context

    # ---- provider contract: vocabulary ----
    def list_models(self) -> tuple[str, ...]:
        return _CLAUDE_CODE_MODELS

    def accepts_model(self, model: str) -> bool:
        bare = wire_bare_model(model).lower()
        return bool(bare) and (bare.startswith("claude") or bare in _CLAUDE_CODE_MODEL_ALIASES)

    def wire_model(self, model: str) -> str:
        bare = wire_bare_model(model)
        return f"{bare}[1m]" if self._enable_1m_context and _supports_extended_context(bare) else bare

    def list_efforts(self) -> tuple[str, ...]:
        return _CLAUDE_CODE_EFFORTS

    def max_output_tokens(self, model: str) -> int | None:
        return _CLAUDE_CODE_MAX_OUTPUT_TOKENS

    def context_window(self, model: str) -> int:
        extended = (self._enable_1m_context or model.strip().lower().endswith("[1m]")) and _supports_extended_context(
            wire_bare_model(model)
        )
        return _CLAUDE_CODE_EXTENDED_WINDOW if extended else _CLAUDE_CODE_STANDARD_WINDOW

    # ---- provider contract: hooks ----
    def compose_system_prompt(self, stable: str, volatile: str) -> str:
        return compose_worker_system_prompt(stable, volatile)

    def register_forked_session(self, fork_session_id: str, parent_session_id: str | None) -> None:
        register_forked_sdk_session(fork_session_id, parent_session_id)

    def live_session_eligible(self) -> bool:
        from scigent.model.providers.worker_process import LIVE_SESSION_ELIGIBLE

        return bool(LIVE_SESSION_ELIGIBLE.get())

    def live_session_manager(self) -> Any | None:
        from scigent.model.providers import worker_process

        return worker_process

    def steer(self, session_id: str, text: str, *, timeout: float = 2.0) -> bool:
        """Plan §5: a uuid-stamped ``client.query()`` into the session's running CLI turn.

        Works on both paths: the one-shot ``WorkerSession`` (the default) and the persistent live
        process. The running turn's reader then reads until a result answers the steer, so the
        send returns one response covering both messages. False when no governed turn is running
        for ``session_id`` or the turn refused the write (closing, stopping, no uuid echo yet).
        """
        port = _steer_port_for(session_id)
        if port is None:
            return False
        try:
            return bool(port(text, timeout))
        except Exception:  # noqa: BLE001 - a failed steer falls back to the caller's queue
            logger.debug("claude_code: steer for %s failed", session_id, exc_info=True)
            return False

    def _check_sdk(self) -> None:
        if self._sdk_available is True:
            return
        try:
            import claude_agent_sdk  # noqa: F401

            self._sdk_available = True
        except ImportError as exc:
            self._sdk_available = False
            raise RuntimeError(
                "claude-agent-sdk is not installed. Run `pip install claude-agent-sdk` "
                "or reinstall SCIGENT with all deps (`pip install -e .`)."
            ) from exc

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
        # Accepted for interface uniformity (the router forwards it to every provider). SOFT-3017:
        # this provider does not stream extended thinking, so it never calls it.
        thinking_callback: ThinkingCallback | None = None,
        tool_progress: ToolProgressCallback | None = None,
    ) -> ProviderResponse:
        self._check_sdk()

        # Coerce structured system to plain text (file-prompt path).
        if isinstance(system, list):
            system_text = "".join(b.get("text", "") for b in system if isinstance(b, dict))
        else:
            system_text = system or ""

        # WAVE2 §5.A / plan 1.4: the router sets ``session_key`` only under SCIGENT_PERSISTENT_SESSIONS
        # (and only for an eligible governed worker send); everything below is the one-shot path.
        if (extra or {}).get("session_key"):
            return self._send_live(
                model=model,
                system_text=system_text,
                messages=messages,
                extra=dict(extra or {}),
                stream_callback=stream_callback,
                tool_progress=tool_progress,
            )

        workdir = (extra or {}).get("cwd") or self._default_workdir
        effort = (extra or {}).get("effort") or os.environ.get("SCIGENT_CAS_EFFORT", self._default_effort)
        max_turns = int((extra or {}).get("max_turns") or self._max_turns)
        # The kernel routes its selected ToolSpecs here via extra (claude_code
        # only — see ModelRouter.send). They back the in-process scigent_tools MCP
        # server below. Absent specs → empty server, i.e. built-in tools only.
        tool_specs = (extra or {}).get("tool_specs") or []
        # h3 PR2 (SOFT-1514): the kernel sets these when resuming a same-process SDK session — it then
        # also hands us ONLY the new user message in ``messages`` (the CLI loads prior history disk-side
        # via --resume). Absent → a normal seed/full-send turn.
        resume_session_id = (extra or {}).get("resume_session_id")
        fork_session = bool((extra or {}).get("fork_session"))
        # SOFT-2148: the authoritative SCIGENT session id, threaded here by the router (claude_code-only).
        # This is the PRODUCTION MCP dispatch boundary, so normalize a missing id to "" — the
        # per-session guards (web_fetch provenance) then fail closed rather than
        # trusting the SDK handler task's context lineage. (A missing id is defensive only: the kernel
        # always threads a real self.session_id for the worker role; `None`->ambient is reserved for
        # direct/legacy non-provider callers of the bio_tools builders.)
        authoritative_session_id = (extra or {}).get("authoritative_session_id") or ""
        active_agent_id = (extra or {}).get("active_agent_id") or ""
        # PCAP-2 (SOFT-2400, Task 5): the persona's resolved Capability, threaded here by the
        # router (claude_code-only — see ModelRouter.send) exactly like registry_lookup/
        # can_use_tool above. _build_worker_options requires it explicitly (no permissive
        # default for an absent/None capability), so a caller that doesn't thread one gets a
        # loud TypeError here rather than the worker silently launching with maximum builtin
        # access.
        capability = (extra or {}).get("capability")
        if capability is None and (extra or {}).get("text_only"):
            # A router-declared text-only send (no persona, no tools): the inert profile, i.e. no
            # builtin at all. Never a fallback for a governed send, which must thread its own.
            capability = _text_only_capability()
        # Plan 0.2: a resume replays the prompt the CLI recorded on the session's first request.
        # When this send's prompt differs from that record, disable the snapshot for the session.
        prompt_digest = _prompt_digest(system_text)
        snapshot_off = _SESSION_LEDGER.snapshot_off_for(resume_session_id, prompt_digest)

        # Base options. WorkerSession owns the per-session wiring: it sets
        # ``mcp_servers`` (seeding the scigent_tools server, incl. 4b meta-tools) and
        # ``can_use_tool`` (the gate) via ``_with_session_wiring``. It adds
        # ``mcp__scigent_tools__*`` to allowed_tools ONLY when no gate is wired; a wired
        # gate must govern scigent_tools instead (SOFT-1286). We therefore leave those
        # off the constructor here and pass only the builtin allowlist. The
        # security-critical fields (allowlist, permission_mode, scrubbed env) live in
        # ``_build_worker_options`` so they're unit-pinned (d1/d4, SOFT-1306/1309).
        options = _build_worker_options(
            system_text=system_text,
            workdir=workdir,
            max_turns=max_turns,
            model=model,
            effort=effort,
            capability=capability,
            resume_session_id=resume_session_id,
            fork_session=fork_session,
            system_prompt_snapshot_off=snapshot_off,
            reply_schema=(extra or {}).get("reply_schema") or None,
            session_id=authoritative_session_id or None,
        )

        prompt = _flatten_messages_to_prompt(messages)

        # k4 (SOFT-1721): the kernel hands us a per-partition ProjectToolCache handle via extra
        # (claude_code-only) — the SAME the kernel's own _invoke_tool seam uses, so host ⇄ worker share hits.
        # ``tool_cache_resolver`` (the production path) is a callable the worker re-invokes per tool call so a
        # mid-turn registry eviction can't strand it on an orphaned instance; ``tool_cache`` is the direct
        # fallback for tests / simple callers. None (unknown partition / cache disabled) → tools just execute.
        tool_cache = (extra or {}).get("tool_cache")
        tool_cache_resolver = (extra or {}).get("tool_cache_resolver")

        # The WorkerSession is the SINGLE message-handling loop (text accumulation,
        # thinking, cost/billing, stream deltas). send() is a thin caller. It owns the shared
        # ``tool_events`` buffer that every worker-seam handler appends to (in execution order); we
        # read it back after run() and surface it on the response so the kernel (k6/obs1) can see the
        # worker-run tool calls the SDK otherwise hides.
        ws = WorkerSession(
            options=options,
            tool_specs=tool_specs,
            can_use_tool=(extra or {}).get("can_use_tool"),
            registry_lookup=(extra or {}).get("registry_lookup"),
            on_tool_exec=(extra or {}).get("on_tool_exec"),
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
            tool_cache=tool_cache,
            tool_cache_resolver=tool_cache_resolver,
            on_expand=(extra or {}).get("on_expand"),
            on_tool_invocation=(extra or {}).get("on_tool_invocation"),
            on_tool_result_capture=(extra or {}).get("on_tool_result_capture"),
            tool_cache_bypass=(extra or {}).get("tool_cache_bypass"),
            prompt_digest=prompt_digest,
        )
        # Plan 2.3: a one-shot CLI process holds the ephemeral weight ``E`` for its lifetime when the
        # capacity manager is on (None otherwise, and inside a legacy child that holds its own).
        permit = _acquire_oneshot_permit((extra or {}).get("capacity_manager"))
        # MD-1: make this turn reachable by a stop / stop_delegation / a child deadline. The closer
        # runs on the stopping thread and schedules ``client.interrupt()`` on the turn's own loop;
        # before the client exists it is a no-op, and ``_run_async`` checks the aborted flag right
        # after connect (the flag is set before the closer runs, so one of the two always sees it).
        from scigent.model import inflight

        def _closer() -> None:
            ws._schedule_abort_interrupt()

        # The same closer serves the graceful stop (``soft_stop_inflight``, the host's Stop button):
        # the gate denies further tools and the CLI is interrupted, but the call then returns its
        # truncated result normally instead of raising, so the kernel exits ``interrupted_by_user``.
        token = inflight.register_stream(authoritative_session_id, _closer, soft_closer=_closer)
        ws._abort_token = token
        # Plan §5: a governed worker turn can be steered while it runs (``ClaudeCodeProvider.steer``).
        steer_token = (
            _register_steer_port(authoritative_session_id, ws.steer_from_thread)
            if (extra or {}).get("can_use_tool") is not None
            else None
        )
        try:
            try:
                result = ws.run(prompt, stream_callback=stream_callback, tool_progress=tool_progress)
            except inflight.StreamAborted:
                raise
            except Exception as exc:
                if inflight.stream_aborted(token):
                    # The interrupt tore the run down mid-flight: report the stop, not a model fault
                    # (the router would otherwise retry or fall back and re-issue the stopped turn).
                    raise inflight.StreamAborted(authoritative_session_id, cause=exc) from exc
                raise
        finally:
            _unregister_steer_port(authoritative_session_id, steer_token)
            inflight.unregister_stream(authoritative_session_id, token)
            if permit is not None:
                permit.release()
        if inflight.stream_aborted(token) and not ws._aborted_after_done:
            # A stop that landed after the CLI had already delivered its terminal result (the turn
            # finished on its own) does not discard that finished turn.
            raise inflight.StreamAborted(authoritative_session_id, partial_text=result.text)
        return _provider_response(model, result, snapshot_off, ws)

    def _send_live(
        self,
        *,
        model: str,
        system_text: str,
        messages: list[dict[str, Any]],
        extra: dict[str, Any],
        stream_callback: StreamCallback | None,
        tool_progress: ToolProgressCallback | None,
    ) -> ProviderResponse:
        """One turn on the session's persistent CLI process (plan 1.2-1.5, WAVE2 §5.A).

        Resume / reseed rule (provider-only; the kernel is unchanged):

        * kernel ``resume_session_id`` == the live session's CLI id -> send the delta only;
        * kernel resume != the live id (e.g. a one-shot text-only send started another CLI session)
          -> rebind: drop the process, reconnect ``--resume <kernel's id>``, send the delta;
        * no kernel resume (first turn in this process, compression reseed, cold restart) -> reseed
          (a fresh CLI session) and send the full flattened prompt -- unless the user resumed this
          session after a restart (Q-8: :func:`worker_process.offer_user_resume`) and the transcript
          passes the integrity check, in which case ``--resume`` and only the new user message.
        """
        from scigent.model import inflight
        from scigent.model.providers import worker_process as wp

        session_key = str(extra["session_key"])
        authoritative_session_id = extra.get("authoritative_session_id") or ""
        active_agent_id = extra.get("active_agent_id") or ""
        workdir = extra.get("cwd") or self._default_workdir
        effort = extra.get("effort") or os.environ.get("SCIGENT_CAS_EFFORT", self._default_effort)
        max_turns = int(extra.get("max_turns") or self._max_turns)
        tool_specs = extra.get("tool_specs") or []
        capability = extra.get("capability")
        can_use_tool = extra.get("can_use_tool")
        registry_lookup = extra.get("registry_lookup")
        on_expand = extra.get("on_expand")
        reply_schema = extra.get("reply_schema") or None
        prompt_digest = _prompt_digest(system_text)

        mgr = wp.get_manager()
        live = mgr.get(session_key)
        resume = extra.get("resume_session_id") or None
        send_messages = messages
        if resume:
            if live is not None and live.sdk_sid != resume:
                if live.connected and live.sdk_sid and live.router_live_count() > 0:
                    # Q-11: in-host background children live in this process. A rebind (the kernel
                    # holds a one-shot text-only send's id) would tear it down and lose them, so the
                    # rebind is deferred like a fingerprint recycle: the turn continues the live CLI
                    # session (which lacks only that hand-back exchange) and the kernel takes the live
                    # id back from this turn's result.
                    logger.info("claude_code: rebind of %s to %s deferred (in-host children live)", session_key, resume)
                else:
                    mgr.reseed(session_key, resume_sid=resume)
        else:
            user_resume = _take_user_resume(session_key, workdir)
            if user_resume:
                if live is not None:
                    mgr.reseed(session_key, resume_sid=user_resume)
                resume = user_resume
                send_messages = messages[-1:]
            elif live is not None and (live.started or live.connected):
                mgr.reseed(session_key)
        live = mgr.get(session_key)
        if live is None:
            resumed_from = resume
        else:
            resumed_from = live.sdk_sid if live.started else None
        snapshot_off = _SESSION_LEDGER.snapshot_off_for(resumed_from, prompt_digest)

        options = _build_worker_options(
            system_text=system_text,
            workdir=workdir,
            max_turns=max_turns,
            model=model,
            effort=effort,
            capability=capability,
            resume_session_id=resume if live is None else None,
            fork_session=False,
            system_prompt_snapshot_off=snapshot_off,
            reply_schema=reply_schema,
            session_id=authoritative_session_id or None,
        )
        connecting = live is None or not live.connected
        host_builtins, agent_digests, child_specs = _apply_in_host_options(
            options,
            capability,
            authoritative_session_id,
            parent_tools=tool_specs,
            refresh=connecting,
        )
        wiring = _live_wiring(
            session_key,
            refresh=connecting,
            tool_specs=tool_specs,
            child_specs=child_specs,
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
            with_meta=registry_lookup is not None,
            with_expand=on_expand is not None,
        )
        options.mcp_servers = wiring.servers
        allowed = list(getattr(options, "allowed_tools", None) or [])
        if can_use_tool is None and "mcp__scigent_tools__*" not in allowed:
            allowed.append("mcp__scigent_tools__*")  # SOFT-1286: only when ungated (as the one-shot path)
        if on_expand is not None:
            from scigent.bio_tools.mcp_server import SERVER_NAME
            from scigent.tool_cache import TOOL_NAME

            expand_name = f"mcp__{SERVER_NAME}__{TOOL_NAME}"
            if expand_name not in allowed:
                allowed.append(expand_name)
        options.allowed_tools = allowed
        fingerprint_extra = [
            f"prompt:{prompt_digest}",
            f"advertised:{','.join(wiring.tool_names)}",
            f"session:{authoritative_session_id}",
            f"agent:{active_agent_id}",
            f"gated:{can_use_tool is not None}",
            f"reply_schema:{bool(reply_schema)}",
            *(f"agents:{d}" for d in agent_digests),
        ]

        # The per-turn state holder: the same WorkerSession the one-shot path uses, never connected.
        ws = WorkerSession(
            options=dataclasses.replace(options, resume=resumed_from),
            tool_specs=tool_specs,
            can_use_tool=can_use_tool,
            registry_lookup=registry_lookup,
            on_tool_exec=extra.get("on_tool_exec"),
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
            tool_cache=extra.get("tool_cache"),
            tool_cache_resolver=extra.get("tool_cache_resolver"),
            on_expand=on_expand,
            on_tool_invocation=extra.get("on_tool_invocation"),
            on_tool_result_capture=extra.get("on_tool_result_capture"),
            tool_cache_bypass=extra.get("tool_cache_bypass"),
            prompt_digest=prompt_digest,
        )
        ws._reset_skill_batch()
        binding = wp.TurnBinding(
            additional_context=extra.get("additional_context") or None,
            tool_events=ws.tool_events,
            stream_callback=stream_callback,
            tool_progress=tool_progress,
            on_tool_exec=extra.get("on_tool_exec"),
            on_expand=on_expand,
            cache_resolver=extra.get("tool_cache_resolver"),
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
        )
        st = _StreamState(
            stream_callback=stream_callback,
            tool_progress=tool_progress,
            emit=lambda fn: binding.post(fn) is not None or fn(),
        )
        ws._stream_state = st
        binding.gate = ws._gate_recording_denials(can_use_tool)
        binding.scratch["ws"] = ws

        async def _on_message(message: Any) -> None:
            await ws._handle_stream_message(message, st)

        binding.on_message = _on_message
        binding.ctx = contextvars.copy_context()

        def _configure(session: Any) -> None:
            session.host_builtins = host_builtins
            session.host_denied_mcp = wiring.child_only_mcp or None
            ws._terminal_capture_loop = session.lt.loop
            ws._terminal_capture_client = _LiveInterrupter(session)
            if host_builtins is not None:
                # Q-11 only (wave-1 hosts unchanged): the host CLI's cumulative cost includes its
                # in-process subagents, which the bridge books under the children; this turn's
                # delta and every CLI-initiated wake turn are offset by them (§3.3.2, §6.4).
                ws._cost_offset = session.consume_in_host_spend
                session.on_unsolicited_result = functools.partial(
                    _record_host_cli_wake,
                    session_key,
                    session,
                    wire_bare_model(str(getattr(options, "model", "") or "")),
                )

        def _closer() -> None:
            session = mgr.get(session_key)
            if session is not None:
                session.lt.submit(session.interrupt())

        token = inflight.register_stream(authoritative_session_id, _closer)
        ws._abort_token = token  # MD-1: the gate denies every tool call once this turn is aborted
        # Plan §5: the live turn is steerable through the manager (``LiveSession.steer``).
        steer_token = _register_steer_port(
            authoritative_session_id, lambda text, timeout: mgr.steer(session_key, text, timeout=timeout)
        )
        try:
            if inflight.stream_aborted(token):
                raise inflight.StreamAborted(authoritative_session_id)
            turn = mgr.run_turn(
                session_key,
                options,
                _flatten_messages_to_prompt(send_messages),
                binding=binding,
                model=_cli_model(model),
                fingerprint_extra=fingerprint_extra,
                configure=_configure,
            )
        finally:
            _unregister_steer_port(authoritative_session_id, steer_token)
            inflight.unregister_stream(authoritative_session_id, token)
            ws._terminal_capture_client = None
            ws._terminal_capture_loop = None
        if inflight.stream_aborted(token):
            # A stop closed this turn (plan §3.1 Interrupt). Nothing is recorded in the cost ledger:
            # the next turn's cumulative delta then carries this turn's spend (nothing is lost).
            raise inflight.StreamAborted(authoritative_session_id, partial_text=turn.text)
        return _provider_response(model, ws._finish_stream(st), snapshot_off, ws)

    def pricing(self, model: str) -> dict[str, float]:
        """Claude Code's pricing is reported per-call via ``raw["total_cost_usd"]``.

        That value is this turn's delta of the CLI's session-cumulative ``total_cost_usd``
        (:class:`_SdkSessionLedger`), not the cumulative figure itself.

        We return zeros here because ``usage_to_usd`` would otherwise compute
        based on (zero) token counts. The router special-cases this provider
        by reading ``raw["total_cost_usd"]`` directly.
        """
        return ZERO_PRICING


def _provider_response(model: str, result: WorkerResult, snapshot_off: bool, ws: Any) -> ProviderResponse:
    """Map a turn's :class:`WorkerResult` to the ``ProviderResponse`` (both send paths; the ``raw``
    keys are the contract the router/kernel read)."""
    cli_init = getattr(result, "cli_init", None) or {}
    return ProviderResponse(
        text=result.text,
        thinking=result.thinking,
        tool_calls=[],  # Claude Code resolves tools inside its own process
        stop_reason="end_turn",
        usage=result.usage,
        raw={
            "model": model,
            # Plan 0.1: THIS turn's cost (cumulative delta per SDK session) — the router bills it
            # as the call's cost. The CLI's cumulative figure rides beside it for visibility.
            "total_cost_usd": result.cost_usd,
            "cumulative_total_cost_usd": getattr(result, "cumulative_cost_usd", result.cost_usd),
            "model_usage": getattr(result, "model_usage", None),
            "terminal_reason": getattr(result, "terminal_reason", None),
            "claude_code_version": cli_init.get("claude_code_version"),
            "system_prompt_snapshot": "off" if snapshot_off else "on",
            "session_id": result.session_id,
        },
        billing=result.billing,
        # k4: buffered worker-run tool calls (in execution order). getattr-guarded so a test double
        # WorkerSession that predates the attribute still returns a valid (empty) tool_events list.
        tool_events=list(getattr(ws, "tool_events", []) or []),
        # Ledger v2: the validated reply envelopes of this turn (``as_dict()``, in order).
        reply_envelopes=list(getattr(result, "reply_envelopes", None) or []),
        # A non-envelope caller schema (``extra['reply_schema']``): the CLI-validated object.
        structured_output=getattr(result, "structured_output", None),
    )


def _result_block_text(content: Any) -> str:
    """Best-effort flatten of a ToolResultBlock's content to a short text preview (str or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for b in content:
            t = getattr(b, "text", None)
            if t is None and isinstance(b, dict):
                t = b.get("text")
            if t:
                parts.append(str(t))
        return " ".join(parts)
    return str(content) if content else ""


@dataclass
class WorkerResult:
    text: str
    usage: ProviderUsage
    session_id: str | None = None
    thinking: str | None = None
    cost_usd: float = 0.0
    billing: str = "subscription"
    # Plan 0.1: the CLI's session-cumulative figures are reduced to this turn's share in
    # ``cost_usd`` / ``model_usage``; the cumulative cost is kept for visibility.
    cumulative_cost_usd: float = 0.0
    model_usage: dict[str, dict[str, float]] | None = None
    terminal_reason: str | None = None
    cli_init: dict[str, Any] | None = None
    # Ledger v2: the validated reply envelopes (``ReplyEnvelope.as_dict()``), one per result, in order.
    reply_envelopes: list[dict[str, Any]] = field(default_factory=list)
    # A non-envelope caller schema's validated object (``ProviderResponse.structured_output``).
    structured_output: dict[str, Any] | None = None


def _call_now(fn: Callable[[], Any]) -> None:
    fn()


# Plan §5 steer: the running governed turn of each session, reachable from another thread.
# ``session_id -> (token, port)``; ``port(text, timeout) -> bool``. A turn registers for exactly its
# own duration and unregisters with its token, so a late unregister never removes a newer turn's port.
_STEER_PORTS: dict[str, tuple[object, Callable[[str, float], bool]]] = {}
_STEER_LOCK = threading.Lock()


def _register_steer_port(session_id: str, port: Callable[[str, float], bool]) -> object | None:
    if not session_id:
        return None
    token = object()
    with _STEER_LOCK:
        _STEER_PORTS[session_id] = (token, port)
    return token


def _unregister_steer_port(session_id: str, token: object | None) -> None:
    if token is None:
        return
    with _STEER_LOCK:
        current = _STEER_PORTS.get(session_id)
        if current is not None and current[0] is token:
            del _STEER_PORTS[session_id]


def _steer_port_for(session_id: str) -> Callable[[str, float], bool] | None:
    with _STEER_LOCK:
        current = _STEER_PORTS.get(session_id)
    return current[1] if current is not None else None


@dataclass
class _StreamState:
    """One turn's accumulator for :meth:`WorkerSession._handle_stream_message`.

    ``emit`` runs a (self-guarding) kernel callback: inline on the one-shot path, posted to the
    waiting kernel thread (in order) on the persistent live path."""

    stream_callback: StreamCallback | None = None
    tool_progress: ToolProgressCallback | None = None
    emit: Callable[[Callable[[], Any]], Any] = _call_now
    assistant_parts: list[str] = field(default_factory=list)
    thinking_parts: list[str] = field(default_factory=list)
    result_text: str = ""
    usage: ProviderUsage = field(default_factory=ProviderUsage)
    cumulative_cost: float = 0.0
    cumulative_model_usage: dict[str, Any] | None = None
    terminal_reason: str | None = None
    billing: str = "subscription"  # the worker env never carries a metered key (subscription only)
    tool_names: dict[str, str] = field(default_factory=dict)  # tool_use_id -> display name
    builtin_tool_args: dict[str, dict[str, Any]] = field(default_factory=dict)
    # LT2-1 (SOFT-1916): per tool_use_id, (ordinal, monotonic-start, wall-start) so the paired
    # ToolResultBlock can emit a structured tool_exec record.
    tool_starts: dict[str, tuple[int, float, float]] = field(default_factory=dict)
    tool_ordinal: int = 0
    # Plan §5: results seen this turn. A steer the CLI answered separately ends the turn with a
    # second result; its text and usage add to the first instead of replacing it.
    results: int = 0
    # Ledger v2 (reply envelope): the CLI's ``StructuredOutput`` tool call carries the envelope.
    # content-block index -> (tool_use id, extractor) for the blocks streaming in the current message.
    reply_blocks: dict[int, tuple[str, MsgFieldExtractor]] = field(default_factory=dict)
    reply_streamed: dict[str, str] = field(default_factory=dict)  # tool_use id -> msg text emitted
    # True once any msg text was emitted for the current result: a schema retry is not streamed again.
    reply_streamed_this_result: bool = False
    envelopes: list[dict[str, Any]] = field(default_factory=list)  # validated, one per result
    # The reply text of each result, in order: its envelope's msg, or (missing/invalid envelope) its
    # raw result text. A turn with any valid envelope joins these, so no result's answer is lost.
    reply_parts: list[str] = field(default_factory=list)
    reply_tool_ids: set[str] = field(default_factory=set)  # StructuredOutput tool_use ids (not tool calls)

    def progress(self, name: str, status: str) -> None:
        """Emit one ``tool_progress(name, status)`` beat through ``emit`` (in stream order). The one
        emitter for a tool card: the stream's own tool calls and ``batch``'s sub-calls
        (``WorkerSession.sub_call_progress``). Never raises."""
        callback = self.tool_progress
        if callback is None or not name:
            return

        def _beat() -> None:
            try:
                callback(name, status)
            except Exception:  # noqa: BLE001 — progress must never break the run
                pass

        self.emit(_beat)

    # A caller schema that is not the reply envelope (e.g. contract verdicts): the CLI-validated
    # ``ResultMessage.structured_output`` object, newest result wins.
    structured_output: dict[str, Any] | None = None


class WorkerSession:
    """Driven ClaudeSDKClient: seeds the scigent_tools server + gates via can_use_tool.

    Captures ``session_id`` (surfaced in the response ``raw``). The kernel persists it (PR1) and,
    on the next same-process turn, threads it back as ``ClaudeAgentOptions.resume`` while sending only
    the new user message (h3 PR2, SOFT-1514) — so the worker resumes its on-disk session instead of
    re-flattening the transcript.

    Provider-layer; takes kernel callbacks so it never imports the kernel.
    (4b adds find_tools/request_tool execute-on-behalf provisioning via registry_lookup.
    k8/SOFT-1725 adds the strictly-internal expand_tool_result hot wire via on_expand.)
    """

    def __init__(
        self,
        *,
        options: Any,  # ClaudeAgentOptions — typed Any: the SDK import is lazy/guarded
        tool_specs: list[Any] | None,  # list[ToolSpec] — Any avoids a kernel import (circular)
        can_use_tool: Callable[..., Any] | None = None,
        registry_lookup: Callable[[str], list[Any]] | None = None,
        on_tool_exec: Callable[..., None] | None = None,
        authoritative_session_id: str | None = None,
        active_agent_id: str | None = None,
        tool_cache: Any = None,  # ProjectToolCache | None — Any avoids a kernel/tool_cache import at signature time
        tool_cache_resolver: Callable[[], Any] | None = None,  # () -> ProjectToolCache | None (re-resolves per call)
        on_expand: Callable[[str], str] | None = None,
        on_tool_invocation: Callable[[str, dict[str, Any]], None] | None = None,
        on_tool_result_capture: Callable[..., bool | None] | None = None,
        tool_cache_bypass: Callable[[str, dict[str, Any]], bool] | None = None,
        prompt_digest: str | None = None,
    ) -> None:
        self._options = options
        # Plan 0.2: digest of the system prompt this send carries, recorded in _SESSION_LEDGER.
        self._prompt_digest = prompt_digest
        #: Q-11 (live path): ``fn(turn_delta) -> usd`` taken off this turn's cost (in-host children's
        #: spend the bridge already booked under them). ``None`` everywhere else.
        self._cost_offset: Callable[[float], float] | None = None
        self.cli_init: dict[str, Any] | None = None
        self._tool_specs = tool_specs or []
        self._can_use_tool = can_use_tool
        self._registry_lookup = registry_lookup
        # LT2-1 (SOFT-1916): fired per worker tool execution with the structured tool_exec record.
        self._on_tool_exec = on_tool_exec
        # SOFT-2148: the authoritative SCIGENT session id to bind at each MCP dispatch (both the
        # advertised-tool handler via _build_mcp_servers and the request_tool escalation via
        # _run_tool_on_behalf). Set by the provider at the production boundary ("" fails closed);
        # None on a direct/legacy construction leaves the ambient ContextVar untouched.
        self._authoritative_session_id = authoritative_session_id
        # Dispatch-bound persona authority travels beside the session id. Unlike the legacy
        # session behavior above, an absent identity never inherits ambient authority: the MCP
        # reconstruction normalizes it to the denied empty string.
        self._active_agent_id = active_agent_id
        # SOFT-1972: tool_use_ids of governance-DENIED calls (recorded by the can_use_tool wrapper at deny
        # time). The stream loop skips their synthetic ToolResultBlock — a denied tool never executed, so
        # (like the api seam) it emits no tool_exec. Cleared at each _run_async entry.
        self._denied_tool_use_ids: set[str] = set()
        # SOFT-3395 E1: ids proposed by the current AssistantMessage. The kernel gate keeps one
        # SkillGateBatch while these calls are consulted; consuming every paired result rotates the
        # batch so a later assistant generation may execute revised arguments.
        self._assistant_tool_use_ids: set[str] = set()
        # k8 (SOFT-1725): the kernel's expand_tool_result callback (open one stub level). When set, the
        # expand hot wire is added to the scigent_tools server and specifically allowlisted (see wiring).
        self._on_expand = on_expand
        self.session_id: str | None = None
        # k4 (SOFT-1721): the per-partition tool-result cache (None → cache disabled) and the SHARED,
        # mutable ToolEvent buffer that every worker-seam handler (the scigent_tools MCP handlers AND
        # _run_tool_on_behalf) appends to in execution order. send() reads it back onto the response.
        # ``_tool_cache`` is a pinned handle (tests / simple callers); ``_tool_cache_resolver`` re-resolves
        # the live instance per call (production) so a mid-turn eviction can't orphan the worker — see
        # _resolve_tool_cache.
        self._tool_cache = tool_cache
        self._tool_cache_resolver = tool_cache_resolver
        self._on_tool_invocation = on_tool_invocation
        self._on_tool_result_capture = on_tool_result_capture
        self._tool_cache_bypass = tool_cache_bypass
        self._terminal_capture_loop: asyncio.AbstractEventLoop | None = None
        self._terminal_capture_client: Any = None
        self._terminal_interrupt_requested = threading.Event()
        #: MD-1: this turn's ``inflight.register_stream`` token (None when unregistered). Once it is
        #: aborted the gate denies every tool call and the one-shot run sends no further query.
        self._abort_token: object | None = None
        #: Set (under ``_abort_lock``) once the response stream has drained; an abort arriving after
        #: that finds the turn already complete and is recorded in ``_aborted_after_done`` instead.
        self._abort_lock = threading.Lock()
        self._stream_done = False
        self._aborted_after_done = False
        self.tool_events: list[dict[str, Any]] = []
        #: The running turn's stream accumulator (set when a turn's ``_StreamState`` is built): the
        #: live-progress emitter ``batch``'s sub-calls report through (:meth:`sub_call_progress`).
        self._stream_state: _StreamState | None = None

    def _resolve_tool_cache(self) -> Any:
        """The live per-partition ProjectToolCache for THIS invocation (None → cache disabled).

        Prefer the resolver: it re-resolves through the process-wide registry each call, so if this
        partition was LRU-evicted mid-turn the worker gets the CURRENT instance (the same one the kernel's
        _invoke_tool seam re-resolves), never an orphaned handle whose writes would silently diverge from
        the kernel's. Falls back to the pinned ``_tool_cache`` for direct/test construction."""
        if self._tool_cache_resolver is not None:
            return self._tool_cache_resolver()
        return self._tool_cache

    def _capture_tool_result(self, name: str, args: dict[str, Any], text: str, *, effective_ok: bool) -> bool:
        """Capture source authority and interrupt Claude before another model pass."""

        callback = self._on_tool_result_capture
        terminal = bool(callback(name, args, text, effective_ok=effective_ok)) if callback is not None else False
        loop = self._terminal_capture_loop
        client = self._terminal_capture_client
        if terminal and loop is not None and client is not None and not self._terminal_interrupt_requested.is_set():
            self._terminal_interrupt_requested.set()
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            future = (
                loop.create_task(client.interrupt())
                if current_loop is loop
                else asyncio.run_coroutine_threadsafe(client.interrupt(), loop)
            )

            def _observe_interrupt(done) -> None:
                try:
                    done.result()
                except Exception:  # noqa: BLE001 — capture remains authoritative even if transport stop fails
                    logger.warning("stored-read terminal interrupt failed", exc_info=True)

            future.add_done_callback(_observe_interrupt)
        return terminal

    def _turn_aborted(self) -> bool:
        """MD-1: whether a stop / deadline (hard abort) OR a graceful stop ended this turn's
        inflight registration. Either way no further tool runs and no further query is sent."""
        if self._abort_token is None:
            return False
        from scigent.model import inflight

        return inflight.stream_aborted(self._abort_token) or inflight.stream_soft_stopped(self._abort_token)

    def _turn_hard_aborted(self) -> bool:
        """MD-1: whether this turn was hard-aborted (the call must leave through ``StreamAborted``)."""
        if self._abort_token is None:
            return False
        from scigent.model import inflight

        return inflight.stream_aborted(self._abort_token)

    def _schedule_abort_interrupt(self) -> None:
        """MD-1: the one-shot inflight closer. Runs on a FOREIGN thread (whoever handles the stop).

        Schedules ``client.interrupt()`` on the turn's own event loop. Before the client exists this is
        a no-op: ``_run_async`` re-checks the aborted flag after connect, and the flag is set before
        any closer runs. Never raises (``abort_inflight`` swallows, but keep the stop path quiet).
        """
        with self._abort_lock:
            if self._stream_done:
                # The CLI already delivered its terminal result: nothing to interrupt, and the
                # finished turn stands (send() keys off this flag).
                self._aborted_after_done = True
                return
            loop = self._terminal_capture_loop
            client = self._terminal_capture_client
        if loop is None or client is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(client.interrupt(), loop)
        except RuntimeError:  # the loop already closed: the run is over anyway
            return

        def _observe(done: Any) -> None:
            try:
                done.result()
            except Exception:  # noqa: BLE001 — the aborted flag still reports the stop
                logger.debug("claude_code: abort interrupt failed", exc_info=True)

        future.add_done_callback(_observe)

    def run(
        self,
        prompt: str,
        stream_callback: StreamCallback | None = None,
        tool_progress: ToolProgressCallback | None = None,
    ) -> WorkerResult:
        """Run the session to completion and return the consolidated WorkerResult.

        ``stream_callback`` (when provided) fires once per assistant text delta;
        ``tool_progress`` (when provided) fires ``(tool_name, status)`` as the worker's in-SDK tools
        start/finish (status ∈ {"starting", "done", "error"}). Any exception either callback raises is
        swallowed so display can't break the run.
        """
        try:
            return asyncio.run(self._run_async(prompt, stream_callback=stream_callback, tool_progress=tool_progress))
        finally:
            self._terminal_capture_client = None
            self._terminal_capture_loop = None

    async def _run_async(
        self,
        prompt: str,
        stream_callback: StreamCallback | None = None,
        tool_progress: ToolProgressCallback | None = None,
    ) -> WorkerResult:
        # SOFT-1972: reset per-run denial bookkeeping. The set is instance state (unlike the per-run
        # tool_starts/tool_ordinal locals below), so clear it here to keep a reused WorkerSession correct.
        self._denied_tool_use_ids.clear()
        self._assistant_tool_use_ids.clear()
        self._reset_skill_batch()
        self._terminal_interrupt_requested.clear()
        with self._abort_lock:
            self._stream_done = False
            self._aborted_after_done = False
        self.cli_init = None
        self._terminal_capture_loop = asyncio.get_running_loop()
        opts = self._with_session_wiring(self._options)
        # This is the SINGLE message-handling loop for the worker role. A multi-turn
        # worker run (Read/Edit/Bash) emits several AssistantMessages, so we accumulate
        # EVERY AssistantMessage TextBlock across the loop into ``assistant_parts`` (never
        # reassign per message, or we'd keep only the last turn's text). The terminal
        # ResultMessage carries a consolidated ``result`` string; we PREFER it when
        # non-empty and otherwise fall back to the joined assistant text — see the
        # ``text = (result_text or "".join(assistant_parts)).strip()`` resolution below.
        # We deliberately do NOT append both: the ResultMessage.result already subsumes
        # the assistant text, so concatenating them would duplicate the final answer.
        # The same loop also collects thinking (ThinkingBlock), cost/billing
        # (ResultMessage.total_cost_usd), the session_id, and fires stream_callback on
        # text deltas.
        st = _StreamState(
            stream_callback=stream_callback,
            tool_progress=tool_progress,
        )
        self._stream_state = st
        async with ClaudeSDKClient(options=opts) as client:
            self._terminal_capture_client = client
            if self._turn_hard_aborted():
                # MD-1: a stop landed before (or while) the CLI connected; send nothing.
                from scigent.model import inflight

                raise inflight.StreamAborted(self._authoritative_session_id or "")
            # ``can_use_tool`` requires the SDK's control-protocol ("streaming") mode. The
            # persistent ClaudeSDKClient is already in it: ``__aenter__`` calls
            # ``connect(prompt=None)`` (so the str-only ValueError guard never fires) and
            # ``query(str)`` wraps the string into a streaming user-message. Verified live
            # against claude-agent-sdk 0.2.88 (SOFT-1286); no AsyncIterable refactor needed.
            await client.query(prompt)
            if self._turn_aborted():
                # MD-1: the closer's interrupt may have reached an idle CLI before the query did.
                await client.interrupt()
            from scigent.model.providers.worker_process import SteerTurn

            # Plan §5: steers written into this turn (``steer_from_thread``). Without one this reads
            # exactly to the first result, as before. With one it reads on until a result answers
            # every steer, so the answer is this turn's and the next turn does not lag by one.
            steer_turn = SteerTurn()
            self._steer_turn = steer_turn
            try:
                while not steer_turn.closed:
                    saw_result = False
                    async for msg in client.receive_response():
                        steer_turn.note_echo(msg)
                        await self._handle_stream_message(msg, st)
                        if type(msg).__name__ == "ResultMessage":
                            saw_result = True
                            steer_turn.settle(msg, force=self._turn_aborted())
                    if not saw_result:
                        break  # the stream ended without a result: nothing more will come
            finally:
                steer_turn.closed = True
            with self._abort_lock:
                self._stream_done = True
        self._terminal_capture_client = None
        self._terminal_capture_loop = None
        return self._finish_stream(st)

    async def _steer_write(self, text: str) -> bool:
        """Plan §5 (one-shot path): write ``text`` into this running turn as a uuid-stamped message.

        Runs on the turn's loop. Refused when the turn is closing or stopped, nothing is connected,
        or the CLI has not echoed a prompt uuid yet in this turn (the reader could not tell when the
        steer is answered)."""
        from scigent.model.providers.worker_process import user_message_stream

        rs = getattr(self, "_steer_turn", None)
        client = self._terminal_capture_client
        if rs is None or rs.closed or client is None or not rs.echo or not text.strip():
            return False
        if self._turn_aborted():
            return False
        steer_uuid = str(uuid.uuid4())
        rs.add_steer(steer_uuid)
        try:
            await client.query(user_message_stream(steer_uuid, text))
        except BaseException as exc:  # noqa: BLE001 - a failed write falls back to the caller's queue
            rs.drop_steer(steer_uuid)
            logger.debug("claude_code: one-shot steer write failed (%r)", exc)
            return False
        return True

    def steer_from_thread(self, text: str, timeout: float) -> bool:
        """Run :meth:`_steer_write` on this turn's loop from another thread; False on any failure."""
        loop = self._terminal_capture_loop
        if loop is None or loop.is_closed():
            return False
        try:
            if asyncio.get_running_loop() is loop:
                return False
        except RuntimeError:
            pass
        try:
            fut = asyncio.run_coroutine_threadsafe(self._steer_write(text), loop)
        except RuntimeError:
            return False
        try:
            return bool(fut.result(timeout))
        except Exception:  # noqa: BLE001 - a late or failed steer is a refused steer
            fut.cancel()
            return False

    async def _handle_stream_message(self, msg: Any, st: _StreamState) -> None:
        """One SDK message of the worker stream (plan 1.2: the reader body shared by the one-shot
        ``WorkerSession`` loop and the persistent live turn). Kernel callbacks go through
        ``st.emit``: inline on the one-shot path, onto the waiting kernel thread on the live path."""
        mtype = type(msg).__name__
        stream_callback = st.stream_callback
        if mtype == "SystemMessage":
            if getattr(msg, "subtype", None) == "init" and isinstance(getattr(msg, "data", None), Mapping):
                try:
                    self.cli_init = _note_cli_init(msg.data)
                except Exception:  # noqa: BLE001 — version logging must never break the run
                    logger.debug("claude_code: init frame summary failed", exc_info=True)
        elif mtype == "StreamEvent":
            self._handle_reply_stream_event(msg, st)
        elif mtype == "AssistantMessage":
            content = list(getattr(msg, "content", None) or [])
            main_thread = not getattr(msg, "parent_tool_use_id", None)
            reply_blocks = [b for b in content if main_thread and _is_reply_tool_block(b)]
            if reply_blocks:
                content = [b for b in content if not any(b is r for r in reply_blocks)]
                for block in reply_blocks:
                    self._reconcile_reply_block(block, st)
            await self._precheck_assistant_tool_batch(content)
            for block in content:
                btype = type(block).__name__
                if btype == "TextBlock":
                    t = getattr(block, "text", "")
                    if t:
                        st.assistant_parts.append(t)
                        if stream_callback:

                            def _stream(t: str = t) -> None:
                                try:
                                    stream_callback(t)
                                except Exception:  # noqa: BLE001
                                    pass

                            st.emit(_stream)
                elif btype == "ThinkingBlock":
                    tt = getattr(block, "thinking", "")
                    if tt:
                        st.thinking_parts.append(tt)
                elif btype == "ToolUseBlock":
                    # Tool-call START. Record id->name so the later ToolResultBlock (which carries
                    # only the id) can be named; emit "starting" with the mcp__scigent_tools__ prefix stripped.
                    raw_name = getattr(block, "name", "") or ""
                    disp = raw_name.removeprefix(_MCP_TOOLS_PREFIX)
                    tuid = getattr(block, "id", "") or ""
                    if tuid and disp:
                        st.tool_names[tuid] = disp
                        st.tool_starts[tuid] = (st.tool_ordinal, time.perf_counter(), time.time())
                        self._assistant_tool_use_ids.add(tuid)
                        st.tool_ordinal += 1
                        if raw_name == "Read":
                            raw_args = getattr(block, "input", None)
                            read_args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                            st.builtin_tool_args[tuid] = read_args
                            if self._on_tool_invocation is not None:

                                def _invoked(disp: str = disp, read_args: dict[str, Any] = read_args) -> None:
                                    try:
                                        self._on_tool_invocation(disp, read_args)
                                    except Exception:
                                        self._capture_tool_result(disp, read_args, "", effective_ok=False)

                                st.emit(_invoked)
                    if disp:
                        st.progress(disp, "starting")
        elif mtype == "UserMessage":
            # Tool-call RESULT(s). The SDK delivers each tool_result inside a UserMessage; pair it
            # back to its start via tool_use_id and emit "done"/"error" (is_error is the 3-state
            # bool|None — only True is an error). content may be a bare str (not a list); iterating it
            # then yields single chars whose type name isn't "ToolResultBlock", so they skip harmlessly.
            for block in getattr(msg, "content", None) or []:
                if type(block).__name__ != "ToolResultBlock":
                    continue
                tuid = getattr(block, "tool_use_id", "") or ""
                if tuid and tuid in st.reply_tool_ids:
                    continue  # the StructuredOutput acknowledgement: not a tool result
                self._consume_assistant_tool_result(tuid)
                disp = st.tool_names.pop(tuid, "")
                if not disp:
                    continue  # unpaired (defensive) — no recorded name to show
                block_is_err = getattr(block, "is_error", None) is True
                tool_result_text: str | None = None
                payload_is_err = False
                try:
                    tool_result_text = _result_block_text(getattr(block, "content", None))
                    payload_is_err = tool_payload_failed(tool_result_text)
                except Exception:  # noqa: BLE001 — progress/capture is best-effort; never break the run
                    if self._on_tool_exec is not None:
                        logger.warning(
                            "tool_exec result preparation failed for tool %r; payload inference skipped",
                            disp,
                            exc_info=True,
                        )
                is_err = block_is_err or payload_is_err
                read_args = st.builtin_tool_args.pop(tuid, None)
                if read_args is not None:

                    def _captured(
                        disp: str = disp,
                        read_args: dict[str, Any] = read_args,
                        text: str = tool_result_text or "",
                        ok: bool = not is_err and tool_result_text is not None,
                    ) -> None:
                        self._capture_tool_result(disp, read_args, text, effective_ok=ok)

                    st.emit(_captured)
                st.progress(disp, "error" if is_err else "done")
                # LT2-1 (SOFT-1916): emit the structured execution record (best-effort).
                # SOFT-1972: a governance-DENIED tool_use_id gets NO tool_exec — it never executed
                # (the ToolResultBlock here is the SDK's synthetic denial), matching the api seam.
                # The ordinal it consumed at its ToolUseBlock is simply not emitted.
                start = st.tool_starts.pop(tuid, None)
                if (
                    self._on_tool_exec is not None
                    and start is not None
                    and tuid not in self._denied_tool_use_ids
                    and tool_result_text is not None
                ):
                    ended_at = time.time()
                    latency_ms_now = None
                    try:
                        latency_ms_now = int((time.perf_counter() - start[1]) * 1000)
                    except Exception:  # noqa: BLE001
                        latency_ms_now = None

                    def _exec(
                        disp: str = disp,
                        tuid: str = tuid,
                        start: tuple[int, float, float] = start,
                        is_err: bool = is_err,
                        text: str = tool_result_text,
                        ended_at: float = ended_at,
                        latency_ms: int | None = latency_ms_now,
                    ) -> None:
                        try:
                            # Prep is INSIDE the guard so ANY failure (record-building or the hook)
                            # degrades to a warning — matches the api seam's full-body best-effort.
                            ordinal, mono0, wall0 = start
                            preview = text[:200]
                            self._on_tool_exec(
                                tool_name=disp,
                                ok=not is_err,
                                latency_ms=latency_ms
                                if latency_ms is not None
                                else int((time.perf_counter() - mono0) * 1000),
                                ordinal=ordinal,
                                call_id=tuid,
                                started_at=wall0,
                                ended_at=ended_at,
                                error=(failure_detail(text) if is_err else None),
                                result_preview=(None if is_err else preview),
                            )
                        except Exception:  # noqa: BLE001 — tool_exec hook is best-effort; never break the run
                            logger.warning(
                                "on_tool_exec raised for tool %r; tool_exec capture skipped", disp, exc_info=True
                            )

                    st.emit(_exec)
        elif mtype == "ResultMessage":
            self.session_id = getattr(msg, "session_id", None)
            usage = _usage_from_result(msg)
            rt = getattr(msg, "result", None)
            if getattr(msg, "is_error", False) is True:
                # Usage governor backstop (plan B.1): a limit error that arrived with no warning first.
                from scigent.runtime import plan_usage

                plan_usage.record_limit_error(rt)  # never raises; ignores non-limit errors
            if st.results:
                # Plan §5: a later result of the same turn (it answered a steer). ``usage`` is per
                # result, so it adds up; cost and model_usage below are cumulative, so the last wins.
                st.usage = _sum_usage(st.usage, usage)
                if isinstance(rt, str) and rt:
                    st.result_text = f"{st.result_text}\n\n{rt}" if st.result_text else rt
            else:
                st.usage = usage
                if isinstance(rt, str) and rt:
                    st.result_text = rt
            st.results += 1
            envelope = parse_envelope(getattr(msg, "structured_output", None))
            if envelope is not None:
                st.envelopes.append(envelope.as_dict())
                st.reply_parts.append(envelope.msg)
            else:
                raw_structured = getattr(msg, "structured_output", None)
                if isinstance(raw_structured, Mapping):
                    st.structured_output = dict(raw_structured)
                if isinstance(rt, str) and rt.strip():
                    st.reply_parts.append(rt)
            # Streaming of the reply resets per result (a steer's answer streams afresh).
            st.reply_streamed_this_result = False
            st.reply_blocks.clear()
            st.terminal_reason = getattr(msg, "terminal_reason", None)
            raw_model_usage = getattr(msg, "model_usage", None)
            st.cumulative_model_usage = dict(raw_model_usage) if isinstance(raw_model_usage, Mapping) else None
            cost = getattr(msg, "total_cost_usd", None)
            if isinstance(cost, (int, float)) and cost > 0:
                # Do NOT read cost>0 as metered: the worker env never carries an API key
                # (subscription only). OAuth plans report an API-equivalent total_cost_usd
                # even though the call is not metered; it is kept for visibility only.
                st.cumulative_cost = float(cost)
        elif mtype == "RateLimitEvent":
            # Plan usage windows (spike S9): the numbers live only in rate_limit_info.raw, so the
            # store parses that; it feeds the desktop usage meter. Best effort, never breaks the run.
            try:
                from scigent.runtime import plan_usage

                plan_usage.record_event(msg)
            except Exception:  # noqa: BLE001
                logger.debug("claude_code: rate-limit event not recorded", exc_info=True)

    def _finish_stream(self, st: _StreamState) -> WorkerResult:
        """Consolidate one turn's stream into the WorkerResult (cost via the session ledger)."""
        if st.envelopes:
            # Ledger v2: the envelope's msg is the reply (ResultMessage.result is not, in schema mode).
            # A result of the same turn with a missing/invalid envelope keeps its raw text, in order.
            text = "\n\n".join(p for p in st.reply_parts if p.strip()).strip()
        else:
            text = (st.result_text or "".join(st.assistant_parts)).strip()
        turn_cost, turn_model_usage, usage = self._account_turn(
            cumulative_cost=st.cumulative_cost,
            cumulative_model_usage=st.cumulative_model_usage,
            usage=st.usage,
            terminal_reason=st.terminal_reason,
        )
        return WorkerResult(
            text=text,
            usage=usage,
            session_id=self.session_id,
            thinking="\n".join(st.thinking_parts) if st.thinking_parts else None,
            cost_usd=turn_cost,
            billing=st.billing,
            cumulative_cost_usd=st.cumulative_cost,
            model_usage=turn_model_usage or None,
            terminal_reason=st.terminal_reason,
            cli_init=self.cli_init,
            reply_envelopes=list(st.envelopes),
            structured_output=st.structured_output,
        )

    def _handle_reply_stream_event(self, msg: Any, st: _StreamState) -> None:
        """Stream the ``msg`` field of a main-thread ``StructuredOutput`` call as it arrives.

        Runs inside the live reader loop, so it stays cheap: it posts through ``st.emit`` only when
        ``msg`` characters were decoded. Subagent events (``parent_tool_use_id`` set) and every event
        other than the reply tool's ``input_json_delta`` are ignored (``text_delta`` is not used:
        text keeps streaming per ``TextBlock``).
        """
        if getattr(msg, "parent_tool_use_id", None):
            return
        event = getattr(msg, "event", None)
        if not isinstance(event, Mapping):
            return
        etype = event.get("type")
        if etype == "message_start":
            st.reply_blocks.clear()
            return
        if etype == "content_block_start":
            block = event.get("content_block")
            if (
                isinstance(block, Mapping)
                and block.get("type") == "tool_use"
                and block.get("name") == STRUCTURED_OUTPUT_TOOL
                and not st.reply_streamed_this_result
            ):
                index = event.get("index")
                if isinstance(index, int):
                    st.reply_blocks[index] = (str(block.get("id") or ""), MsgFieldExtractor())
            return
        if etype != "content_block_delta":
            return
        entry = st.reply_blocks.get(event.get("index"))  # type: ignore[arg-type]
        delta = event.get("delta")
        if entry is None or not isinstance(delta, Mapping) or delta.get("type") != "input_json_delta":
            return
        partial = delta.get("partial_json")
        if not isinstance(partial, str) or not partial:
            return
        tool_use_id, extractor = entry
        out = extractor.feed(partial)
        if not out:
            return
        st.reply_streamed_this_result = True
        if tool_use_id:
            st.reply_streamed[tool_use_id] = extractor.emitted
        self._emit_reply_text(out, st)

    def _reconcile_reply_block(self, block: Any, st: _StreamState) -> None:
        """A main-thread ``StructuredOutput`` ``ToolUseBlock``: not a tool call, the reply itself.

        Emits whatever part of ``input["msg"]`` the stream did not deliver (all of it when partial
        messages were unavailable). A retry within the same result, or a mismatch with what streamed,
        emits nothing more: the persisted transcript text replaces the live segment at turn end.
        """
        tool_use_id = getattr(block, "id", "") or ""
        if tool_use_id:
            st.reply_tool_ids.add(tool_use_id)
        raw_input = getattr(block, "input", None)
        full = raw_input.get("msg") if isinstance(raw_input, Mapping) else None
        if not isinstance(full, str):
            return
        seen = st.reply_streamed.get(tool_use_id, "") if tool_use_id else ""
        if not seen and st.reply_streamed_this_result:
            return  # another attempt of this result already streamed (schema retry)
        if not full.startswith(seen):
            return
        rest = full[len(seen) :]
        if not rest:
            return
        st.reply_streamed_this_result = True
        if tool_use_id:
            st.reply_streamed[tool_use_id] = full
        self._emit_reply_text(rest, st)

    @staticmethod
    def _emit_reply_text(text: str, st: _StreamState) -> None:
        stream_callback = st.stream_callback
        if not stream_callback or not text:
            return

        def _stream(t: str = text) -> None:
            try:
                stream_callback(t)
            except Exception:  # noqa: BLE001 - display must never break the run
                pass

        st.emit(_stream)

    def _account_turn(
        self,
        *,
        cumulative_cost: float,
        cumulative_model_usage: dict[str, Any] | None,
        usage: ProviderUsage,
        terminal_reason: str | None,
    ) -> tuple[float, dict[str, dict[str, float]], ProviderUsage]:
        """Plan 0.1: reduce the CLI's session-cumulative cost/model_usage to this turn's share.

        Returns ``(turn_cost, turn_model_usage, usage)``. ``usage`` is replaced by the
        ``model_usage`` delta when the result carried all-zero ``usage`` — what an interrupted turn
        reports (``terminal_reason`` ``aborted_streaming``/``aborted_tools``) even though tokens
        were spent. With no session id (no ResultMessage) nothing is recorded; the next turn's delta
        then includes this turn's spend, so nothing is lost.
        """
        if not self.session_id:
            return 0.0, {}, usage
        resume = getattr(self._options, "resume", None)
        snapshot_off = (getattr(self._options, "extra_args", None) or {}).get("system-prompt-snapshot") == "off"
        turn_cost, turn_model_usage, baseline_known = _SESSION_LEDGER.record_turn(
            sdk_session_id=self.session_id,
            resumed_from=resume,
            prompt_digest=self._prompt_digest,
            snapshot_off=snapshot_off,
            cumulative_cost_usd=cumulative_cost,
            cumulative_model_usage=cumulative_model_usage,
        )
        usage_is_zero = not (
            usage.input_tokens or usage.output_tokens or usage.cache_read_tokens or usage.cache_create_tokens
        )
        if usage_is_zero and turn_model_usage:
            usage = model_usage_to_provider_usage(turn_model_usage)
            if terminal_reason in _ABORTED_TERMINAL_REASONS:
                logger.debug("claude_code: interrupted turn (%s); usage from model_usage delta", terminal_reason)
        if not baseline_known and cumulative_cost > 0:
            # Resumed a session this process never accounted for: its cumulative figure includes
            # earlier turns. Price this turn from its own per-turn usage instead (main model only).
            pricing = get_model_pricing(wire_bare_model(str(getattr(self._options, "model", "") or "")))
            if any(pricing.values()):
                turn_cost = usage_to_usd(usage, pricing)
            # else: no rate table for the model; keep the cumulative figure (over- rather than
            # under-report).
            logger.warning(
                "claude_code: resumed SDK session %s has no cost baseline in this process; "
                "recording $%.6f for the turn (session cumulative $%.6f)",
                self.session_id,
                turn_cost,
                cumulative_cost,
            )
        offset = getattr(self, "_cost_offset", None)
        if offset is not None and turn_cost > 0:
            try:
                turn_cost -= float(offset(turn_cost))
            except Exception:  # noqa: BLE001 - an offset failure over-reports, never under-reports
                logger.warning("claude_code: in-host spend offset failed", exc_info=True)
        return turn_cost, turn_model_usage, usage

    def _reset_skill_batch(self) -> None:
        """Rotate the optional kernel-owned claim set without importing kernel types here."""
        reset = getattr(self._can_use_tool, "_scigent_reset_skill_batch", None)
        if callable(reset):
            reset()
        reset_tool_batches = getattr(self._can_use_tool, "_scigent_reset_tool_batches", None)
        if callable(reset_tool_batches):
            reset_tool_batches()

    async def _precheck_assistant_tool_batch(self, content: list[Any]) -> None:
        """Preflight all tool uses from one AssistantMessage before permissions can grant any."""

        precheck = getattr(self._can_use_tool, "_scigent_precheck_tool_batch", None)
        if not callable(precheck):
            return
        calls: list[tuple[str, str, dict[str, Any]]] = []
        for block in content:
            if type(block).__name__ != "ToolUseBlock":
                continue
            tool_use_id = getattr(block, "id", "") or ""
            raw_name = getattr(block, "name", "") or ""
            raw_args = getattr(block, "input", None)
            calls.append(
                (
                    tool_use_id,
                    raw_name,
                    dict(raw_args) if isinstance(raw_args, Mapping) else {},
                )
            )
        if calls:
            await precheck(calls)

    def _consume_assistant_tool_result(self, tool_use_id: str) -> None:
        """Rotate claims only after every call from the current assistant tool generation resolved."""
        if tool_use_id not in self._assistant_tool_use_ids:
            return
        self._assistant_tool_use_ids.discard(tool_use_id)
        # A missing result leaves this set non-empty and pins the batch for the rest of the run (deny direction).
        if not self._assistant_tool_use_ids:
            self._reset_skill_batch()

    async def _run_tool_on_behalf(self, name: str, args: dict[str, Any]) -> str:
        """Resolve ``name`` via registry_lookup, gate it through can_use_tool, execute, return result text.

        This is the execute-on-behalf mechanism (Task 0): the tool is NOT added to the worker's
        native allowlist; it runs kernel-side (here, via the injected callbacks) through the gate.

        RESOLUTION/GATE failures are signalled STRUCTURALLY by RAISING — no registry →
        ``LookupError``, tool not found → ``LookupError``, denied by the gate →
        ``PermissionError`` (raised AFTER the gate denies, BEFORE executing, so the func never
        runs), no executable impl → ``RuntimeError``. ``request_tool``'s handler catches the
        raise and surfaces ``is_error=True`` to the model. SUCCESS returns the tool's result text.

        NOTE (SOFT-2123): an *in-tool* failure does NOT raise here — the ``@bio_tool`` never-raise
        wrapper turns it into a structured ``{ok: false}`` string, which this method FORWARDS unchanged.
        Both the buffered inner event and ``request_tool``'s outer MCP response flag the complete payload
        as an error; resolution/gate failures still RAISE.

        k4 (SOFT-1721): this is the SECOND worker execution seam and mirrors the scigent_tools handler's
        cache/buffer sequence — resolve → gate → cache ``get`` (non-volatile, cache present, non-internal)
        → HIT: serve cached RAW result, skip execution, buffer ``cache_hit=True`` → MISS: execute, ``put``
        the RAW result (volatile off the resolved spec), buffer ``cache_hit=False``. ``expand_tool_result``
        bypasses get/put and is buffered ``internal=True``. On a tool exception a ``is_error=True`` event is
        buffered BEFORE re-raising (the raise-contract is preserved — request_tool's handler surfaces it),
        so obs1/k6 see the same event population as the MCP handler seam.
        """
        from scigent.model.providers.base import make_tool_event

        if self._registry_lookup is None:
            raise LookupError(f"request_tool: no registry available to resolve {name!r}")
        args = args or {}
        spec = next((s for s in self._registry_lookup(name) if getattr(s, "name", None) == name), None)
        if spec is None:
            raise LookupError(f"request_tool: no tool named {name!r} found")
        if self._can_use_tool is not None:
            # k4 (SOFT-1721): re-enter the gate on the underlying tool for governance, tagged on_behalf=True so
            # its audit skips the gate span — this call ALWAYS produces a tool_event, so drain spans it
            # post-return (no double-count). A deny still audits success=False → drain never sees it → the gate
            # spans it, keeping exactly one span per call.
            decision = await self._can_use_tool(name, args, None, on_behalf=True)
            if type(decision).__name__ == "PermissionResultDeny":
                raise PermissionError(f"request_tool: {name} denied: {getattr(decision, 'message', '')}")
        func = getattr(spec, "func", None)
        if func is None:
            # F-contested-C: the gate ALLOW above already suppressed its own span (on_behalf=True), so this
            # no-impl raise must append a tool_event or drain_worker_events reconstructs ZERO spans (breaking
            # the exactly-one-span invariant). Mirror the execution-exception path below: buffer an is_error
            # event BEFORE re-raising. internal/key aren't computed yet here → rely on their defaults.
            self.tool_events.append(
                make_tool_event(
                    name=name, args=args, result=f"request_tool: {name} has no executable implementation", is_error=True
                )
            )
            raise RuntimeError(f"request_tool: {name} has no executable implementation")

        # k4: expand_tool_result is the internal drill wire (k8) — never cached, buffered internal=True.
        # Folded via the flag (not a duplicated branch); today request_tool can't resolve it (fwd-looking).
        internal = name == _EXPAND_TOOL_NAME
        volatile = bool(getattr(spec, "volatile", False))
        cache = self._resolve_tool_cache()  # re-resolve per call — never a stale pinned handle (review)
        cache_active = (
            cache is not None
            and not volatile
            and not internal
            and not (self._tool_cache_bypass is not None and self._tool_cache_bypass(name, args))
        )
        key = ""  # the cache key; sourced from hit.key (hit) or execute_and_stub's return (miss) — no re-hash

        # SOFT-2073 × k4 (two-stage content guard): request_tool's SERVED result is the escalated tool's
        # output — untrusted external text. The escalated result is now SANITIZED ONCE at ingest, upstream
        # in execute_and_stub (Stage 1: sanitize+cap — the cache stores the sanitized raw), which hands back
        # the ingest ``findings`` + ``truncated`` so the serve can Stage-2 wrap WITHOUT re-sanitizing. This
        # seam therefore ENVELOPES ONCE (Stage 2 wrap only) — mirroring the api seam
        # (ScigentAgent._run_tool_on_behalf_api). C4#3: the served view is enveloped OUTERMOST, then that
        # enveloped text is BOTH event-recorded and returned (event stays 1:1 with what the worker receives —
        # live == recorded, matching the MCP handler seam). Scoped to a governed turn (can_use_tool present) —
        # the same governed-turn scoping as the api seam, and the only mode a production caller builds; an
        # ungoverned test call returns the served view raw (``_govern`` False).
        from scigent.kernel.content_guard import envelope
        from scigent.skills.index import consult_skill_for

        _govern = self._can_use_tool is not None
        # HP-6 (SOFT-2227): the escalated tool's own provenance key — this seam is how a specialist
        # reaches a foot-gun tool that isn't in its advertised set, so it must hint like the others.
        _data_class = getattr(spec, "data_class", None)

        if cache_active:
            try:
                hit = cache.get(name, args)  # get self-computes the key; a hit carries it as hit.key
            except Exception:  # noqa: BLE001 — a cache fault must never break a tool call; fall through
                hit = None
            if hit is not None:
                from scigent.tool_cache import serve_view

                # stub-live (SOFT-1717): serve the top stub, enveloped OUTERMOST. The cached entry is ALREADY
                # sanitized (Stage 1 ran at ingest in execute_and_stub), so the serve only Stage-2 wraps —
                # replaying the entry's own ingest ``guard_findings`` / ``guard_truncated`` into the envelope
                # (no re-sanitize). C4#3: the event records EXACTLY the served text the worker receives (the
                # enveloped stub) — "live == recorded", matching the MCP handler seam. The full sanitized raw
                # stays only in the cache (drillable via expand), and raw_len from the entry is the cheap size
                # handle obs1 needs for tokens_saved. No raw reconstruction on the hit path.
                stub = serve_view(cache, hit, self._authoritative_session_id or "")
                served = (
                    envelope(
                        stub,
                        source=name,
                        findings=getattr(hit, "guard_findings", ()),
                        truncated=getattr(hit, "guard_truncated", False),
                        # HP-6: a cache entry is an effective success by construction (the put gate
                        # never stores an {ok:false}), so the data_class alone gates the advisory.
                        consult_skill=consult_skill_for(_data_class),
                    )
                    if _govern
                    else stub
                )
                self.tool_events.append(
                    make_tool_event(
                        name=name,
                        args=args,
                        result=served,
                        key=hit.key,
                        raw_len=getattr(hit, "raw_len", 0),
                        cache_hit=True,
                        cache_active=cache_active,
                    )
                )
                return served

        try:
            # k4 #1: execute + cache-put + stub-render on ONE worker thread (execution was already offloaded
            # — same single hop) via the SHARED seam helper. stub-live (SOFT-1717): the worker gets the TOP
            # STUB; the raw is cached. (SOFT-2073: the served view is guarded at the return below.)
            from scigent.bio_tools.mcp_server import execute_and_stub, is_error_payload
            from scigent.kernel.content_guard import DEFAULT_MAX_RESULT_SIZE_CHARS

            # F8: cap the RAW at the tool's per-tool result-size limit AT SOURCE, exactly like the MCP handler,
            # so the cache + all k8 drills inherit the cap. Explicit None-check (NOT ``or``): a manifest may set
            # 0 to DISABLE the cap. getattr default handles a spec lacking the attr → module DEFAULT (an internal
            # expand_tool_result has no spec cap, but internal calls never reach execute_and_stub here anyway).
            max_chars = (
                spec.max_result_size_chars
                if getattr(spec, "max_result_size_chars", None) is not None
                else DEFAULT_MAX_RESULT_SIZE_CHARS
            )
            # SOFT-2073 (two-stage): execute_and_stub SANITIZES the raw ONCE at ingest (Stage 1: the cache
            # stores the sanitized text) and returns the ingest ``findings`` + ``truncated`` so this serve
            # can Stage-2 wrap without re-sanitizing. SOFT-2148: thread the authoritative sid so this SECOND
            # dispatch site binds the active-session scope exactly like the advertised-tool handler (request_tool
            # escalations run web_fetch, which reads the session-scoped guard). ``payload_ok``
            # also keeps the buffered inner event truthful when a never-raise tool returns ``{ok:false}``.
            text, served, key, findings, truncated, _payload_ok = await asyncio.to_thread(
                execute_and_stub,
                func,
                args,
                name,
                cache if cache_active else None,
                volatile,
                max_chars=max_chars,
                session_id=self._authoritative_session_id,
                active_agent_id=self._active_agent_id,
                on_invocation=self._on_tool_invocation,
                on_result_capture=self._capture_tool_result,
            )
        except Exception as exc:  # noqa: BLE001 — buffer an is_error event (symmetry with the MCP handler), then re-raise
            self.tool_events.append(
                make_tool_event(name=name, args=args, result=repr(exc), key=key, is_error=True, internal=internal)
            )
            raise
        # MISS: envelope the served view (the served stub, or the raw for a volatile tool) OUTERMOST — Stage 2
        # ONLY (the raw was sanitized at ingest above), replaying execute_and_stub's ingest ``findings`` /
        # ``truncated`` into the envelope. C4#3: the event records EXACTLY the served text the worker receives
        # (the enveloped view) — "live == recorded", matching the MCP handler seam. raw_len is the just-put
        # raw's length (unused while cache_hit=False, but kept accurate).
        # HP-6 (SOFT-2227): ``_payload_ok`` finally earns its keep — the provenance advisory needs
        # EFFECTIVE success, so a soft {ok:false} is enveloped but never advertises a playbook.
        guarded = (
            envelope(
                served,
                source=name,
                findings=findings,
                truncated=truncated,
                # ``_payload_ok`` alone is not enough: a STRING-encoded {"ok": false} reads opaque-True
                # (and request_tool returns a string), so pair it with is_error_payload — the same
                # two-reader gate the cache put uses.
                consult_skill=(
                    consult_skill_for(_data_class) if (_payload_ok and not is_error_payload(text)) else None
                ),
            )
            if _govern
            else served
        )
        self.tool_events.append(
            make_tool_event(
                name=name,
                args=args,
                result=guarded,
                key=key,
                raw_len=len(text),
                cache_hit=False,
                internal=internal,
                cache_active=cache_active,
                is_error=not _payload_ok,
            )
        )
        return guarded

    def sub_call_progress(self, name: str, status: str) -> None:
        """``batch``'s live-progress callback (``DispatchContext.tool_progress``): one beat of a batched
        call, through the running turn's stream state exactly as the stream's own tool calls report.
        No turn running: nothing to show, dropped."""
        st = self._stream_state
        if st is not None:
            st.progress(name, status)

    async def decide_as_direct(self, name: str, args: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
        """The permission decision a DIRECT call of scigent tool ``name`` gets on this turn, for a call
        that reaches the tool server without its own CLI permission request (``batch``).

        Same order and objects as :meth:`_gate_recording_denials` + the raw gate: a stopped turn runs
        no tool; no gate wired means scigent tools are auto-allowed (as the CLI allowlist does then);
        otherwise the turn's ``can_use_tool`` (gate layers, permission broker incl. user asks and the
        ancestor walk, autonomy mode) decides on the MCP-prefixed name, tagged ``on_behalf`` because
        the call's own ToolEvent carries its span (as ``request_tool``'s re-entry). A denial signals
        the terminal capture like a direct denial. Returns ``(deny_reason_or_None, effective_args)``;
        a broker ``updated_input`` replaces the arguments, as the CLI would."""
        bare = name.removeprefix(_MCP_TOOLS_PREFIX)
        args = dict(args or {})
        if self._turn_aborted():
            return _TURN_STOPPED_DENIAL, args
        if self._can_use_tool is None:
            return None, args
        decision = await self._can_use_tool(f"{_MCP_TOOLS_PREFIX}{bare}", args, None, on_behalf=True)
        if type(decision).__name__ == "PermissionResultDeny":
            message = getattr(decision, "message", "") or "tool denied"
            self._capture_tool_result(bare, args, message, effective_ok=False)
            return message, args
        updated = getattr(decision, "updated_input", None)
        return None, dict(updated) if isinstance(updated, Mapping) else args

    def _gate_recording_denials(self, gate: Callable[..., Any] | None) -> Callable[..., Any] | None:
        """Wrap ``gate`` so a governance denial records its ``tool_use_id`` for the tool_exec skip.

        SOFT-1972: the SDK surfaces a ``can_use_tool`` ``PermissionResultDeny`` as a synthetic
        ``ToolResultBlock(is_error=True)`` in the stream, which ``_run_async`` would otherwise pair and
        emit a spurious ``tool_exec`` for — a tool that never executed. We record the denied call's
        ``context.tool_use_id`` (populated at deny time, and equal to that block's ``tool_use_id``) into
        ``self._denied_tool_use_ids`` so the emit loop skips it — matching the api seam (denied -> no
        tool_exec).

        The wrapper is **verdict-transparent and fail-closed**: it returns the gate's decision UNCHANGED
        and does NOT catch exceptions (a gate raise propagates exactly as the raw gate's would). On denial
        it records the id and signals the optional terminal-result callback so a host stored-read turn can
        interrupt before another model pass; neither side effect can alter the enforcement outcome.
        ``self._can_use_tool`` stays RAW for ``_run_tool_on_behalf`` (the execute-on-behalf path attributes
        its denial to ``request_tool``, which DID run, and passes no SDK ``tool_use_id``).
        """
        if gate is None:
            return None  # ungated path unchanged (no wrapper)

        async def _recording_gate(tool_name: str, tool_input: Any, context: Any) -> Any:
            if self._turn_aborted():
                # MD-1: a stopped / timed-out turn runs no further tools, whatever the gate says.
                from claude_agent_sdk import PermissionResultDeny

                tuid = getattr(context, "tool_use_id", None)
                if tuid:
                    self._denied_tool_use_ids.add(tuid)
                return PermissionResultDeny(message=_TURN_STOPPED_DENIAL, interrupt=True)
            decision = await gate(tool_name, tool_input, context)
            # String-name check (not isinstance) is deliberate — matches _run_tool_on_behalf's sibling
            # check and keeps this module's SDK import lazy/guarded (it must import without claude_agent_sdk).
            # A PermissionResultDeny subclass would be missed, but the sole gate factory returns the concrete
            # class and the miss is telemetry-only (enforcement is unaffected — the Deny is returned unchanged).
            if type(decision).__name__ == "PermissionResultDeny":
                tuid = getattr(context, "tool_use_id", None)
                if tuid:
                    self._denied_tool_use_ids.add(tuid)
                else:
                    # The SDK guarantees a non-empty tool_use_id at deny time; if that ever changes we
                    # can't correlate the skip, so the denial's synthetic ToolResultBlock would emit a
                    # spurious tool_exec. Log it so the regression is greppable, not silent (telemetry-only —
                    # enforcement is unaffected: the Deny below is still returned to the SDK unchanged).
                    logger.warning(
                        "can_use_tool denied %r but context carried no tool_use_id; tool_exec suppression "
                        "will not engage (a spurious tool_exec may be emitted)",
                        tool_name,
                    )
                # Signal capture authority even though no tool body ran. The shared
                # capture seam consumes recoverable pre-execution gaps without an SDK
                # interrupt; terminal gaps still interrupt before another model pass.
                denied_args = dict(tool_input) if isinstance(tool_input, Mapping) else {}
                self._capture_tool_result(
                    tool_name.removeprefix(_MCP_TOOLS_PREFIX),
                    denied_args,
                    getattr(decision, "message", "") or "tool denied",
                    effective_ok=False,
                )
            return decision

        return _recording_gate

    def _with_session_wiring(self, options: Any) -> Any:
        """Augment the provider-built options with the seeded scigent_tools server + the gate.

        registry_lookup is None -> no meta-tools (4a behaviour). When registry_lookup is set,
        build the (find_tools, request_tool) meta-tools and pass them to the server as
        extra_tools so the worker can discover + execute-on-behalf (4b). Always set
        options.mcp_servers and options.can_use_tool (the latter via the SOFT-1972 denial-recording
        wrapper; ``None`` stays ``None`` when ungated).

        Allowlist vs gate (SOFT-1286): the Claude Code permission flow resolves an
        ``allowed_tools`` match BEFORE it ever consults ``can_use_tool`` (the gate is the
        last resort). So auto-allowlisting ``mcp__scigent_tools__*`` would silently bypass the
        soul/reviewer gate for EVERY scigent_tools call. We therefore add that wildcard ONLY
        when no gate is wired (``can_use_tool is None``) — an ungated fallback so the tools
        stay callable. When a gate IS wired (the production path) we deliberately leave the
        wildcard OFF so the SDK routes every scigent_tools call through ``can_use_tool``.
        Verified live (claude-agent-sdk 0.2.88): with the wildcard the gate is never
        consulted; without it, it is. Mutate + return options (freshly built per send()).
        """
        extra_tools = None
        if self._registry_lookup is not None:
            from scigent.bio_tools.mcp_server import make_meta_tools

            find_tools, request_tool = make_meta_tools(self._registry_lookup, self._run_tool_on_behalf)
            extra_tools = [find_tools, request_tool]
        # k8 (SOFT-1725): append the strictly-internal expand_tool_result hot wire to extra_tools BEFORE
        # the server is built. No manifest/registry entry — the kernel's on_expand callback backs it directly.
        if self._on_expand is not None:
            from scigent.bio_tools.mcp_server import _make_expand_tool

            # Thread the shared tool_events buffer so each drill appends an internal=True ToolEvent → the
            # kernel's drain reconstructs its span (tokens_revealed) uniformly with every other worker tool.
            extra_tools = (extra_tools or []) + [_make_expand_tool(self._on_expand, tool_events=self.tool_events)]
        # k4: thread the per-partition cache + the SHARED tool_events buffer to the scigent_tools handlers so
        # worker-run tool calls dedup + append (in execution order) to the same list _run_tool_on_behalf uses.
        # SOFT-2148: forward the authoritative sid so the bio_tool handlers bind the active-session scope.
        options.mcp_servers = _build_mcp_servers(
            self._tool_specs,
            extra_tools=extra_tools,
            authoritative_session_id=self._authoritative_session_id,
            active_agent_id=self._active_agent_id,
            tool_cache=self._tool_cache,
            tool_cache_resolver=self._tool_cache_resolver,
            tool_events=self.tool_events,
            on_tool_invocation=self._on_tool_invocation,
            on_tool_result_capture=self._capture_tool_result,
            tool_cache_bypass=self._tool_cache_bypass,
            decide_tool=self.decide_as_direct,
            tool_progress=self.sub_call_progress,
        )
        allowed = list(getattr(options, "allowed_tools", None) or [])
        # Only auto-allow scigent_tools when UNGATED; a wired gate must govern them (SOFT-1286).
        if self._can_use_tool is None and "mcp__scigent_tools__*" not in allowed:
            allowed.append("mcp__scigent_tools__*")
        # k8 (SOFT-1725): the expand wire is an INTERNAL wire — it only reveals data the worker already
        # had, so it is not subject to governance. Allowlist that ONE exact tool name (NOT the
        # mcp__scigent_tools__* wildcard, which would wrongly bypass the gate for every tool) so the SDK's
        # permission flow resolves it before ever consulting can_use_tool, keeping it callable even when
        # a gate is wired.
        if self._on_expand is not None:
            from scigent.bio_tools.mcp_server import SERVER_NAME
            from scigent.tool_cache import TOOL_NAME

            expand_name = f"mcp__{SERVER_NAME}__{TOOL_NAME}"
            if expand_name not in allowed:
                allowed.append(expand_name)
        options.allowed_tools = allowed
        # SOFT-1972: install the denial-recording wrapper (verdict-transparent; None stays None when ungated).
        options.can_use_tool = self._gate_recording_denials(self._can_use_tool)
        return options


# ---------------------------------------------------------------------------------------------
# Persistent live path helpers (plan 1.2-1.5 / 2.3, WAVE2 §5.A; SCIGENT_PERSISTENT_SESSIONS)
# ---------------------------------------------------------------------------------------------

#: Live-path wiring per session key (bounded; rebuilt when the advertised surface changes).
_WIRING: OrderedDict[str, _LiveWiring] = OrderedDict()
_WIRING_LOCK = threading.Lock()
_WIRING_MAX = 512

#: Q-11 host agent definitions: ``fn(host_session_id) -> {name: AgentDefinitionSpec}``.
_HOST_AGENTS_FACTORY: Callable[[str], Mapping[str, Any]] | None = None


def register_host_agents_factory(factory: Callable[[str], Mapping[str, Any]] | None) -> None:
    """Install the Q-11 per-persona definition source (``agent_defs.host_agent_definitions`` bound
    to the gateway's config/user/project/access). Consulted only when
    ``fanout.in_host_single_enabled()``; ``None`` (the default) registers no agents."""
    global _HOST_AGENTS_FACTORY
    _HOST_AGENTS_FACTORY = factory


#: Q-11 per-host cache: ``host_session_id -> (definitions, child ToolSpecs)``. Prompt bodies are a
#: snapshot taken when the host process spawns (WAVE2 §6.3 / OQ-3), so the definitions are rebuilt
#: only while no process is connected (``refresh``); every other turn reuses them (stable fingerprint,
#: and no per-turn memory/skills gathering for every persona).
_IN_HOST_CACHE: OrderedDict[str, tuple[dict[str, Any], tuple[Any, ...]]] = OrderedDict()
_IN_HOST_CACHE_MAX = 256


def _default_host_agents(host_session_id: str, parent_tools: Sequence[Any]) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """The production Q-11 definition source: ``agent_defs.host_agent_definitions`` for the host's
    owner partition, plus the ToolSpecs those children are scoped to (resolved exactly as the legacy
    rail resolves them, ``spawn._resolve_child_scope``). The host's ``scigent_tools`` server must
    serve those specs: an in-process server cannot travel inside an AgentDefinition (S1)."""
    from scigent.config import ScigentConfig
    from scigent.delegation import agent_defs
    from scigent.delegation.spawn import _resolve_child_scope
    from scigent.profile.role import resolve_access_context
    from scigent.state.db import get_state_db

    config = ScigentConfig.from_env()
    state_db = get_state_db(config)
    row = state_db.get_session(host_session_id) or {}
    user_id_int = row.get("user_id") if isinstance(row.get("user_id"), int) else None
    specs = agent_defs.host_agent_definitions(
        config=config,
        host_session_id=host_session_id,
        user_id_int=user_id_int,
        project_id=None,
        access=resolve_access_context(config),
        state_db=state_db,
        parent_tools=list(parent_tools),
    )
    child_specs: dict[str, Any] = {}
    for spec in specs.values():
        persona = str(spec.extra.get("persona") or "")
        scope = _resolve_child_scope(
            persona="" if persona == agent_defs.ADHOC_AGENT_ID else persona,
            tool_allowlist="",
            parent_tools=list(parent_tools),
            config=config,
        )
        for tool_spec in scope.get("child_tools") or ():
            child_specs.setdefault(str(tool_spec.name), tool_spec)
    return specs, tuple(child_specs.values())


def _in_host_definitions(
    host_session_id: str, parent_tools: Sequence[Any], *, refresh: bool
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """The host's Q-11 definitions and child ToolSpecs (cached per host; see ``_IN_HOST_CACHE``). A
    registered factory (:func:`register_host_agents_factory`) replaces the default source; its
    children are served only the host's own tools."""
    if not refresh:
        with _WIRING_LOCK:
            cached = _IN_HOST_CACHE.get(host_session_id)
        if cached is not None:
            return cached
    if _HOST_AGENTS_FACTORY is not None:
        built: tuple[dict[str, Any], tuple[Any, ...]] = (dict(_HOST_AGENTS_FACTORY(host_session_id) or {}), ())
    else:
        built = _default_host_agents(host_session_id, parent_tools)
    with _WIRING_LOCK:
        _IN_HOST_CACHE[host_session_id] = built
        _IN_HOST_CACHE.move_to_end(host_session_id)
        while len(_IN_HOST_CACHE) > _IN_HOST_CACHE_MAX:
            _IN_HOST_CACHE.popitem(last=False)
    return built


def _apply_in_host_options(
    options: Any,
    capability: Any,
    host_session_id: str,
    *,
    parent_tools: Sequence[Any] = (),
    refresh: bool = True,
) -> tuple[frozenset[str] | None, list[str], tuple[Any, ...]]:
    """Q-11 host options (WAVE2 §5.A last row): ``agents`` = one definition per persona, ``tools`` =
    host builtins + ``Agent`` + the persona builtins, ``Agent``/persona builtins out of
    ``disallowed_tools`` and the S3b subagent cap in the env. Returns ``(host_builtins, digests,
    child_specs)``: the host's own builtin set for the PreToolUse main-thread check (``None`` when
    nothing was widened), the agents' structural digests for the fingerprint, and the in-host
    children's ToolSpecs the host's server must also serve. Flags off: ``(None, [], ())``."""
    from scigent.delegation import fanout

    if not fanout.in_host_single_enabled():
        return None, [], ()
    try:
        specs, child_specs = _in_host_definitions(host_session_id, parent_tools, refresh=refresh)
    except Exception:  # noqa: BLE001 - Q-11 must never break a host turn; the legacy rail remains
        logger.warning("claude_code: host agent definitions failed; in-host delegates off", exc_info=True)
        return None, [], ()
    if not specs:
        return None, [], ()
    from scigent.config import ScigentConfig

    host_builtins = frozenset(getattr(capability, "builtins", None) or ())
    persona_builtins = {t for spec in specs.values() for t in (getattr(spec, "tools", None) or ()) if "__" not in t}
    persona_builtins.discard("Agent")
    options.agents = {name: spec.to_sdk() for name, spec in specs.items()}
    options.tools = sorted(set(options.tools or ()) | {"Agent"} | persona_builtins)
    options.disallowed_tools = sorted(
        t for t in (options.disallowed_tools or ()) if t != "Agent" and t not in persona_builtins
    )
    options.env = {
        **(options.env or {}),
        "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": str(ScigentConfig.from_env().max_background_delegates),
    }
    digests = sorted(f"{name}={getattr(spec, 'structural_digest', '') or ''}" for name, spec in specs.items())
    return host_builtins, digests, child_specs


def _live_dispatch_context(binding: Any, tool_use_id: str | None) -> Any:
    """The host turn's ``DispatchContext`` (WAVE2 §3.1): every per-turn handle the one-shot path
    captured at build time, taken from the turn's :class:`WorkerSession`, run in the turn's Context."""
    from scigent.bio_tools.dispatch_binding import DispatchContext

    ws: WorkerSession = binding.scratch["ws"]
    return DispatchContext(
        session_id=ws._authoritative_session_id or "",
        active_agent_id=ws._active_agent_id or "",
        tool_use_id=tool_use_id,
        allowed_tools=None,
        tool_cache_resolver=ws._resolve_tool_cache,
        tool_events=ws.tool_events,
        on_tool_invocation=ws._on_tool_invocation,
        on_tool_result_capture=ws._capture_tool_result,
        tool_cache_bypass=ws._tool_cache_bypass,
        registry_lookup=ws._registry_lookup,
        run_tool_on_behalf=ws._run_tool_on_behalf,
        on_expand=ws._on_expand,
        ctx=binding.ctx,
        decide_tool=ws.decide_as_direct,
        tool_progress=ws.sub_call_progress,
    )


def _live_dispatch_resolver(
    session_key: str, *, child_only: frozenset[str] = frozenset()
) -> Callable[[str | None, str], Any]:
    """The connect-time ``dispatch_resolver`` of a live session's scigent_tools server (S1).

    T -> an in-host child's context when the Q-11 router owns T; else T -> the generation-stamped
    turn binding -> that turn's context. Unknown T, a stale or interrupted turn, a ``deny_all_tools``
    turn or any error -> ``None`` (refused, nothing executed; WAVE2 I2, no ordering fallback)."""

    async def _resolve(tool_use_id: str | None, tool_name: str) -> Any:
        from scigent.model.providers import worker_process as wp

        if not tool_use_id:
            return None
        mgr = wp.current_manager()
        live = mgr.get(session_key) if mgr is not None else None
        if live is None:
            return None
        router = live.agent_router
        if router is not None:
            child = router.resolve_dispatch(tool_use_id, tool_name)
            if child is not None:
                return child
        owns = getattr(router, "owns_tool_use", None) if router is not None else None
        is_router_call = getattr(live, "is_router_tool_use", None)
        if (callable(is_router_call) and is_router_call(tool_use_id)) or (callable(owns) and owns(tool_use_id)):
            # Q-11: an in-host subagent's call whose child resolve failed (forgotten, stopped, an
            # evicted verdict): refused, never re-attributed to the host turn (fail closed, WAVE2 I2).
            return None
        if tool_name in child_only:
            return None  # Q-11: served for in-host children only, never to the host's own turn
        binding = await live.resolve_binding(tool_use_id)
        if binding is None or binding.deny_all_tools or "ws" not in binding.scratch:
            return None
        ctx = _live_dispatch_context(binding, tool_use_id)
        if child_only and dataclasses.is_dataclass(ctx):
            # Q-11: the host's own calls never reach the in-host children's tools, by name (above)
            # and, for a ``batch`` call that names them, by the context's scope.
            ctx = dataclasses.replace(ctx, denied_tools=child_only)
        return ctx

    return _resolve


class _LiveInterrupter:
    """``WorkerSession``'s terminal-capture interrupt target on the live path: interrupts the live
    turn (draining state + fail-closed late callbacks), never the bare client."""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def interrupt(self) -> None:
        await self._session.interrupt()


class _LiveWiring:
    """The scigent_tools MCP server of one live session, built once at connect (plan 1.2) with a
    per-call ``dispatch_resolver`` instead of build-time capture."""

    def __init__(
        self,
        session_key: str,
        *,
        tool_specs: list[Any],
        authoritative_session_id: str,
        active_agent_id: str,
        with_meta: bool,
        with_expand: bool,
        child_specs: Sequence[Any] = (),
    ) -> None:
        from scigent.bio_tools.mcp_server import (
            SERVER_NAME,
            _make_expand_tool,
            bio_tools_to_sdk_tools,
            make_meta_tools,
        )

        # Q-11: the in-host children's scoped tools the host does not advertise itself are served by
        # the same server (S1: one top-level server), but only ever to a router-owned call.
        host_names = {str(getattr(s, "name", "")) for s in tool_specs}
        extra = [s for s in child_specs if str(getattr(s, "name", "")) not in host_names]
        self.child_only: frozenset[str] = frozenset(str(s.name) for s in extra)
        self.child_only_mcp: frozenset[str] = frozenset(f"mcp__{SERVER_NAME}__{n}" for n in self.child_only)
        resolver = _live_dispatch_resolver(session_key, child_only=self.child_only)
        tools = bio_tools_to_sdk_tools(
            [*tool_specs, *extra],
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
            dispatch_resolver=resolver,
        )
        if with_meta:
            tools += list(make_meta_tools(None, None, dispatch_resolver=resolver))
        if with_expand:
            tools.append(_make_expand_tool(None, dispatch_resolver=resolver))
        self.tool_names = sorted(t.name for t in tools)
        self.servers: dict[str, Any] = {}
        if tools:
            from claude_agent_sdk import create_sdk_mcp_server

            self.servers = {SERVER_NAME: create_sdk_mcp_server(name=SERVER_NAME, tools=tools)}


def _live_wiring(session_key: str, *, refresh: bool = False, **kwargs: Any) -> _LiveWiring:
    """The session's connect-time wiring. ``refresh`` (no process connected yet) always rebuilds it:
    the server's tools close over THIS turn's ToolSpec callables, and a cached server from an
    earlier process (same session key, same tool names, e.g. an agent rebuilt after eviction)
    would otherwise dispatch into stale callables. A connected process keeps its server."""
    tool_specs = kwargs["tool_specs"]
    key = repr(
        (
            sorted(str(getattr(s, "name", "")) for s in tool_specs),
            sorted(str(getattr(s, "name", "")) for s in kwargs.get("child_specs") or ()),
            kwargs["authoritative_session_id"],
            kwargs["active_agent_id"],
            kwargs["with_meta"],
            kwargs["with_expand"],
        )
    )
    with _WIRING_LOCK:
        cached = None if refresh else _WIRING.get(session_key)
        if cached is not None and getattr(cached, "_key", None) == key:
            _WIRING.move_to_end(session_key)
            return cached
    wiring = _LiveWiring(session_key, **kwargs)
    wiring._key = key  # type: ignore[attr-defined]
    with _WIRING_LOCK:
        _WIRING[session_key] = wiring
        _WIRING.move_to_end(session_key)
        while len(_WIRING) > _WIRING_MAX:
            _WIRING.popitem(last=False)
    return wiring


def _take_user_resume(session_key: str, workdir: str | None) -> str | None:
    """Q-8: the CLI session id the user asked to reattach after a restart, if its transcript passes
    the integrity check (the main chain parses, no unanswered tool call, no re-dispatch hazard).
    On a mismatch the session reseeds instead (plan §7.1 Q-8)."""
    from scigent.model.providers import worker_process as wp

    sdk_sid = wp.take_user_resume(session_key)
    if not sdk_sid:
        return None
    try:
        from scigent.model.providers.worker_env import build_claude_worker_env
        from scigent.sessions.fork import (
            dangling_tool_uses,
            locate_session_file,
            read_chain_entries,
            redispatch_hazards,
        )

        config_dir = build_claude_worker_env().get("CLAUDE_CONFIG_DIR") or None
        path = locate_session_file(sdk_sid, directory=workdir, config_dir=config_dir)
        entries = read_chain_entries(path)
        if not entries or dangling_tool_uses(entries) or redispatch_hazards(entries):
            raise ValueError("transcript is not at a clean turn boundary")
    except Exception as exc:  # noqa: BLE001 - any doubt reseeds (never a half-consistent resume)
        logger.info("claude_code: user resume of %s rejected (%s); reseeding", session_key, exc)
        return None
    return sdk_sid


def _record_host_cli_wake(session_key: str, live: Any, model: str, message: Any) -> None:
    """S11 / WAVE2 §6.4: a CLI-initiated main-thread turn on a Q-11 host (a background child's task
    notification while the host was idle). Advance the session ledger's cumulative baseline (so the
    next user turn's delta excludes it) and book ``delta - in-host children finalized meanwhile`` under
    the host as ``role='host_cli_wake'`` (direct spend). Runs off the loop; never raises."""
    try:
        sdk_sid = getattr(message, "session_id", None)
        cumulative = getattr(message, "total_cost_usd", None)
        if not sdk_sid or cumulative is None:
            return
        delta, _usage, _known = _SESSION_LEDGER.record_turn(
            sdk_session_id=str(sdk_sid),
            resumed_from=None,
            prompt_digest=None,
            snapshot_off=False,
            cumulative_cost_usd=float(cumulative),
            cumulative_model_usage=getattr(message, "model_usage", None),
        )
        usd = max(0.0, float(delta) - float(live.consume_in_host_spend(max(0.0, float(delta)))))
        if usd <= 0:
            return
        from scigent.state.db import get_state_db

        get_state_db().log_cost(
            session_id=session_key,
            turn_id=None,
            provider="claude_code",
            role="host_cli_wake",
            model=model or "-",
            usd=usd,
        )
    except Exception:  # noqa: BLE001 - cost bookkeeping must never break the host reader
        logger.warning("claude_code: host_cli_wake cost for %s failed", session_key, exc_info=True)


def _acquire_oneshot_permit(enabled: bool | None = None) -> Any:
    """Plan 2.3: the ephemeral weight ``E`` for a one-shot CLI process when the capacity manager is
    on. ``None`` when it is off, and inside a legacy delegated child (its run holds the child's
    ``legacy_child`` permit: ``worker_process.HOLDS_CHILD_PERMIT``). Under red pressure this waits in
    the semaphore queue; it is never rerouted.

    ``enabled``: the router's ``config.capacity_manager`` (``extra["capacity_manager"]``), the same
    source the legacy-child wrapper reads; ``None`` (a direct provider caller) reads the env."""
    from scigent.config import _strict_bool_env
    from scigent.model.providers.worker_process import HOLDS_CHILD_PERMIT

    if enabled is None:
        enabled = _strict_bool_env("SCIGENT_CAPACITY_MANAGER", False)
    if not enabled or HOLDS_CHILD_PERMIT.get():
        return None
    from scigent.runtime.capacity import get_capacity_manager

    cap = get_capacity_manager()
    return cap.semaphore.acquire(cap.ephemeral_weight_mb(), kind="oneshot", label="claude_code")


def _is_reply_tool_block(block: Any) -> bool:
    """True for the CLI's ``StructuredOutput`` tool-use block (the reply envelope, not a tool call)."""
    return type(block).__name__ == "ToolUseBlock" and getattr(block, "name", None) == STRUCTURED_OUTPUT_TOOL


def _supports_extended_context(bare: str) -> bool:
    """Whether the 1M-context window (the ``[1m]`` wire suffix) applies to this bare model.

    A model-family check inside this provider's own vocabulary: Haiku models have no 1M window, so
    they never get the suffix (the CLI would reject or mis-size the model) nor the extended window.
    The ``default`` alias names no family (the plan picks it), so it never claims the 1M window either.
    """
    lowered = bare.strip().lower()
    return bool(lowered) and "haiku" not in lowered and lowered != "default"


def _cli_model(model: str) -> str:
    """The ``--model`` value for the Claude Code CLI.

    The ``[1m]`` suffix passes through when the model asked for it (``wire_model`` adds it when
    ``enable_1m_context`` is on) and :func:`_supports_extended_context` allows it, so the CLI really
    runs at 1M; any other bracketed suffix, or ``[1m]`` on a model without the 1M window, is dropped.
    """
    bare = wire_bare_model(model)
    if model.strip().lower().endswith("[1m]") and _supports_extended_context(bare):
        return f"{bare}[1m]"
    return bare
