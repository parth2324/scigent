"""ScigentAgent — the kernel loop.

Implements the L1 spec from ``agent-arch-main/scigent-arch/level1/level1_taraagent.md``.
Phases:

1. **INIT**: take handles to Lifecycle (state_db, memory, reasoning, profile,
   credentials) and Context (skills, tools, agents registries) and Model
   (router). The kernel does not own any of this state.
2. **SYS_PROMPT**: 10-layer assembly, cached per session, rebuilt only on
   compression boundary.
3. **RUN_CONV**: sanitize → build/load prompt → preflight (skipped MVP) → kernel
   loop → persist → return ResultDict.
4. **KERNEL**: while budget > 0 → intent dispatch → tool retrieval → pre-gate →
   LLM call → tool dispatch → post-gate → loop.
5. **PERSIST**: append messages with cursor flush, log cost, flush traces.

MVP status (documented inline): streaming, basic compression (summarise-middle),
bg_review (findings extraction), and a single-pass LLM review gate are WIRED.
Remaining MVP shortcuts: compression does not yet rotate the session (no
``parent_session_id`` linkage / snapshot rebuild); bg_review extracts findings
only (no skill-draft synthesis — Plan 02 Task 2.18); the review gate is single-pass
(no worker⇄reviewer revise loop); the ``delegate_task`` primitive + depth cap exist,
but parent context is published only in ``_invoke_tool`` (kernel-side dispatch), which
the claude_code worker bypasses — so worker-invoked ``delegate_task`` / ``launch_campaign``
currently return ``no_parent_context`` (SOFT-1259).
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import logging
import math
import numbers
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from scigent.agents.capability_policy import (
    META_TOOL_NAMES,
    Capability,
    CapabilityDeclarationError,
    resolve_capability,
    unsatisfied_declarations,
)
from scigent.agents.registry import (
    AgentManifest,
    apply_tool_reachable,
    apply_tool_scope,
    get_agents_registry,
)
from scigent.bio_tools.wrap import payload_ok as _payload_ok  # single source of the {ok} read (SOFT-2123)
from scigent.bio_tools.wrap import prepare_tool_args
from scigent.config import ScigentConfig
from scigent.inflight_runs import session_run_registered
from scigent.kernel import compression
from scigent.kernel import prompt_assembly as _prompt_assembly
from scigent.kernel.activity import (
    ACTIVITY,
    ActivityEmitter,
    ActivityEvent,
    bounded_args_json,
    live_span_index,
    truncate_beat_body,
)
from scigent.kernel.budget import IterationBudget
from scigent.kernel.callbacks import Callbacks, InputConsumed
from scigent.kernel.compression import estimate_tokens
from scigent.kernel.content_guard import cap_tool_output, envelope, sanitize
from scigent.kernel.continuation import (
    ContinuationAction,
    ContinuationContext,
    ContinuationPolicy,
)
from scigent.kernel.embedding import embed_and_store
from scigent.kernel.fs_policy import WritePolicy
from scigent.kernel.gates import (
    EscalationOutcome,
    GateDecision,
    GateResult,
    OpenAsk,
    ToolGate,
    TurnOrigin,
    append_reviewer_advisory,
    build_can_use_tool,
    review_plan_with_llm,
    soul_check,
)
from scigent.kernel.gates import (
    # SOFT-2690: the SINGLE owner of tool-name normalisation. The revalidation seam and the
    # co-batch classifier must classify names exactly as ``ToolGate.decide`` does, so they call
    # the gate's own normaliser rather than re-deriving the rule (which is how the gate and the
    # mutation paths came to disagree about the same row once already).
    _normalize_tool_name as normalize_tool_name,
)
from scigent.kernel.host_session import is_host_session
from scigent.kernel.intent import dispatch, strip_yolo
from scigent.kernel.markers import parse_hypothesis_markers
from scigent.kernel.policy_types import Decision
from scigent.kernel.resource_governor import ResourceGovernor
from scigent.kernel.session_context import (
    active_session_scope,
    active_tool_call_id,
    get_active_session_id,
    ledger_anchor_scope,
    set_active_ledger_anchor,
    set_active_session_id,
)
from scigent.kernel.skill_gate import SkillGate
from scigent.kernel.suspension import (
    BriefRuntimeContext,
    brief_runtime_bound,
    current_brief_context,
    set_brief_runtime_context,
)
from scigent.kernel.tool_cache_obs import ToolCacheObserver, TurnTrace
from scigent.memory.prefetch import StreamingContextScrubber, prefetch, scrub_memory_context
from scigent.memory.snapshot import MemorySnapshot, build_snapshot
from scigent.model.providers.base import _EXPAND_TOOL_NAME, ProviderUsage
from scigent.model.router import ModelResponse, ModelRouter
from scigent.model.runtime_controls import (
    RuntimeControlsInitial,
    RuntimeControlsStored,
    WorkerRuntimeRoute,
    context_window_tokens_for_model,
    default_initial_runtime_controls,
    resolve_runtime_controls,
    runtime_controls_stored_from_row,
    validate_initial_runtime_controls,
    worker_runtime_from_pins,
)
from scigent.profile import LocalProfile, process_profile, set_active_profile
from scigent.profile.role import AccessContext, resolve_access_context
from scigent.reasoning.capture import (
    TurnBuffer,
    capture_delegation,
    capture_gate_dialog,
    capture_plan,
    capture_provider_quality,
    capture_rationale,
    capture_skill_load,
    capture_thinking,
    capture_tool_exec,
)
from scigent.reasoning.delegation_sink import set_delegation_sink
from scigent.reasoning.query import failure_detail
from scigent.reasoning.skill_load_sink import set_skill_load_sink
from scigent.skills.exposure import visible_tool_specs
from scigent.skills.index import SkillsIndex, consult_skill_for, get_skills_index
from scigent.skills.scope import SkillScope, UnscopedPolicy
from scigent.skills.scope_sink import skill_scope_bound
from scigent.state.db import StateDB, get_state_db
from scigent.state.sessions import ensure_session_artifact_dir
from scigent.state.transcript import (
    SKILL_MANUAL_OPEN,
    append_skill_manual,
    frame_skill_manual,
    is_model_history_row,
    neutralize_skill_markers,
    normalize_public_turn_failure,
    protocol_safe_prefix_index,
    strip_skill_manuals,
)
from scigent.state.transcript import parse_messages_jsonl as _parse_messages_jsonl
from scigent.state.transcript import serialize_messages_jsonl as _serialize_messages_jsonl
from scigent.telemetry.instrument import (
    AgentPostSpan,
    AgentPreSpan,
    ToolPostSpan,
    ToolPreSpan,
)
from scigent.tool_cache import (
    DESCRIPTION as _EXPAND_DESCRIPTION,
)
from scigent.tool_cache import (
    INPUT_SCHEMA as _EXPAND_INPUT_SCHEMA,
)
from scigent.tool_cache import (
    TOOL_NAME,
    parse_served_key,
    serve_view,
)
from scigent.tool_cache.cache import flush_project_cache

logger = logging.getLogger(__name__)

# The per-dispatch kernel ToolGate an in-call ``request_tool`` escalation re-uses (X1: provider-neutral;
# both the kernel tool loop and the worker-seam escalation publish it).
_TOOL_GATE_CONTEXT: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "scigent_tool_gate",
    default=None,
)


@dataclass(frozen=True)
class WorkerContract:
    """The kernel's view of the worker provider's contract (X1).

    Every kernel branch that used to compare a backend NAME reads one of these instead, so the kernel
    never assumes which provider serves the worker role. Flags come from the provider's
    ``ProviderCapabilities`` (through the router); hooks are the provider's own vocabulary methods.
    See :func:`resolve_worker_contract`.

    ``owns_tool_loop``: the provider runs tool calls itself (returns no ``tool_calls``); when False the
    kernel drives the loop and gates calls with its own :class:`~scigent.kernel.gates.ToolGate`.
    ``supports_session_resume``: a delta send may resume the provider's own session.
    ``accepts_workdir``: the provider takes ``extra["cwd"]`` (the session artifact dir).
    ``accepts_governance_handles``: the provider takes ``can_use_tool`` / ``registry_lookup`` /
    ``capability`` and the other per-call dispatch handles.
    A hook is ``None`` when the provider does not offer it.
    """

    owns_tool_loop: bool = False
    supports_session_resume: bool = False
    accepts_workdir: bool = False
    accepts_governance_handles: bool = False
    max_output_tokens: Callable[[str], Any] | None = None
    context_window: Callable[[str], Any] | None = None
    list_models: Callable[[], Any] | None = None
    compose_system_prompt: Callable[[str, str], str] | None = None


_CONTRACT_FLAGS = ("owns_tool_loop", "supports_session_resume", "accepts_workdir", "accepts_governance_handles")
_CONTRACT_HOOKS = ("max_output_tokens", "context_window", "list_models", "compose_system_prompt")


def resolve_worker_contract(router: Any) -> WorkerContract:
    """Read the worker provider's contract through the model router (X1).

    Capabilities: ``router.capabilities("worker")`` when the router publishes it, else the resolved
    worker provider's ``capabilities``. Hooks: the resolved worker provider's methods. Anything the
    router or provider does not publish takes the conservative default (flag False, hook None).
    """
    try:
        provider, _model = router.resolve("worker")
    except Exception:  # noqa: BLE001 — a router double without resolve(); defaults apply
        provider = None
    caps: Any = None
    caps_fn = getattr(router, "capabilities", None)
    if callable(caps_fn):
        caps = caps_fn("worker")
    if caps is None:
        caps = getattr(provider, "capabilities", None)
    flags = {flag: getattr(caps, flag, False) is True for flag in _CONTRACT_FLAGS}
    hooks = {hook: getattr(provider, hook, None) for hook in _CONTRACT_HOOKS}
    return WorkerContract(**flags, **{k: (v if callable(v) else None) for k, v in hooks.items()})


_DISPATCH_ABANDONED_TAG = "dispatch:abandoned"
_DISPATCH_ERROR_TAG = "dispatch:error"


def _is_batch_tool(name: str) -> bool:
    """Is ``name`` the ``batch`` tool? (Imported here: the ``scigent.tools`` package imports this module.)"""
    from scigent.tools.batch import BATCH_TOOL_NAME

    return name == BATCH_TOOL_NAME


def _is_composite_tool(name: str) -> bool:
    """A tool whose result is OTHER tools' results, each already sanitized and enveloped by its own
    inner ``_invoke_tool`` (the meta pair, ``batch``): the outer call is neither re-sanitized nor
    re-enveloped (no double envelope)."""
    return name in META_TOOL_NAMES or _is_batch_tool(name)


#: ``batch`` sub-call ordinals (LT2-1 ``tool_exec``): ``(outer ordinal + 1) * base + index`` keeps them
#: distinct from every direct call of the same dispatch (a dispatch never holds ``base`` calls).
_BATCH_ORDINAL_BASE = 1000


def _run_to_completion(coro: Any) -> Any:
    """Run ``coro`` to completion from synchronous tool code (``batch`` on the kernel tool loop).

    A tool runs on a dispatch worker thread with no event loop, so this is ``asyncio.run``. A caller
    that already has a running loop on this thread (an in-process test, a nested seam) gets the
    coroutine run on a helper thread in a copy of this Context instead of a nested-loop error."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="scigent-batch") as ex:
        return ex.submit(contextvars.copy_context().run, asyncio.run, coro).result()


# SOFT-2707 (WU-E): the folded rabbit-hole budget (SOFT-2519) governs the `persona_completion` axis,
# keyed by child_session_id (a Class-B persona-completion review cycle). Distinct delegations →
# distinct children → distinct budget keys, so no cross-cycle bleed by construction — and because a
# child key is unique to one cycle there is no cross-cycle "success" reset to model (it is
# cycle-terminal). N reviewer denials in a cycle trigger a "step back and rethink" INTERVENTION that
# resets the N-tier; after K interventions the gate HARD-BLOCKS.
_COMPLETION_MAX_ATTEMPTS = 2  # N — reviewer denials in a cycle before an intervention
_COMPLETION_MAX_INTERVENTIONS = 2  # K — interventions before a hard block

# The tools the folded rabbit-hole budget governs. Any other tool returns ("legacy", "") so the gate
# falls back to its SOFT-1171 per-turn revise ceiling (a future expensive tool never silently loses
# it). persona_completion reads denials only.
_BUDGET_GOVERNED_TOOLS = frozenset({"persona_completion"})

_RABBIT_HOLE_INTERVENE_MSG = (
    "**Step back and rethink.** You've spent several attempts on this job (repeated failures and/or "
    "reviewer rejections) without landing it. Stop iterating on the same approach — reconsider the "
    "method from the top, check the inputs/assumptions, or ask the user for direction before "
    "resubmitting. This is a deliberate pause, not a hard block: a genuinely reconsidered next "
    "attempt is allowed."
)
_RABBIT_HOLE_BLOCK_MSG = (
    "**Blocked — repeated rework limit reached.** This job has hit the retry ceiling after multiple "
    "'step back and rethink' prompts and is still not landing. Stopping here to avoid burning more "
    "effort. Summarize what was tried and what's blocking it, and surface it to the user for a "
    "decision rather than resubmitting."
)


# SOFT-2519 (H4): observability for the budget-read degrade path. When the durable read fails, the
# gate proceeds un-budgeted (fail-open). Count it per tool so a spike is visible — a silent loss of a
# containment budget must surface, not hide. Mirrors gates.py ``_reviewer_fail_open_counts``.
_budget_read_degrade_counts: dict[str, int] = {}


def budget_read_degrade_counts() -> dict[str, int]:
    """Snapshot of the per-tool rabbit-hole budget-read degrade counter (SOFT-2519 H4)."""
    return dict(_budget_read_degrade_counts)


def _reset_budget_read_degrade_counts_for_tests() -> None:
    _budget_read_degrade_counts.clear()


def evaluate_rabbit_hole_budget(
    state_db: Any,
    *,
    session_id: str,
    tool_name: str,
    args: dict[str, Any],
    turn_id: int | None = None,
    in_turn_denials: int = 0,
    config: Any | None = None,
) -> tuple[str, str]:
    """SOFT-2519: the folded rabbit-hole budget decision — the REAL logic behind the gate's
    ``budget_policy`` (extracted to module scope so it is unit-tested directly, not via a
    hand-mirrored copy). Returns ``(verdict, message)`` where verdict is one of:

    * ``"legacy"``  — this tool is not budget-governed; the gate applies its SOFT-1171 per-turn
      revise ceiling instead (so a future expensive tool never silently loses its ceiling).
    * ``"block"``   — K interventions → hard block.
    * ``"intervene"`` — N denials in this cycle → "step back", write a reset marker.
    * ``"proceed"`` — under budget; the gate runs the reviewer.

    The ``persona_completion`` axis (SOFT-2707 WU-E) is keyed by ``child_session_id`` and reads
    reviewer PLAN-DENIALS purely from the durable store. It has NO compute-failure signal and NO
    cross-cycle success reset — the child key is unique per cycle (cycle-terminal), so the N-tier
    boundary is the last intervention marker only. ``in_turn_denials`` and ``config`` are accepted
    for the gate's ``budget_policy`` signature and do not change this axis."""
    del in_turn_denials, config  # not consulted by the completion axis (durable reads only)
    if tool_name not in _BUDGET_GOVERNED_TOOLS:
        return ("legacy", "")

    artifact = args.get("child_session_id") or None
    interventions = state_db.count_budget_interventions(
        session_id, tool_name=tool_name, artifact_key=artifact, since_ts=None
    )
    if interventions >= _COMPLETION_MAX_INTERVENTIONS:
        return ("block", _RABBIT_HOLE_BLOCK_MSG)

    boundary_ts = state_db.last_intervention_ts(session_id, tool_name=tool_name, artifact_key=artifact)
    denials = state_db.count_reviewer_denials(
        session_id,
        tool_name=tool_name,
        artifact_key=artifact,
        exclude_turn_id=turn_id,
        since_ts=boundary_ts,
    )
    if denials >= _COMPLETION_MAX_ATTEMPTS:
        state_db.record_budget_intervention(session_id, tool_name=tool_name, artifact_key=artifact)
        return ("intervene", _RABBIT_HOLE_INTERVENE_MSG)
    return ("proceed", "")


def safe_evaluate_rabbit_hole_budget(
    state_db: Any,
    *,
    session_id: str,
    tool_name: str,
    args: dict[str, Any],
    turn_id: int | None = None,
    in_turn_denials: int = 0,
    config: Any | None = None,
) -> tuple[str, str]:
    """SOFT-2519: :func:`evaluate_rabbit_hole_budget` wrapped with the gate's fail-open +
    observability. This is the whole body of the gate's ``budget_policy`` closure (kept at module
    scope so BOTH the decision logic AND the fail-open path are unit-tested, not a closure the
    suite can't reach). A durable-read error must NOT block the gate — it fails OPEN (proceed) but
    the degrade is counted + logged so a silent loss of the budget surfaces (H4). An
    intervene/hard-block is logged (a SQL-only ``tool_audit`` row is not
    discoverable)."""
    try:
        verdict, message = evaluate_rabbit_hole_budget(
            state_db,
            session_id=session_id,
            tool_name=tool_name,
            args=args,
            turn_id=turn_id,
            in_turn_denials=in_turn_denials,
            config=config,
        )
    except Exception:
        logger.warning("rabbit-hole budget read failed for %s; proceeding un-budgeted", tool_name, exc_info=True)
        _budget_read_degrade_counts[tool_name] = _budget_read_degrade_counts.get(tool_name, 0) + 1
        return ("proceed", "")
    if verdict == "block":
        logger.warning("rabbit-hole HARD BLOCK: %s hit the rework limit (session=%s)", tool_name, session_id)
    elif verdict == "intervene":
        logger.info("rabbit-hole intervention: nudging %s to step back (session=%s)", tool_name, session_id)
    return (verdict, message)


# SOFT-1833 review: the boot embed-backfill sweep must fire AT MOST ONCE per process, not once per
# root-host agent construction. Two host agents built within one sweep's (seconds-long) embed latency
# would each pull the same still-``'failed'`` rows and re-embed + double-bill them. This lock is a
# one-shot process-global CLAIM: the first constructor to acquire it (non-blocking) owns the sweep and
# never releases it — subsequent constructors fail the acquire and skip. (A process backfills once; more
# than ``limit`` failed rows drain across restarts, as documented on backfill_failed_embeddings.)
_EMBED_BACKFILL_CLAIM = threading.Lock()

# h3 PR2 (SOFT-1514): a captured worker SDK session_id is only a valid ClaudeAgentOptions.resume id if
# it's a canonical UUID. SCIGENT uses non-UUID ids elsewhere ('cli-session'/'default'); the SDK does NOT
# pre-validate the resume id (the CLI errors at runtime), so we gate before assigning it.
_SID_UUID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def _context_budget_for_window(config: Any, window_tokens: int) -> int:
    """``config.context_budget_for_window(window)`` (the one capping rule, in ``scigent.config``); the
    window itself for a narrow test config that does not carry the budget."""
    cap = getattr(config, "context_budget_for_window", None)
    if callable(cap):
        try:
            budget = cap(window_tokens)
        except Exception:  # noqa: BLE001 - a malformed config shell falls back to the window
            logger.debug("context budget unavailable; using the window", exc_info=True)
        else:
            if isinstance(budget, int) and budget > 0:
                return budget
    return int(window_tokens)


def _as_update_envelope(envelope: Any) -> Any:
    """``envelope`` recorded as a progress note: ``kind=update`` with no info items (a budget pause's
    last update; the work is not done, so it cannot close a unit, open criteria or ask a question)."""
    return dataclass_replace(envelope, kind="update", info=())


def _is_uuid(value: str | None) -> bool:
    """True iff value is a canonical 8-4-4-4-12 lowercase-hex UUID (a valid SDK resume id)."""
    return bool(value and _SID_UUID_RE.match(value))


# Tools routed through the worker's can_use_tool soul-gate (in addition to the
# audit every worker call gets). Bare names — the gate strips the in-process
# ``mcp__scigent_tools__`` prefix before membership testing.
#
# This is a CONSERVATIVE, MANUALLY-CURATED gate-seam allowlist, not a flag-derived
# set: ToolManifest has no clean side-effect/mutating flag.
#
# Membership here means a call is soul-checked and AUDITED; it does NOT guarantee
# the gate can DENY. The gate only denies when ``soul_check``'s hard-rule patterns
# match the rendered call — today those patterns catch run_python/run_script
# misuse (single-cell Wilcoxon, plt.show(), rm -rf /).
# ``clear_state``/``update_memory`` have no matching pattern, so they are audited
# but not pattern-deniable at the gate. (Read-only worker calls are audited too —
# see _audit_worker_call — but skip the soul-check entirely.)
# A tripwire test (test_consequential_names_all_resolve_to_real_tools) asserts
# every name here still resolves to a real tool, so a rename/typo can't silently
# un-gate a tool.
CONSEQUENTIAL = frozenset({"run_python", "run_script", "clear_state", "update_memory"})

# SOFT-2706 (reviewer trigger expansion, Class A). Delegation launches are LOCAL compute
# (``compute_class="local"``) so ``_expensive_lookup`` never picks them up — but they ARE consequential:
# ``delegate_task`` / ``delegate_parallel`` launch a wave of children on a composed brief. Arm the LLM
# reviewer (Level 2) on them so the host's delegation plan is reviewed before the fan-out; the reviewer
# sees the whole ``briefs`` list as the one call's args → ONE review per wave (no per-child seam). The
# recursion floor strips ``delegate_*`` from children, so in practice only the host arms.
#
# DELIBERATE DEVIATION FROM SPEC §2.1: these are NOT added to ``CONSEQUENTIAL`` (Level-1 ``soul_check``).
# A brief is machine-composed prose, and ``soul_check`` is polarity-blind (SOFT-2479/2480) — a correct
# brief that QUOTES a forbidden practice ("do NOT run single-cell wilcoxon") would be falsely denied, the
# exact false-red SOFT-2479 documents (host session cf2389ab). Level 2 (the LLM) judges polarity in
# context; the deterministic pre-scan is left to the fuller SOFT-2706 iteration to resolve against 2479.
_REVIEWED_DELEGATION = frozenset({"delegate_task", "delegate_parallel"})


def _is_valid_image_block(block: Any) -> bool:
    """D10 (SOFT-2164) Part B: is ``block`` a WELL-FORMED base64 Anthropic image content-block?

    Not just ``type == "image"``: the ``source`` must be a dict of ``type == "base64"`` carrying a
    non-empty ``data`` string. A malformed image shape — missing or non-dict ``source``, a base64 source
    with no ``data``, an unrecognized source ``type`` — is REJECTED here (review: blocker #3) so it falls
    through to :func:`_is_image_block_list` = False and gets ``json.dumps``-stringified, degrading to inert
    text. Otherwise a tool with a typo'd ``source`` would be passed verbatim into ``tool_result.content``
    and take the whole turn down with an Anthropic 400 — where every other bad tool result degrades to a
    local error string. Every tool on this path returns base64 image bytes (e.g. D7 ``view_as_image``);
    ``url`` / ``file`` sources are not produced here, so they are intentionally not recognized (an
    unrecognized shape degrades to a string rather than 400-ing the turn).
    """
    if not (isinstance(block, dict) and block.get("type") == "image"):
        return False
    source = block.get("source")
    if not isinstance(source, dict) or source.get("type") != "base64":
        return False
    return isinstance(source.get("data"), str) and bool(source.get("data"))


def _is_valid_text_block(block: Any) -> bool:
    """Is ``block`` a well-formed Anthropic text content-block with a non-empty string?

    Companion to :func:`_is_valid_image_block`. A text block is admitted into a passthrough
    content list (alongside image blocks) so a tool can carry a d3 ``<untrusted_tool_output>``
    frame or a per-page ``[page N failed to render]`` notice next to its images (SOFT-2136 review:
    Sunit P2, Aiden #2). An empty/malformed text block is rejected so it degrades to a string like
    any other bad shape rather than silently emitting a blank block.
    """
    return (
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and bool(block.get("text"))
    )


def _is_image_block_list(result: Any) -> bool:
    """D10 (SOFT-2164) Part B: is ``result`` a NON-EMPTY passthrough content list the model can SEE?

    A tool (e.g. D7 ``view_as_image``) may return ``[{"type": "image", "source": {"type": "base64",
    "media_type": "image/png", "data": ...}}, ...]`` so the model SEES the image. The kernel passes such a
    return through to ``tool_result.content`` as a block LIST instead of ``json.dumps``-stringifying it
    (which would make the image invisible).

    A MIXED list is admitted too: every block must be a valid image (:func:`_is_valid_image_block`) OR a
    well-formed text block (:func:`_is_valid_text_block`), and at least ONE must be an image — Anthropic
    accepts mixed text+image content, so a tool can prepend a d3 ``<untrusted_tool_output>`` frame (Sunit
    P2) or interleave a ``[page N failed to render]`` notice (Aiden #2) without losing the images.

    Deliberately narrow on BOTH sides: an ordinary JSON list of data dicts is still stringified and cached
    exactly as before, and so is a MALFORMED image block (bad/empty ``source``) or an empty text block — a
    block that is neither a valid image nor valid text makes the whole list degrade locally rather than
    400-ing the turn. A list with no image at all also degrades (a pure text list is not a passthrough).
    The path is the kernel ``_invoke_tool`` seam; the MCP worker seam converts the same blocks itself
    (``bio_tools.mcp_server``).
    """
    if not (isinstance(result, list) and len(result) > 0):
        return False
    if not all(_is_valid_image_block(b) or _is_valid_text_block(b) for b in result):
        return False
    return any(_is_valid_image_block(b) for b in result)


def _image_blocks_from_result(result: Any) -> list[dict] | None:
    """D10 (SOFT-2164) Part B: extract the passthrough image-block list from a tool result, or None.

    Two accepted shapes:
      * a bare non-empty list of well-formed image blocks (the original passthrough contract), and
      * a SUCCESS envelope ``{"ok": True, "images": [<blocks>], ...}`` (the D7 ``view_as_image``
        contract) — so an image tool can carry the same ``{ok}`` dict every other ``@bio_tool``
        returns AND still have its images reach the model.

    Anything else — a ``{"ok": False}`` failure envelope, an ordinary JSON list/dict, a string —
    returns None and stringifies + caches exactly as before (a failure dict never leaks its
    ``images`` as content). Narrow on both sides so a malformed block degrades locally rather than
    400-ing the turn (see :func:`_is_valid_image_block`).
    """
    if _is_image_block_list(result):
        return result
    if isinstance(result, dict) and result.get("ok") is True and _is_image_block_list(result.get("images")):
        return result["images"]
    return None


_TOOL_AUDIT_SUMMARY_MAX_CHARS = 500


def _summarize_tool_audit_result(preview: str) -> str:
    """Keep identifying execution-result content in a bounded, visibly lossy audit summary."""
    if len(preview) <= _TOOL_AUDIT_SUMMARY_MAX_CHARS:
        return preview

    marker = f"…[truncated from {len(preview)} chars]"
    body_budget = _TOOL_AUDIT_SUMMARY_MAX_CHARS - len(marker)

    def _finish_long_summary(body: str) -> str:
        return f"{body}{marker}".encode("utf-8", "replace").decode("utf-8")

    def _fit_head_tail(value: str, budget: int, separator: str = "…[middle omitted]…") -> str:
        if len(value) <= budget:
            return value
        if budget <= len(separator):
            return value[:budget]
        retained_budget = budget - len(separator)
        head_chars = (retained_budget + 1) // 2
        tail_chars = retained_budget - head_chars
        tail = value[-tail_chars:] if tail_chars else ""
        return f"{value[:head_chars]}{separator}{tail}"

    lines = preview.splitlines()
    error_lines = [index for index, line in enumerate(lines) if line == "ERROR:"]
    if error_lines:
        section_start = error_lines[-1] + 1
        section_end = len(lines)
        uncaptured_figures = re.compile(r"\d+ figure\(s\) generated but not saved: no artifact directory configured\.")
        for index in range(section_start, len(lines)):
            line = lines[index]
            if line == "STDERR:" or line.startswith("Figures saved: ") or uncaptured_figures.fullmatch(line):
                section_end = index
                break
        terminal_line = next(
            (line for line in reversed(lines[section_start:section_end]) if line.strip()),
            None,
        )
        if terminal_line is not None:
            error_prefix = "ERROR:\n"
            line_budget = body_budget - len(error_prefix)
            if len(terminal_line) <= line_budget:
                fitted_line = terminal_line
            else:
                type_name, colon, message = terminal_line.partition(":")
                type_prefix = f"{type_name}{colon}"
                if colon and len(type_prefix) + 1 < line_budget:
                    fitted_message = _fit_head_tail(message, line_budget - len(type_prefix), separator="…")
                    fitted_line = f"{type_prefix}{fitted_message}"
                else:
                    fitted_line = _fit_head_tail(terminal_line, line_budget, separator="…")
            return _finish_long_summary(f"{error_prefix}{fitted_line}")

    try:
        decoded = json.loads(preview)
    except (ValueError, RecursionError):
        decoded = None
    if isinstance(decoded, Mapping):
        keys = list(decoded)
        key_tokens = [json.dumps(key, ensure_ascii=True) for key in keys]
        diagnostic_names = {
            "ok",
            "empty",
            "health",
            "status",
            "error",
            "errors",
            "success",
            "failed",
            "failure",
            "warning",
            "warnings",
            "reason",
            "message",
            "assessment",
        }
        diagnostics: list[tuple[int, str]] = []
        for index, key in enumerate(keys):
            normalized_key = re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")
            final_component = normalized_key.rsplit("_", 1)[-1]
            value = decoded[key]
            if normalized_key not in diagnostic_names and final_component not in diagnostic_names:
                continue
            if not isinstance(value, (type(None), bool, int, float, str)):
                continue
            try:
                compact_value = json.dumps(
                    value,
                    ensure_ascii=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            except (TypeError, ValueError):
                continue
            if len(compact_value) <= 80:
                diagnostics.append((index, f"{key_tokens[index]}={compact_value}"))

        key_list = f"keys=[{', '.join(key_tokens)}]"
        diagnostic_list = f"diagnostics={{{', '.join(item for _index, item in diagnostics)}}}"
        complete_parts = [key_list]
        if diagnostics:
            complete_parts.append(diagnostic_list)
        complete_body = "; ".join(complete_parts)
        if len(complete_body) <= body_budget:
            return _finish_long_summary(complete_body)

        selected_diagnostics: list[tuple[int, str]] = []
        selected_keys: list[tuple[int, str]] = []

        def _render_selected() -> str:
            parts = []
            if selected_diagnostics:
                parts.append(f"diagnostics={{{', '.join(item for _index, item in selected_diagnostics)}}}")
            if selected_keys:
                parts.append(f"keys=[{', '.join(token for _index, token in selected_keys)}]")
            shown = len(selected_diagnostics) + len(selected_keys)
            if shown < len(keys):
                parts.append(f"{shown}/{len(keys)} keys shown")
            return "; ".join(parts)

        for diagnostic in diagnostics:
            selected_diagnostics.append(diagnostic)
            if len(_render_selected()) > body_budget:
                selected_diagnostics.pop()

        diagnostic_indexes = {index for index, _item in selected_diagnostics}
        for index, token in enumerate(key_tokens):
            if index in diagnostic_indexes:
                continue
            selected_keys.append((index, token))
            if len(_render_selected()) > body_budget:
                selected_keys.pop()

        return _finish_long_summary(_render_selected())

    return _finish_long_summary(_fit_head_tail(preview, body_budget))


def _scrub_dict_key(key: Any) -> Any:
    """SOFT-2635 (Half 2): a dict KEY's non-finite scrub, distinct from a value's.

    A value scrubs to ``None`` (see :func:`_scrub_non_finite_floats`); a key cannot use
    the same target — ``json.dumps({None: 1, "null": 2})`` produces the genuinely invalid
    ``{"null": 1, "null": 2}`` (a real duplicate key) once both stringify to the same JSON
    key. Stringifying to ``"nan"``/``"inf"``/``"-inf"`` instead keeps the key's own
    identity distinguishable from a bare ``None``/``"null"`` collision, at the cost of a
    much rarer collision with a literal string key of the same spelling (documented, not
    silent: last-write-wins, matching normal dict-construction semantics)."""
    if isinstance(key, numbers.Real) and not math.isfinite(key):
        return "nan" if math.isnan(key) else ("inf" if key > 0 else "-inf")
    return key


def _scrub_non_finite_floats(value: Any) -> Any:
    """SOFT-2635 (Half 2): recursively replace ``NaN``/``inf``/``-inf`` with ``None``.

    ``json.dumps`` defaults to ``allow_nan=True`` and emits bare ``NaN``/``Infinity`` —
    invalid per RFC 8259. ``default=str`` does not help (``float`` already has a native
    JSON encoder, so ``default`` is never invoked for it), and a Python ``json.loads``
    round-trip test cannot detect the defect (CPython's parser is lenient about the bare
    tokens). This scrub runs on a COPY before ``json.dumps`` at the call site below — never
    on the caller's own ``result`` object, which the cache put, the image-block path, and
    the ``:3159`` telemetry line all still read afterward.

    ``inf``/``-inf`` are scrubbed alongside ``NaN``, not just ``NaN`` alone — the issue notes
    ``inf`` happens to be caught by some callers' ``x > 1`` domain guards only
    coincidentally; the kernel-layer scrub does not inherit that coincidence.

    Matches on ``numbers.Real``, not ``isinstance(value, float)`` alone: ``np.float64``
    happens to subclass ``float`` so a plain ``float`` check would already catch it, but
    ``np.float32``/``np.float16`` do NOT — and most ``@bio_tool`` payloads carry numpy
    scalars from pandas/numpy computations, not native Python floats. A non-finite
    ``np.float32`` is worse than a `float` gap: `json.dumps`'s ``default=str`` fallback
    (already in the call site below) silently stringifies it to the lowercase, quoted
    string ``"nan"`` — valid JSON, no error, and invisible to `allow_nan=False` (which never
    fires because `json` never sees a float to reject) — measured directly, not assumed.
    ``numbers.Real`` also covers plain Python ``int``/``bool`` and numpy integer types
    (``np.int64`` etc — verified ``isinstance(np.int64(3), numbers.Real)`` is ``True``);
    ``math.isfinite`` on any of them is always ``True``, so they round-trip through
    unchanged (a no-op, not a miscategorization — no need to special-case them out).
    ``np.bool_`` (numpy's own boolean scalar type, distinct from Python's ``bool``) is NOT
    a ``numbers.Real`` (verified ``isinstance(np.bool_(True), numbers.Real)`` is ``False``)
    and falls through this branch untouched — the correct outcome regardless, since it was
    never a finiteness question. ``complex`` makes `json.dumps` error regardless of
    finiteness — orthogonal to this issue, a type error, not a silent one.

    ``Decimal`` is a KNOWN, NOT-YET-FIXED gap of the same species as the ``np.float32``
    hole above, not something already handled correctly: ``Decimal('NaN')`` is not a
    ``Real`` (falls through untouched), and ``default=str`` silently stringifies it to the
    quoted literal ``"NaN"`` — no error, indistinguishable from a real answer, exactly the
    float32 failure shape one type over. Left unscrubbed here deliberately (see the PR's
    disclosed type-coverage table) — this is Decimal, not float, and inventing a
    Decimal-specific finiteness check inside a float-scrub helper is a shape mismatch worth
    its own pass, not a two-line addition like the numbers.Real widening was.

    A non-finite VALUE becomes ``None`` (never omitted, never a sentinel) — the tool-level
    fix (SOFT-2635 Half 1) pairs this with an explicit top-level count/list field
    (``non_finite_tfs``/``n_non_finite`` etc.) so ``None`` reads as "computed, came out
    unmeasurable," not "never applicable."

    Dict KEYS are scrubbed too, not just values — ``json.dumps`` stringifies a key via a
    separate code path from a value, so a non-finite ``float`` key would still hit
    ``allow_nan=False`` and raise even after every value is clean (verified directly). A
    non-finite KEY is stringified to ``"nan"``/``"inf"``/``"-inf"``, NOT mapped to ``None``
    like a value — adversarial review caught that ``None``-as-key is a DIFFERENT, worse
    bug: ``json.dumps({None: 1, "null": 2})`` produces the genuinely invalid
    ``{"null": 1, "null": 2}`` (a real duplicate key), because ``None`` and the string
    ``"null"`` collide once both stringify to the same JSON key — keys have no
    ``None``-is-a-valid-JSON-value escape the way values do. This repo's dict keys are
    realistically gene/drug/model identifiers (strings), so the key path is unlikely to be
    live today, but the scrub should not depend on that holding forever for a cheap fix.
    """
    if isinstance(value, numbers.Real):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {_scrub_dict_key(k): _scrub_non_finite_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_non_finite_floats(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub_non_finite_floats(v) for v in value)
    return value


# Per-turn worker effort applied when --yolo is set (SOFT-1164). Minimal placeholder:
# the worker is already "high"; the true max/ultracode policy is SOFT-1279.
_YOLO_WORKER_EFFORT = "high"


class ReviewEscalation(BaseModel):
    """A terminal-blocking reviewer outcome from THIS turn (SOFT-2518).

    Accumulated per-turn and surfaced on :class:`ResultDict` so an autonomous wake's ``_deliver``
    can route it through the idle-notify seam. Populated ONLY for the two terminal-blocking reviewer
    paths the issue enumerates: a revisions-exhausted deny (``outcome="revisions-exhausted"``) and a
    non-fail-open infra block (``outcome`` in ``{"truncated", "malformed"}``). Fail-open
    (``unavailable-*``), advisory-allowed, and mid-loop reviewer:red revise prompts are NOT terminal
    and never land here — they either proceed or give the worker a chance to revise."""

    tool_name: str
    outcome: EscalationOutcome  # closed set of terminal-blocking tags (SOFT-2518)
    detail: str | None = None  # the gate's ``error`` text — the concrete reason, for the notification


class ResultDict(BaseModel):
    """Per-spec ``ResultDict`` returned by ``run_conversation``."""

    session_id: str
    text: str
    iterations_used: int
    cost_usd: float
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    exit_reason: str = "completion"
    thinking: str | None = None
    gate_result: GateResult | None = None
    intent_label: str | None = None
    tools_used: list[str] = Field(default_factory=list)
    advisory: str | None = None
    stop_reason: str | None = None
    output_tokens: int | None = None
    max_tokens: int | None = None
    # Per-case turn boundary (SOFT-1918 / LT2-3). The live-test harness reads these off the summary panel
    # to attribute tool/cost rows to THIS turn's range instead of the whole (shared) chat session. None on
    # pre-dispatch early returns. (SOFT-1978: per-case COST is no longer snapshotted here — the report
    # derives it at report time from cost_ledger via session_cost_usd_for_turns, symmetric with tools.)
    # Additive and defaulted, so the daemon-wire ResultDict.to_dict() consumers are unaffected.
    turn_id_start: int | None = None
    turn_id_end: int | None = None
    # SOFT-2518: terminal-blocking reviewer outcomes from this turn (revisions-exhausted / infra
    # truncated / malformed). Empty on the common path; ``_deliver`` reads it to escalate a BLOCKING
    # outcome on an unattended wake through the idle-notify seam. Additive + defaulted, so daemon-wire
    # ``to_dict`` consumers are unaffected.
    review_escalations: list[ReviewEscalation] = Field(default_factory=list)
    suppress_output: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "text": self.text,
            "iterations_used": self.iterations_used,
            "cost_usd": self.cost_usd,
            "tool_calls": self.tool_calls,
            "exit_reason": self.exit_reason,
            "thinking": self.thinking,
            "gate": {"verdict": self.gate_result.verdict, "issues": self.gate_result.issues}
            if self.gate_result
            else None,
            "intent_label": self.intent_label,
            "tools_used": self.tools_used,
            "advisory": self.advisory,
            "stop_reason": self.stop_reason,
            "output_tokens": self.output_tokens,
            "max_tokens": self.max_tokens,
            "turn_id_start": self.turn_id_start,
            "turn_id_end": self.turn_id_end,
            "review_escalations": [e.model_dump() for e in self.review_escalations],
            "suppress_output": self.suppress_output,
        }


class ToolSpec(BaseModel):
    """Adapter contract between the registry and the kernel.

    A ``ToolSpec`` carries everything the kernel needs to expose a tool to the
    LLM (schema for ``tools=`` argument) plus the callable that runs it.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    description: str
    input_schema: dict[str, Any]
    func: Any  # Callable[[dict[str, Any]], Any]
    # Discovery-only parameter modes. Kept out of description and Anthropic wire schemas.
    advertised_modes: tuple[str, ...] = ()
    always_available: bool = False
    # Per-tool compute cost class (``local`` or a non-local tier),
    # threaded from ToolManifest.compute_class. The kernel builds the EXPENSIVE
    # reviewer-trigger set from this (SOFT-1172). Default "local" keeps tools that
    # never set it (and hand-built test specs) out of the reviewer path.
    compute_class: str = "local"
    # Per-tool cap on untrusted result size (chars), threaded from
    # ToolManifest.max_result_size_chars. None → fall back to
    # ScigentConfig.max_result_size_chars; content_guard enforces it at the MCP result
    # boundary (d3 PR3). Kernel-side metadata — NOT sent to the API (like compute_class).
    max_result_size_chars: int | None = None
    # Result must BYPASS the tool-result cache (threaded from ToolManifest.volatile).
    # Kernel-side metadata — NOT sent to the API (like compute_class); k4 reads it to
    # bypass the cache for volatile tools (SOFT-1718).
    volatile: bool = False
    # Tool may return an image content-block list (threaded from ToolManifest.image_result).
    # When True the cache is bypassed entirely (no lookup + no put) — a cached string error
    # cannot poison a later image-returning call. D10 (SOFT-2164).
    image_result: bool = False
    # Filesystem effect (threaded from ToolManifest.fs_effect; code-dev item I4). Kernel-side metadata,
    # NOT sent to the API: ``external`` makes both execution seams run the code-dev flush barrier first
    # (``mcp_server.external_fs_barrier``).
    fs_effect: str = "none"
    # Provenance data-class key (threaded from ToolManifest.data_class; HP-6/SOFT-2227).
    # Kernel-side metadata — NOT sent to the API (like compute_class); the serve-time
    # envelope maps it to a covering skill and renders the consult-playbook advisory.
    data_class: str | None = None
    # When true, kernel injects ``project_id`` (int) and ``project_name`` (str) from the
    # active session profile into the args dict before dispatch. The tool must NOT expose
    # these fields in its input_schema; they are kernel-resolved, not LLM-supplied.
    inject_project_context: bool = False
    # When true, kernel injects ``content_key`` = a content hash of the ``path`` arg into the args
    # BEFORE the cache lookup (SOFT-2139). This makes the k-cache key content-addressed: the same
    # bytes HIT, an in-place edit at the same path MISSES (new key → new entry, stale one evicts).
    # Hot-wired to ``process_document`` only (NOT the shared ``inject_project_context`` — ``view_as_image``
    # sets that too but must stay volatile: pages + image binaries). The tool must accept ``content_key``
    # (kernel-supplied, hidden from its input_schema) and may reuse it to skip re-hashing.
    cache_content_key: bool = False

    def to_anthropic_tool(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


def _worker_registry_lookup(query_or_name: str) -> list[ToolSpec]:
    """Resolve by exact name first, else semantic search — WITHOUT any authorization.

    **No production caller as of SOFT-2360**, and that is deliberate rather than dead code.
    ``_reachable_lookup`` used to wrap this and filter its RESULT; it now composes the same two
    primitives itself so authorization can run on the candidate manifests *before* ranking and
    *before* ``to_tool_spec`` imports an implementation. What remains here is the unauthorized
    reference the tests measure against — several assertions are only non-vacuous because this
    shows what an unfiltered lookup WOULD have returned (e.g. that the registry really does
    resolve a tool the wrapper hides, so "the wrapper hides it" is not just an empty registry).

    Keeping an authorization-free resolver alive is exactly the shape that caused SOFT-2360, so
    ``tests/test_kernel_reach_tripwire.py`` pins it to zero production callers. If that test ever
    fails, someone has wired this back into a live path — narrow it or route them through
    ``ScigentAgent._reachable_specs``; do not relax the assertion.

    Imported locally: ``scigent.tools.registry`` imports ``ToolSpec`` from this module, so a
    module-level import would be circular.
    """
    from scigent.tools.registry import get_tools_registry

    reg = get_tools_registry()
    spec = _registry_exact_spec(reg, query_or_name)
    return [spec] if spec is not None else list(reg.retrieve(query_or_name))


def _registry_exact_spec(reg: Any, query_or_name: str) -> ToolSpec | None:
    """Exact-name resolve, or ``None`` when absent OR when the impl import fails.

    Extracted so :func:`_reachable_lookup` shares one exact-resolve path with
    :func:`_worker_registry_lookup` instead of duplicating this error handling — a second
    copy would be free to drift into raising, and a raise here would be observable to the
    worker as a difference between a hidden name and an absent one.
    """
    try:
        return reg.resolve(query_or_name)
    except Exception:  # noqa: BLE001  (broken impl import -> log + fall back to semantic)
        logger.warning(
            "registry.resolve(%r) failed; falling back to semantic search",
            query_or_name,
            exc_info=True,
        )
        return None


def _reachable_lookup(
    manifest: AgentManifest | None,
    query_or_name: str,
    *,
    ctx: AccessContext,
) -> list[ToolSpec]:
    """T3 gate (SOFT-1528): :func:`_worker_registry_lookup` filtered by the persona's
    ``tool_reachable`` allowlist.

    A ``None`` manifest or the default ``tool_reachable=["*"]`` is a passthrough, so
    ``request_tool`` / ``find_tools`` reach the full registry (the soft, trusted-persona
    default). A hard-bounded persona whose ``tool_reachable`` mirrors its ``tool_scope``
    can only reach its own tools — its identity is its authorization boundary.

    ``None`` means "unregistered agent identity", NOT "depth 0": any unregistered
    ``active_agent_id`` resolves to ``None`` here (``agent.py:389``), including the
    child-shaped agents the test suite constructs directly. Containment must therefore never
    be inferred from this branch. The production ad-hoc delegation path no longer reaches it —
    ``_resolve_child_scope`` stamps a bounded synthetic manifest on every persona-less child
    (SOFT-2345, ``scigent/delegation/spawn.py``), so a delegated worker always arrives here with a
    real ``tool_reachable``. Note that the ``None`` passthrough is a PERSONA-axis statement
    only: the role filter below applies to it too (SOFT-2360).

    ``ctx`` is REQUIRED and keyword-only (SOFT-2360). It is deliberately not defaulted:
    ``resolve_access_context()`` reads ``$SCIGENT_ROLE`` then the marker file BEFORE falling
    back to ``user``, so a defaulted context would re-sample AMBIENT authority and could
    return ``developer`` for a session constructed as ``user`` — fail-ambient, not
    fail-closed. Required makes a forgotten argument a ``TypeError``: an availability
    failure, never an authorization bypass.
    """
    from scigent.tools.registry import get_tools_registry

    reg = get_tools_registry()

    def _authorize(items: list[Any]) -> list[Any]:
        """Both narrowing axes, applied to manifests OR specs (both key on ``.name``).

        d6.A ROLE narrowing is UNCONDITIONAL — role is a property of the SESSION, not of the
        persona identity, so it must never ride on ``manifest is None``. Persona narrowing
        legitimately is conditional. Construction applies both axes and escalation mirrors it.
        """
        items = visible_tool_specs(items, ctx=ctx)
        return apply_tool_reachable(manifest, items) if manifest is not None else items

    # EXACT path, authorized on the MANIFEST (SOFT-2360). ``reg.get`` is a dict lookup; only
    # ``to_tool_spec`` imports the implementation. Checking authorization first means the impl
    # of a tool this session may not use is never imported and its module-level code never
    # runs — and it keeps the hidden case off the slower import path, which would otherwise be
    # a timing difference between "hidden" and "absent".
    exact_manifest = reg.get(query_or_name)
    if exact_manifest is not None and _authorize([exact_manifest]):
        # Authorized by name above, so the resolved spec needs no second filtering pass.
        exact = _registry_exact_spec(reg, query_or_name)
        if exact is not None:
            return [exact]
    # DELIBERATE FALL-THROUGH (SOFT-2360) for the unauthorized-exact and absent cases alike.
    # An exact hit this session may not see must behave EXACTLY like a name that does not
    # exist. Returning [] here instead would make "empty" uniquely mean "the name you guessed
    # exists but is hidden from you" — a probe oracle over the hidden roster, which is
    # SOFT-2286's B2 finding on the tool axis. ``retrieve`` ranks every authorized candidate and
    # has no score cutoff, so zero-score tail entries fill any remaining ``k`` slots and the result
    # effectively never returns empty. ``format_find_tools_result`` renders only the empty list as
    # "(no matching tools)", so the early return would be directly observable to the worker. The
    # role/persona filter still runs before both exact and semantic lookup. ``request_tool`` still
    # fails: no fuzzy result carries the requested name, so ``_run_tool_on_behalf`` raises
    # the same LookupError an absent name produces.
    #
    # ``authorize=`` rather than filtering the result: the predicate has to run before ranking
    # and before to_tool_spec, or a hidden candidate consumes a top-k slot and its impl gets
    # imported anyway. See ``ToolsRegistry.retrieve``.
    return list(reg.retrieve(query_or_name, authorize=_authorize))


def _permission_gate_binding(session_id: str) -> Any:
    """The permission broker's per-session seam for ``build_can_use_tool`` (throttling plan §D), or
    ``None`` when the broker cannot be built (the gate's verdict is then the whole answer, as before)."""
    try:
        from scigent.permissions.broker import gate_binding

        return gate_binding(session_id)
    except Exception:  # noqa: BLE001 - a broker fault must never break a turn's setup
        logger.warning("permission broker unavailable for session %s", session_id, exc_info=True)
        return None


def _end_code_dev_turn(session_id: str) -> None:
    """Tell code-dev this session's turn ended, so its sticky region edit leases drop now (owner
    decision Q6) instead of at the idle lapse. A no-op unless code-dev wired its backends; never
    raises — a release fault must never mask the turn's own result or exception."""
    try:
        from scigent.code_dev import assembly

        assembly.end_turn(session_id)
    except Exception:  # noqa: BLE001 - best-effort release; the idle lease still lapses
        logger.warning("code-dev turn-end release failed for session %s", session_id, exc_info=True)


def _expensive_lookup(manifest: AgentManifest | None, advertised: Iterable[ToolSpec]) -> frozenset[str]:
    """SOFT-2344: every non-local tool this persona can EXECUTE — ADVERTISED (T1) **or**
    escalated via ``find_tools``/``request_tool`` (T3) — so Layer 2 arms on BOTH paths.

    Before this, ``expensive`` came from the advertised set alone while both escalation
    seams (:meth:`ScigentAgent._run_tool_on_behalf`; the provider's own
    ``_run_tool_on_behalf``) resolve from the REACHABLE set — so a persona that could reach
    but not advertise a non-local tool ran it with no pre-exec review, while one that
    advertised it was reviewed for the identical call. The escalation path
    was strictly LESS governed than the advertised path.

    Read off the registry INDEX (``list_all``), never ``to_tool_spec`` — no impl import, so
    this stays cheap even though ``tool_reachable=["*"]`` spans every manifest. Deliberately
    does NOT apply any credential gate: arming the reviewer for a tool that will fail at
    execution is harmless; un-arming it is the bug.

    UNIONs the advertised set so this can never NARROW what was expensive before, even if a
    future persona's ``tool_scope`` escapes its ``tool_reachable``.

    A ``None`` manifest — an *unregistered agent identity*, in the sense
    :func:`_reachable_lookup` spells out above — gets the whole non-local set: fail CLOSED,
    deliberately the OPPOSITE of that function's fail-open passthrough, because arming costs
    one reviewer call while not arming is the vulnerability. Since SOFT-2345 the production
    ad-hoc delegated child no longer arrives here (``_resolve_child_scope`` stamps a bounded
    synthetic manifest on every persona-less child), so this branch now covers unregistered
    identities only — which is exactly why it must stay fail-closed: that set is open-ended.
    """
    # Local import: scigent/tools/registry.py imports ToolSpec from this module, so a
    # module-level import here would close a cycle. Mirrors _worker_registry_lookup.
    from scigent.tools.registry import get_tools_registry

    advertised = list(advertised)
    advertised_nonlocal = {t.name for t in advertised if getattr(t, "compute_class", "local") != "local"}
    # Bare call: get_tools_registry returns the process singleton once initialized and
    # IGNORES a config argument thereafter, so threading config through would mislead.
    registry = get_tools_registry()
    nonlocal_manifests = [m for m in registry.list_all() if m.compute_class != "local"]
    # SOFT-2706 (Class A): delegation launches are LOCAL compute, so they never appear in
    # ``nonlocal_manifests`` — add them as reach CANDIDATES so the SAME ``tool_reachable`` filter decides
    # whether this persona arms the LLM reviewer on them. A persona that can reach ``delegate_*`` (the host)
    # arms; a hard-bounded scout that cannot still arms nothing (preserving the SOFT-2344 reach principle,
    # not an unconditional union). They are NOT added to Level-1 ``soul_check`` — see ``_REVIEWED_DELEGATION``.
    delegation_manifests = [m for m in registry.list_all() if m.name in _REVIEWED_DELEGATION]
    candidates = nonlocal_manifests + delegation_manifests
    if manifest is None:
        reachable = candidates
    else:
        # ONE call on the manifest list — apply_scope filters purely on ``.name``, which
        # ToolManifest carries, so no ToolSpec round-trip and no per-item rebuild of the
        # allowlist set.
        reachable = apply_tool_reachable(manifest, candidates)
    # Also arm ADVERTISED delegation (a host lists ``delegate_*`` in its scope) so arming can't NARROW
    # even if a future ``tool_reachable`` somehow excludes what ``tool_scope`` grants — mirrors the
    # advertised-nonlocal union above.
    advertised_delegation = {t.name for t in advertised if t.name in _REVIEWED_DELEGATION}
    return frozenset(advertised_nonlocal | {m.name for m in reachable} | advertised_delegation)


# SOFT-2609: the cross-module fold-disposition protocol (mirrors the TurnOrigin pattern in
# gates.py — a string vocabulary whose polarity is a safety property). The gateway's
# stamp-or-requeue decision tests membership in FOLD_DELIVERED, so the delivered set is
# exported from the kernel that writes the values rather than re-spelled at the consumer.
FoldDisposition = Literal["durable", "narrated", "dropped"]
FOLD_DELIVERED: frozenset[str] = frozenset({"durable", "narrated"})

# Plan §5: what ``ScigentAgent.steer`` did with a mid-turn message (see its docstring). "degraded" is
# the visible signal that the message waits for the next turn instead of reaching the running one.
SteerOutcome = Literal["delivered", "queued", "degraded"]

# The closed API-message overlay registry. Text overlays are joined in this exact order; structured
# overlays trail the leading text block unchanged. Names are provenance identities, not provider keys.
_API_TEXT_OVERLAYS: tuple[tuple[str, str], ...] = (
    ("memory-context", "_turn_memory_context"),
    # Throttling plan §C: the session's effective autonomy mode, rendered once per turn by
    # scigent.runtime.autonomy.turn_overlay ("" when no mode is configured on the delegation chain).
    ("autonomy-mode", "_turn_autonomy_context"),
)
_API_STRUCTURED_OVERLAYS: tuple[tuple[str, str], ...] = (("attachments", "_turn_resolved_attachment_blocks"),)


@dataclass(frozen=True, slots=True)
class ApiMessageComposition:
    """Provider messages plus non-serialized provenance for the exact composition attempt."""

    messages: list[dict[str, Any]]
    target_index: int | None
    injected_text_overlays: tuple[str, ...]


# Workstream E (wave 2): the L2-identity helpers, their asset/slot names and the L9 degraded-mode
# floor moved to the ONE assembly seam, ``scigent.kernel.prompt_assembly``. The underscore names below
# are aliases of that single home (not copies), kept so existing kernel call sites read unchanged.
_L9_HARD_LINES_HEADING = _prompt_assembly.L9_HARD_LINES_HEADING
_L9_FIGURE_HARD_LINE = _prompt_assembly.L9_FIGURE_HARD_LINE
_PromptAssemblyError = _prompt_assembly.PromptAssemblyError
_SPECIALIST_RETURN_CONTRACT_PROMPT = _prompt_assembly.SPECIALIST_RETURN_CONTRACT_PROMPT
_SPECIALIST_RETURN_CONTRACT_SLOT = _prompt_assembly.SPECIALIST_RETURN_CONTRACT_SLOT
_DELEGATE_WORKER_IDENTITY_PROMPT = _prompt_assembly.DELEGATE_WORKER_IDENTITY_PROMPT
_DELEGATE_WORKER_FUSE_SCOPE_SLOT = _prompt_assembly.DELEGATE_WORKER_FUSE_SCOPE_SLOT
_HOST_FUSE_SCOPE_OPENING = _prompt_assembly.HOST_FUSE_SCOPE_OPENING
_load_specialist_return_contract = _prompt_assembly.load_specialist_return_contract
_inject_specialist_return_contract = _prompt_assembly.inject_specialist_return_contract
_extract_host_communication_unit = _prompt_assembly.extract_host_communication_unit
_extract_host_fuse_scope_unit = _prompt_assembly.extract_host_fuse_scope_unit
_load_delegate_worker_identity = _prompt_assembly.load_delegate_worker_identity


@dataclass(frozen=True)
class PlannedRepoint:
    """One agent's not-yet-applied project repoint (SOFT-2993) — the output of
    :meth:`ScigentAgent.plan_repoint_project`, the input to :meth:`ScigentAgent.apply_repoint_project`.

    A value rather than a closure so the gateway can plan EVERY member of a moved delegate tree
    (the part that reads the DB and can raise) before it assigns any of them (the part that cannot).
    """

    project_id: str
    project_id_int: int
    write_policy: WritePolicy
    memory_snapshot: MemorySnapshot


class _ThinkingEndsWhenTheAnswerStarts:
    """Pass-through wrapper on the ANSWER rail that closes the thinking scrubber first.

    ``StreamingContextScrubber`` holds any trailing run that is a prefix of a memory fence until
    ``close()``. Its only close was at the end of ``_call_llm``, which is after the round's whole
    stream — so a thought ending on a bare ``<`` had that char published after the answer, and the
    web reasoning rail rendered a thinking card below it (see the call site's comment).

    Every delta closes, not just the first: ``close()`` is a no-op on an empty buffer and leaves the
    scrubber usable, so an interleaved think -> speak -> think round flushes at each boundary rather
    than only at the first one. Forwards the delta untouched afterwards — this wrapper decides
    WHEN the thought ends, never what the answer says.

    Single-threaded by construction, like ``_ThinkingClock``: the provider drives one stream on the
    calling thread, and both rails are fed from it.
    """

    __slots__ = ("_scrubber", "_sink")

    def __init__(self, scrubber: StreamingContextScrubber, sink: Callable[[str], None]) -> None:
        self._scrubber = scrubber
        self._sink = sink

    def feed(self, delta: str) -> None:
        self._scrubber.close()
        self._sink(delta)


class _ThinkingClock:
    """Pass-through wrapper that times a response's extended-thinking rail (SOFT-3071).

    Measures the wall-clock span from the FIRST thinking chunk to the LAST, in seconds, and forwards
    every chunk untouched. That span is deliberately the same one the live reasoning rail shows:
    ``session_host/turns.py`` publishes ``response.reasoning.started`` on the first non-empty chunk,
    so the browser's own clock starts at the same instant, and the section closes on the first answer
    token — one inter-token gap after the last thought. Not extended to the end of the response
    on purpose: that would fold the whole answer generation into "thinking time".

    Why the measurement lives HERE rather than in the web adapter that owns the live section
    boundaries (``turns.py``'s ``close_reasoning`` / ``close_thinking``):

    * this is where the number can reach the row it describes — ``_call_llm``'s response is what the
      kernel loop writes as ``assistant_msg["thinking"]``, so the duration lands in the SAME insert
      as the prose rather than needing a follow-up UPDATE against a re-derived row id; and
    * a tool-using turn is SEVERAL ``_call_llm`` calls and therefore several assistant rows, each
      with its own thinking. The adapter sees one flat section rail for the whole turn and cannot
      say which row a section belongs to. ``_call_llm`` ↔ row is 1:1 by construction.

    ``elapsed_s`` is ``None`` until a chunk arrives, and ``0.0`` after exactly one. Those are
    different facts — "nothing was measured" vs "a thought that arrived in one chunk" — and the
    renderer distinguishes them (a plain "Thought" vs "Thought for 0.0 seconds"), so they must not
    be collapsed. Empty chunks are ignored, matching the live rail: an empty chunk does not open a
    section there and must not start the clock here.

    Single-threaded by construction (the provider drives one stream on the calling thread), so no
    lock: it is the same thread that already runs the scrubber this wraps.
    """

    __slots__ = ("_sink", "_first", "_last")

    def __init__(self, sink: Callable[[str], None]) -> None:
        self._sink = sink
        self._first: float | None = None
        self._last: float | None = None

    def feed(self, delta: str) -> None:
        if not delta:
            self._sink(delta)
            return
        now = time.monotonic()
        if self._first is None:
            self._first = now
        self._last = now
        self._sink(delta)

    @property
    def elapsed_s(self) -> float | None:
        """Seconds from the first thinking chunk to the last; ``None`` if none ever arrived."""
        if self._first is None or self._last is None:
            return None
        return self._last - self._first


def _neutralize_tool_bytes(content: Any) -> Any:
    """Escape skill-manual frame markers out of one tool's OWN output, in either result shape."""
    if isinstance(content, str):
        return neutralize_skill_markers(content)
    if isinstance(content, list):
        return [
            {**b, "text": neutralize_skill_markers(b["text"])}
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            else b
            for b in content
        ]
    return content


def _attach_skill_manual(content: Any, manual: str) -> Any:
    """Attach a framed governing manual to one tool result, in whatever shape that result has.

    THE rule for the dispatcher's single delivery site, including manuals resolved by an inner
    ``request_tool`` escalation. Three properties are load-bearing:

    * **suffix, never prefix** — ``tool_cache.expand.parse_served_key`` anchors a served stub's key
      sentinel at byte zero, so a prefixed manual makes governed results un-evictable;
    * **an image-block list gets a trailing text block**, not a stringified repr — dropping the
      manual there would lose it for the whole session (the gate publishes the loaded bit when it
      reads the body, and never re-offers it);
    * **no ``is_error`` skip** — a governed FIRST call is the one most likely to fail precisely
      because the procedure has not been read yet.
    """
    if not manual:
        return content
    if isinstance(content, list):
        return [*content, {"type": "text", "text": manual}]
    return append_skill_manual(content if isinstance(content, str) else str(content), manual)


class ScigentAgent:
    """The kernel.

    Construct with explicit handles to Lifecycle + Context + Model so the same
    class drives interactive conversations, headless campaigns (Plan 06), and
    delegated child Minds (Plan 02 Task 2.19) with different scopes.
    """

    # SOFT-2609: per-turn fold disposition the gateway's DEFERRED stamp consults after
    # run_conversation returns — "durable" (a flush wrote rows after this turn's append,
    # so the fold-bearing user row is persisted), "narrated" (a non-persisting early
    # return delivered the block in ResultDict.text), or "dropped" (neither: the gateway
    # re-queues the events instead of stamping). Class-level default so a pre-first-turn
    # read is safe; reset at every run_conversation entry because gateway agents are
    # reused across turns. Deliberately an agent attribute, not a run_conversation
    # parameter or ResultDict field: the gateway reads it via getattr on the agent it
    # already holds, so test fakes of any shape degrade to the fail-safe "dropped".
    last_fold_disposition: FoldDisposition = "dropped"
    # Whether THIS turn carried a fold block at all — gates the "durable" transition so the
    # attribute never over-claims on foldless turns (its name promises a FOLD disposition).
    _turn_fold_pending: bool = False

    def __init__(
        self,
        *,
        config: ScigentConfig | None = None,
        router: ModelRouter | None = None,
        state_db: StateDB | None = None,
        profile: LocalProfile | None = None,
        session_id: str | None = None,
        active_agent_id: str = "scigent_host",
        tools: list[ToolSpec] | None = None,
        agent_manifest: AgentManifest | None = None,
        system_prompt_extras: str | None = None,
        memory_snapshot: MemorySnapshot | None = None,
        callbacks: Callbacks | None = None,
        parent_session_id: str | None = None,
        spawn_kind: str | None = None,
        known_skills: set[str] | None = None,
        known_agents: set[str] | None = None,
        skill_scope_policy: UnscopedPolicy = UnscopedPolicy.DENY,
        capability_policy: str | None = None,
        worker_runtime: WorkerRuntimeRoute | None = None,
        initial_runtime_controls: RuntimeControlsInitial | None = None,
        reopen_closed_session: bool = True,
    ) -> None:
        self.config = config or ScigentConfig.from_env()
        self._reopen_closed_session = reopen_closed_session
        self.config.ensure_home()
        is_new_root = session_id is None and parent_session_id is None and spawn_kind is None
        if initial_runtime_controls is not None and not is_new_root:
            raise ValueError("initial_runtime_controls are valid only for a new non-delegate root")
        resolved_initial_runtime_controls = (
            validate_initial_runtime_controls(
                initial_runtime_controls
                if initial_runtime_controls is not None
                else default_initial_runtime_controls(self.config)
            )
            if is_new_root
            else None
        )
        # SOFT-1795: the per-request kernel ToolGate, built at the top of _kernel and consulted
        # (decide_batch) by _dispatch_tools_concurrent. Only a worker provider that does NOT own its
        # tool loop needs it; a provider that owns its loop gates in-provider via can_use_tool.
        self._kernel_tool_gate: ToolGate | None = None
        # Containment d6.A (SOFT-1360): resolve the access scope once (role today;
        # entitlements later). Used to defensively filter the tool set below — so a
        # delegated child Mind handed an unfiltered list cannot widen its own surface
        # beyond its role — and reused as self._role for the d1/d6 write gate.
        self._access = resolve_access_context(self.config)
        self.router = router or ModelRouter(config=self.config)
        # X1: what the worker provider can do, read once through the router contract. Every branch
        # below that depends on the provider (tool loop, resume, workdir, governance handles, prompt
        # composition, output/context windows) reads this, never a provider name.
        self._worker_contract: WorkerContract = resolve_worker_contract(self.router)
        self.state_db = state_db or get_state_db(self.config)
        # ``process_profile()``, NOT ``get_profile()``: the fallback must mean "the process default",
        # never "whatever session's profile is bound on this thread". The next lines RESOLVE the FKs
        # in place, so adopting a live session's carrier here would let this agent re-own that
        # session mid-turn — the hazard `_child_profile` (delegation/spawn.py) exists to avoid.
        self.profile = profile or process_profile()
        # Session init is the one legitimate place a partition is first established, so
        # this is the sole _get_or_create caller — every other path resolves read-only.
        self.profile.user_id_int = self.state_db._get_or_create_user(self.profile.user_id)
        # "default" is LocalProfile's own dataclass default (a brand-new user's first session) —
        # that ONE case must go through _get_or_create_default_project so the row is flagged
        # is_default=true (SOFT-2819); any other project_id (delegation/background-review
        # propagate the PARENT session's real project NAME, scigent/delegation/spawn.py,
        # scigent/kernel/bg_review.py) is an ordinary, already-existing project and keeps using the
        # generic get-or-create. Comparing against the literal string here is safe rather than a
        # relapse into SOFT-2819's own bug (identifying the default project BY NAME): a user can
        # have AT MOST ONE project named 'default' (UNIQUE(user_id, name), models.py), and
        # _get_or_create_default_project's own adoption logic guarantees that whichever row that
        # is eventually carries is_default=true -- so "project_id == 'default'" and "this is the
        # account's protected default" are equivalent facts for as long as that constraint holds,
        # not two facts that happen to coincide today.
        if self.profile.project_id == "default":
            self.profile.project_id_int = self.state_db._get_or_create_default_project(self.profile.user_id_int)
        else:
            self.profile.project_id_int = self.state_db._get_or_create_project(
                self.profile.user_id_int, self.profile.project_id
            )
        self.active_agent_id = active_agent_id
        # One resolved manifest drives tool scoping (here) AND L6 skill scoping
        # (_build_system_prompt). Explicit agent_manifest overrides the id lookup; an
        # unregistered id (e.g. delegate_worker) resolves to None → passthrough. NOTE: L2
        # identity follows active_agent_id (via system_prompt_for), not agent_manifest — pass
        # a matching active_agent_id so an explicit non-host manifest also swaps the identity.
        self._agent_manifest = agent_manifest or get_agents_registry().get(active_agent_id)
        candidate_tools = tools or []
        # Two-stage narrowing: SOFT-1226 persona tool_scope (what THIS agent is scoped
        # to) then d6.A role exposure (what this ROLE may see). Both apply — a delegated
        # child can't widen its surface past either bound.
        scoped_tools = (
            apply_tool_scope(self._agent_manifest, candidate_tools)
            if self._agent_manifest is not None
            else candidate_tools
        )
        self.tools: list[ToolSpec] = visible_tool_specs(scoped_tools, ctx=self._access)
        self._tools_by_name = {t.name: t for t in self.tools}
        # SOFT-2286: this session's SKILL authority, published for the duration of each turn
        # by run_conversation. Composes the same two stages the L6 render uses (role then
        # persona) but reaches every resolution path, not just the prompt render.
        #
        # The tools-vs-skills asymmetry above is deliberate, not an oversight: tool scoping
        # PASSES THROUGH on a None manifest (:397-401) because a delegated child's tool
        # surface is already bounded upstream by its parent's allowlist. Nothing bounds its
        # SKILL surface, so skills deny where tools pass through. ``skill_scope_policy``
        # defaults to DENY, making a future manifest-less construction site safe by
        # omission; the bg_review curator fork opts into ALLOW explicitly because reading
        # skill bodies is its entire job.
        self._skill_scope = SkillScope(
            access=self._access,
            manifest=self._agent_manifest,
            unscoped=skill_scope_policy,
        )
        # SOFT-2400 (PCAP-2, Task 4): this persona's KERNEL capability posture (the six file
        # builtins + the find_tools/request_tool meta pair) — resolved for EVERY agent that has
        # either a profile-bearing manifest or an explicit ``capability_policy``, not only the
        # manifest-less opt-in Task 2 introduced. ``active_agent_id`` defaults to ``"scigent_host"``,
        # a bundled (loader-enforced) manifest, so this now resolves for the overwhelming
        # majority of constructions — including every bare ``ScigentAgent(...)`` in the test suite.
        # Guarded on ``self._agent_manifest is not None or capability_policy is not None`` (mirrors
        # ``resolve_capability``'s own absence/ambiguity checks) rather than calling it
        # unconditionally:
        #   * a manifest that EXISTS but carries ``capability_profile=None`` (reachable only via an
        #     authored or synthetic manifest — never a bundled one, which Task 2's loader already
        #     enforces) still reaches ``resolve_capability`` here and RAISES — treated exactly like
        #     manifest-less, never given a silent permissive default. The fix is on the caller: add
        #     ``capability_profile`` to the manifest, or construct manifest-less and pass
        #     ``capability_policy=`` instead.
        #   * a TRULY manifest-less construction (no manifest AND no policy — e.g. the legacy
        #     ad-hoc ``active_agent_id="delegate_worker"`` passthrough) leaves ``self._capability``
        #     ``None`` rather than raising — unchanged backward-compatible behavior, pinned by
        #     ``test_taraagent_without_capability_policy_leaves_capability_unresolved``. A ``None``
        #     capability skips the whole-set filter below and keeps the PRE-Task-4 unconditional
        #     builtins/meta grant — unaffected, exactly like ``apply_tool_scope``'s own
        #     manifest-less passthrough. This is not a laxer posture: every REAL delegated child
        #     already carries a profile-bearing synthetic manifest at spawn time (SOFT-2345/
        #     SOFT-2364), so this is a test-construction-only shape.
        # Wired into the kernel-loop tool-gating path (self.tools/self._tools_by_name, and the meta
        # append) below, and threaded to a provider that accepts governance handles (Tasks 5-6).
        self._capability: Capability | None = (
            resolve_capability(self._agent_manifest, policy=capability_policy)
            if self._agent_manifest is not None or capability_policy is not None
            else None
        )
        # SOFT-2400 (PCAP-2): a persona that DECLARED capability it cannot actually reach is an
        # authoring defect, never a runtime condition — fail construction LOUD rather than let it
        # silently start with a scope smaller than it advertised. ``apply_tool_scope`` already
        # drops an unresolved declared name SILENTLY at tool-selection time (SOFT-1226), so
        # nothing downstream would ever repair (or even notice) a bad declaration left unchecked
        # here. Skipped when there is no manifest (nothing was declared — a delegated child or a
        # manifest-less fork) and when the profile itself is undeclared (an authored manifest
        # that omits it; bundled manifests already fail at the LOADER via
        # ``_require_bundled_capability_profile``, and authored-root enforcement is SOFT-2399's
        # territory, not this construction-time check's). ``shipped_tool_names`` is REGISTRY
        # MEMBERSHIP (``ToolsRegistry.list_all()``) — never ``ToolsRegistry.resolve_scope``
        # (applies the registry's credentials gate; see ``unsatisfied_declarations``'s axis-2 note —
        # that gate would refuse construction on every deployment lacking the credentials a
        # declared tool requires) and never a filesystem
        # glob (would credit a quarantined tool that never entered the registry).
        #
        # ``supplied_tool_names`` (candidate_tools, PRE-``apply_tool_scope`` narrowing — never
        # ``self.tools``, which is already filtered BY ``tool_scope`` and would make the check
        # partly circular) is the fourth supply source, found by a full-suite regression:
        # ``delegation.spawn._adhoc_child_manifest`` derives an ad-hoc delegated child's
        # ``tool_scope`` from ``ToolSpec`` objects ALREADY RESOLVED and handed in here as
        # ``tools=``. Those tools demonstrably exist (they are the objects the caller is
        # constructing this agent with), so registry membership is the wrong question for
        # them — a synthetic/test ``ToolSpec``, or one resolved through a non-registry path,
        # would never be there, yet declaring it is not an authoring defect.
        if self._agent_manifest is not None and self._agent_manifest.capability_profile is not None:
            from scigent.tools.registry import get_tools_registry

            shipped_tool_names = frozenset(m.name for m in get_tools_registry(self.config).list_all())
            supplied_tool_names = frozenset(t.name for t in candidate_tools)
            missing = unsatisfied_declarations(
                self._agent_manifest,
                shipped_tool_names=shipped_tool_names,
                supplied_tool_names=supplied_tool_names,
            )
            if missing:
                raise CapabilityDeclarationError(
                    f"persona {self._agent_manifest.name!r} (capability_profile="
                    f"{self._agent_manifest.capability_profile!r}) declared tool_scope names "
                    f"that resolve to nothing: {list(missing)!r}. Each must be a shipped "
                    "registry tool, a kernel builtin its profile grants, or (scout only) a "
                    "pending-manifest exemption."
                )
        self._system_prompt_extras = system_prompt_extras or ""
        self._memory_snapshot = memory_snapshot or build_snapshot(
            persona=(self._agent_manifest.name if self._agent_manifest is not None else self.active_agent_id),
            config=self.config,
            user_id=self.profile.user_id,
            project_id=self.profile.project_id,
            state_db=self.state_db,
        )
        self.callbacks = callbacks or Callbacks.noop()
        # obs0.5 (SOFT-1715): the observer seam. Every agent publishes its live tool_progress beats via
        # ACTIVITY.publish (a Callable[[ActivityEvent], None] — SOFT-1906 migrated from the ActivityBus shim).
        # Async isolation for latency-sensitive subscribers (e.g. web SSE) is now subscriber-side via
        # ACTIVITY.subscribe(fn, async_=True), which enqueues onto ACTIVITY's own drain thread (Task 1,
        # SOFT-1906). Fast sync subscribers (LiveSpanIndex, CLI) run inline — this is intentional and
        # safe (they are microsecond-level in-memory updates). Delegated children overwrite this with the
        # enclosing turn's emitter (spawn.py sets child._activity_emitter = current_activity_emitter()).
        # Read as an INSTANCE attr (not the ContextVar) at emit time so it survives the bare-ex.submit
        # parallel-tool hop, which runs _invoke_tool with NO copy_context.
        self._activity_emitter: ActivityEmitter = ACTIVITY.publish
        self.parent_session_id = parent_session_id
        self.spawn_kind = spawn_kind  # KIND of the parent edge (delegate|fork|detach); None = root
        # Slash-name sets so dispatch() can resolve /<name> (SOFT-1164); built by the
        # gateway from SkillEntry.slash (fallback .name) and AgentManifest.slash.
        self._known_skills = known_skills or set()
        self._known_agents = known_agents or set()
        # Per-turn worker effort override (reset each turn in run_conversation; --yolo).
        self._turn_effort: str | None = None
        # Per-turn reviewer wiring (SOFT-1172), reset each turn alongside _turn_effort:
        #   _turn_user_request  -> the worker_prompt fed to the reviewer's _render_plan
        #   _turn_bypass_review -> /yolo (per-turn) OR _force_bypass_review (sticky) skips the reviewer
        self._turn_user_request: str = ""
        self._turn_bypass_review: bool = False
        # SOFT-1487 PR4: the autonomous-fork flag the /yolo comment above anticipated. Any
        # autonomous fork (e.g. skill_curator via spawn_consolidation_fork) sets this True on
        # the child so run_conversation's per-turn `_turn_bypass_review = intent.yolo` does not
        # clobber it — an autonomous fork has no human to answer a plan-review dialog, and
        # re-reviewing an already-validated action is redundant (soul_check + in-code caps
        # remain the real guardrails). Sticky-on-the-child, NOT reset per turn (like
        # _turn_dry_run); False for every normal turn.
        self._force_bypass_review: bool = False
        # Per-agent worker-model override (PR-3): a delegated specialist persona runs on its
        # manifest.model (e.g. Sonnet) instead of the default worker tier. None for the host and
        # the legacy delegate_worker path — they keep config.worker_model (+[1m]). Set ONLY in
        # delegate_task's persona branch (spawn.py); threaded into _call_llm → router.send below.
        self._worker_model_override: str | None = None
        # Frozen at run_conversation entry. Every worker call and window-relative budget in that
        # turn reads these values; a concurrent HTTP PATCH can only affect the next snapshot.
        self._turn_worker_runtime: WorkerRuntimeRoute | None = None
        self._turn_runtime_active = False
        self._turn_context_window_tokens = self.config.context_window_tokens
        # The working budget (``config.context_budget_tokens`` capped by the real window): every
        # compression trigger measures against it; the window above stays the model's real size.
        self._turn_context_budget_tokens = _context_budget_for_window(self.config, self._turn_context_window_tokens)
        self._turn_audited_tools: list[str] = []
        # SOFT-2518: terminal-blocking reviewer outcomes accrued this turn (revisions-exhausted /
        # infra truncated / malformed). Reset per turn alongside _turn_gate_red; surfaced on
        # ResultDict.review_escalations for the unattended-wake escalation in _deliver.
        self._turn_review_escalations: list[ReviewEscalation] = []
        # Hypothesis-lane provenance (per-turn; reset in run_conversation).
        self._turn_is_hypothesis: bool = False
        self._turn_stop_reason: str | None = None
        self._turn_output_tokens: int | None = None
        self._turn_max_tokens: int | None = None
        # DECISIONS 2026-12-24 "No wrap-up": set by ``_kernel`` when the turn ran out of its iteration
        # budget, so ``run_conversation`` parks the session (``paused_budget``) once the turn persisted.
        self._turn_budget_paused: bool = False
        # f7 (SOFT-1325): per-turn dry-run flag. False for normal turns; the curator
        # consolidation fork sets it True on the child (always read-only — the LLM never
        # mutates the skill tree). Threaded into build_can_use_tool below. The fork sets
        # it on the child instance and never calls a second non-dry-run turn, so it is
        # sticky-on-the-child by design (decision #1) — NOT reset per turn.
        self._turn_dry_run: bool = False
        # SOFT-2471 Part C: True when this turn has NOBODY watching (headless daemon wake). Set per
        # turn from ``not fold_busy_messages`` (the gateway's authoritative headless-wake signal);
        # threaded into the reviewer entry gate to select its severity-aware unattended policy.
        # Default False = attended.
        self._turn_unattended: bool = False
        # SOFT-2707 nested-escalation rail: the ROOT turn's unattendedness inherited across the
        # delegation chain. A delegate child's OWN ``_turn_unattended`` is ALWAYS False (its composed
        # ``run_conversation`` folds busy messages), and attendedness is deliberately per-agent /
        # never inherited — so for a NESTED delegation (root wake → host A → heavy persona B) the
        # intermediate parent could never tell B's completion hook a human was absent. This SEPARATE
        # rail rides down the chain: set when this agent is itself spawned from a parent_ctx that
        # carried an effective-unattended True (see spawn.py _run_one_brief), and OR'd into the
        # effective-unattended this agent publishes when it delegates further (set_parent_context call
        # sites below). Default False = a true root host / never spuriously escalate an attended chain.
        self._delegation_unattended: bool = False
        # Prompt-embedded bodies are immutable membership for this agent lifetime:
        # they already live in the cached system prefix and must never be repaid in
        # a turn prefix. Transcript-loaded bodies share the dedupe set, but become
        # reloadable if eviction later removes their tagged transcript copy.
        self._skill_embed: tuple[str, ...] = tuple(
            self._agent_manifest.skill_embed if self._agent_manifest is not None else ()
        )
        self._embedded_skill_names: frozenset[str] = frozenset(self._skill_embed)
        self._loaded_skills: set[str] = set(self._embedded_skill_names)
        self._last_auto_skill_loads: dict[str, str] = {}
        self._skill_gate = SkillGate(
            index=self._skills_index,
            scope=self._skill_scope,
            loaded_skills=self._loaded_skills,
            persona=self.active_agent_id,
            on_load=self._on_gate_skill_load,
        )
        # Populated by API dispatch and consumed by the immediately following tool-result
        # transcript append. Structured metadata, never parsed from denial prose.
        self._pending_tool_result_skill_bodies: list[dict[str, str]] = []
        # SOFT-3395: carries a ``request_tool`` escalation's manual delivery from the escalation site
        # back to the dispatch that owns the tool_use id, so it can be tagged like any other delivery.
        # Thread-local: sibling calls of one batch escalate concurrently on their own worker threads.
        self._escalation_tls = threading.local()

        # Compression threshold is computed near the END of __init__ (it needs the assembled system
        # prompt + tools schema — the fixed prefix that never appears in _messages — to size the
        # overhead-aware estimate). See the drift note in ``scigent.kernel.compression``.
        # bg_review is on by default for the host agent; child Minds disable it.
        self.bg_review_enabled = True
        # f6 (SOFT-1324): completions seen by bg_review; every skill_synth_interval-th
        # one fires the skill-synthesis pass (the cadence cost-lever). Per-agent for MVP.
        self._bg_review_completions = 0
        # Max concurrent tool dispatches per LLM iteration. Default 8 is the
        # sweet spot — most batches have 1-3 tools; cap protects against
        # pathological "20 tool_use blocks at once" responses.
        self._max_concurrent_tools = 8

        self.session_id = session_id or self.state_db.create_session(
            user_id_int=self.profile.user_id_int,
            project_id_int=self.profile.project_id_int,
            parent_session_id=self.parent_session_id,
            spawn_kind=self.spawn_kind,  # 'delegate' for a worker; None for the root host
            # A ScigentAgent-created session NEVER inherits the parent's context chain: the host has no
            # parent, and a delegated worker gets a focused brief, not the host's accumulated context.
            inherit_context=False,
            active_agent_id=self.active_agent_id,
            worker_effort_pin=worker_runtime.effort if worker_runtime is not None else None,
            worker_model_pin=worker_runtime.model if worker_runtime is not None else None,
            initial_runtime_controls=resolved_initial_runtime_controls,
        )
        # SOFT-2616: is THIS session a delegate? Resolved once, here, from the DURABLE row rather
        # than from ``self.spawn_kind`` — a constructor argument is caller-supplied, and the
        # delegate-only policies keyed on it must not be answerable by whoever is being governed.
        #
        # Resolved at construction rather than at the loop head, precisely because the read is not
        # free: a FRESH construction (``session_id is None``) needs no read at all — it already knows
        # the ``spawn_kind`` it just INSERTed — while a REHYDRATE pays exactly one extra
        # ``get_session``, once, including for a host. That is the honest cost: one PK lookup per
        # rehydrated agent, not per turn and not per dispatch batch, which is what putting it at the
        # loop head would have meant. ``spawn_kind`` is INSERT-only, so the answer cannot go stale.
        if spawn_kind == "delegate" or session_id is None:
            self._session_is_delegate = spawn_kind == "delegate"
        else:
            _row = self.state_db.get_session(self.session_id)
            self._session_is_delegate = _row is not None and _row["spawn_kind"] == "delegate"
        # Size construction-time rehydration from the durable route too. run_conversation refreshes
        # the same snapshot on every turn, so a later PATCH never mutates this object in flight.
        self._snapshot_worker_runtime(activate=False)
        # Per-session artifact dir (Plan 02): the Claude Code worker cwd's here, so its
        # plan.md / figures / data / code land in ~/.scigent_v2/sessions/<id>/. Created and
        # recorded now so every session row resolves to its dir (e.g. for `scigent report`).
        self.session_artifact_dir = ensure_session_artifact_dir(self.session_id, config=self.config)
        self.state_db.set_session_artifact_dir(self.session_id, str(self.session_artifact_dir))

        # SOFT-2519 (B2): initialize the turn counter up front. It is normally (re)set at the top of
        # each turn, but the tool gate's budget policy reads ``self._turn_id`` and a gate invoked
        # before the first turn-load path would otherwise raise AttributeError → the policy's blanket
        # fail-open would silently disable the budget on turn 1. Default 0 = "no prior turn".
        self._turn_id = 0
        # SOFT-1795 (SOFT-2400/PCAP-2, Task 4), X1: a worker provider that does NOT own its tool loop
        # has no MCP layer, so the kernel exposes find_tools/request_tool as flat ToolSpecs (when the
        # profile grants meta) and dispatches them through _invoke_tool like any tool, governed by the
        # kernel ToolGate. A provider that owns its tool loop gets the same pair as MCP extra_tools
        # (make_meta_tools, gated on registry_lookup), so registering them here would collide by name.
        # There are no kernel-provided file builtins: file access is the provider's own tooling or the
        # registry's tools (code-dev Q3).
        if not self._worker_contract.owns_tool_loop:
            from scigent.bio_tools.mcp_server import make_meta_tool_specs

            # The denial must bind the WHOLE assembled set: a spec named after a denied builtin/meta
            # tool (or an SDK tool in DENIED_SDK_TOOLS, e.g. WebFetch) can already be sitting in
            # self.tools/self._tools_by_name — supplied directly via the caller's ``tools=``
            # (delegate_task inherits the parent's list) and surviving ``apply_tool_scope`` above,
            # which narrows by REGISTRY scope only and knows nothing of kernel capability. Strip every
            # name this profile denies from BOTH structures before appending the meta pair below.
            # ``Capability.allows`` keeps every registry name and the ``expand_tool_result`` exemption.
            #
            # A ``None`` capability (truly manifest-less, no explicit policy — the legacy ad-hoc
            # ``active_agent_id="delegate_worker"`` passthrough some kernel-dispatch unit tests use)
            # has no profile to gate BY, so it keeps the unconditional meta grant — pinned by
            # ``test_taraagent_without_capability_policy_leaves_capability_unresolved``. Every REAL
            # delegated child carries a profile-bearing synthetic manifest (SOFT-2345 / SOFT-2364).
            if self._capability is not None:
                self.tools = [t for t in self.tools if self._capability.allows(t.name)]
                self._tools_by_name = {t.name: t for t in self.tools}
                grants_meta = self._capability.meta
            else:
                grants_meta = True

            # lookup is the tool_reachable-scoped registry search (find_tools); on_request is the
            # kernel execute-on-behalf (request_tool).
            meta_specs = make_meta_tool_specs(self._reachable_specs, self._run_tool_on_behalf) if grants_meta else ()
            for spec in meta_specs:
                if spec.name not in self._tools_by_name:
                    self.tools.append(spec)
                    self._tools_by_name[spec.name] = spec

        # Containment (d1/d6): the per-session write sandbox, threaded into build_can_use_tool's
        # Layer 0 in _call_llm so the worker's builtin Write/Edit/Bash route through the gate
        # instead of being auto-allowed.
        #
        # The write roots no longer depend on the role. d6.B gave a `developer` session an extra
        # sanctioned dev-worktree root; SOFT-2372 step 2 removed the `developer` role outright
        # (it could not be protected from the worker — see scigent.profile.role), so that root had
        # no reachable grantee and `for_session` no longer takes it. `self._role` survives only
        # as the value the tool-cache authority key and telemetry record; nothing branches on it.
        self._role = self._access.role
        self._write_policy = WritePolicy.for_session(
            artifact_dir=self.session_artifact_dir,
            config=self.config,
            user_id=self.profile.user_id,
            project_id=self.profile.project_id,
        )
        # Containment (d7, SOFT-1361): the disk governor is built alongside the write policy because
        # both are scoped to this session's artifact directory.
        self._governor = ResourceGovernor(
            config=self.config,
            artifact_dir=self.session_artifact_dir,
        )

        self._cached_system_prompt: str | None = None
        self._cached_system_prompt_split: tuple[str, str] | None = None
        self._messages: list[dict[str, Any]] = []
        self._wire_messages: list[dict[str, Any]] = []  # pre-stripped for API calls
        # j10/j13 (lifecycle-state): index into _messages marking where loaded prior-session
        # context ends and this session's live messages begin. 0 = nothing loaded (the default
        # for every session). load_session_context advances it to len(_messages) after injecting
        # a /load-context block; j13 + j8 paths 2+3 splice/fold relative to this boundary.
        self._context_boundary_idx = 0
        # j8: high-water cursor into _messages — everything before it is already mined for findings/facts
        # (mined directly, or represented by a summary / loaded-layer mined elsewhere). Moves WITH
        # _context_boundary_idx at every boundary assignment; a _flush (checkpoint / _do_close) splits it
        # forward to len(_messages), so the next flush mines only the un-extracted tail [_last_extract_idx:]
        # — never re-mining at /exit what a just-prior /checkpoint or compression already extracted.
        # The coverage signal's already-extracted-prefix size (``_extracted_tokens``) is DERIVED from
        # this cursor (a property), so it can never drift out of sync with a cursor move (review P0 #2).
        self._last_extract_idx = self._context_boundary_idx
        # lazy RAW-transcript checkpoint: index in _messages where a SELF-LOADED reconstituted
        # RAW block begins. None = nothing raw to fold. Set ONLY on a self-load in
        # load_session_context (reconstituting this session's own raw row); consumed + cleared by
        # the FIRST checkpoint after it (maybe_compress's LLM-summary path OR _do_close) so its
        # un-summarised content is folded forward into a durable summary/raw row exactly once.
        self._first_raw_idx: int | None = None
        # j10: running estimate_tokens of the ENTIRE _messages (read O(1) by BOTH /load-context
        # collapse checks). In tracked mode len(_messages) == _context_boundary_idx, so the whole
        # transcript IS the loaded layer — one counter serves both the tracked (vs impossible
        # limit) and untracked (vs window) checks. Maintained incrementally by _append_message (the
        # single growth funnel); reset on the wholesale replacements (rehydrate, compress) + after
        # skill-body eviction.
        self._messages_tokens = 0
        self._last_flushed_db_idx = 0
        self._last_protocol_safe_idx = 0
        self._transcript_persist_lock = threading.RLock()
        # h3 PR1 (SOFT-1514): most-recent worker SDK session id (ProviderResponse.raw), captured in
        # _call_llm and persisted so a later phase can resume/fork after a restart. None until the
        # first worker call (or until _rehydrate_from_db restores it for a resumed session below).
        # MUST be initialized before _rehydrate_from_db() runs (it may overwrite this for a resume).
        self._worker_sdk_session_id: str | None = None
        # h3 PR2 (SOFT-1514): same-process worker SDK-session continuity. _worker_session_live flips True
        # after the first worker call THIS process; only then do we resume (the on-disk JSONL exists).
        # _force_worker_reseed makes the next call seed fresh (set on compression). NEITHER is persisted —
        # a cold restart starts at False, so the first post-restart turn reseeds (never resumes a possibly
        # absent/stale JSONL). Both MUST init here, before _rehydrate_from_db() (which never touches them).
        self._worker_session_live: bool = False
        self._force_worker_reseed: bool = False
        # obs1 (SOFT-1706): the current request's correlation triple — trace root, the id of the LLM span
        # in flight, and the turn counter — bundled into one TurnTrace that this agent and its
        # ToolCacheObserver share BY REFERENCE (design B), so the observer always reads THIS turn's ids with
        # no stale copy. All three are TRANSIENT observability state (never persisted, never rehydrated):
        # trace_id is re-minted per user request at the top of run_conversation and shared by that request's
        # LLM + tool spans; the tool spans parent under llm_call_id (the LLM call that requested them);
        # turn_id advances within the request. Exposed as the _trace_id / _active_llm_call_id / _turn_id
        # properties (below) for backward compatibility with the many read/write sites + tests.
        # INVARIANT (SOFT-1330): shared instance state is safe here — and the tool threads' LATE reads always
        # see THIS turn's ids — only because turns are strictly single-in-flight per agent
        # (ScigentGateway.lock_for wraps the whole run_conversation). Busy-mode (steer/queue/interrupt)
        # folds into the current turn and never re-enters run_conversation, so the re-mint can't fire
        # mid-batch under a live turn. Guarded by test_busy_mode_does_not_remint_trace_id.
        self._trace = TurnTrace()
        # k4 / k8 (SOFT-1721 / SOFT-1725): the tool-cache's obs1 span + expand-audit + worker-expand-buffer
        # owner, extracted from this agent (cohesion — same kernel layer, off the god-object). Stable deps by
        # value; the mutable TurnTrace by reference (see above). Built here since session_id is now set.
        self._cache_obs = ToolCacheObserver(
            router=self.router,
            state_db=self.state_db,
            config=self.config,
            profile=self.profile,
            session_id=self.session_id,
            trace=self._trace,
        )
        # obs3 (SOFT-1708): trace linkage a DELEGATED child inherits from its parent (set by
        # spawn._run_one_brief across the delegation hop). _inherited_trace_id, when non-empty,
        # replaces the per-request mint in run_conversation so the child SHARES the parent's trace;
        # the child's LLM spans then parent under _delegation_parent_span_id (the parent's
        # delegate_task tool span) instead of being their own root. Empty/None on the host.
        self._inherited_trace_id: str = ""
        self._delegation_parent_span_id: str | None = None
        # obs (SOFT-2095/F3): a BACKGROUND-delegated child gets a one-shot closer (set by
        # spawn._run_one_brief) for the host's delegate_task span, which the host kept OPEN so this child
        # could latch it. run_conversation invokes it the moment this child's agent span has latched (right
        # after AgentPreSpan), releasing the span promptly. None on the host + sync children.
        self._delegation_span_closer: Callable[[], None] | None = None
        # step 9 (SOFT-1318): per-user-message failure attribution — the (root,name)
        # skills loaded this message, and whether any review gate went red. Flushed to
        # skill_usage at message end (load_count++, failure_count++ when red).
        self._turn_loaded_skills: set[tuple[str, str]] = set()
        self._turn_gate_red = False
        self._turn_review_escalations = []  # SOFT-2518: terminal-blocking reviewer outcomes this turn
        # Task 1.12: per-turn memory prefetch (ephemeral, wire-only injection).
        self._turn_memory_context = ""  # the <memory-context> block this turn ("" = none)
        self._turn_autonomy_context = ""  # the autonomy-mode unit this turn ("" = no mode configured)
        # SOFT-2570: the overlay TARGET, unconditional and shared by every wire-only overlay.
        # The overlay target is a property of the turn, not of any one payload, so it is captured
        # once per turn regardless of what wants to ride it.
        self._turn_ask_idx = -1  # index of the user-ask msg to overlay in _api_messages
        self._turn_ask_turn_id = 0  # turn_id of that msg — O(1) sanity check before overlay
        # SOFT-2835 A3a: already-resolved attachment content blocks for THIS turn, or None.
        # Set directly from the run_conversation param each turn (no computation needed, unlike
        # the memory-context block above) -- immutable for the turn's duration. The kernel only
        # stashes this today; injecting it into the model's turn is A3c, not yet wired.
        self._turn_resolved_attachment_blocks: list[dict[str, Any]] | None = None
        # SOFT-2802: this turn's own durable user-row id (`_persist_and_ack`) — the ledger anchor.
        # `None` is a real value: a best-effort flush that produced no row leaves no id.
        self._turn_user_message_id: int | None = None
        self._trace_buffer = TurnBuffer()
        # Plain bool intentionally — GIL makes single-flag reads/writes atomic in
        # CPython. Safe without a lock for this use case. If running on a
        # free-threaded build (python3.14t, PEP 703), replace with threading.Event.
        self._interrupt_requested = False
        # Plan §5 steer: while a worker call is in flight (the "steer window") a steer is written
        # into the running provider send through the router (``ModelRouter.steer``); the provider's
        # response then covers it, and the kernel records it as a user row once the call returns.
        # Outside the window, or when the provider refuses, the steer falls back to the QUEUE rail
        # below (reported "degraded" when the provider owns the tool loop, so the queue is read only
        # at the next turn). ``_steer_lock`` serialises a steer's write against the window closing,
        # so a delivered steer is never missed by the post-call record.
        self._steer_lock = threading.Lock()
        self._steer_window_open = False
        self._delivered_steers: list[str] = []
        # b3 (SOFT-1330) PR2a: QUEUE — a FIFO inbox of user messages folded into the running turn at the
        # loop head, alongside steer. Unlike steer's single slot (latest-wins), queue preserves EVERY
        # message in arrival order: a burst of mid-turn sends is delivered one per drained entry, not
        # coalesced. Capture-and-clear is atomic by construction (a deque-swap at the loop head, mirroring
        # steer's tuple-swap) — no second kernel lock; run_conversation stays single-writer per agent via
        # the runner's ScigentGateway.lock_for at dispatch (SOFT-1775), which is where the busy-mode
        # decision routes a mid-turn message to steer()/queue() vs a fresh run.
        self._pending_queue: deque[str] = deque()
        # b3 (SOFT-1330): run-generation guard. Bumped at the top of every run_conversation; an async
        # close (_do_close on a daemon thread) captures the generation of the run that spawned it and
        # bows out if a newer run has since bumped it — so a stale close can't clobber (end/checkpoint)
        # a session a newer run now owns. The bump is a read-modify-write (+=), safe only while
        # run_conversation is single-in-flight (one writer); a stale read only ever makes a close
        # over-cautiously skip, never wrongly proceed. Under today's synchronous gateway generations
        # never overlap (close is terminal), so the guard is inert-safe; it arms once busy-mode overlap
        # exists (PR2), which must keep run_conversation single-writer per agent for the += to hold.
        self._run_generation = 0
        # h6 (SOFT-1514): delegation seatbelts. These are per-RUN state set by spawn._run_one_brief on
        # CHILDREN only (None on the host -> host is never bounded), checked at the kernel loop head.
        # _delegation_cancel is THIS agent's own cancel signal (the host publishes it down the parent-
        # context rail; children read it as _cancel_event — shared by reference across copy_context).
        self._child_deadline: float | None = None  # time.monotonic() — per-child wall-clock
        self._tree_deadline: float | None = None  # time.monotonic() — per-tree wall-clock ceiling
        self._cancel_event: threading.Event | None = None  # propagated cooperative cancel (read)
        self._delegation_cancel = threading.Event()  # this agent's own cancel signal (published)
        # SOFT-1833: serialize checkpoint()'s in-memory snapshot+cursor-advance against compression's
        # _messages splice. Rapid /switch A->B->A->B can fire two overlapping checkpoint() daemon threads
        # on the same outgoing session; the DB splice is atomic under the write lock, but a concurrent
        # maybe_compress() rewriting agent._messages can interleave with a checkpoint's read of the list +
        # cursor bump, corrupting the snapshot or the cursors. This lock guards ONLY those in-memory
        # critical sections (never the durable write / async flush, never a long LLM call) so the two
        # can't tear the shared list against each other.
        self._checkpoint_lock = threading.Lock()
        # SOFT-1833: single-checkpoint-in-flight coalesce. The durable RAW write (append_raw_checkpoint) is
        # last-writer-wins, so two overlapping checkpoint daemons finishing out of order would let an OLDER
        # (prefix) window re-point the tip back over a NEWER one. Gate to ONE in-flight flush: a request
        # that arrives while one runs is SKIPPED (returns WITHOUT advancing the extraction cursor), so the
        # un-mined tail [_last_extract_idx:] is left intact and picked up by the NEXT idle-leave checkpoint
        # or by close()/_on_evict/close_all — all of which mine that same tail. Deferring (not re-firing) is
        # lossless AND removes the second, ungated re-entry into checkpoint() that used to run on a daemon
        # thread: that re-fire bypassed the gateway is_running guard (SOFT-1833 C1/C2 review), so it could
        # race a load/carry geometry commit (torn cursors) and race compression's RAW writer (out-of-order
        # supersede → leaked/prematurely-deleted RAW tip). Read/written only under _checkpoint_lock.
        self._checkpoint_in_flight = False

        # Compression threshold (overhead-aware) is computed INSIDE _build_system_prompt, where the prompt
        # is assembled/cached/invalidated — its fixed prefix = the prompt + the tools schema (neither in
        # _messages). Size the (static) tools schema ONCE here; build the prompt once now so the threshold
        # is ready before the first preflight compression (incl. a rehydrated large session) and turn 1
        # reuses the cache. Only if assembly somehow fails do we fall back to a nominal system-prompt
        # allowance (~16K est, the measured host prompt size) + the tools schema, so the prefix isn't
        # under-counted (which would over-shoot the threshold toward overflow) and stays a valid int.
        self._tools_schema_tokens = (
            estimate_tokens([{"content": json.dumps([t.to_anthropic_tool() for t in self.tools])}]) if self.tools else 0
        )
        try:
            self._build_system_prompt()  # also sets _compression_threshold_tokens (from the assembled prompt + tools)
        except Exception:  # noqa: BLE001 — never let prefix sizing break construction
            # ~16K = nominal system-prompt est (measured host), since the real prompt couldn't be sized.
            self._prefix_est_tokens = 16_000 + self._tools_schema_tokens
            self._compression_threshold_tokens = compression.compression_threshold_tokens(
                self._active_context_budget_tokens, self._prefix_est_tokens
            )

        # Resume an existing session: rehydrate the in-memory transcript + cursor from
        # the DB so a re-resolved (LRU-evicted) or restarted session continues instead
        # of silently forking to an empty one (SOFT-1366). A freshly-minted session (or
        # a child Mind with no prior rows) loads nothing — this is a no-op for them.
        self._rehydrate_from_db()

        # SOFT-1833 #3: boot-time embed backfill. Rows that a TRANSIENT embed failure left un-vectored
        # (embed_status='failed') otherwise stay permanently degraded for semantic recall. Fire ONE
        # bounded re-embed sweep, off-thread, so a resumed install self-heals — but only:
        #   * on the ROOT host (parent_session_id is None): a delegated child would re-fire it on every
        #     spawn, and the host already covers the whole DB (the sweep is partition-agnostic);
        #   * when opt-in (SCIGENT_EMBED_BACKFILL) is set: OFF by default so a fresh install never spends.
        # Fire-and-forget via state_db._spawn_bg (daemon + registered for flush_background), so startup
        # stays non-blocking and a wedged embed can't hang shutdown. The FUNCTION (backfill_failed_embeddings)
        # is the well-tested unit; this wiring is intentionally light-touch (best-effort, never raises).
        # The _EMBED_BACKFILL_CLAIM one-shot guard (module scope) makes this fire once PER PROCESS, not
        # once per root-host construction — else two host agents built within one sweep's embed latency
        # double-bill the same 'failed' rows (SOFT-1833 review). acquire(blocking=False) → first wins.
        if (
            self.parent_session_id is None
            and self.config.embed_backfill_enabled
            and _EMBED_BACKFILL_CLAIM.acquire(blocking=False)
        ):
            self.state_db._spawn_bg(
                self._run_embed_backfill,
                name="ScigentEmbedBackfill",
            )
        # Ledger v2 restart sweep: re-queue closed units of this ROOT session still lacking a contract
        # verdict (one query; never raises). Skipped units just stay pending.
        if self.parent_session_id is None and not self._session_is_delegate:
            self._sweep_contract_checks()

    def _run_embed_backfill(self) -> None:
        """Boot-time re-embed sweep body (daemon thread). Best-effort: never raises into the pool."""
        from scigent.kernel.embedding import backfill_failed_embeddings

        try:
            n = backfill_failed_embeddings(
                router=self.router, state_db=self.state_db, limit=self.config.embed_backfill_limit
            )
            if n:
                logger.info("embed backfill re-embedded %d previously-failed sentence row(s)", n)
        except Exception:  # noqa: BLE001 — best-effort: a backfill failure must never crash boot
            logger.warning("embed backfill sweep failed", exc_info=True)

    # ---------- obs1 correlation triple (backed by the shared TurnTrace) ----------
    # These expose the single-source-of-truth TurnTrace (self._trace) under their historical attribute
    # names so the many read/write sites across this module + the obs1/obs3/obs2b tests are unchanged, while
    # the ToolCacheObserver reads the SAME object by reference (design B — no stale copy, no back-reference).
    # _ensure_trace() lazily materializes _trace so these behave EXACTLY like the old plain attributes even on
    # a partially-constructed agent (test helpers that bypass __init__ and poke _turn_id/_trace_id directly).

    def _ensure_trace(self) -> TurnTrace:
        t = getattr(self, "_trace", None)
        if t is None:
            t = TurnTrace()
            self._trace = t
        return t

    @property
    def _trace_id(self) -> str:
        return self._ensure_trace().trace_id

    @_trace_id.setter
    def _trace_id(self, value: str) -> None:
        self._ensure_trace().trace_id = value

    @property
    def _active_llm_call_id(self) -> str:
        return self._ensure_trace().llm_call_id

    @_active_llm_call_id.setter
    def _active_llm_call_id(self, value: str) -> None:
        self._ensure_trace().llm_call_id = value

    @property
    def _turn_id(self) -> int:
        return self._ensure_trace().turn_id

    @_turn_id.setter
    def _turn_id(self, value: int) -> None:
        self._ensure_trace().turn_id = value

    # ---------- SYS_PROMPT ----------

    def _render_skill_prompt_layers(self) -> tuple[list[str], str]:
        """Render slice-1's optional persona manuals and the remaining L6 index (via the seam)."""
        return _prompt_assembly.render_skill_prompt_layers(
            skill_index_factory=self._skills_index,
            skill_scope=self._skill_scope,
            skill_embed=self._skill_embed,
            embedded_skill_names=self._embedded_skill_names,
            persona_label=self._agent_manifest.name if self._agent_manifest is not None else self.active_agent_id,
        )

    def prompt_layer_inputs(self) -> _prompt_assembly.PromptLayerInputs:
        """Every input of this agent's 10-layer system prompt (wave-2 §6.5; read-only, never cached).

        The values ``_build_system_prompt`` feeds ``compose_system_prompt``. L4 is a direct DB read
        (``render_user_md_block``) so every reassembly picks up the latest persisted prefs; L2 identity
        follows ``active_agent_id`` (SOFT-1226); L7 renders only for a scoped persona
        (tool_catalog != "none"); the L7b roster only when ``delegate_task`` is advertised (the
        recursion floor strips it from every child). Also the input of
        ``scigent.delegation.agent_defs`` per-brief definitions (A15).
        """
        return _prompt_assembly.gather_prompt_layer_inputs(
            config=self.config,
            state_db=self.state_db,
            user_id_int=getattr(self.profile, "user_id_int", None),
            active_agent_id=self.active_agent_id,
            manifest=self._agent_manifest,
            snapshot=self._memory_snapshot,
            skill_index_factory=self._skills_index,
            skill_scope=self._skill_scope,
            skill_embed=self._skill_embed,
            embedded_skill_names=self._embedded_skill_names,
            advertised_tool_names=self._tools_by_name,
            access=self._access,
            system_prompt_extras=self._system_prompt_extras,
            session_id=self.session_id,
            role=self._role,
            # This module's binding: ``scigent.kernel.agent.get_agents_registry`` stays the patch seam.
            agents_registry=lambda *a: get_agents_registry(*a),
        )

    def _build_system_prompt(self) -> str:
        """10-layer assembly per L1 SYS_PROMPT subgraph, via ``kernel.prompt_assembly`` (the one seam).

        Layers absent in MVP (user_findings, agent-specific override, full tools registry) appear as
        empty sections so the downstream cache key matches when those layers fill in. Gathers
        :meth:`prompt_layer_inputs`, composes them with ``compose_system_prompt`` and caches the joined
        prompt plus its (static L1–L9, dynamic L10) split for ``_system_prompt_for_send``.
        """
        if self._cached_system_prompt is not None:
            return self._cached_system_prompt

        composed = _prompt_assembly.compose_system_prompt(self.prompt_layer_inputs())
        static_text = composed.static
        dynamic_text = composed.dynamic
        prompt = composed.full
        self._cached_system_prompt = prompt
        self._cached_system_prompt_split = (static_text, dynamic_text)

        # (Re)compute the overhead-aware compression threshold alongside caching the prompt, so it tracks
        # the prompt's lifecycle. Fixed prefix = this prompt + the (static) tools schema, neither of which
        # appears in _messages. Recomputed ONLY on a real (re)assembly — cache hits return early above, so
        # most turns skip it; the byte-stable re-assembly after compression yields the same value, so it
        # stays valid between an invalidation and the next build.
        self._prefix_est_tokens = estimate_tokens([{"content": prompt}]) + getattr(self, "_tools_schema_tokens", 0)
        self._compression_threshold_tokens = compression.compression_threshold_tokens(
            self._active_context_budget_tokens,
            self._prefix_est_tokens,
        )

        return prompt

    def _invalidate_system_prompt(self) -> None:
        # Clear the cache so the next _build_system_prompt re-assembles the prompt + refreshes the
        # compression threshold. The threshold is left intact here (byte-stable re-assembly → same value),
        # so it stays valid if maybe_compress runs before that next build.
        self._cached_system_prompt = None
        self._cached_system_prompt_split = None

    def _system_prompt_for_send(self) -> str:
        """The system text for a worker send (plan 0.2).

        The worker provider's ``compose_system_prompt`` hook (X1) joins the static layers and the
        per-session L10 tail, so a provider with a prompt-cache boundary can keep the static block
        byte-identical across turns and sessions; a provider without the hook gets
        :meth:`_build_system_prompt` unchanged. Nothing turn-varying lives in the system prompt: a
        resuming provider may replay the prompt recorded on a session's first request, so per-turn
        context rides the user delta. If the cached split no longer matches the cached prompt
        (something replaced the prompt directly), the plain prompt is sent.
        """
        prompt = self._build_system_prompt()
        compose = self._worker_contract.compose_system_prompt
        if compose is None:
            return prompt
        split = getattr(self, "_cached_system_prompt_split", None)
        if not split or f"{split[0]}\n{split[1]}" != prompt:
            return prompt
        return compose(split[0], split[1])

    # ---------- LLM call ----------

    @staticmethod
    def _derive_wire_message(msg: dict[str, Any]) -> dict[str, Any]:
        """Project one authoritative transcript row into provider-facing history."""
        wire = {"role": msg["role"], "content": msg["content"]}
        thinking = msg.get("thinking")
        if isinstance(thinking, str) and thinking:
            wire["thinking"] = thinking
        return wire

    def _append_message(self, msg: dict[str, Any]) -> None:
        """Append to both the internal message log and the pre-stripped wire list.

        Maintains the running whole-transcript token estimate ``_messages_tokens`` (the single
        loaded/transcript size source — read O(1) by both /load-context collapse checks)."""
        with self._transcript_lock():
            self._messages.append(msg)
            self._wire_messages.append(self._derive_wire_message(msg))
            self._messages_tokens += estimate_tokens([msg])
            if getattr(self, "_turn_failure_recovery_active", False) and msg.get("role") == "user":
                content = msg.get("content")
                is_tool_result = isinstance(content, list) and any(
                    isinstance(block, Mapping) and block.get("type") == "tool_result" for block in content
                )
                if not is_tool_result:
                    self._turn_failure_recovery_eligible = True

    def _transcript_lock(self) -> threading.RLock:
        """Return the transcript mutex, lazily supporting lightweight unit shells."""
        lock = getattr(self, "_transcript_persist_lock", None)
        if lock is None:
            self._transcript_persist_lock = threading.RLock()
            lock = self._transcript_persist_lock
        return lock

    def _resync_derived(self) -> None:
        """Rebuild the DERIVED views (``_wire_messages`` + ``_messages_tokens``) from ``_messages``.

        The single place these two are recomputed for a wholesale change — called by
        :meth:`_commit_context` on every geometry commit and directly after an in-place message-content
        edit (skill-body eviction). Keeping the derivation in one spot is what guarantees the wire mirror
        and the token estimate can never drift from ``_messages``. (Incremental append keeps them in sync
        the other way, via :meth:`_append_message`.)"""
        self._wire_messages = [self._derive_wire_message(m) for m in self._messages]
        self._messages_tokens = estimate_tokens(self._messages)

    def _reconcile_loaded_skills_from_messages(self) -> None:
        """Rebuild the body-presence guard after a transcript splice or body eviction."""

        loaded = set(getattr(self, "_embedded_skill_names", ()))
        for message in self._messages:
            skill_body = message.get("skill_body")
            if isinstance(skill_body, Mapping):
                name = skill_body.get("name")
                if isinstance(name, str):
                    loaded.add(name)
                if skill_body.get("form") == "tool_result":
                    items = skill_body.get("items")
                    if isinstance(items, list):
                        loaded.update(
                            item["name"]
                            for item in items
                            if isinstance(item, Mapping) and isinstance(item.get("name"), str)
                        )
            tool_skill_bodies = message.get("tool_skill_bodies")
            if isinstance(tool_skill_bodies, Mapping):
                loaded.update(name for name in tool_skill_bodies.values() if isinstance(name, str))
        # SkillGate retains this set by reference; mutate it so transcript reconciliation and
        # pre-execution ownership checks continue to share one loaded-state source. Lightweight
        # test shells created with ``object.__new__`` predate this field; establish it on those
        # shells while preserving the shared identity on every initialized agent.
        loaded_skills = getattr(self, "_loaded_skills", None)
        if loaded_skills is None:
            self._loaded_skills = loaded
        else:
            loaded_skills.clear()
            loaded_skills.update(loaded)

    def _commit_context(
        self,
        messages: list[dict[str, Any]],
        *,
        boundary: int,
        last_extract: int,
        last_flushed: int,
        last_protocol_safe: int | None = None,
        first_raw: int | None,
    ) -> None:
        """THE single writer for the context geometry — it moves as one unit or not at all (SOFT-1833).

        Replaces ``_messages`` and re-derives its wire mirror + token count (via :meth:`_resync_derived`,
        so those can never drift), then commits the four coupled cursors ATOMICALLY, validating the
        in-range invariant in ONE place. Every wholesale splice (compression, fold, rehydrate) and every
        cursor advance (checkpoint, close, carry, load) routes through here, passing the WHOLE geometry —
        so a caller can never nudge one cursor and forget the coupled ones (the torn-cursor bug class this
        commit + assert exists to make unreachable). A pure cursor advance passes ``self._messages`` and
        the current value for the cursors it isn't moving.

        This method takes the transcript lock but deliberately does not take ``_checkpoint_lock``:
        callers that race a checkpoint daemon (compression, checkpoint) already hold that outer,
        non-reentrant lock around their compute-then-commit. ``_force_worker_reseed`` is intentionally
        NOT part of the geometry: some commits (loads, cursor advances) leave the worker seed untouched,
        so it stays a separate explicit signal at the splice sites that need it."""
        with self._transcript_lock():
            n = len(messages)
            if last_protocol_safe is None:
                last_protocol_safe = getattr(self, "_last_protocol_safe_idx", last_flushed)
            assert 0 <= boundary <= n and 0 <= last_extract <= n, (boundary, last_extract, n)
            assert 0 <= last_flushed <= last_protocol_safe <= n, (
                last_flushed,
                last_protocol_safe,
                n,
            )
            assert first_raw is None or 0 <= first_raw <= n, (first_raw, n)
            # SOFT-1833 review: re-derive the wire mirror + token sum ONLY on a genuine list swap. A pure
            # cursor advance (checkpoint/close/carry/load) passes ``self._messages`` unchanged, and the derived
            # views are already maintained incrementally by _append_message — so the O(transcript) rebuild would
            # be pure waste on that hot path. Identity check is safe: the only in-place content mutation
            # (skill-body eviction) calls _resync_derived() directly, never through here.
            if messages is not self._messages:
                self._messages = messages
                self._resync_derived()
                self._reconcile_loaded_skills_from_messages()
            self._context_boundary_idx = boundary
            self._last_extract_idx = last_extract
            self._last_flushed_db_idx = last_flushed
            self._last_protocol_safe_idx = last_protocol_safe
            self._first_raw_idx = first_raw

    def _is_brief_context_host(self) -> bool:
        """Whether THIS agent is the session's host (identity AND not a delegated child).

        The name is historical (it gated research-brief context); it is now the shared host
        predicate for host-only context and tools (LEDGER_ONLY.md D5).
        """
        return is_host_session(self)

    #: Ceiling on the rendered answer block, in characters. Human input has no length bound, and
    #: on a chain-primary cold rehydrate this overlay can be the worker's ONLY copy of the answer.
    _MAX_ANSWER_BLOCK_CHARS = 6000

    def _compose_api_messages(self) -> ApiMessageComposition:
        """Return provider messages and provenance for this one composition attempt.

        Fast path (common): nothing to overlay this turn → return the wire list
        unchanged, O(1), no copy.

        Inject path: overlay the prefetched ``<memory-context>`` block (and any resolved
        attachment content blocks) onto the user-ask message in a SHALLOW COPY (wire-only) so the
        model sees them every tool-loop iteration while persisted ``_messages`` stays clean.

        SOFT-2854 (A3c-1): ``_turn_resolved_attachment_blocks`` is structurally different — it is
        NOT text, so it cannot be joined into the text ``prefix``. When present, ``content``
        becomes a list (``[{"type": "text", ...}, *blocks]``) instead of the plain string.

        Stays a PURE accessor: the memory block is computed once per turn by the prefetch, never
        here.
        """
        text_overlays = tuple(
            (name, value) for name, attribute in _API_TEXT_OVERLAYS if (value := getattr(self, attribute, None))
        )
        structured_overlays = tuple(
            (name, value) for name, attribute in _API_STRUCTURED_OVERLAYS if (value := getattr(self, attribute, None))
        )
        blocks = [block for _name, values in structured_overlays for block in values]
        if not text_overlays and not structured_overlays:
            return ApiMessageComposition(self._wire_messages, None, ())
        i = self._turn_ask_idx
        if not (0 <= i < len(self._wire_messages)):
            if blocks:
                # SOFT-2854 (A3c-1): a user-supplied file vanishing with no signal is worse than a
                # computed overlay vanishing — log it so an attachment that never reached the model
                # is at least debuggable.
                logger.warning(
                    "attachment blocks dropped: _turn_ask_idx %d out of range for session %s", i, self.session_id
                )
            return ApiMessageComposition(self._wire_messages, None, ())
        # O(1) sanity check that the lockstep message is still the captured user-ask.
        src = self._messages[i]
        if src.get("role") != "user" or src.get("turn_id", 0) != self._turn_ask_turn_id:
            if blocks:
                logger.warning(
                    "attachment blocks dropped: lockstep mismatch (SOFT-2811 shape) for session %s",
                    self.session_id,
                )
            return ApiMessageComposition(self._wire_messages, None, ())
        wire = list(self._wire_messages)  # O(n) shallow copy: new list, same dict refs
        original = wire[i]
        prefix = "\n\n".join(value for _name, value in text_overlays)
        # SOFT-2854 (A3c-1): a resolved attachment block (image/document/text) is STRUCTURED
        # content, not text to prefix — unlike the text overlays above, it turns `content`
        # from a string into a list. `if prefix else original["content"]` avoids a stray leading
        # "\n\n" on a turn whose ONLY overlay is the attachment (the pre-A3c-1 early-out made
        # an empty prefix unreachable here; adding `blocks` to it above makes that case real).
        # Text leads and blocks trail: the text overlays never touch `content`'s list shape, so there
        # is no truncation path here that could push a leading block out. Leading with text is the
        # lower-risk placement given today's code, not a mirror of Anthropic's image-before-text
        # guidance.
        text = f"{prefix}\n\n{original['content']}" if prefix else original["content"]
        content: Any = [{"type": "text", "text": text}, *blocks] if blocks else text
        wire[i] = {"role": original["role"], "content": content}
        return ApiMessageComposition(
            messages=wire,
            target_index=i,
            injected_text_overlays=tuple(name for name, _value in text_overlays),
        )

    def _api_messages(self) -> list[dict[str, Any]]:
        """Compatibility wrapper returning only the provider-safe message list."""
        return self._compose_api_messages().messages

    # request_tool's bare (gate-normalized) name — the execute-on-behalf meta-tool whose underlying call
    # runs through _run_tool_on_behalf and thus lands in tool_events (kept in sync with mcp_server.py).
    _REQUEST_TOOL_NAME = "request_tool"

    def _is_drain_covered(self, tool_name: str) -> bool:
        """True iff a worker call by this (gate-normalized) name produces a ``tool_event`` — i.e. it runs
        through our MCP ``_handler`` (a surfaced scigent tool, ``self._tools_by_name``) or ``request_tool``
        (execute-on-behalf). Those get their obs1 span — with cache facts, under the worker LLM span — from
        :meth:`ToolCacheObserver.drain_worker_events` post-return, so ``_audit_worker_call`` must NOT also
        span them. Every other gated call (CC built-ins like Bash/Write/Edit, or a denied call) has no
        tool_event and is spanned at the gate instead. The partition tests in ``test_obs2b_worker_span.py``
        pin this set against what actually lands in tool_events so a new cacheable tool can't double-count."""
        return tool_name in self._tools_by_name or tool_name == self._REQUEST_TOOL_NAME

    def _audit_worker_call(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        success: bool = True,
        error: str | None = None,
        result_summary: str | None = None,
        effective_ok: bool | None = None,
        gate_red: bool = False,
        escalation: EscalationOutcome | None = None,
        emit_span: bool = True,
        on_behalf: bool = False,
        **_: Any,
    ) -> None:
        """Audit a worker (claude_code) tool call surfaced by the can_use_tool gate.

        Writes a tool_audit row only. ``success``/``error`` reflect the gate verdict (a
        soul-DENIED consequential call is recorded as a failure with the issue text), so the
        audit log distinguishes allowed from denied calls. ``effective_ok`` is the terminal
        dispatch/effect outcome supplied by the gate: ``False`` for a refusal and ``None`` for an
        allow whose execution outcome has not happened yet. ``result_summary`` overrides the
        default row summary (e.g. ``"soul:green+reviewer:red"`` — SOFT-2470's composite verdict
        tag from ``ToolGate.decide``); defaults to ``"(worker tool call — gated)"`` so every
        audited row is non-null. Cost is NOT recorded here (per-tool USD is unavailable at gate
        time; it is attributed on the per-call log_cost path). Best-effort: never raises.

        F11 (SOFT-1795 review): ``emit_span`` gates the obs2b telemetry span below. On the
        claude_code path (default True) this is the ONLY span source for a worker tool call
        (the SDK runs the tool — there is no _invoke_tool), so the audit must emit it. On the
        api path an EXECUTED tool already gets its Tool{Pre,Post}Span from _invoke_tool, so the
        gate-wired audit passes ``emit_span=False`` to avoid a duplicate span per allowed call;
        a DENIED api call (which never reaches _invoke_tool) is span-emitted at the dispatch
        site instead. The tool_audit ROW + the §6 ``_turn_gate_red`` signal are always written.
        """
        self._turn_audited_tools.append(tool_name)
        # SOFT-2470 (step 9): the §6 skill-failure signal is now an EXPLICIT field on the gate
        # verdict (a soul-red or reviewer-red deny), not an inference from row shape. The old
        # heuristic — ``reviewer:red`` OR ``(not success and result_summary is None)`` — read the
        # Layer-1 soul-red's summary-less shape, which the composite-tag consolidation erased.
        # ``gate_red`` deliberately excludes reviewer:yellow (sub-question (b)) and layer0:* denies.
        if gate_red:
            self._turn_gate_red = True
        # SOFT-2518: a terminal-blocking gate outcome (revisions-exhausted / infra truncated /
        # malformed / budget-hardblock) — accrue it so ResultDict.review_escalations carries it out to
        # _deliver, which escalates through the idle-notify seam. Distinct from gate_red (red-verdict-
        # only, and also covers mid-loop revise prompts): only TERMINAL blocks set ``escalation`` at
        # the gate, so this list holds exactly the outcomes the worker can no longer recover this turn.
        # Gated on ``_turn_unattended`` so the "escalate only what no human saw" invariant is enforced
        # BY CONSTRUCTION here, not merely trusted downstream: an ATTENDED turn's block is already
        # visible inline (the deny reaches the live transcript), so it must never accrue — otherwise a
        # future publisher reachable from an attended path would double-surface it. The gate still
        # EMITS ``escalation`` regardless of attendedness (it can't see the turn); this sink is where
        # the unattended scoping lives.
        if escalation is not None and self._turn_unattended:
            # Best-effort, honoring this method's never-raises contract: ``outcome`` is a closed
            # ``EscalationOutcome`` Literal, so an out-of-set value (a future gate change, or a caller
            # bypassing the type via ``**kw``) would raise a pydantic ValidationError HERE — which,
            # unguarded, would propagate out of the gate's audit callback and crash the tool call. A
            # missed escalation is a lost notification; a raised one is a broken turn.
            try:
                self._turn_review_escalations.append(
                    ReviewEscalation(tool_name=tool_name, outcome=escalation, detail=error)
                )
            except Exception:  # noqa: BLE001 — an escalation accrual must never break the worker
                logger.warning("Failed to accrue review escalation %r for %r", escalation, tool_name, exc_info=True)
        try:
            self.state_db.log_tool_call(
                session_id=self.session_id,
                turn_id=self._turn_id,
                user_id_int=self.profile.user_id_int,
                tool_name=tool_name,
                args=args,
                result_summary=result_summary or "(worker tool call — gated)",
                success=success,
                latency_ms=0,
                error=error,
                effective_ok=effective_ok,
            )
        except Exception:  # noqa: BLE001 — audit must never break the worker
            logger.warning("Failed to audit worker tool call %r", tool_name, exc_info=True)

        # obs2b (SOFT-1716): the in-kernel guarantee — emit a telemetry span for this worker
        # (claude_code) tool call so the worker's tool activity nests under the turn's agent span
        # in the trace tree, INDEPENDENT of whether the SDK propagates trace context. The DD sink
        # parents every child span under the open agent span it looked up by trace_id, so any
        # Tool{Pre,Post}Span carrying self._trace_id becomes a sibling of the LLM span under the
        # agent — no explicit parent needed there; we still set parent_span_id=self._trace_id (the
        # agent span's id IS the trace_id) for the JSONL sink, which parents by that field. The
        # audit is post-hoc (the gate already ran the call), so there is no real pre-timing:
        # pre + post are emitted back-to-back with latency_ms=0. Carries NO cost (ToolPostSpan has
        # no usd field) — worker cost is owned by Claude Code's own stream and bills $0 here.
        # Guarded on has_sinks + a real trace_id (both "" when telemetry is off) and kept in its own
        # nested block AFTER the audit write, so the disabled path emits nothing and a construction
        # error here can never skip the audit above. SinkRegistry.emit swallows per-sink failures.
        #
        # k4/k8 (SOFT-1721/1725): a call that produces a tool_event (our scigent tools + request_tool) gets its
        # span — WITH cache facts, under the worker LLM span — from ToolCacheObserver.drain_worker_events
        # post-return, so DON'T also emit here for an ALLOWED such call (that would double-count it). Still
        # emit here for the two cases drain can't see: a DENIED call (success=False → never executes → no
        # tool_event; the gate span is its only trace) and a CC built-in (Bash/Write/Edit/… → never runs
        # through our _handler → no tool_event). See _is_drain_covered; a tripwire test pins the partition.
        # ``on_behalf`` (request_tool execute-on-behalf, SOFT-1721): the underlying call ALWAYS produces a
        # tool_event, so drain covers it whenever it SUCCEEDS — fold it into drain_covered exactly like a
        # surfaced tool. A DENIED on-behalf call (success=False) is NOT drain-covered → the gate spans it, so
        # the exactly-one-span partition holds for allow AND deny (no separate suppress flag needed).
        drain_covered = success and (on_behalf or self._is_drain_covered(tool_name))
        inst = self.router._instrument
        # emit_span (F11/SOFT-1795, main): the api path passes False for an EXECUTED tool (already spanned by
        # _invoke_tool); the claude_code path defaults True. not drain_covered (k4, ours): on the claude_code
        # path a scigent tool / request_tool call is spanned by drain_worker_events post-return (with cache
        # facts), so the gate must NOT also span it. Both gates apply: a built-in/denied claude_code call
        # (emit_span=True, not drain-covered) spans here; a drain-covered or api-executed call does not.
        if emit_span and inst.has_sinks and self._trace_id and not drain_covered:
            try:
                call_id = inst.new_call_id()
                inst.emit(
                    ToolPreSpan(
                        call_id=call_id,
                        tool_name=tool_name,
                        args=args,
                        session_id=self.session_id,
                        turn_id=self._turn_id,
                        trace_id=self._trace_id,
                        parent_span_id=self._trace_id,
                    )
                )
                inst.emit(
                    ToolPostSpan(
                        call_id=call_id,
                        tool_name=tool_name,
                        success=success,
                        latency_ms=0,
                        result_chars=len(result_summary or ""),
                        error=error,
                        trace_id=self._trace_id,
                        parent_span_id=self._trace_id,
                    )
                )
            except Exception:  # noqa: BLE001 — telemetry must never break the worker/audit
                logger.warning("Failed to emit worker tool span %r", tool_name, exc_info=True)

    def _audit_resource_stop(self, decision: Decision) -> None:
        """Audit a d7 ResourceGovernor stop-with-message to ``tool_audit`` (best-effort).

        Mirrors the Layer-0 ``layer0:deny`` audit convention with a ``resource:deny`` summary so
        a governor stop is visible in the audit log. Deliberately NOT routed through
        ``_audit_worker_call`` (it is not a worker tool call — it must not land in ``tools_used``
        or flip the step-9 ``_turn_gate_red`` skill-failure signal). Never raises into the loop.
        """
        try:
            self.state_db.log_tool_call(
                session_id=self.session_id,
                turn_id=self._turn_id,
                user_id_int=self.profile.user_id_int,
                tool_name="_resource_governor",
                args={},
                result_summary="resource:deny",
                success=False,
                latency_ms=0,
                error=decision.reason,
                effective_ok=False,
            )
        except Exception:  # noqa: BLE001 — audit must never break the loop
            logger.warning("Failed to audit resource-governor stop", exc_info=True)

    def _record_turn_skill(self, entry: Any) -> None:
        """step 9: note a skill loaded this message for failure attribution. Writable lanes
        only — bundled is read-only and never curated, so it is excluded (f4 parity)."""
        if entry is not None and entry.root in ("user", "project"):
            self._turn_loaded_skills.add((entry.root, entry.name))

    def _auto_skill_overlay_for_tool(self, tool_name: str) -> tuple[str, str] | None:
        """Load one visible, unloaded bundled skill that declares ``tool_name``.

        ``required_tools`` is routing evidence only: it neither grants a tool nor bypasses the
        existing gate. Resolution starts from this session's already-authorized visible skills,
        then narrows to shipped bundled bodies so an authored skill cannot turn a tool call into
        an implicit prompt injection. A unique matching ``auto_inject`` skill takes precedence;
        when no match carries that curated bit, uniqueness across all matching declarations is the
        fallback. Ambiguity in either path and every index/read fault fail closed to no overlay;
        the tool call itself must remain unaffected.
        """

        try:
            index = self._skills_index()
            claimants = [
                entry
                for entry in self._skill_scope.visible(index.list_all())
                if entry.root == "bundled"
                and entry.name not in self._loaded_skills
                and entry.required_tools is not None
                and tool_name in entry.required_tools
            ]
            candidates = self._skill_scope.model_loadable(claimants)
            preferred = [entry for entry in candidates if entry.auto_inject is True]
            if preferred:
                if len(preferred) != 1:
                    return None
                entry = preferred[0]
            else:
                if len(claimants) != 1 or len(candidates) != 1 or claimants[0] is not candidates[0]:
                    return None
                entry = candidates[0]
            body = index.load_body_for(entry)
            self._loaded_skills.add(entry.name)
            self._record_turn_skill(entry)
            self._capture_skill_load(name=entry.name, root=entry.root, source="auto")
            return entry.name, body
        except Exception:  # noqa: BLE001 — skill routing must never break the triggering tool call
            logger.warning("required-tool skill auto-load failed for %r; omitting overlay", tool_name, exc_info=True)
            return None

    def _append_auto_skill_overlay(self, tool_name: str, content: Any) -> tuple[Any, str | None]:
        """Append a one-shot skill body to one model-facing tool result.

        Cached text results keep their key sentinel at byte zero so the existing transcript
        evictor can still recognize them. The full result and overlay enter the same user message,
        before the model's next call, so the skill contract is in context before presentation.
        """

        loaded = self._auto_skill_overlay_for_tool(tool_name)
        if loaded is None:
            return content, None
        name, body = loaded
        # Framed with the same delimiters as a gate-delivered manual: both are procedure text the
        # model must read and no human-facing projection may render, so they get one strip rule
        # (``scigent.state.transcript.strip_skill_manuals``) rather than two that can drift apart.
        overlay = frame_skill_manual(f"## Loaded skill: {name}\n\n{body}")
        if isinstance(content, str):
            return f"{content}\n\n{overlay}", name
        if isinstance(content, list):
            return [*content, {"type": "text", "text": overlay}], name
        return f"{content!s}\n\n{overlay}", name

    def _flush_turn_skill_loads(self) -> None:
        """step 9: at message end, record one load per loaded skill (``failed`` = a gate went
        red this message). Best-effort — telemetry never affects the turn. Clears the set so a
        defensive double-call cannot double-count."""
        if not self._turn_loaded_skills:
            return
        try:
            for root, name in self._turn_loaded_skills:
                self.state_db.record_skill_load(
                    user_id_int=self.profile.user_id_int,
                    project_id_int=self.profile.project_id_int,
                    root=root,
                    name=name,
                    failed=self._turn_gate_red,
                )
        except Exception:  # noqa: BLE001 — attribution telemetry never breaks a turn
            logger.debug("skill-load attribution flush failed", exc_info=True)
        finally:
            self._turn_loaded_skills = set()

    @property
    def _active_context_window_tokens(self) -> int:
        """Current turn window, with compatibility for narrow ``__new__`` test shells."""

        return int(getattr(self, "_turn_context_window_tokens", self.config.context_window_tokens))

    @property
    def _active_context_budget_tokens(self) -> int:
        """Current turn working budget (the configured budget capped by the real window): what the
        compression triggers measure against. Derived from the window for narrow test shells."""

        budget = getattr(self, "_turn_context_budget_tokens", None)
        if isinstance(budget, int) and budget > 0:
            return budget
        return _context_budget_for_window(self.config, self._active_context_window_tokens)

    @property
    def _turn_impossible_limit_tokens(self) -> int:
        """Tracked loaded-layer ceiling for the effective model in this turn."""

        legacy_test_limit = getattr(self, "_impossible_limit_tokens", None)
        if isinstance(legacy_test_limit, (int, float)):
            return int(legacy_test_limit)
        return int(self._active_context_budget_tokens * self.config.impossible_limit_ratio)

    def _worker_serves_runtime_controls(self) -> bool:
        """True when the worker provider publishes a model vocabulary (X1), so per-session model /
        effort pins can route its sends. A provider that lists no models keeps the configured model."""
        list_models = self._worker_contract.list_models
        if list_models is None:
            return False
        try:
            return bool(list_models())
        except Exception:  # noqa: BLE001 — an unreadable vocabulary means no runtime controls, not a crash
            logger.warning("worker provider list_models() failed; runtime controls disabled", exc_info=True)
            return False

    def _worker_context_window(self, model: str) -> int:
        """The acting worker model's context window: the provider's figure when it knows one."""
        hook = self._worker_contract.context_window
        if hook is not None:
            try:
                window = int(hook(model) or 0)
            except Exception:  # noqa: BLE001 — fall back to the configured table
                window = 0
            if window > 0:
                return window
        return context_window_tokens_for_model(model, self.config)

    def _snapshot_worker_runtime(self, *, activate: bool = True) -> None:
        """Freeze this session's worker route and every window-relative budget."""

        if not self._worker_serves_runtime_controls():
            route = None
            window = self.config.context_window_tokens
        else:
            row = self.state_db.get_session(self.session_id)
            if row is None:
                if activate:
                    raise LookupError(f"no sessions row for runtime controls on {self.session_id!r}")
                # Constructor-only assembly tests intentionally use synthetic ids without rows.
                # No paid call can use this inactive snapshot; turn entry remains strict above.
                effective = resolve_runtime_controls(RuntimeControlsStored(), self.config)
                route = WorkerRuntimeRoute(model=effective.host_model, effort=effective.host_effort)
            elif row.get("spawn_kind") == "delegate":
                route = worker_runtime_from_pins(row)
                if route is None:
                    # Additive-migration compatibility: delegates that predate launch pins retain
                    # the process worker route they historically used. A partial/malformed pair
                    # still fails closed in worker_runtime_from_pins.
                    effective = resolve_runtime_controls(RuntimeControlsStored(), self.config)
                    route = WorkerRuntimeRoute(
                        model=effective.specialist_model,
                        effort=effective.specialist_effort,
                    )
            else:
                effective = resolve_runtime_controls(runtime_controls_stored_from_row(row), self.config)
                route = WorkerRuntimeRoute(model=effective.host_model, effort=effective.host_effort)
            window = self._worker_context_window(route.model)

        self._turn_worker_runtime = route
        self._turn_runtime_active = activate
        self._turn_context_window_tokens = window
        self._turn_context_budget_tokens = _context_budget_for_window(self.config, window)
        prefix = getattr(self, "_prefix_est_tokens", None)
        if isinstance(prefix, int):
            self._compression_threshold_tokens = compression.compression_threshold_tokens(
                self._turn_context_budget_tokens, prefix
            )

    def _worker_max_tokens(self, role: str) -> int:
        """The acting worker model's output budget (X1).

        The provider's ``max_output_tokens(model)`` when it publishes one (its full safe window, with a
        warning when the configured cap exceeds it); otherwise ``config.max_tokens_per_call`` — a
        provider that owns its budget returns ``None`` and gets the configured value.
        """
        configured_floor = int(self.config.max_tokens_per_call)
        hook = self._worker_contract.max_output_tokens
        if hook is None:
            return configured_floor
        try:
            _, resolved_model = self.router.resolve(role)
        except Exception:  # noqa: BLE001 — model resolution failure preserves the configured fallback
            return configured_floor
        acting_model = (
            self._turn_worker_runtime.model
            if role == "worker" and self._turn_runtime_active and self._turn_worker_runtime is not None
            else self._worker_model_override
            if role == "worker" and self._worker_model_override is not None
            else resolved_model
        )
        try:
            window = int(hook(acting_model) or 0)
        except Exception:  # noqa: BLE001 — an unreadable window preserves the configured fallback
            window = 0
        if window <= 0:
            return configured_floor
        if configured_floor > window:
            logger.warning(
                "configured max_tokens_per_call=%d exceeds model output window=%d for %s; clamping",
                configured_floor,
                window,
                acting_model,
            )
        return window

    def _autonomy_turn_overlay(self) -> str:
        """This turn's autonomy-mode unit (``scigent.runtime.autonomy``): the effective mode of this
        session, inherited down its DELEGATION chain at any depth; ``""`` when no mode is configured.
        Provider-neutral: it rides the user-ask as a wire-only text overlay. Never breaks a turn."""
        from scigent.runtime import autonomy

        def ancestors(session_id: str) -> Any:
            return self.state_db.session_ancestors(session_id, max_depth=autonomy.MAX_CHAIN_HOPS, spawn_kind="delegate")

        try:
            return autonomy.turn_overlay(self.session_id, ancestors=ancestors)
        except Exception:  # noqa: BLE001 - a broken mode store must not fail the user's turn
            logger.warning("autonomy overlay unavailable for session %s", self.session_id, exc_info=True)
            return ""

    def _worker_extra(self) -> dict[str, Any]:
        """A fresh per-send ``extra``: the session artifact dir as the workdir when the worker provider
        accepts one (X1), else empty — the router forwards ``extra`` to the provider as-is."""
        return {"cwd": str(self.session_artifact_dir)} if self._worker_contract.accepts_workdir else {}

    def _wants_reply_envelope(self, role: str) -> bool:
        """Ledger v2: does this send ask for a structured reply envelope? Every root worker send.

        Not for a child, delegate or fan-out session. Every root send carries the schema, the
        text-only hand-back included, so the live process
        fingerprint never changes for a schema reason. Capability is the router's business: it
        strips ``reply_schema`` for a provider without ``supports_reply_schema``, so no capability
        check happens here.
        """
        return (
            role == "worker"
            and getattr(self, "parent_session_id", None) is None
            and not getattr(self, "_session_is_delegate", False)
        )

    def _with_reply_schema(self, extra: dict[str, Any], role: str) -> dict[str, Any]:
        """``extra`` plus ``reply_schema`` when :meth:`_wants_reply_envelope` holds (else unchanged)."""
        if not self._wants_reply_envelope(role):
            return extra
        try:
            from scigent.model import reply_envelope

            extra["reply_schema"] = reply_envelope.reply_schema()
        except Exception:  # noqa: BLE001 - a missing schema degrades to a plain reply, never a failed send
            logger.warning("reply envelope schema unavailable for session %s", self.session_id, exc_info=True)
        return extra

    def _call_worker(self, budget: IterationBudget, **kwargs: Any) -> ModelResponse:
        """Consume one logical worker-call unit immediately before provider dispatch."""
        if budget.remaining <= 0:
            raise RuntimeError("worker call budget exhausted")
        budget.consume()
        return self._call_llm(role="worker", **kwargs)

    def _call_llm(
        self,
        *,
        role: str = "worker",
        stream: bool = True,
        tool_mode: Literal["normal", "text_only"] = "normal",
    ) -> ModelResponse:
        """Single LLM round trip through the Model Router.

        When ``stream=True`` (default), text deltas flow to
        ``self.callbacks.on_stream_delta`` as they arrive. Tool-call blocks
        only resolve at end-of-stream — that's an Anthropic API constraint.

        ``tool_mode="text_only"`` is the superseded-hand-back path: it sends only the resident transcript with no
        tools, extension capability, or newly composed overlays.
        """
        if tool_mode == "text_only":
            return self._call_llm_text_only(role=role, stream=stream)
        if tool_mode != "normal":
            raise ValueError(f"unknown tool mode: {tool_mode}")
        system = self._system_prompt_for_send()
        tools_payload = [t.to_anthropic_tool() for t in self.tools] if self.tools else None
        # k8 / review #6: when the tool-result cache is active, a dispatched tool result is served as a STUB
        # with <hash> holes. Advertise expand_tool_result so a tool-dispatching METERED provider (Anthropic/
        # OpenAI on the kernel-direct _invoke_tool seam) can drill those holes instead of being stranded with
        # truncated content. The claude_code worker gets expand via the MCP wire (_make_expand_tool) and
        # IGNORES this ``tools`` payload (it seeds from extra["tool_specs"]), so this reaches only the
        # metered/kernel-direct path — no double-advertise to the worker.
        # SOFT-2400 (PCAP-2, Task 4): gated on tool-cache activity ALONE, not ``tools_payload is not
        # None`` — an ``inert``/``supervised``/``retrieval`` persona's capability-filtered tool set can
        # be legitimately EMPTY (no builtins, no meta, no scoped registry tools), which previously left
        # ``tools_payload`` at ``None`` and silently dropped this wire for exactly the personas whose
        # own dispatched results still populate the cache. ``expand_tool_result`` is a deliberate,
        # always-on internal exemption (``INTERNAL_EXEMPT``), not a tool the persona "has", so it must
        # survive independent of whether ``self.tools`` is empty.
        if self._get_tool_cache() is not None:
            tools_payload = (tools_payload or []) + [
                {"name": TOOL_NAME, "description": _EXPAND_DESCRIPTION, "input_schema": _EXPAND_INPUT_SCHEMA}
            ]
        stream_cb = self.callbacks.stream_delta if stream else None
        # SOFT-3017: the extended-thinking rail, gated on `stream` for the same reason stream_cb is —
        # it is a LIVE surface. `thinking_restart` rides with it so a transient-retry re-stream opens a
        # NEW section instead of concatenating onto the abandoned partial thought (see
        # `Callbacks.thinking_restart`); it is not gated on `stream` being *currently* mid-section
        # because the router may fire it before any chunk arrived, which is a harmless no-op.
        # Gated on the FIELD being set, not just on `stream`. `Callbacks.thinking` is a bound method and
        # therefore never None, so gating on `stream` alone handed EVERY headless and delegated turn a
        # live callback that fires a try/except per thinking token just to reach a `None` check inside.
        # Checking `on_thinking` makes "no consumer ⇒ nothing is produced" structural rather than
        # incidental, and keeps the provider on its non-streaming path when nobody is listening.
        wants_thinking = stream and self.callbacks.on_thinking is not None
        thinking_cb = self.callbacks.thinking if wants_thinking else None
        thinking_restart_cb = self.callbacks.thinking_restart if wants_thinking else None
        retry_status_cb = self.callbacks.status if self.callbacks.on_status is not None else None
        # PR2 (worker tool-progress): the dual-fan wrapper (always present; swallows handler exceptions
        # internally). Unlike stream_cb it is NOT gated on `stream` (tool progress is not text streaming)
        # and NOT wrapped by the scrubber below (tool names carry no echoed memory-context). obs0.5
        # (SOFT-1715): source _on_tool_progress (not self.callbacks.tool_progress) so worker-resolved
        # tool activity on the dominant path fans to the ActivityBus too.
        tool_progress_cb = self._on_tool_progress
        # Task 1.12 (3b): when we injected a <memory-context> block this turn, the
        # worker may echo it — wrap the stream callback so echoed tags never reach
        # the live terminal. Gated on _turn_memory_context: zero overhead on turns
        # with no injection (the common case today).
        scrubber: StreamingContextScrubber | None = None
        if stream_cb is not None and self._turn_memory_context:
            scrubber = StreamingContextScrubber(stream_cb)
            stream_cb = scrubber.feed
        # SOFT-3017/SOFT-3388: the THINKING rail gets its own scrubber whenever it has a live
        # consumer. The reasoning boundary is non-authoritative but still user-visible, so fence
        # syntax is sanitized even on turns with no memory overlay. This remains live-display hygiene
        # only: authoritative response.thinking stays unchanged for persistence and forensic traces.
        # Its own instance, not a shared one: the scrubber is a STATEFUL fence matcher, so sharing it
        # across two interleaved streams would let one rail's partial tag swallow the other's text.
        thinking_scrubber: StreamingContextScrubber | None = None
        if thinking_cb is not None:
            thinking_scrubber = StreamingContextScrubber(thinking_cb)
            thinking_cb = thinking_scrubber.feed
        # M5 used to arm a second pair of fence scrubbers here, because the shared-ledger overlay put
        # an <untrusted_tool_output> region on the wire and an echoed orphan tag reaches the user as
        # broken syntax. The overlay is file metadata now — a bounded block of SCIGENT's own, no fence,
        # no foreign prose — so there is nothing to echo and the scrubbers are gone rather than left
        # running over a string that no longer contains what they matched.
        # SOFT-3071: time the thinking rail. OUTERMOST — the clock wraps the scrubber, not the other
        # way round, because the scrubber HOLDS a trailing partial fence until `close()`; a clock
        # inside it would stamp that tail at flush time (after the whole answer) instead of at
        # arrival. Wrapped only when the rail exists at all: a clock is not a consumer, and
        # manufacturing a `thinking_callback` just to hold a stopwatch would drag every headless turn
        # onto the provider's streaming path (see `wants_thinking` above).
        thinking_clock: _ThinkingClock | None = None
        if thinking_cb is not None:
            thinking_clock = _ThinkingClock(thinking_cb)
            thinking_cb = thinking_clock.feed

        # The answer opening IS the thought ending, so the scrubber's held tail flushes HERE rather
        # than waiting for the `close()` below. That close is at the end of the ROUND — after the
        # answer has streamed — so a thought that happened to end on a fence prefix (a bare `<`,
        # `</`, …) published its last char AFTER the answer it preceded. On the web that re-opens a
        # reasoning section: `session_host/turns.py`'s `on_delta` clears `in_reasoning` when text
        # starts, so the late char arrives with a fresh `reasoning.started` and the browser paints a
        # thinking card UNDER the answer — while a reload, which projects one leading reasoning item
        # per row, paints it above. SOFT-3388 is what made this reachable everywhere by dropping the
        # `_turn_memory_context` half of the scrubber's guard.
        #
        # OUTERMOST on the text rail, so it sees the provider's delta at ARRIVAL — the text scrubber
        # below it may hold a partial fence of its own, and the thought must close on the answer
        # being produced, not on the answer being cleared to display. `close()` is idempotent and
        # leaves the scrubber usable, so an interleaved think -> speak -> think round (adaptive
        # thinking auto-enables interleaving) simply opens a new section on the next chunk, which is
        # the same boundary the live rail and the reducer already draw.
        if thinking_scrubber is not None and stream_cb is not None:
            stream_cb = _ThinkingEndsWhenTheAnswerStarts(thinking_scrubber, stream_cb).feed

        # Bind the gpt-5.6-sol reviewer (``config.reviewer_model``) to the router. user_request="" because the gate's
        # _render_plan owns the full "USER REQUEST / WORKER IS ABOUT TO CALL" framing.
        # Both the in-provider gate (here) and the kernel gate (_build_tool_gate) share ONE routing
        # helper (self._run_reviewer) so they can't diverge — SOFT-2705.
        #
        # #1037: the callable is wired unconditionally and the operator POLICY travels as a value
        # (``reviewer_enabled``) — ``ToolGate.decide`` is the one place that decides arming. Binding it
        # is free; the reviewer costs a round-trip only when the gate actually invokes it.
        reviewer = self._run_reviewer

        # Hypothesis-lane gate hook: capture each reviewer ruling (SOFT-1197).
        def _on_gate_dialog(rp: Any, tool_name: str) -> None:
            capture_gate_dialog(
                self._trace_buffer,
                self._turn_id,
                f"{rp.rationale}\n\n{rp.to_user_message()}",
                verdict=rp.verdict,
                tool=tool_name,
                issues=[i.model_dump() for i in rp.issues],
                round=getattr(rp, "rounds", 1),  # SOFT-1171: revise-round number
            )

        # Publish parent context for delegation BEFORE invoking the worker (SOFT-1259 / h1); the
        # block's one home is ``publish_worker_dispatch_context`` (the fan-out child path reuses it).
        self.publish_worker_dispatch_context()

        # h3 PR2 (SOFT-1514): resume the live same-process SDK session and send ONLY the new user
        # message (the CLI loads prior history from its on-disk JSONL via --resume). Seed (full send)
        # on the first call of the process, after compression, after a cold restart, or for a non-UUID
        # id. DELTA SAFETY: _api_messages()[-1:] is exactly the new user-ask because the claude_code
        # provider returns tool_calls=[] (claude_code.py), so _kernel calls _call_llm ONCE per worker
        # turn — no within-turn tool_result is appended between calls (pinned by
        # test_claude_code_send_returns_no_tool_calls). The last wire message carries any memory-context
        # overlay / skill-body, so those ride the delta intact.
        # SOFT-1795, X1: session resume (delta-only send) needs a provider that keeps its own session
        # (supports_session_resume). A provider without it — e.g. one whose tool loop the kernel
        # drives, calling _call_llm once per loop iteration — always gets the full kernel-held history.
        resuming = (
            self._worker_contract.supports_session_resume
            and self._worker_session_live
            and not self._force_worker_reseed
            and _is_uuid(self._worker_sdk_session_id)
        )
        composition = self._compose_api_messages()
        if resuming:
            last_index = len(composition.messages) - 1
            composition = ApiMessageComposition(
                messages=composition.messages[-1:],
                target_index=0 if composition.target_index == last_index else None,
                injected_text_overlays=(
                    composition.injected_text_overlays if composition.target_index == last_index else ()
                ),
            )
        worker_messages = composition.messages
        # Defensive: the resume delta MUST be the new user-ask. This holds because the worker returns
        # tool_calls=[] (one _call_llm per turn), but guard it so a future change that surfaced worker
        # tool_calls fails loudly here instead of silently resuming with the wrong delta.
        if resuming:
            assert worker_messages and worker_messages[-1].get("role") == "user", "resume delta is not the user-ask"
        # The workdir rides ``extra["cwd"]`` only for a provider that accepts one (X1); the router
        # forwards ``extra`` to the provider as-is.
        worker_extra = self._with_reply_schema(self._worker_extra(), role)
        if resuming:
            worker_extra["resume_session_id"] = self._worker_sdk_session_id

        worker_max_tokens = self._worker_max_tokens(role)

        # Build the send kwargs ONCE (everything but messages/extra) so the resume-failure retry below
        # re-sends with a full reseed without duplicating the governance wiring.
        send_kwargs: dict[str, Any] = dict(
            role=role,
            system=system,
            tools=tools_payload,
            # Executable ToolSpecs alongside the schemas — the router forwards them only to a provider
            # that accepts governance handles (it resolves tools in its own process, e.g. via the
            # in-process scigent_tools MCP server). A kernel-loop provider gets the schemas and returns
            # tool_calls the KERNEL dispatches + executes via _invoke_tool instead.
            tool_specs=self.tools or None,
            max_tokens=worker_max_tokens,
            # Per-agent worker-model override (PR-3): None for the host; manifest.model for a persona child.
            model_override=self._worker_model_override,
            effort=self._turn_effort,
            worker_runtime=(self._turn_worker_runtime if role == "worker" and self._turn_runtime_active else None),
            stream_callback=stream_cb,
            thinking_callback=thinking_cb,
            thinking_restart=thinking_restart_cb,
            retry_status=retry_status_cb,
            tool_progress=tool_progress_cb,
            # obs1 (SOFT-1706): correlation ids for the worker LLM span. On the HOST this
            # worker call is the request's root span (parent_span_id None); the tool calls
            # it triggers parent under ITS call_id (see _invoke_tool below). A DELEGATED
            # child instead parents under the parent's delegation span (obs3, below).
            session_id=self.session_id,
            active_agent_id=self.active_agent_id,
            turn_id=self._turn_id,
            trace_id=self._trace_id,
            # obs3 (SOFT-1708): a delegated child's LLM spans parent under the parent's delegate_task
            # tool span (_delegation_parent_span_id); the host leaves this None (its worker call is
            # the request root, pre-obs1 behavior). router.send already accepts parent_span_id.
            parent_span_id=self._delegation_parent_span_id or None,
        )
        # SOFT-1795, X1: the in-provider permission callback + registry_lookup go only to a provider that
        # accepts governance handles. build_can_use_tool returns the permission objects such a provider
        # consults in-process; a kernel-loop provider gets the equivalent governance synchronously in the
        # kernel (a gates.ToolGate on self._kernel_tool_gate, consulted via decide_batch in
        # _dispatch_tools_concurrent).
        if self._worker_contract.accepts_governance_handles:
            # SOFT-2400 (PCAP-2, Task 5): thread this persona's resolved Capability so the provider can
            # derive its builtin allowed/disallowed/tools lists. Threaded via send_kwargs (NOT
            # worker_extra) — the resume-reseed retry below re-passes **send_kwargs, so it survives a
            # reseed; worker_extra is REBUILT FROM SCRATCH on that path (see the except block below) and
            # would silently drop it, reseeding the persona with permissive defaults.
            # A None self._capability here eventually raises (ModelRouter drops a None capability from
            # extra, so the provider gets none and refuses). Unreachable in production: Task 4's AST
            # guard (test_every_taraagent_construction_declares_its_capability_posture) enforces that
            # every real ScigentAgent(...) construction declares a capability posture.
            send_kwargs["capability"] = self._capability
            # Governance handles (Task 6b). The gate audits every worker call and soul-checks CONSEQUENTIAL
            # ones; registry_lookup backs the worker's find_tools/request_tool.
            # SOFT-2344: tools whose compute_class != "local" TRIGGER an LLM plan review before they run.
            # Derived from REACHABLE ∪ ADVERTISED, because the
            # claude_code escalation seam (_run_tool_on_behalf -> can_use_tool) executes from the
            # reachable set — deriving from self.tools alone let request_tool skip Layer 2 entirely.
            # Built HERE, inside the branch, rather than at the top of _call_llm: this is its only
            # consumer, and a kernel-loop provider would otherwise pay a registry read — which takes the
            # registry lock — on every kernel iteration and discard it.
            expensive = _expensive_lookup(self._agent_manifest, self.tools)

            send_kwargs["can_use_tool"] = build_can_use_tool(
                consequential=CONSEQUENTIAL,
                audit=self._audit_worker_call,
                expensive=expensive,
                reviewer=reviewer,
                # #1037: process-wide Layer-2 policy. The gate — not this seam — applies it, so the
                # kernel loop and the in-provider loop get the same answer for the same tool.
                reviewer_enabled=self.config.reviewer_enabled,
                user_request=self._turn_user_request,
                user_message_id=self._turn_user_message_id,
                bypass_review=self._turn_bypass_review,
                on_gate_dialog=_on_gate_dialog,
                # Layer 0 (d1): the per-session write sandbox — makes the worker's builtin
                # Write/Edit/Bash hit the gate instead of the SDK's auto-allow. No role is threaded:
                # Layer 0 stopped branching on it in SOFT-2372 step 2.
                write_policy=self._write_policy,
                # f7 (SOFT-1325): the curator fork runs read-only — deny+audit mutating skill tools.
                dry_run=self._turn_dry_run,
                max_revise_rounds=self.config.max_revise_rounds,  # SOFT-1171
                unattended=self._turn_unattended,  # SOFT-2471 Part C: severity-aware headless-wake policy
                budget_policy=self._rabbit_hole_budget_policy,
                skill_gate=self._skill_gate,
                # Throttling plan §D: mode policy + the permission broker (ancestor walk, then the user).
                permission_broker=_permission_gate_binding(self.session_id),
            )
            # The in-provider worker dispatch wiring (T3 registry_lookup, tool_exec capture, the
            # tool-cache resolver, the expand wire) — one builder, shared with the fan-out child path.
            send_kwargs.update(self.worker_dispatch_kwargs())
        # ``extra["cwd"]`` cwds the worker into the session artifact dir (Plan 02). Built from the
        # WORKER provider's contract, so it is valid only because _call_llm runs as role="worker".
        #
        # SOFT-3118: imported locally, like the delegation ContextVar publishers above. The module is
        # already resident (scigent.model.router imports it), so this is a dict lookup, and keeping it
        # here puts the name next to the single handler that reads it.
        from scigent.model.inflight import StreamAborted

        try:
            response = self.router.send(messages=worker_messages, extra=worker_extra, **send_kwargs)
        except StreamAborted:
            # SOFT-3118: a stop closed this call's HTTP stream mid-generation (scigent/model/inflight.py).
            # Ahead of the reseed branch below and re-raised unchanged, because it is neither of the
            # things that branch exists for: not a dead SDK session, and not a model fault. Reseeding
            # would re-issue the very generation the stop just killed. Propagating is what makes the
            # stop land: for a delegated child, ``delegation.spawn``'s L2 handler catches a raising
            # ``run_conversation`` and stamps it non-terminally ``interrupted`` — resumable, partial
            # work readable — which is exactly the shape a stopped child should have, and is what the
            # wind-down turn in ``delegation.stop_registry`` then builds on.
            raise
        except Exception as exc:
            self._log_failed_llm_cost(exc, role=role)
            # h3 PR2: a same-process resume can hard-error if the on-disk session JSONL is gone
            # (ProcessError). Recover ONCE with a full reseed (resume=None); a non-resume failure is a
            # real error and propagates. (Worker tool/expand spans ride the per-send WorkerSession's
            # tool_events, so a failed send's events are discarded with that session — nothing to orphan.)
            if not resuming:
                raise
            logger.warning("worker resume failed; reseeding a fresh SDK session", exc_info=True)
            self._worker_session_live = False
            self._force_worker_reseed = True
            # REBOUND, not retained from the raised attempt: only the successful attempt's exact
            # composition can prove which overlays were injected.
            composition = self._compose_api_messages()
            worker_messages = composition.messages
            # Fresh extra from the contract, like the first attempt (never the resume handle).
            try:
                response = self.router.send(
                    messages=worker_messages,
                    extra=self._with_reply_schema(self._worker_extra(), role),
                    **send_kwargs,
                )
            except StreamAborted:
                raise
            except Exception as reseed_exc:
                self._log_failed_llm_cost(reseed_exc, role=role)
                raise

        # Any provider reports stop_reason and usage (X1): the turn result carries them unconditionally.
        self._turn_stop_reason = response.stop_reason
        self._turn_output_tokens = response.usage["output"]
        self._turn_max_tokens = worker_max_tokens

        # k4 (SOFT-1721): mirror the WORKER seam's tool-cache events onto the obs1 instrument seam
        # (the single post-processing path both send call sites converge to).
        self._cache_obs.drain_worker_events(response)

        # Task 1.12: flush the stream scrubber, then scrub the AUTHORITATIVE text.
        # (3a) on response.text — NOT the stream callback — is what keeps echoed
        # tags out of persisted history (final_text + _assemble_assistant_content
        # both read response.text). Gated identically: only when we injected.
        if scrubber is not None:
            scrubber.close()
        # SOFT-3017: the thinking rail's scrubber needs the SAME flush. `StreamingContextScrubber` holds
        # any trailing run that is a PREFIX of a fence (a bare "<", "<m", …) until `close()` emits it, so
        # an unclosed instance silently eats the tail of the final thought — and with no terminal item
        # and no `/items` projection for reasoning, nothing ever restores it. Adding the second scrubber
        # without its close was the same class of defect the text rail already solved here.
        if thinking_scrubber is not None:
            thinking_scrubber.close()
        # SOFT-3071: hand the measured span to the response, which is what the kernel loop turns into
        # the assistant ROW — so the duration is written in the same insert as the prose it describes.
        # `None` when nothing was timed (no rail, or a turn that thought nothing); see `_ThinkingClock`.
        if thinking_clock is not None:
            response.thinking_duration_s = thinking_clock.elapsed_s
        if self._turn_memory_context:
            response.text = scrub_memory_context(response.text)

        # Cost ledger
        self.state_db.log_cost(
            session_id=self.session_id,
            turn_id=self._turn_id,
            provider=response.provider,
            role=response.role,
            model=response.model,
            input_tokens=response.usage["input"],
            output_tokens=response.usage["output"],
            cache_read_tokens=response.usage["cache_read"],
            cache_create_tokens=response.usage["cache_create"],
            usd=response.usd,
        )

        # Reasoning capture
        if response.thinking:
            capture_thinking(self._trace_buffer, self._turn_id, response.thinking)
        if response.provider_quality is not None:
            capture_provider_quality(self._trace_buffer, self._turn_id, response.provider_quality)

        # h3 PR1 (SOFT-1514): capture the worker's SDK session id off the response's raw dict
        # (ModelResponse.raw, carrying the claude_code provider's session_id) and persist it so a
        # later phase can resume/fork after a restart. We only READ raw here. Write only when present
        # and changed (same per-call cadence as the cost ledger above). This is the sole _call_llm call
        # site and it is always role="worker"; non-worker providers never put a session_id in raw, so
        # the guard makes those a no-op — every kernel that runs a worker turn (host-as-worker +
        # delegated children) writes its OWN session row.
        sdk_session_id = (response.raw or {}).get("session_id")
        if sdk_session_id and sdk_session_id != self._worker_sdk_session_id:
            self._worker_sdk_session_id = sdk_session_id
            self.state_db.set_worker_sdk_session_id(self.session_id, sdk_session_id)
        # h3 PR2 (SOFT-1514): a worker call completed THIS process → the SDK session is live and the next
        # turn may resume it (delta-only). Any forced reseed has now been honored by this (full) send.
        if sdk_session_id:
            self._worker_session_live = True
            self._force_worker_reseed = False

        # obs1 (SOFT-1706): remember this LLM call's span id so the tool calls it
        # requested parent under it (tool.parent_span_id = this call_id). "" when no
        # sink minted an id. Set here — the sole worker _call_llm site — so the loop
        # gets it before dispatching tools.
        self._active_llm_call_id = response.call_id

        return response

    def _log_failed_llm_cost(self, exc: BaseException, *, role: str) -> None:
        """Best-effort cost row for one failed router send; the provider error always wins."""
        try:
            usage = getattr(exc, "_scigent_provider_usage", None)
            if not isinstance(usage, ProviderUsage):
                usage = ProviderUsage()
            resolved_provider, resolved_model = self.router.resolve(role)
            failure_source = getattr(exc, "_scigent_failure_source", None)
            provider = (
                failure_source.strip()
                if isinstance(failure_source, str) and failure_source.strip()
                else resolved_provider.name
            )
            failure_model = getattr(exc, "_scigent_failure_model", None)
            model = (
                failure_model.strip()
                if isinstance(failure_model, str) and failure_model.strip()
                else self._worker_model_override or resolved_model
            )
            self.state_db.log_cost(
                session_id=self.session_id,
                turn_id=self._turn_id,
                provider=provider,
                role=role,
                model=model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_create_tokens=usage.cache_create_tokens,
                usd=0.0,
            )
        except Exception:  # noqa: BLE001 — ledger I/O must not mask the provider exception
            logger.warning("failed to write cost ledger row for failed model call", exc_info=True)

    def _call_llm_text_only(self, *, role: str, stream: bool) -> ModelResponse:
        """Send the resident transcript through a capability-free worker call.

        This is intentionally a separate narrow path rather than a mutation of ``self.tools`` or
        ``self._capability``. It composes no attachment or memory overlays; advertises no tools (including the internal expansion tool); and gives a provider that
        accepts governance handles an inert per-call capability with no MCP extension seams.

        """
        system = self._system_prompt_for_send()
        worker_max_tokens = self._worker_max_tokens(role)
        extra = self._with_reply_schema(self._worker_extra(), role)
        stream_cb = self.callbacks.stream_delta if stream else None
        retry_status_cb = self.callbacks.status if self.callbacks.on_status is not None else None
        send_kwargs: dict[str, Any] = dict(
            role=role,
            system=system,
            tools=None,
            tool_specs=None,
            max_tokens=worker_max_tokens,
            model_override=self._worker_model_override,
            effort=self._turn_effort,
            worker_runtime=(self._turn_worker_runtime if role == "worker" and self._turn_runtime_active else None),
            stream_callback=stream_cb,
            thinking_callback=None,
            thinking_restart=None,
            retry_status=retry_status_cb,
            tool_progress=None,
            session_id=self.session_id,
            active_agent_id=self.active_agent_id,
            turn_id=self._turn_id,
            trace_id=self._trace_id,
            parent_span_id=self._delegation_parent_span_id or None,
        )
        if self._worker_contract.accepts_governance_handles:
            send_kwargs["capability"] = resolve_capability(None, policy="inert")

        # Full resident transcript, never a resumed SDK delta: a stale worker session could retain
        # context or extension wiring that this one bounded hand-back is specifically withdrawing.
        from scigent.model.inflight import StreamAborted

        try:
            response = self.router.send(messages=self._wire_messages, extra=extra, **send_kwargs)
        except StreamAborted:
            raise
        except Exception as exc:
            self._log_failed_llm_cost(exc, role=role)
            raise

        # Any provider reports stop_reason and usage (X1): the turn result carries them unconditionally.
        self._turn_stop_reason = response.stop_reason
        self._turn_output_tokens = response.usage["output"]
        self._turn_max_tokens = worker_max_tokens
        self.state_db.log_cost(
            session_id=self.session_id,
            turn_id=self._turn_id,
            provider=response.provider,
            role=response.role,
            model=response.model,
            input_tokens=response.usage["input"],
            output_tokens=response.usage["output"],
            cache_read_tokens=response.usage["cache_read"],
            cache_create_tokens=response.usage["cache_create"],
            usd=response.usd,
        )
        if response.thinking:
            capture_thinking(self._trace_buffer, self._turn_id, response.thinking)
        if response.provider_quality is not None:
            capture_provider_quality(self._trace_buffer, self._turn_id, response.provider_quality)
        sdk_session_id = (response.raw or {}).get("session_id")
        if sdk_session_id and sdk_session_id != self._worker_sdk_session_id:
            self._worker_sdk_session_id = sdk_session_id
            self.state_db.set_worker_sdk_session_id(self.session_id, sdk_session_id)
        if sdk_session_id:
            self._worker_session_live = True
            self._force_worker_reseed = False
        self._active_llm_call_id = response.call_id
        return response

    # ---------- TOOL_DISPATCH ----------

    def _emit_denial_span(self, tool_name: str, args: dict[str, Any], error: str | None) -> None:
        """Emit a back-to-back obs2b Tool{Pre,Post}Span pair for a gate-DENIED api tool call.

        A denied call never reaches ``_invoke_tool`` (the api path's usual span source), so its
        containment decision would otherwise be invisible in the trace tree. Mirrors the post-hoc
        pair ``_audit_worker_call`` emits on the claude_code path (latency_ms=0, parent_span_id =
        trace_id). Guarded on ``has_sinks`` + a real ``trace_id`` (both "" when telemetry is off) and
        wrapped best-effort so telemetry never breaks the dispatch.

        Parameters
        ----------
        tool_name : str
            The denied tool's name.
        args : dict[str, Any]
            The (unexecuted) call arguments, for the pre-span.
        error : str | None
            The gate's denial message, recorded on the post-span.
        """
        inst = self.router._instrument
        if not (inst.has_sinks and self._trace_id):
            return
        try:
            call_id = inst.new_call_id()
            inst.emit(
                ToolPreSpan(
                    call_id=call_id,
                    tool_name=tool_name,
                    args=args,
                    session_id=self.session_id,
                    turn_id=self._turn_id,
                    trace_id=self._trace_id,
                    parent_span_id=self._trace_id,
                )
            )
            inst.emit(
                ToolPostSpan(
                    call_id=call_id,
                    tool_name=tool_name,
                    success=False,
                    latency_ms=0,
                    result_chars=0,
                    error=error,
                    trace_id=self._trace_id,
                    parent_span_id=self._trace_id,
                )
            )
        except Exception:  # noqa: BLE001 — telemetry must never break the dispatch
            logger.warning("Failed to emit denial span for %r", tool_name, exc_info=True)

    def _settle_gate_decision(self, tool_name: str, args: dict[str, Any], decision: GateDecision) -> str | None:
        """The kernel tool loop's reading of one gate verdict: ``None`` for an allow, else the
        model-facing denial text, with the denied call's obs2b span emitted (the gate's own audit
        suppressed it). One home for a direct call (:meth:`_dispatch_tools_concurrent`) and a
        ``batch`` sub-call (:meth:`_run_batch`), so a denial reads identically on both."""
        if decision.allow:
            return None
        self._emit_denial_span(tool_name, args, decision.message or None)
        return decision.message or f"{tool_name}: denied by governance policy"

    def _publish_escalated_skill_decision(self, decision: GateDecision, pending: Any) -> None:
        """Hand a body-bearing gate decision of a call made INSIDE another call (a ``request_tool``
        escalation, a ``batch`` sub-call) to the outer dispatch (SOFT-3395), which attaches and tags
        its manual on the outer ``tool_result``. ``pending`` is that dispatch's per-call list
        (``_escalation_tls.gate_decisions``); with none, no result can carry the body, so the skill is
        re-armed instead of burned."""
        if not decision.skill_manual or not decision.skill_body_bearing or decision.skill_name is None:
            return
        if isinstance(pending, list):
            pending.append(decision)
        else:
            self._skill_gate.evict(decision.skill_name)

    def _run_batch(self, args: dict[str, Any], *, tool_gate: Any, ordinal: int) -> Any:
        """``batch`` on the kernel tool loop (DECISIONS 2026-12-24 "Ordered and mixed tool batches").

        ``batch_tool.execute_batch`` validates and schedules; each sub-call is decided and run on the
        path a direct call of that tool takes on this loop: the same gate's ``decide`` (the per-call
        function ``decide_batch`` runs, with one skill batch for the whole batch as a dispatch has),
        settled by :meth:`_settle_gate_decision`, then :meth:`_invoke_tool` (cache, flush barrier,
        sanitize + envelope, spans, audit, live beats named ``batch › <tool>``). A reviewer advisory
        rides its sub-call's result; a governing manual is handed to the outer dispatch like a
        ``request_tool`` escalation's. Batchable: this agent's own tools, minus the composite /
        internal ones. No gate wired: the batch is refused and nothing runs (user, 2026-12-24), the
        same as the MCP seam with no decision path bound.

        Returns the batch result text, an image-bearing block list, or ``{ok: False}`` when the batch
        was rejected (nothing ran)."""
        from scigent.tools import batch as batch_tool  # scigent.tools imports this module

        if tool_gate is None:
            return {"ok": False, "error": batch_tool.UNAVAILABLE_TEXT}
        pending = getattr(self._escalation_tls, "gate_decisions", None)
        new_skill_batch = getattr(tool_gate, "new_skill_batch", None)
        skill_batch = new_skill_batch() if callable(new_skill_batch) else None
        advisories: dict[tuple[int, int | None], str] = {}
        next_ordinal = iter(range((ordinal + 1) * _BATCH_ORDINAL_BASE, (ordinal + 2) * _BATCH_ORDINAL_BASE))

        def _permits(name: str) -> str | None:
            if name not in self._tools_by_name or _is_composite_tool(name) or name == TOOL_NAME:
                return batch_tool.NOT_BATCHABLE_TEXT
            return None

        def _decide_sync(call: batch_tool.BatchCall) -> tuple[str | None, dict[str, Any]]:
            if self._interrupt_requested:
                return batch_tool.INTERRUPTED_TEXT, call.args
            if tool_gate is None:
                return None, call.args
            decision = tool_gate.decide(call.tool, call.args, _skill_batch=skill_batch)
            self._publish_escalated_skill_decision(decision, pending)
            denial = self._settle_gate_decision(call.tool, call.args, decision)
            if denial is not None:
                self._emit_denial_beats(
                    batch_tool.sub_call_display_name(call.tool),
                    call.args,
                    denial,
                    tool_use_id="",
                    call_id=str(uuid.uuid4()),
                )
                return denial, call.args
            if getattr(decision, "advisory", ""):
                advisories[(call.step, call.call)] = decision.advisory
            return None, call.args

        async def _decide(call: batch_tool.BatchCall) -> tuple[str | None, dict[str, Any]]:
            return await asyncio.to_thread(_decide_sync, call)

        async def _execute(call: batch_tool.BatchCall, call_args: dict[str, Any]) -> batch_tool.CallOutcome:
            _boundary_ok, effective_ok, result = await asyncio.to_thread(
                self._invoke_tool,
                call.tool,
                call_args,
                ordinal=next(next_ordinal),
                tool_gate=tool_gate,
                beat_name=batch_tool.sub_call_display_name(call.tool),
            )
            if isinstance(result, str):
                note = advisories.get((call.step, call.call))
                text = append_reviewer_advisory(result, note) if note and effective_ok else result
                return batch_tool.CallOutcome(effective_ok, text)
            return batch_tool.outcome_from_content(effective_ok, list(result))

        outcome = _run_to_completion(
            batch_tool.execute_batch(
                args, permits=_permits, decide=_decide, execute=_execute, normalize=normalize_tool_name
            )
        )
        if outcome.error is not None:
            return {"ok": False, "error": outcome.error}
        if outcome.extra_content:
            return [{"type": "text", "text": outcome.text}, *outcome.extra_content]
        return outcome.text

    def _emit_denial_beats(
        self, tool_name: str, args: dict[str, Any], denial: str, *, tool_use_id: str, call_id: str = ""
    ) -> None:
        """Emit the ACTIVITY ``starting``/``error`` beat pair for a gate-DENIED api tool call (SOFT-3070).

        The display twin of :meth:`_emit_denial_span`, for the same reason and with the same
        best-effort stance. A denied call never reaches ``_invoke_tool`` — the ACTIVITY beat source —
        so a blocked tool used to produce NO live card at all: the user watching an attended turn saw
        nothing, and the evidence surfaced only when the transcript was next hydrated from ``/items``
        as an ``is_error`` ``function_call_output`` (``response_completed`` does not invalidate that
        query, so not even at turn end).

        The pair is the GATED TOOL's own — ``run_python``, ``run_script`` — never a
        "reviewing" step: the reviewer's card was deliberately removed from the web UI (SOFT-3070)
        and ``session_host/activity.py::translate_beat`` drops it outright. Both halves are emitted
        back-to-back because a lone ``starting`` would open a card, and a spinner nothing can ever
        settle is strictly worse than the absent card this fixes.

        Routed through :meth:`_on_tool_progress`, NOT a hand-built ``ActivityEvent``, so the beats are
        indistinguishable from an ordinary tool pair: they pick up ``session_id`` / ``agent_id`` /
        ``parent_session_id`` / the trace triple / ``turn_id`` from the one owner of that shape, and
        every existing subscriber handles them as it already handles a tool that failed — the CLI's
        ``ThinkingBox`` flips its running line to ✗, ``LiveSpanIndex`` opens then closes the entry
        (leaving nothing to hydrate), and the web observer renders one red-X card.

        Bounding matches the ordinary path exactly: ``bounded_args_json`` for the args, and
        ``truncate_beat_body`` for the denial text, which is what the cap is for — a refusal is model-
        facing prose that can carry a reviewer's full rationale, and an unbounded body would sit on
        the bus queue.

        Parameters
        ----------
        tool_name : str
            The denied tool's name — the card's title.
        args : dict[str, Any]
            The (unexecuted) call arguments, rendered on the card.
        denial : str
            The model-facing denial text, rendered as the card's error output.
        tool_use_id : str
            The call's REAL ``tool_use.id``. Load-bearing (SOFT-2825 rung 1, ``live_card_key``): it is
            the only id that also exists on the persisted blocks, so the live card and its ``/items``
            twin collapse into ONE card instead of the reload duplicating it.
        call_id : str
            The pair's span id, for a call with no transcript id of its own (a ``batch`` sub-call), so
            the two beats still pair. ``""`` for a direct call, which pairs on ``tool_use_id``.
        """
        try:
            self._on_tool_progress(
                tool_name, "starting", call_id=call_id, args=bounded_args_json(args), tool_use_id=tool_use_id
            )
            self._on_tool_progress(
                tool_name, "error", call_id=call_id, result=truncate_beat_body(denial), tool_use_id=tool_use_id
            )
        except Exception:  # noqa: BLE001 — a display beat must never break the dispatch
            logger.warning("Failed to emit denial activity beats for %r", tool_name, exc_info=True)

    def _emit_abandonment_beat(self, call: dict[str, Any], text: str) -> None:
        """Emit the TERMINAL ACTIVITY beat for a call abandoned at the dispatch bound (SOFT-3071).

        ``_invoke_tool`` emits the ``starting`` beat and emits the terminal one only when the tool
        RETURNS. A tool abandoned by :meth:`_dispatch_tools_concurrent`'s bound keeps running on its
        own thread (an arbitrary Python callable cannot be cancelled, SOFT-1368), so that terminal
        beat used to arrive late — or, for a wedged tool, never. The call's card therefore had no
        close, and that single missing beat produced BOTH observed defects:

        * **Live**: the web tool card spun with no completion frame for the rest of the turn, and
          the moment the model's next thought landed the card lost its trailing-live-tool spinner
          and folded into the collapsed step summary — a step that visibly did nothing.
        * **On reload**: ``LiveSpanIndex`` still held the call OPEN, so the cold-mount snapshot
          (``session_host/activity.py::active_tool_calls``) reconciled it as a ``failed`` entry
          under a ``None`` response id — the frontend files those under a SYNTHETIC group id — while
          the ``/items`` projection rendered the call's REAL persisted ``tool_result`` under the real
          response id. Two ``call:<responseId>:<callId>`` identities for one call ⇒ TWO cards, the
          second one claiming "the session ended while it was running" about a turn that had in fact
          answered.

        The beat carries EXACTLY the ``text`` the model is fed, so the live card, the ``/items``
        twin and the transcript cannot disagree about what happened; ``"error"`` status because an
        abandoned call is a failed step (red-X card, ``ThinkingBox`` ✗), matching the ``is_error``
        ``tool_result`` this same branch builds. Only the terminal half is emitted — the ``starting``
        half already went out from ``_invoke_tool`` under the same ``tool_use_id``, so
        ``live_card_key`` rung 1 pairs them and ``LiveSpanIndex._end`` closes the very entry that
        ``starting`` opened. (That is why this is NOT the ``_emit_denial_beats`` shape, which must
        emit both halves: a denied call never reaches ``_invoke_tool`` at all.)

        A late-returning tool still emits its OWN terminal beat from ``_invoke_tool``. That second
        beat is harmless by construction: the index ``pop`` is idempotent, the frontend reducer
        dedupes a repeated ``function_call_output`` by ``(responseId, callId)``, and the model never
        sees it — the abandoned result is discarded either way.

        Skipped when the call carries no ``tool_use.id``: without it the beat has neither a real id
        nor this call's obs ``span_id`` (minted inside ``_invoke_tool`` and not visible here), so
        ``LiveSpanIndex._end`` could not tell which entry to close and the frontend could not pair
        the card. Unreachable on the api path (the provider always supplies one) — a guard, not a
        live branch.

        Best-effort and non-raising, like every other display beat: the dispatch contract (every
        ``tool_use`` id paired with a ``tool_result``) outranks a card.
        """
        tool_use_id = str(call.get("id") or "")
        if not tool_use_id:
            return
        try:
            self._on_tool_progress(
                str(call.get("name") or "tool"),
                "error",
                result=truncate_beat_body(text),
                tool_use_id=tool_use_id,
            )
        except Exception:  # noqa: BLE001 — a display beat must never break the dispatch
            logger.warning("Failed to emit abandonment activity beat for %r", call.get("name"), exc_info=True)

    def _require_session_row(self) -> Mapping[str, Any]:
        """This session's durable row, or raise. Used by the SOFT-2809 recorder, whose caller
        classifies the raise — an absent row means the observation cannot be attributed, and a
        silently-attributed one would be worse than a missing one."""
        row = self.state_db.get_session(self.session_id)
        if row is None:
            raise LookupError(f"no sessions row for {self.session_id!r}")
        return row

    def _dispatch_tools_concurrent(
        self, tool_calls: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Dispatch a batch of tool_use blocks in parallel.

        Returns (tool_result_blocks_in_call_order, batch_audit_log_entries).

        The order is preserved by ``zip(tool_calls, futures)`` — `submit`-ed
        futures run concurrently, but `future.result()` is called in the
        original tool_calls order so the resulting list is index-aligned. This
        matches the Anthropic API expectation that tool_result blocks appear in
        the same order as the tool_use blocks they correspond to.

        EVERY non-empty batch goes through the executor, single-tool ones included, and each call has
        an operator-owned per-effective-tool dispatch bound (SOFT-2795/SOFT-3495). That bound RETURNS
        THE HOST THREAD; it does not cancel a running tool. A late result follows the SOFT-3330
        publication rail. SOFT-2821 also applies one shared batch deadline equal to the maximum
        per-tool bound and cancels locally queued work before it starts.
        """
        # SOFT-1795: govern a kernel-loop provider's tools HERE — gate the whole batch via the ToolGate's
        # ``decide_batch`` (which evaluates the calls IN PARALLEL; Layers 0/1 are pure and the reviewer
        # layer is lock-guarded, so it's race-free), then dispatch the ALLOWED calls in parallel below.
        # A denied call never executes; its denial is fed back as an is_error tool_result. ``_run``
        # returns the denial for gated-out calls and executes the rest via _invoke_tool. Inert when
        # the provider owns its tool loop (gate is None — it gates in-provider).
        #
        # F11 (SOFT-1795 review): the gate is wired with an ``audit`` callback in _build_tool_gate,
        # so ``decide``/``decide_batch`` now audit EVERY verdict — allows AND denials (layer0:*,
        # soul-deny, reviewer:*, dryrun:deny) — plus fire the on_gate_dialog hook,
        # exactly as the in-provider can_use_tool gate does. We therefore do NOT re-audit denials here
        # (the gate already recorded the row + flipped the §6 _turn_gate_red signal); doing so would
        # double-write the row and double-flip the signal. We DO emit the obs2b telemetry span for each
        # denied call here (via _emit_denial_span), because a denied call never reaches _invoke_tool
        # (the kernel loop's usual span source) — the gate's audit suppressed its span (emit_span=False).
        # SOFT-3070: for the SAME reason a denied call also has no ACTIVITY beat, so it had no live web
        # card either. ``_emit_denial_beats`` supplies that pair — ONCE per denied call, in a single
        # pass over the settled ``_denials`` map after the gate block below, not per denial site.
        _denials: dict[str, str] = {}
        # Per-batch handoff to the transcript append in ``_kernel``. Message-level metadata never
        # reaches the provider wire, but lets compression reconcile ``_loaded_skills`` when a
        # tool result carrying an auto-injected body later leaves context.
        self._last_auto_skill_loads: dict[str, str] = {}
        self._pending_tool_result_skill_bodies = []
        batch_tool_gate = self._kernel_tool_gate
        # SOFT-2471 Part B contract (review follow-up): an unattended advisory-only ALLOW carries
        # worker-facing advisory text on the GateDecision. Retain it per tool-call id and append it to
        # that call's model-facing tool_result AFTER execution (is_error unchanged — advice must not
        # turn the allow into a retry). Keyed by id, applied per result, so a co-batched call without an
        # advisory is untouched.
        _advisories: dict[str, str] = {}
        # SOFT-3395: tool_use id -> inner GateDecisions published by an in-call ``request_tool``
        # escalation. The per-call lists are allocated before submission, then exposed through TLS
        # to that call's worker thread. This keeps the MANUAL out of ``spec.func``'s result bytes while
        # letting the outer dispatcher apply the same attach/tag lifecycle as a direct governed call.
        # A live list also lets a timeout result carry a manual when the inner gate has already settled;
        # if it has not, the late callback re-arms the decision once the worker publishes it.
        _escalated_gate_decisions: dict[str, list[GateDecision]] = {call["id"]: [] for call in tool_calls}
        _gate_decisions: dict[str, GateDecision] = {}
        if self._kernel_tool_gate is not None:
            # One dispatch batch: the open-ask snapshot the reviewer packet carries is per batch.
            self._kernel_tool_gate.begin_dispatch_batch()
            _gated = [c for c in tool_calls if c["id"] not in _denials]
            _verdicts = self._kernel_tool_gate.decide_batch([(c["name"], c.get("input") or {}) for c in _gated])
            for _call, _decision in zip(_gated, _verdicts):
                _gate_decisions[_call["id"]] = _decision
                _denial = self._settle_gate_decision(_call["name"], _call.get("input") or {}, _decision)
                if _denial is not None:
                    _denials[_call["id"]] = _denial
                elif getattr(_decision, "advisory", ""):
                    _advisories[_call["id"]] = _decision.advisory

        # SOFT-3070: give every denied call its LIVE web card. One pass over the SETTLED ``_denials``
        # map, deliberately NOT a per-site call beside each ``_emit_denial_span``:
        #  * EXACTLY ONCE per call. Two of the three denial sites above iterate the whole batch, so a
        #    call refused by both would get two card lifecycles from a per-site emit;
        #  * it carries the FINAL denial text — the same string ``_run`` feeds the model below — so the
        #    card's red-X output is byte-identical to the ``function_call_output`` the reload projects;
        #  * BEFORE the dispatch, so the card appears alongside its allowed siblings' rather than after
        #    them, and in ``tool_calls`` order.
        # Non-raising by construction (see ``_emit_denial_beats``), so its position inside the hot path
        # cannot cost a turn.
        for _call in tool_calls:
            _denial = _denials.get(_call["id"])
            if _denial is not None:
                self._emit_denial_beats(
                    _call["name"], _call.get("input") or {}, _denial, tool_use_id=_call.get("id") or ""
                )

        def _append_advisory(call_id: str, content: Any, is_error: bool) -> Any:
            """Append the reviewer's allowed-call advisory to the model-facing tool_result content.
            Only for a successful (is_error=False) string result — an image-block list or an error is
            left untouched. The shared delimiter (``gates.append_reviewer_advisory``) marks it as
            reviewer feedback, not tool output, and tells the worker not to retry."""
            note = _advisories.get(call_id)
            if not note or is_error or not isinstance(content, str):
                return content
            return append_reviewer_advisory(content, note)

        _manuals_delivered: set[str] = set()
        _manuals_rearmed: set[str] = set()
        _manual_delivery_lock = threading.Lock()

        def _skill_body_decisions(call_id: str) -> tuple[GateDecision, ...]:
            """Return each body-bearing decision whose manual belongs on this outer result."""
            candidates: list[GateDecision] = []
            direct = _gate_decisions.get(call_id)
            if direct is not None:
                candidates.append(direct)
            candidates.extend(_escalated_gate_decisions.get(call_id, ()))
            decisions: list[GateDecision] = []
            seen: set[tuple[str, str]] = set()
            for decision in candidates:
                if not decision.skill_body_bearing or decision.skill_name is None or not decision.skill_manual:
                    continue
                identity = (decision.skill_name, decision.skill_manual)
                if identity not in seen:
                    seen.add(identity)
                    decisions.append(decision)
            return tuple(decisions)

        def _append_skill_manual(
            call_id: str,
            content: Any,
            decisions: tuple[GateDecision, ...],
        ) -> Any:
            """Append this call's governing manual (SOFT-3395) to its model-facing tool_result.

            Deliberately NOT shaped like ``_append_advisory`` above, in the two ways that matter:

            * it does not skip on ``is_error``. A governed FIRST call is the one most likely to fail
              precisely because the model has not read the procedure yet, and that is exactly when
              the manual has to arrive;
            * it does not skip a non-string result. An image-block list gets the manual as a trailing
              text block, because the alternative is silently dropping a manual the gate has already
              marked loaded and will never offer again.

            Appended as a SUFFIX, always: ``tool_cache.expand.parse_served_key`` anchors a served
            stub's key sentinel at byte zero, so a prefixed manual would make every governed tool
            result un-evictable.
            """
            if not decisions:
                return content
            with _manual_delivery_lock:
                if call_id in _manuals_delivered or call_id in _manuals_rearmed:
                    return content
                # Exactly once per tool_use id. The timeout branch registers the late-completion
                # callback and then FALLS THROUGH to the shared collection tail, so an abandoned
                # governed call would otherwise take the manual on its in-turn timeout result AND
                # again on the late notice — two copies, only one of which is tagged and therefore
                # evictable.
                _manuals_delivered.add(call_id)
            for decision in decisions:
                content = _attach_skill_manual(content, decision.skill_manual)
            return content

        def _run(call: dict[str, Any], ordinal: int) -> tuple[bool, bool, str | list[dict[str, Any]]]:
            denial = _denials.get(call["id"])
            if denial is not None:
                # denied → never executed → no tool_exec (ordinal consumed, not emitted). boundary+payload
                # both False so the model still sees is_error, exactly as before.
                return False, False, denial
            # SOFT-2825: hand down the REAL tool_use id — the same id the ``tool_result`` block below
            # persists — so the live activity beats and the rehydrated card share one key.
            # The inner escalation publishes its full GateDecision onto this call-owned list. Bind
            # before invocation so deny and boundary-failure raises take the same handoff path as
            # success, and clear in ``finally`` so a reused pool thread cannot leak a prior decision.
            self._escalation_tls.gate_decisions = _escalated_gate_decisions[call["id"]]
            try:
                boundary_ok, effective_ok, text = self._invoke_tool(
                    call["name"],
                    call["input"],
                    ordinal=ordinal,
                    tool_use_id=call.get("id") or "",
                    tool_gate=batch_tool_gate,
                )
            finally:
                self._escalation_tls.gate_decisions = None
            # SOFT-1308 Phase B: the content-guard boundary MOVED INTO ``_invoke_tool`` — it now
            # sanitizes@ingest once at execution and envelopes@serve exactly once at its return (excluding
            # meta-tools / errors / the expand intercept, the same policy the old guard here applied). So
            # ``text`` is already enveloped when appropriate; re-guarding here would double-envelope. No-op.
            # SOFT-2123: boundary_ok drives batch_log/is_error-audit; effective_ok (boundary AND payload)
            # drives the model's is_error — both threaded straight through, unchanged by the guard move.
            return boundary_ok, effective_ok, text

        # SOFT-2795: there is deliberately NO ``len(tool_calls) <= 1`` fast path any more. It ran the
        # call inline on the host thread with no timeout at all — the most common batch shape, and so
        # the worst instance of the unbounded-dispatch defect the bound below exists to close. Every
        # non-empty batch now goes through the executor and is bounded identically; the cost is one
        # sub-millisecond thread hop against tool latencies measured in seconds. The EMPTY batch keeps
        # an early return of its own: ``ThreadPoolExecutor(max_workers=0)`` raises ValueError, and the
        # deleted fast path was what silently absorbed that case.
        if not tool_calls:
            return [], []

        from concurrent.futures import CancelledError as FuturesCancelled
        from concurrent.futures import ThreadPoolExecutor
        from concurrent.futures import TimeoutError as FuturesTimeout

        # F3 (SOFT-1795 review): run each tool inside a COPY of the calling thread's context
        # (``contextvars.copy_context().run``), so per-request ContextVars set on this thread — notably
        # ``scigent.kernel.session_context.active_session_id`` (set in run_conversation) — are visible
        # inside the worker threads. Without this, a bare ``ex.submit`` runs on a fresh thread with
        # default-valued ContextVars, so a co-batched session-scoped tool (``web_fetch``,
        # ``linear_file_issue``, ``memory``) would observe session_id="" and fail closed. A ``Context`` is single-use (``run`` can be entered only once), so we take a
        # FRESH copy per submission — each seeded identically from this thread (its ContextVars don't
        # change between iterations) but independently runnable. The existing per-thread re-publication
        # inside _invoke_tool (set_parent_context / set_activity_emitter / set_trace_context) still
        # works — it mutates that thread's isolated copy, not the shared parent.
        max_workers = min(len(tool_calls), self._max_concurrent_tools)

        # SOFT-2795: EXPLICIT executor, NOT ``with`` — mirroring scigent/delegation/spawn.py's fan-out join,
        # which solved this same defect. The context manager's ``__exit__`` runs ``shutdown(wait=True)``,
        # and the collection loop was the last statement in the block, so the per-future bound below
        # decided only what text the MODEL saw: the host thread still blocked until every tool genuinely
        # returned. ``run_turn`` holds the per-session lock for the whole turn, so that block IS the
        # session going unresponsive — for as long as the tool ran, not for ``timeout_s``. Collect with a
        # per-future cap under SOFT-2821's shared maximum batch deadline, then
        # ``shutdown(wait=False, cancel_futures=True)`` in ``finally`` so the batch returns at that
        # shared deadline. Started tools are abandoned rather than cancelled.
        def _audit_dispatch_outcome(
            call: dict[str, Any],
            tag: str,
            submitted_at: float,
            error: str | None,
            *,
            success: bool = False,
            effective_ok: bool = False,
        ) -> None:
            audit_fields: dict[str, Any] = {
                "session_id": self.session_id,
                "turn_id": self._turn_id,
                "user_id_int": self.profile.user_id_int,
                "tool_name": call["name"],
                "args": call["input"],
                "result_summary": tag,
                "success": success,
                "latency_ms": int((time.perf_counter() - submitted_at) * 1000),
                "error": error,
                "effective_ok": effective_ok,
            }
            try:
                self.state_db.log_tool_call(**audit_fields)
            except Exception:  # noqa: BLE001 — observability must never break result assembly
                logger.warning("Failed to audit dispatch outcome for tool %r", call["name"], exc_info=True)

        ex = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="scigent-tool")
        try:
            _dispatch_started_at = time.perf_counter()
            dispatches: list[tuple[Any, int]] = []
            for i, call in enumerate(tool_calls):
                timeout_s = self.config.tool_dispatch_timeout_s
                if call["id"] in _denials:
                    dispatches.append((None, timeout_s))
                    continue

                def _submit(call: dict[str, Any] = call, ordinal: int = i):
                    return ex.submit(contextvars.copy_context().run, _run, call, ordinal)

                dispatches.append((_submit(), timeout_s))

            batch_deadline = _dispatch_started_at + max(
                (timeout_s for future, timeout_s in dispatches if future is not None),
                default=0,
            )

            tool_results: list[dict[str, Any]] = []
            batch_log: list[dict[str, Any]] = []
            interrupted_at: int | None = None
            for idx, (call, (future, timeout_s)) in enumerate(zip(tool_calls, dispatches)):
                if self._interrupt_requested:
                    # SOFT-3152: reachable for a DELEGATED child too, at last. This flag used to be
                    # written only by ``interrupt()``, on the object it was called on — and nothing
                    # ever calls that on a child — so a stopped child sat through its whole remaining
                    # batch at ``tool_dispatch_timeout_s`` per tool before reaching the loop head that
                    # reads its cancel Event. ``stop_registry.signal_stop`` now latches both.
                    # Stop collecting results — the user wants out. SOFT-2795 made the rest of this
                    # comment true: the ``finally`` below runs ``shutdown(wait=False, cancel_futures=True)``,
                    # which CANCELS tools still queued for a worker slot and abandons those already
                    # running. The running ones finish on their own threads (an arbitrary Python callable
                    # cannot be cancelled — SOFT-1368) and their results are discarded, but we genuinely
                    # do not WAIT for them. Previously the ``with`` block's ``__exit__`` did
                    # ``shutdown(wait=True)``, so "we just don't wait for them" was exactly false.
                    # Their results never reach the LLM — but every un-collected tool_use id is still
                    # backfilled with an is_error tool_result below (F4): a tool_use with no paired
                    # tool_result is the shape that 400s every turn and survives restart.
                    interrupted_at = idx
                    break
                if future is None:
                    boundary_ok = effective_ok = False
                    text = _denials[call["id"]]
                else:
                    wait_timeout_s = min(timeout_s, max(0.0, batch_deadline - time.perf_counter()))

                    try:
                        boundary_ok, effective_ok, text = future.result(timeout=wait_timeout_s)
                    except (FuturesTimeout, FuturesCancelled):
                        # SOFT-2795: tell the BOUND apart from a tool that itself raised TimeoutError — on
                        # 3.11+ FuturesTimeout IS builtins.TimeoutError, so ``done()`` is the discriminator
                        # (same care as spawn.py's fan-out join). A tool that completed in the microscopic
                        # gap between the bound firing and this check is honoured, never discarded. A
                        # cancelled future is checked first because ``exception()`` raises CancelledError.
                        cancelled_before_start = future.cancelled()
                        recovered_at_edge = False
                        if not cancelled_before_start and future.done():
                            try:
                                _exc = future.exception()
                            except FuturesCancelled:
                                cancelled_before_start = True
                            else:
                                recovered_at_edge = True
                                if _exc is not None:
                                    boundary_ok = effective_ok = False
                                    text = neutralize_skill_markers(f"Tool {call['name']} raised: {_exc!r}")
                                    _audit_dispatch_outcome(
                                        call,
                                        _DISPATCH_ERROR_TAG,
                                        _dispatch_started_at,
                                        repr(_exc),
                                    )
                                else:
                                    boundary_ok, effective_ok, text = future.result()
                        if not recovered_at_edge:
                            boundary_ok = effective_ok = False
                            if not cancelled_before_start:
                                cancelled_before_start = future.cancel() or future.cancelled()
                            if cancelled_before_start:
                                text = (
                                    f"Tool {call['name']} exceeded the {timeout_s}s dispatch bound before it "
                                    "started and was cancelled without running. Retrying this call is safe; no "
                                    "late completion notice will follow."
                                )
                            else:
                                text = (
                                    f"Tool {call['name']} exceeded the {timeout_s}s dispatch bound and was "
                                    "abandoned. It may still be running; if it completes, its result will be "
                                    "delivered to this session in a later-turn notice. No result at the dispatch "
                                    "bound does not mean no data exists. Do not re-run it unless running it twice "
                                    "is safe."
                                )

                            _audit_dispatch_outcome(
                                call,
                                _DISPATCH_ABANDONED_TAG,
                                _dispatch_started_at,
                                "dispatch bound exceeded",
                            )
                            self._emit_abandonment_beat(call, text)

                            # SOFT-3330: the timeout result above remains the original tool_use's ONE
                            # protocol result. Observe the already-running Future exactly once and publish
                            # its already-guarded model-facing value on the deferred notice rail. Snapshot
                            # every origin value now: this callback may run after the batch and turn mutate.
                            if not cancelled_before_start:
                                from scigent.tools.host_background import publish_late_tool_completion

                                _origin_session_id = self.session_id
                                _origin_turn_id = self._turn_id
                                _late_tool_name = call["name"]
                                _late_call_id = call["id"]
                                _late_arguments = copy.deepcopy(call["input"])
                                _late_append_advisory = _append_advisory

                                def _publish_late_completion(
                                    done_future,
                                    *,
                                    origin_session_id: str = _origin_session_id,
                                    origin_turn_id: int = _origin_turn_id,
                                    tool_name: str = _late_tool_name,
                                    call_id: str = _late_call_id,
                                    arguments: dict[str, Any] = _late_arguments,
                                    append_advisory: Callable[[str, Any, bool], Any] = _late_append_advisory,
                                ) -> None:
                                    try:
                                        # A cancelled Future never ran, so there is no late completion
                                        # to publish and a CancelledError notice would be false.
                                        if done_future.cancelled():
                                            return
                                        try:
                                            late_boundary_ok, late_effective_ok, late_content = done_future.result()
                                        except BaseException as exc:  # noqa: BLE001 — callback publishes failure
                                            late_boundary_ok = late_effective_ok = False
                                            late_content = neutralize_skill_markers(
                                                f"Tool {tool_name} raised after dispatch abandonment: {exc!r}"
                                            )
                                        else:
                                            late_content = append_advisory(
                                                call_id,
                                                late_content,
                                                not late_effective_ok,
                                            )
                                        # The late notice is folded into the next USER row, so a
                                        # governing manual must never ride this rail. If the inner
                                        # gate settled only after the in-turn timeout result was
                                        # assembled, re-arm every undelivered escalation instead.
                                        # The lock resolves the microscopic completion-vs-collection
                                        # race: exactly one side either delivers or re-arms.
                                        escalated = tuple(
                                            decision
                                            for decision in _escalated_gate_decisions.get(call_id, ())
                                            if decision.skill_body_bearing
                                            and decision.skill_name is not None
                                            and bool(decision.skill_manual)
                                        )
                                        with _manual_delivery_lock:
                                            if not escalated or call_id in _manuals_delivered:
                                                rearm = ()
                                            else:
                                                _manuals_rearmed.add(call_id)
                                                rearm = escalated
                                        for decision in rearm:
                                            self._skill_gate.evict(decision.skill_name)
                                        publish_late_tool_completion(
                                            origin_session_id=origin_session_id,
                                            origin_turn_id=origin_turn_id,
                                            tool_name=tool_name,
                                            arguments=arguments,
                                            boundary_ok=late_boundary_ok,
                                            effective_ok=late_effective_ok,
                                            content=late_content,
                                        )
                                    except BaseException:  # noqa: BLE001 — notification cannot alter worker verdicts
                                        logger.warning(
                                            "Failed to publish late tool completion: session=%s tool=%s",
                                            origin_session_id,
                                            tool_name,
                                            exc_info=True,
                                        )

                                future.add_done_callback(_publish_late_completion)
                    except Exception as exc:  # noqa: BLE001 — one future cannot take down its siblings
                        boundary_ok = effective_ok = False
                        text = neutralize_skill_markers(f"Tool {call['name']} raised: {exc!r}")
                        _audit_dispatch_outcome(
                            call,
                            _DISPATCH_ERROR_TAG,
                            _dispatch_started_at,
                            repr(exc),
                        )
                # D10 (SOFT-2164) Part B: ``text`` may be an image content-block list — summarize for the log
                # preview (the tool_result "content" below accepts the list as-is; Anthropic allows it).
                _log_result = text[:400] if isinstance(text, str) else "<image content>"
                batch_log.append({**call, "success": boundary_ok, "result": _log_result})  # boundary
                model_content = _append_advisory(call["id"], text, not effective_ok)
                _skill_decisions = _skill_body_decisions(call["id"])
                model_content = _append_skill_manual(call["id"], model_content, _skill_decisions)
                _gate_decision = _gate_decisions.get(call["id"])
                # A skill-gate denial already carries the singular governing procedure. Do not
                # append the upstream required-tool fallback's different candidate to that denial.
                if call["id"] in _denials:
                    auto_skill = None
                elif _skill_decisions or (_gate_decision is not None and _gate_decision.skill_name is not None):
                    auto_skill = None
                else:
                    model_content, auto_skill = self._append_auto_skill_overlay(call["name"], model_content)
                if auto_skill is not None:
                    self._last_auto_skill_loads[call["id"]] = auto_skill
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call["id"],
                        "content": model_content,
                        "is_error": not effective_ok,  # SOFT-2123: payload-aware (boundary AND payload)
                    }
                )
                _skill_items: list[dict[str, str]] = []
                with _manual_delivery_lock:
                    _manual_was_delivered = call["id"] in _manuals_delivered
                if _manual_was_delivered:
                    _skill_items.extend(
                        {"name": decision.skill_name, "tool_use_id": call["id"]} for decision in _skill_decisions
                    )
                elif call["name"] == "load_skill" and effective_ok:
                    _requested_name = (call.get("input") or {}).get("name")
                    if isinstance(_requested_name, str):
                        try:
                            _loaded_entry = self._skill_scope.resolve(_requested_name, index=self._skills_index())
                        except Exception:  # noqa: BLE001 - transcript metadata is best-effort
                            _loaded_entry = None
                        if _loaded_entry is not None:
                            self._skill_gate.mark_loaded(_loaded_entry.name)
                            _skill_items.append({"name": _loaded_entry.name, "tool_use_id": call["id"]})
                self._pending_tool_result_skill_bodies.extend(_skill_items)
        finally:
            # SOFT-2795: ``wait=False`` so a wedged tool cannot hold the host thread past the bound —
            # that is the whole fix. ``cancel_futures=True`` so tools still queued for a worker slot
            # never start, which matters on the two paths that leave the loop early: a user interrupt,
            # and a batch where an earlier tool already blew the bound. Tools already RUNNING are
            # abandoned, not killed (SOFT-1368). In ``finally`` so an exception escaping the collection
            # loop cannot leak the pool.
            ex.shutdown(wait=False, cancel_futures=True)

        # F4 (SOFT-1795 review): a mid-batch interrupt ``break``s having collected only k < N
        # tool_result blocks, but _kernel already appended the assistant message with ALL N tool_use
        # blocks. An assistant(N tool_use) + user(k tool_result) pair is MALFORMED — the api worker
        # resends the full history every turn, so the next _call_llm 400s ("Each tool_use block must
        # have a corresponding tool_result block") and, because the pair is persisted, the error RECURS
        # every turn and SURVIVES RESTART. Backfill an index-aligned is_error tool_result for every
        # un-collected tool_use id so the assistant/user pair is always well-formed.
        if interrupted_at is not None:
            for call in tool_calls[interrupted_at:]:
                # SkillGate publishes the loaded bit while deciding the batch so one sibling owns
                # delivery and every call still executes. An interrupt can discard either a direct
                # or already-completed escalated result before its manual reaches the transcript.
                # The generic backfill below contains no manual, so re-arm every uncollected
                # body-bearing decision; bodies collected earlier remain loaded and tagged above.
                for gate_decision in _skill_body_decisions(call["id"]):
                    self._skill_gate.evict(gate_decision.skill_name)
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call["id"],
                        "content": "Interrupted by user before this tool result was collected.",
                        "is_error": True,
                    }
                )
        return tool_results, batch_log

    def _synthesize_worker_tool_messages(self, response: ModelResponse) -> None:
        """k6 (SOFT-1723): record the claude_code worker's tool calls into the transcript.

        The claude_code provider runs tools inside the SDK loop and returns ``tool_calls=[]``, so the
        kernel never sees them — SCIGENT's recorded ``_messages`` would hide what the worker did. Each
        buffered ``ToolEvent`` (k4) is replayed here as an ``assistant(tool_use)`` + ``user(tool_result)``
        pair, appended BEFORE the turn's final assistant-text message (the caller appends that next). Emitting
        one (assistant, user) pair per event keeps ``_messages`` role-alternating and tool-paired — the
        invariants ``compress_middle`` (which cuts only at tool_use/tool_result pair boundaries) and
        ``inject_prior_context`` rely on — as ``…user-ask, [assistant, user]*, assistant-text…``.

        No-op on the kernel-direct / api path: ``response.tool_events`` is empty there because the kernel
        already dispatched and recorded those pairs itself (:meth:`_dispatch_tools_concurrent`).

        Stub-live (SOFT-1717): ``ev["result"]`` is EXACTLY what the worker saw — the served top stub for a
        cached tool, the raw for a volatile / uncacheable one — recorded 1:1 ("live == recorded"). The full
        raw lives only in the cache (drillable via ``expand_tool_result``), never on this transcript entry.

        Correlation + eviction (k6): the served stub ``ev["result"]`` already embeds its partition key as
        the ``[tool_result key=<k>]`` sentinel (``render_top_stub`` / ``_wrap``) — that IS the correlation
        handle (it ties this entry to its obs span + cache row) and the anchor the compression evictor
        (:meth:`_evict_tool_result_stubs`) parses to build the breadcrumb. No side metadata + no key
        re-derivation: the seam's own output is the single source of truth. The ``expand_tool_result`` wire
        (``internal``, whose RETURN uses the distinct ``-------- tool_result key=… --------`` form) and
        volatile / uncacheable tools carry NO sentinel, so the evictor leaves them → the expand-surfaced info
        is PROMOTED (persists + feeds the compression delta) and ``tool_audit`` stays the authoritative trace.
        """
        events = getattr(response, "tool_events", None) or []
        if not events:
            return
        for i, ev in enumerate(events):
            name = ev.get("name") or "tool"
            # The SDK ran the call, so there is no real tool_use id — mint a deterministic one (turn +
            # batch index) so the a/u blocks pair by id and the id is byte-stable across a reseed / in tests.
            use_id = f"toolu_k6_{self._turn_id}_{i}"
            self._append_message(
                {
                    "role": "assistant",
                    "turn_id": self._turn_id,
                    "content": [{"type": "tool_use", "id": use_id, "name": name, "input": ev.get("args") or {}}],
                }
            )
            user_msg: dict[str, Any] = {
                "role": "user",
                "turn_id": self._turn_id,
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": use_id,
                        "content": ev.get("result") or "",
                        "is_error": bool(ev.get("is_error")),
                    }
                ],
            }
            # The key rides IN the content: ev["result"] is the served stub (with its [tool_result key=…]
            # sentinel) for a cached tool, or raw for a volatile / expand-internal one. The evictor reads
            # the sentinel — no side metadata to attach here.
            self._append_message(user_msg)

    def _on_tool_progress(
        self,
        tool_name: str,
        status: str,
        *,
        call_id: str = "",
        args: str | None = None,
        result: str | None = None,
        tool_use_id: str = "",
    ) -> None:
        """Fan a tool_progress beat to BOTH the per-agent live Callbacks bus and the obs0.5
        ActivityBus observer seam (SOFT-1715), now also tagging the obs3 (SOFT-1708) trace-correlation
        ids so a subscriber can slot the live beat into the trace tree. The emitter is instance-attr
        sourced (never the ContextVar) so it is robust regardless of context propagation on the
        parallel-tool path (F3, SOFT-1795, now runs each tool inside a copy_context() copy; this
        sourcing predated + is independent of that). Best-effort side channel (code-shape rule 10): a
        failure here — event construction or a non-bus emitter — never breaks the turn (the bus itself
        already swallows subscriber exceptions).

        ``call_id`` is this tool call's span id; keyword-only with a "" default because
        ``_on_tool_progress`` is ALSO handed to ``router.send(tool_progress=...)`` and the worker
        calls it POSITIONALLY as ``cb(tool_name, status)`` with no span id (obs3, SOFT-1708).

        ``args``/``result`` (SOFT-1857) ride the beat so the web card renders full inputs + output:
        ``args`` on the ``starting`` beat, ``result`` on the ``done``/``error`` beat. Both default
        ``None`` — the worker-tap positional call carries neither, keeping that path byte-identical.

        ``tool_use_id`` (SOFT-2825) is this call's REAL transcript id — the ``tool_use.id`` the model
        emitted and the ``tool_result.tool_use_id`` we persist — threaded down from
        ``_dispatch_tools_concurrent``'s ``call["id"]`` through :meth:`_invoke_tool`. It rides the beat
        as ``ActivityEvent.call_id`` so the live web tool card and the card rehydrated from the
        persisted blocks key on the SAME id. Defaults ``""`` for the emit sites that have no real id
        (worker positional tap; ``request_tool``'s escalated inner invoke)."""
        self.callbacks.tool_progress(tool_name, status)
        try:
            self._activity_emitter(
                ActivityEvent(
                    session_id=self.session_id,
                    agent_id=self.active_agent_id,
                    tool_name=tool_name,
                    status=status,
                    parent_session_id=self.parent_session_id,
                    # obs3 (SOFT-1708): correlate the live beat to the trace tree.
                    trace_id=self._trace_id,
                    span_id=call_id,
                    parent_span_id=self._active_llm_call_id or None,
                    args=args,
                    result=result,
                    # SOFT-2825: the real transcript id, so live + rehydrated cards share one key.
                    call_id=tool_use_id,
                    # SOFT-2842: the OWNING TURN, so a consumer of the live-span index can tell an
                    # open call of the turn running right now from one LEAKED by an earlier turn (a
                    # tool abandoned by the dispatch bound never emits its terminal beat). Read
                    # inside the swallowing try — the property touches the trace triple.
                    turn_id=self._turn_id,
                )
            )
        except Exception:  # noqa: BLE001 — activity is a side channel, never break the turn
            pass

    def _tool_authority(self):  # -> ToolAuthority
        """SOFT-2368: this session's authorization fingerprint, as folded into the tool-cache key.

        Built from the values fixed at CONSTRUCTION — ``self._access``, ``self.active_agent_id``,
        ``self._agent_manifest`` — and never re-resolved ambiently. Re-sampling ``resolve_role()`` per call
        would let ``$SCIGENT_ROLE`` or the role-marker file change the answer mid-session; that is the
        "fail-ambient, not fail-closed" shape SOFT-2360 rejected when it made ``ctx`` a required
        keyword-only argument on ``_reachable_lookup`` rather than defaulting it.
        """
        from scigent.tool_cache.authority import ToolAuthority

        return ToolAuthority.build(
            access=self._access,
            persona_id=self.active_agent_id,
            manifest=self._agent_manifest,
        )

    def plan_repoint_project(self, project_id: str, project_id_int: int) -> PlannedRepoint:
        """Build — without touching this agent — the state :meth:`apply_repoint_project` will assign.

        The split is what makes a MULTI-agent repoint all-or-nothing. Building does DB reads
        (``build_snapshot``) and can raise; assigning is pure field stores and cannot. The gateway
        plans every member of the moved delegate tree FIRST, then applies to all of them, so a
        failure on the third agent leaves the first two untouched — a tree split across two project
        partitions is the exact failure the repoint exists to prevent, and it is invisible from
        outside once it happens. Same reasoning one level down as this method's own
        construct-then-assign ordering had within a single agent.

        See :meth:`repoint_project` for what derives from the project and why.
        """
        return PlannedRepoint(
            project_id=project_id,
            project_id_int=project_id_int,
            write_policy=WritePolicy.for_session(
                artifact_dir=self.session_artifact_dir,
                config=self.config,
                user_id=self.profile.user_id,
                project_id=project_id,
            ),
            memory_snapshot=build_snapshot(
                persona=(self._agent_manifest.name if self._agent_manifest is not None else self.active_agent_id),
                config=self.config,
                user_id=self.profile.user_id,
                project_id=project_id,
                state_db=self.state_db,
            ),
        )

    def apply_repoint_project(self, planned: PlannedRepoint) -> None:
        """Assign a :meth:`plan_repoint_project` result. Pure field stores, no I/O — so it cannot
        fail partway and leave the partition switched with a stale write policy or memory card."""
        self.profile.project_id = planned.project_id
        self.profile.project_id_int = planned.project_id_int
        self._write_policy = planned.write_policy
        self._memory_snapshot = planned.memory_snapshot

    def repoint_project(self, project_id: str, project_id_int: int) -> None:
        """SOFT-2993: retarget this LIVE agent at a different project partition.

        A project move (``SessionHost.update_session`` → ``move_session_to_project``) rewrites the
        ``sessions`` row, but the running agent resolved its partition ONCE at construction, so a
        moved-but-live session kept writing memory into, and searching, the old project until it
        was rebuilt. The sidebar showed the new folder (it renders the refetched row), which is why
        the move looked "purely UI".

        Three pieces of construction-time state derive from the project and are updated here:

        * ``profile.project_id`` / ``profile.project_id_int`` — the partition itself. Everything
          project-scoped that resolves PER CALL follows from these two fields alone: memory
          reads/writes (``bio_tools/memory.py``), ``search_sessions`` scoping
          (``gateway/runner.py``), the tool-result cache, whose partition is deliberately
          re-resolved on every call rather than memoized (see :meth:`_get_tool_cache`), and — since
          SOFT-3175 — the skills index (see :meth:`_skills_index`), which follows the same
          resolve-per-call rule for the same reason. Before that it followed nothing: it was a
          process-wide singleton pinned to ``local``/``default``, so a move changed which project's
          skills a session SHOULD see and no code path noticed.
        * ``_write_policy`` — the builtin-write allowlist includes ``config.project_dir(project_id)``,
          so a stale policy would keep sanctioning writes into the OLD project's tree. Rebuilt, not
          patched: :meth:`WritePolicy.for_session` is the single place that knows the root set.
        * ``_memory_snapshot`` — the project memory card folded into every system prompt, read once
          at build time to hold the frozen-snapshot / prompt-cache invariant. Rebuilt against the
          new project.

        Callers MUST hold this session's turn lock (the gateway verb does, non-blocking) — swapping
        the snapshot or the write policy underneath a running turn is exactly the split-brain this
        method exists to prevent. This method does no partition-cache invalidation, and for a MOVE
        there is none to do: ``scigent.resolve_ids``'s ``_PARTITION_IDS`` memo maps
        ``(user name, project name) → ids``, and a move changes neither side of any entry. That is a
        statement about the move ONLY — the project DELETE also repoints through here and does
        change a side of the key, retiring the VALUE (the id no longer exists); it invalidates beside
        its own write rather than here (SOFT-3155). See ``StateDB.delete_project``. The project
        RENAME repointed through here too until the identity/label split: ``projects.name`` is now
        immutable and a rename writes only ``projects.display_name``, so it changes neither the memo
        key nor anything this method rebuilds, and no longer calls it.

        Known non-goals, both about agents OTHER than the one moved:

        * the scout persona's library ``deny_paths`` are baked at construction. Scout is a delegate
          child, and this route moves the row the user PATCHed — a host session — so a scout agent
          is never the thing being repointed.
        * a session's resident delegate CHILDREN are handled by the GATEWAY verb, not here:
          :meth:`ScigentGateway.repoint_project` plans the whole resident delegate tree and then applies
          to all of it, under locks the web route already holds. This method repoints exactly the
          agent it is called on, and is the single-agent convenience over the plan/apply pair.
        """
        # Build the derivations before assigning anything: build_snapshot does DB reads and can
        # raise. A mid-way failure would otherwise leave the agent on the new partition while every
        # system prompt still folded in the OLD project's memory card -- a split the caller can't
        # see and can't undo. Constructed-then-assigned makes the swap all-or-nothing; the same
        # ordering across AGENTS is why plan and apply are separately callable.
        self.apply_repoint_project(self.plan_repoint_project(project_id, project_id_int))

    def _skills_index(self) -> SkillsIndex:
        """The skills index for THIS agent's ``(user, project)`` partition (SOFT-3175).

        Resolved through ``get_skills_index`` on EVERY call and never memoized on the agent, for
        the two reasons :meth:`_get_tool_cache` documents and one more:

        * the accessor is itself the canonical per-partition cache (a dict lookup under a lock; it
          only scans on a miss), so an agent-level memo would add nothing and could go stale if this
          partition were evicted from that bounded LRU mid-session;
        * :meth:`apply_repoint_project` retargets a LIVE agent at a different project, and anything
          derived from the partition that is resolved PER CALL follows for free. A handle latched at
          construction would keep serving the old project's skills after a move — which is exactly
          the class of bug ``repoint_project`` exists to close, and the skills index is a FOURTH
          piece of project-derived state its docstring did not list only because it used to be a
          process-wide singleton that ignored the project entirely.

        Explicit partition, not the ambient ``get_profile()`` default: prompt assembly and turn
        dispatch run on the turn thread, OUTSIDE the per-tool-call profile binding, so the ambient
        read would fall back to the process default — nobody's profile in a gateway.

        Resolved through THIS module's binding of ``get_skills_index``, which makes
        ``scigent.kernel.agent.get_skills_index`` the one seam a test patches to inject a broken index.
        Before SOFT-3175 the kernel reached the index by several routes and the suite patched two
        different names for it (``tests/test_kernel_busy_modes.py`` the kernel's, the L6 failure
        tests in ``tests/test_kernel_assembly.py`` the source module's). Routing every call site
        through this one helper collapsed those routes into one, so there is now one seam — patch it
        where it is used. A patch of ``scigent.skills.index.get_skills_index`` no longer reaches here,
        which is why those two tests were moved onto this name rather than left silently green.
        """
        return get_skills_index(
            self.config,
            user_id=self.profile.user_id,
            project_id=self.profile.project_id,
        )

    def _get_tool_cache(self):  # -> AuthorityBoundCache | None
        """k4 (SOFT-1721): the shared ``ProjectToolCache`` for this agent's ``(user, project)`` partition,
        bound to this session's authority (SOFT-2368).

        Resolved through ``get_project_cache(...)`` on EVERY call — NOT memoized on the agent. F6:
        ``get_project_cache`` is itself the canonical, invalidatable registry (a dict lookup + move_to_end
        under a lock; it only builds on a miss), so it IS the correct memo layer. An agent memo would go
        stale if this partition were LRU-evicted from that registry mid-session (long session, more than
        ``tool_cache_max_projects`` concurrent partitions): get/put would keep writing into a now-orphaned
        instance while fresh resolutions build a different object. The underlying partition object is still
        the SAME process-wide instance the worker seams resolve (that's how host ⇄ worker share hits) — the
        :class:`AuthorityBoundCache` is a thin per-call view over it, not a second cache.

        That view is what keeps the two worker seams signature-free: they receive this handle through
        ``tool_cache_resolver`` (a bound method of *this* agent, re-invoked per call) and pass it on to
        ``execute_and_stub``, so the authority rides the handle instead of ~17 threaded parameters across
        ``scigent/model/router.py`` and ``scigent/model/providers/claude_code.py``. Callers keep the same
        ``get``/``put``/``key_for`` arity they always had.

        A ``None`` here (partition truly absent, cache disabled, or a resolution error) degrades to plain
        execution — a broken cache must never crash a tool turn, and running uncached is the fail-closed
        direction for a security property.
        """
        try:
            from scigent.tool_cache.cache import AuthorityBoundCache, get_project_cache

            partition = get_project_cache(
                self.profile.user_id,
                self.profile.project_id,
                config=self.config,
                state_db=self.state_db,
            )
            if partition is None:
                return None
            return AuthorityBoundCache(partition_cache=partition, authority=self._tool_authority())
        except Exception:  # noqa: BLE001 — cache resolution must never break a tool turn
            logger.warning("tool-cache resolution failed; running uncached", exc_info=True)
            return None

    def _invoke_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        ordinal: int = 0,
        spec: ToolSpec | None = None,
        on_behalf: bool = False,
        tool_use_id: str = "",
        tool_gate: Any = None,
        beat_name: str | None = None,
    ) -> tuple[bool, bool, str | list[dict[str, Any]]]:
        """Invoke a tool by name; return ``(boundary_ok, effective_ok, result)`` (SOFT-2123).

        ``result`` is normally the model-facing result TEXT (a str). D10 (SOFT-2164) Part B: a tool that
        returns Anthropic image content-block(s) yields a block LIST instead — passed through verbatim so the
        image reaches the model via ``tool_result.content`` (see :func:`_is_image_block_list`).

        ``boundary_ok`` = the callable did NOT raise — drives the SOFT-1795 guard, ToolPostSpan.success,
        tool_audit.success, and batch_log. ``effective_ok`` = ``boundary_ok AND payload_ok`` (where
        payload_ok is ``wrap.payload_ok(result)`` — a dict result's ``ok``, opaque-True for a string/no-ok
        result) — drives the model's ``is_error`` and the LT2-1 ``tool_exec`` trace. Both are returned
        separately because those two consumer sets must not be pre-collapsed; payload_ok itself is never
        needed alone, so it is folded into ``effective_ok`` here rather than leaked out.

        ``ordinal`` is the tool's index within its dispatch batch (threaded from
        ``_dispatch_tools_concurrent``); it labels the LT2-1 ``tool_exec`` trace this emits.
        ``spec`` (optional) runs a pre-resolved tool that need not be in ``_tools_by_name`` — used by ``request_tool`` execute-on-behalf (SOFT-1979).

        ``tool_use_id`` (SOFT-2825) is this call's REAL transcript id (``call["id"]`` from
        ``_dispatch_tools_concurrent`` — the id the persisted ``tool_use`` / ``tool_result`` blocks
        carry). It is threaded onto BOTH the ``starting`` and the ``done``/``error`` activity beat so a
        live web tool card and the card rehydrated from those blocks key on the same id. ``""`` on the
        ``request_tool`` escalation path (the escalated inner call has no transcript id of its own).

        ``beat_name`` names the live activity beats when they should not carry the bare tool name: a
        ``batch`` sub-call's card reads ``batch › <tool>`` (``batch.sub_call_display_name``). Spans,
        traces and audit rows always carry ``name``.
        """
        effective_tool_gate = tool_gate or _TOOL_GATE_CONTEXT.get() or self._kernel_tool_gate
        if name == TOOL_NAME:
            # k8 hot wire (SOFT-1725): strictly internal, recognized by name, NOT a registry tool. It is
            # allowlisted past the gate so the result is returned directly to the caller without going through
            # the normal dispatch recording path. On the kernel-direct path (this seam) the caller does NOT
            # record the exchange; on real turns the dispatcher (_dispatch_tools_concurrent / worker path) DOES
            # record the result via its own recording seam. It IS observable: ToolCacheObserver.expand writes
            # the tool_audit row, and here we wrap the reveal in a ToolPre/ToolPost pair carrying
            # ``tokens_revealed`` so the drill shows as ONE span in the trace (a drill ADDS to context — the
            # counterpart to a hit's tokens_saved). Never raises (guarded there), so this unguarded fast-path
            # return is safe.
            inst = self.router._instrument
            call_id = inst.new_call_id()
            # Forward the raw ``keys`` arg — expand_for_session is the single chokepoint that normalizes it
            # (a bare-string single key → [key]; per-element str-coercion; empty → ""). Do NOT iterate here:
            # a str is iterable char-by-char, so ``[str(k) for k in "abcd…"]`` would shred a single-hash
            # string into per-character keys before that coercion ever runs. ``or []`` only maps a missing
            # arg to the empty batch; a non-empty string stays whole (truthy) and is coerced downstream.
            keys = args.get("keys") or []
            # Activity beats, ONLY for a model-dispatched call (``tool_use_id`` present — the dispatcher
            # will persist real tool_use/tool_result blocks for it). Without the pair the live transcript
            # has no card for the drill while ``/items`` projects one, so every reconnect/rebind items-merge
            # finds a persisted twin with no live counterpart to dedupe against and splices it at the tail —
            # the drill cards visibly "dump at the end of the turn" until a full refresh. A kernel-internal
            # drill (no id → nothing persists) stays beatless: its card would BE that un-dedupable orphan.
            if tool_use_id:
                self._on_tool_progress(
                    name, "starting", call_id=call_id, args=bounded_args_json(args), tool_use_id=tool_use_id
                )
            if inst.has_sinks:
                inst.emit(
                    ToolPreSpan(
                        call_id=call_id,
                        tool_name=name,
                        args=args,
                        session_id=self.session_id,
                        turn_id=self._turn_id,
                        trace_id=self._trace_id,
                        parent_span_id=self._active_llm_call_id or None,
                    )
                )
            t0 = time.perf_counter()
            # C4#2: expand returns (text, ok) — ``ok`` is the SAME success it wrote to the tool_audit row
            # (False iff the reveal raised). Mirror it on the span (was hardcoded True) so span + audit agree.
            text, drill_ok = self._cache_obs.expand(keys, seam="kernel")
            # Terminal beat BEFORE the envelope, carrying the un-enveloped body — parity with the real
            # execution path (its done beat at the bottom of this method also precedes the serve envelope).
            # ``error`` on a soft-failed reveal mirrors ``effective_ok`` → the card's red X (SOFT-1858).
            if tool_use_id:
                self._on_tool_progress(
                    name,
                    "done" if drill_ok else "error",
                    call_id=call_id,
                    result=truncate_beat_body(text),
                    tool_use_id=tool_use_id,
                )
            # Content-guard boundary (see the INVARIANT in the MISS path): the drilled bytes come from the
            # k4 cache, which now stores content ALREADY sanitized@ingest (sanitize() ran once at the owning
            # tool's execution before the put). So the reveal must NOT be re-sanitized — that would strip a
            # second time. It only needs the serve-time envelope (Stage 2): wrap the sanitized drill in the
            # <untrusted_tool_output> envelope so the revealed level reaches the model as data. Findings are
            # advisory and ride the tool's own served result, so the drill's envelope carries none ().
            # SUCCESS only: a soft-failed reveal returns the SCIGENT-authored re-run sentinel, and the
            # module-wide rule is that errors are never enveloped ("NEVER enveloped: … errors /
            # success=False" — the normal-path boundary below). Enveloping it also made the persisted
            # tool_result differ from the live error beat's body for no reason.
            if drill_ok:
                text = envelope(text, source=name)
            if inst.has_sinks:
                inst.emit(
                    ToolPostSpan(
                        call_id=call_id,
                        tool_name=name,
                        success=drill_ok,
                        latency_ms=int((time.perf_counter() - t0) * 1000),
                        result_chars=len(text),
                        error=None if drill_ok else "expand_tool_result soft-failed",
                        # obs5 (SOFT-1710): the revealed body → the span's output_data (redacted +
                        # capture-gated in the sink), mirroring _finish_tool_call's normal-tool path.
                        # Without this the expand drill shows EMPTY output in the sinks while every other
                        # tool shows its result.
                        result=text,
                        tokens_revealed=len(text) // 4,
                        trace_id=self._trace_id,
                        parent_span_id=self._active_llm_call_id or None,
                    )
                )
            # SOFT-2123 3-tuple: the drill boundary never raises (guarded), so boundary_ok is always True;
            # effective_ok mirrors ``drill_ok`` (the reveal's real success, same value on the ToolPost) so a
            # soft-failed reveal surfaces to the model as is_error, exactly like a soft {ok:false} payload.
            return True, drill_ok, text

        inst = self.router._instrument
        call_id = inst.new_call_id()  # "" when no telemetry sink — keeps obs spans + tool_exec byte-identical

        # === Content-guard boundary (SOFT-1308 Phase B) ===================================================
        # INVARIANT: ``_invoke_tool`` is the SINGLE guard boundary for the kernel/api tool path. Every
        # model-facing SUCCESS result of a REAL tool is enveloped EXACTLY ONCE, here — at the return, AFTER
        # _finish_tool_call's own bookkeeping (ToolPost result/result_chars, tokens_saved, LT2-1 tool_exec,
        # log_tool_call) has run on the UN-enveloped served text (the envelope is model-presentation, not obs).
        # Sanitize (Stage 1) happens ONCE at execution (MISS path below), so the cache + all serves carry
        # sanitized bytes. NEVER enveloped: META tools (find_tools / request_tool — kernel-authored routing,
        # whose escalated payload is already enveloped by the inner _invoke_tool) and errors / success=False
        # (SCIGENT-authored). This is the same exclusion policy the old _dispatch_tools_concurrent guard applied,
        # now moved here so the downstream dispatch / request_tool guards are gone (no double-envelope).
        # GOVERNANCE GATE: guard (sanitize@ingest + envelope@serve) applies ONLY on a governed worker turn
        # (``_kernel_tool_gate`` present) for non-meta tools — the SAME condition the old
        # ``_dispatch_tools_concurrent`` serve-guard used. An UNGOVERNED direct/test call returns raw
        # (pre-refactor behavior; Asha's F1 "ungoverned must not be silently transformed"); meta-tools are
        # kernel-authored routing whose escalated payload is already enveloped by the INNER _invoke_tool.
        # (The expand hot wire is the one exception — it envelopes above, ungoverned, since it IS its own
        # boundary. It follows the errors-are-never-enveloped rule too: a soft-failed reveal returns the
        # SCIGENT-authored sentinel bare.)
        governed = effective_tool_gate is not None and not _is_composite_tool(name)
        beat_label = beat_name or name

        # SOFT-1859: the WEB activity card keys on an always-present id so start/done pair exactly (even
        # for parallel same-name tools). Mint it SEPARATELY from ``call_id`` — reusing an always-minted
        # id for the obs spans / the ``_capture_tool_exec`` deterministic ``t{turn}-c{ordinal}`` fallback
        # would swap that persisted trace id for a random uuid on the telemetry-off path (byte-stability).
        beat_call_id = call_id or str(uuid.uuid4())
        if inst.has_sinks:
            inst.emit(
                ToolPreSpan(
                    call_id=call_id,
                    tool_name=name,
                    args=args,
                    session_id=self.session_id,
                    turn_id=self._turn_id,
                    # obs1 (SOFT-1706): this tool call belongs to the current request's
                    # trace and is a child of the LLM call that requested it.
                    trace_id=self._trace_id,
                    parent_span_id=self._active_llm_call_id or None,
                )
            )

        spec = spec if spec is not None else self._tools_by_name.get(name)
        if not spec:
            err = f"no tool named {name!r}"
            if inst.has_sinks:
                inst.emit(
                    ToolPostSpan(
                        call_id=call_id,
                        tool_name=name,
                        success=False,
                        latency_ms=0,
                        result_chars=0,
                        error=err,
                        trace_id=self._trace_id,
                        parent_span_id=self._active_llm_call_id or None,
                    )
                )
            return False, False, f"Unknown tool: {name}"

        # Publish parent context for delegation. Done here (not at agent
        # construction) because thread-locals persist across calls.
        try:
            from scigent.delegation.spawn import (
                set_activity_emitter,
                set_delegation_span_closer,
                set_parent_context,
                set_trace_context,
            )

            set_parent_context(
                parent_session_id=self.session_id,
                parent_tools=self.tools,
                parent_declared_tool_scope=(
                    list(self._agent_manifest.tool_scope) if self._agent_manifest is not None else None
                ),
                cancel_event=self._cancel_event or self._delegation_cancel,  # h6: forward the tree's cancel
                gateway=getattr(self, "_gateway", None),  # SOFT-2464: carry the owning gateway for delegate retention
                # SOFT-2707 WU-F + nested rail: EFFECTIVE unattended = this turn's own flag OR the root's
                # inherited-from-above unattended, so a NESTED delegation escalates one level down too.
                parent_unattended=self._turn_unattended or self._delegation_unattended,
            )
            # obs0.5 (SOFT-1715): publish this agent's emitter onto the ContextVar so a tool that spawns
            # a delegated child (delegate_task) hands it the enclosing turn's observer across the copy_context hop.
            set_activity_emitter(self._activity_emitter)
            # obs3 (SOFT-1708): publish THIS tool call's span (call_id) as the parent a delegated
            # child (delegate_task on the direct-dispatch path) nests under, + the request trace_id.
            # SOFT-2095: that call_id is the backend-neutral parent the child's DD/OTel sink resolves
            # cross-sink (peeking the host sink's open-span map) to nest the child agent span under this
            # delegate_task span — no per-backend context is captured here.
            set_trace_context(trace_id=self._trace_id, parent_span_id=call_id)
            # LT2-2 (SOFT-1917): publish the skill-load sink for the api dispatch path — load_skill runs
            # here as spec.func and reports its outcome back through the sink.
            set_skill_load_sink(self._on_worker_skill_load)
            # SOFT-2060: publish the delegation sink for the api dispatch path — delegate_task/
            # delegate_parallel run here as spec.func and report their structured outcome through the sink.
            set_delegation_sink(self._capture_delegation)
        except Exception:  # noqa: BLE001
            pass

        # SOFT-2567: the per-dispatch runtime facts, published OUTSIDE the swallow above.
        # Those five publishes are best-effort telemetry, so swallowing suits them. This one is
        # not: a ContextVar read cannot distinguish "published" from "left over from the last
        # dispatch", so a swallowed failure here would hand a tool a STALE turn id rather
        # than letting it fail closed. Re-minted per DISPATCH, never per turn — ``self._turn_id``
        # advances after the per-message reset and again on each kernel iteration. The turn-level
        # ``brief_runtime_bound`` in ``run_conversation`` bounds this unscoped set's lifetime.
        # SOFT-2569: `headless` is INHERITED from the turn-scoped binding, never re-derived and
        # never latched on the agent — and falls back to True when there is no ambient context,
        # matching the MCP seam. A dispatch reached outside any turn cannot establish that a human
        # is present, and on an authority field "cannot establish" must refuse.
        # SOFT-2993 follow-up: publish THIS agent's profile as the ambient caller for the tool about
        # to run. Tools that need the partition (`memory`, `search_findings`, campaign creation in
        # `schedulers/api.py`) read `get_profile()`, which is a process-global — and the gateway gives
        # every agent its own profile object, so in a server that global is nobody's and always reads
        # `local`/`default`. Every `memory` fact a web session wrote landed in project 1 regardless of
        # the session's project. Published HERE, beside the runtime context and under the identical
        # invariant: every dispatch re-publishes before any tool runs, on both the api and worker
        # paths, so a tool can only read the binding its own dispatch just made. The isolation that
        # makes this unscoped `set` safe with no reset token is the `contextvars.copy_context().run`
        # each tool call is submitted through in `_dispatch_tools_concurrent` — the `set` lands in a
        # single-use Context that is discarded with the call. Thread identity is NOT the mechanism:
        # executor threads are POOLED and reused, so a per-thread binding would outlive its dispatch
        # and hand the next session's tool the previous session's partition. (Corollary, see
        # `set_active_profile`: a bare `threading.Thread` a tool spawns starts from an EMPTY Context
        # and falls back to the process default, so read the profile on the dispatch thread.)
        set_active_profile(self.profile)
        # SOFT-3520: direct in-process dispatch can arrive without the turn-level scope above.
        # Fill only the repository's unbound sentinel: an inherited/scoped non-empty value is
        # authoritative and may intentionally differ from this agent fixture's own session.
        if not get_active_session_id():
            set_active_session_id(self.session_id)
        _ambient_brief_ctx = current_brief_context()
        set_brief_runtime_context(
            BriefRuntimeContext(
                active_agent_id=self.active_agent_id,
                turn_id=self._turn_id,
                spawn_kind=self.spawn_kind,
                headless=_ambient_brief_ctx.headless if _ambient_brief_ctx is not None else True,
                user_message_authorized=(
                    getattr(_ambient_brief_ctx, "user_message_authorized", False)
                    if _ambient_brief_ctx is not None
                    else False
                ),
            )
        )

        # SOFT-2139: apply kernel arg injections HERE — BEFORE the cache lookup — so the GET and the
        # PUT key on the SAME args. (Previously project-context was injected AFTER cache.get, so an
        # inject_project_context tool's GET keyed on {path} while the PUT keyed on {path,project_id,
        # project_name} → the keys never matched and it NEVER hit.) ``prepare_tool_args`` is the one
        # implementation, shared with the MCP worker seam: project context from this session's profile,
        # and process_document's content-addressed ``content_key`` + canonical ``sections``.
        args = prepare_tool_args(
            args,
            inject_project_context=spec.inject_project_context,
            cache_content_key=spec.cache_content_key,
            project=(self.profile.project_id_int, self.profile.project_id),
        )

        # k4 (SOFT-1721): the tool-result cache dedup layer, wired into the KERNEL-DIRECT seam.
        # Cacheable iff the tool is known (it is here — unknown errored above), NOT volatile, and NOT
        # the k8 expand wire. The partition cache is resolved once (hot-pathed through get_project_cache);
        # a None cache (partition absent / disabled) degrades to plain execution.
        # image_result tools bypass the cache entirely (no lookup + no put) so a cached string
        # error cannot poison a later image-returning call for the same (tool, args) key.
        cacheable = not spec.volatile and not spec.image_result and name != _EXPAND_TOOL_NAME
        cache = self._get_tool_cache() if cacheable else None
        hit = None
        _lookup_ms = 0.0
        # k4/k8: cache facts ride this tool call's ONE ToolPost span (via _finish_tool_call) — no separate
        # ToolCacheSpan. cache_hit None = cache not consulted (uncacheable/volatile/no partition/fault),
        # True = served hit, False = miss; cache_key comes from the entry (hit.key / put entry.key), so the
        # standalone key_for is gone. Computed regardless of has_sinks (trivial locals); _finish_tool_call
        # guards the actual emit, so the telemetry-off path is unchanged.
        cache_hit: bool | None = None
        tokens_saved = 0
        cache_key = ""
        hit_started_at = time.time()  # wall clock bracketing the lookup, for the HIT's LT2-1 tool_exec record
        if cache is not None:
            # A cache fault must NEVER break a tool call — degrade to plain execution (mirrors both
            # worker seams). On a raise we drop the handle here so the put below is skipped too.
            try:
                _t_lookup = time.perf_counter()
                hit = cache.get(name, args)  # get self-computes the key; a hit carries it as hit.key
                _lookup_ms = (time.perf_counter() - _t_lookup) * 1000
            except Exception:  # noqa: BLE001 — a cache fault must never break a tool call
                logger.warning("tool-cache get failed for tool %r", name, exc_info=True)
                cache, hit = None, None
        if hit is not None:
            # HIT: skip execution entirely (spec.func is NOT called). Fall through to the SHARED
            # post-span + audit-log + return path (_finish_tool_call) so a cache hit is still a fully-recorded
            # tool call — same ToolPost + LT2-1 tool_exec + tool_call row, just with the lookup latency and no
            # spec.func run. Progress beats route through _on_tool_progress (obs0.5, SOFT-1715) so a cache hit
            # is still visible on the ActivityBus, and carry args/result on the beat exactly like a real
            # execution (SOFT-1857/1859: beat_call_id pairs the web card's start/done).
            self._on_tool_progress(
                beat_label, "starting", call_id=beat_call_id, args=bounded_args_json(args), tool_use_id=tool_use_id
            )
            # stub-live (SOFT-1717): the model sees the TOP STUB, not the full result; it drills <hash>
            # holes on demand via expand_tool_result (k8). The full result stays in the cache, rebuilt from
            # the node tree on demand (k3 dropped the redundant RAM full_result copy).
            text = serve_view(cache, hit, self.session_id)
            success = True
            error = None
            latency_ms = int(_lookup_ms)
            self._on_tool_progress(
                beat_label, "done", call_id=beat_call_id, result=truncate_beat_body(text), tool_use_id=tool_use_id
            )
            # cache facts ride the ToolPost: tokens_saved = raw kept out of context MINUS the stub we did send.
            cache_hit, cache_key = True, hit.key
            tokens_saved = max(0, (getattr(hit, "raw_len", 0) - len(text)) // 4)
            # _finish_tool_call does its bookkeeping on the UN-enveloped stub, then we envelope its return
            # value ONCE (the single boundary). The ingest-time guard attributes were carried through the
            # cache entry at put time (guard_findings / guard_truncated) and are re-attached here.
            # A served HIT is always EFFECTIVE (boundary AND payload): the MISS-path put gate never caches an
            # {ok:false} error payload, so a cache entry is by construction a genuine success — effective_ok=True.
            _hit_ok, _hit_eff, _hit_text = self._finish_tool_call(
                inst,
                call_id,
                name,
                args,
                success,
                text,
                latency_ms,
                error,
                ordinal=ordinal,
                started_at=hit_started_at,
                ended_at=time.time(),
                effective_ok=True,
                cache_hit=cache_hit,
                tokens_saved=tokens_saved,
                cache_key=cache_key,
            )
            # Envelope ONCE (the single serve boundary) — only on a governed non-meta success; an error or an
            # ungoverned/meta call returns the un-enveloped served stub. Re-attach the entry's ingest guard attrs.
            if _hit_ok and governed:
                # HP-6 (SOFT-2227): a served HIT is EFFECTIVE by construction (the MISS-path put gate
                # never caches an {ok:false} payload), so the provenance advisory rides here on the
                # tool's declared data_class alone — no separate effective-ok term. NOTE: ``effective_ok``
                # is assigned further down the MISS path and is UNBOUND on this branch; don't use it.
                _hit_text = envelope(
                    _hit_text,
                    source=name,
                    findings=getattr(hit, "guard_findings", ()) or (),
                    truncated=bool(getattr(hit, "guard_truncated", False)),
                    consult_skill=consult_skill_for(getattr(spec, "data_class", None)),
                )
            return _hit_ok, _hit_eff, _hit_text
        if cache is not None:
            cache_hit = False  # a real MISS — recorded on the ToolPost below; cache_key set from the put (if any)

        # MISS / uncacheable: execute. SOFT-1857: args (bounded valid-JSON, snapshotted here — never by ref)
        # on the start beat.
        self._on_tool_progress(
            beat_label, "starting", call_id=beat_call_id, args=bounded_args_json(args), tool_use_id=tool_use_id
        )
        started_at = time.time()  # wall clock for the LT2-1 tool_exec record
        t0 = time.perf_counter()  # monotonic for latency
        # obs (SOFT-2095/F3): delegate_task backgrounds by default — it dispatches a detached child and
        # returns in ~ms. The child's cross-sink parent lookup needs THIS tool span OPEN at the instant the
        # child emits its AgentPreSpan (the parent link is latched at span CREATION, then immutable). So we
        # must not close it inline — it would be gone before the child latches and the child would orphan
        # into a second root. Instead publish a ONE-SHOT closer the child invokes the moment its agent span
        # has latched (kernel run_conversation, on the child's thread), so the span's duration reflects the
        # dispatch — NOT the child's whole run — and the child subtree extends beyond it (async-continuation
        # shape). The bg-thread finally is an idempotent fallback for a child that never emits an agent span
        # (telemetry off / early return). Sync (background=False) never consumes the closer and closes inline.
        _bg_span_deferred = False
        _publish_span_closer = inst.has_sinks and bool(self._trace_id) and name == "delegate_task"
        if _publish_span_closer:
            _bg_trace_id, _bg_parent = self._trace_id, (self._active_llm_call_id or None)
            _bg_fired = [False]  # best-effort one-shot (see below)

            def _close_delegate_span() -> None:
                # Invoked on the CHILD's thread — once its agent span has latched (primary) or from
                # _spawn_background_child's finally (fallback). Emits the delegate_task ToolPost so the host
                # sinks finish the span they kept open. success=True: the DISPATCH succeeded; the child's own
                # outcome rides its (nested) subtree + CHILD_FINISHED, not this span. `result=""`: a
                # fire-and-forget dispatch has no inline body here (the handle is the tool's normal return to
                # the model); keeping it empty also sidesteps a benign fill-vs-fire race. `_bg_fired` is a
                # BEST-EFFORT guard that keeps the common case to a single emit (so the JSONL post isn't
                # duplicated) — it is NOT a hard lock: in the child-timeout sub-case the finally (outer
                # thread) can race the still-running child. The real idempotency is `OpenSpanMap.pop` under
                # its own lock, so at most one emit finishes a live span; a loser is a harmless "unpaired
                # post" debug line on the SDK sinks.
                if _bg_fired[0]:
                    return
                _bg_fired[0] = True
                try:
                    inst.emit(
                        ToolPostSpan(
                            call_id=call_id,
                            tool_name=name,
                            success=True,
                            latency_ms=int((time.perf_counter() - t0) * 1000),
                            result_chars=0,
                            error=None,
                            trace_id=_bg_trace_id,
                            parent_span_id=_bg_parent,
                            result="",
                        )
                    )
                except Exception:  # noqa: BLE001 — telemetry must never break the background child
                    logger.debug("deferred delegate_task span close failed", exc_info=True)

            set_delegation_span_closer(_close_delegate_span)
        _g = None  # sanitize@ingest result for a SUCCESS (findings/truncated ride to the cache + serve)
        is_image_result = False  # D10 (SOFT-2164) Part B: an image content-block return, passed through raw
        # NOTE (SOFT-2139): arg injection (project context + the process_document content_key) was applied
        # ABOVE, before the cache lookup, so GET and PUT key identically. ``args`` here already carries
        # those injected fields — do NOT re-inject. The content_key makes process_document's k-cache
        # content-addressed (same bytes HIT; in-place edit MISSES → new entry). The transient-error
        # cache-poison hazard is closed separately by ``is_error_payload`` recognizing the ⟨error⟩ marker
        # (the put gate below skips {ok:false} payloads); the library read-through cache also never
        # persists an error result (see ``_process_one``/``_cache_write``).
        try:
            gate_token = _TOOL_GATE_CONTEXT.set(effective_tool_gate)
            call_id_token = active_tool_call_id.set(tool_use_id or "")
            try:
                # Code-dev I4: an ``fs_effect: external`` tool first waits for pending buffered flushes (the
                # same barrier as the MCP seam); a refusal stands in for the result and the tool never runs.
                from scigent.bio_tools.mcp_server import external_fs_barrier

                with external_fs_barrier(name, getattr(spec, "fs_effect", "none"), self.session_id) as fs_refusal:
                    if fs_refusal is not None:
                        result = fs_refusal
                    elif _is_batch_tool(name):
                        # ``batch`` runs its calls on this loop's own direct-call path (the registry
                        # impl is the refusal a seam without one returns).
                        result = self._run_batch(args, tool_gate=effective_tool_gate, ordinal=ordinal)
                    else:
                        result = spec.func(args) if not callable_takes_kwargs(spec.func) else spec.func(**args)
            finally:
                active_tool_call_id.reset(call_id_token)
                _TOOL_GATE_CONTEXT.reset(gate_token)
            success = True
            # D10 (SOFT-2164) Part B: a tool may return Anthropic image content-block(s). Pass them THROUGH
            # as a block list (``text`` becomes a list, not a str) so the model sees the image on the next
            # turn via ``tool_result.content``. Such a return is EXEMPT from sanitize@ingest, the F8 cap
            # (Part A), the text-collapse cache, result_chars telemetry, and the serve-time envelope — it is
            # not text to scrub/cap/stub/wrap. Any other non-string result stringifies + sanitizes as before.
            _image_blocks = _image_blocks_from_result(result)
            is_image_result = _image_blocks is not None
            if is_image_result:
                # D10 (SOFT-2164) Part B: project each returned image to its granularity CLASS —
                # a per-image tier chosen by image_granularity — BEFORE the durable transcript.
                # The shipped policy is DEFAULT-FULL: real content stays at the 2576px high-res
                # ceiling (lossless — the API downscales anything larger to it anyway), and ONLY a
                # provably near-blank frame (band energy below the detail floor) ladders down. Bounding
                # is fail-safe: any classification error falls back to the full tier.
                # This bounds the image's PIXELS (a retina/oversized return is capped to the ceiling
                # instead of stored at native size), which keeps the common case well under Anthropic's
                # per-image limit. It does NOT guarantee a byte size (see bound_image_block's docstring):
                # a high-detail PNG at 2576px can still exceed the per-image cap, and a multi-frame return
                # is only bounded per-frame, so an extreme return can still be rejected by the API.
                # Bound the EXTRACTED block list (``_image_blocks``), not ``result``: a D7 ``view_as_image``
                # return is the ``{ok, images:[...]}`` envelope dict, and bounding a dict is a no-op that
                # would silently disable image bounding for it.
                result = compression.bound_image_blocks_adaptive(_image_blocks)
                text: str | list[dict[str, Any]] = result
                _g = None
            else:
                if isinstance(result, str):
                    text = result
                else:
                    # SOFT-2635 (Half 2): scrub non-finite floats to None on a COPY before
                    # serializing — extends the SAME "sanitize@ingest (Stage 1)" execution-
                    # boundary pattern the comment below already documents for
                    # invisibles/bidi/ANSI, one data type over. Must run BEFORE json.dumps,
                    # never after: allow_nan=False downstream only encodes the invariant this
                    # scrub establishes, and running the scrub on the caller's OWN `result`
                    # (rather than a copy) would leak into the cache put / image-block path /
                    # the `:3159` telemetry line, all of which still read `result` below.
                    text = json.dumps(_scrub_non_finite_floats(result), default=str, allow_nan=False)
                # sanitize@ingest (Stage 1): scrub the RAW success output ONCE, here at the execution boundary,
                # BEFORE the cache put + the F8 cap below — so the cache and EVERY serve (this MISS, later HITs,
                # k8 drills) carry sanitized bytes. ``_g.cleaned`` is the safe-to-cache text (invisibles/bidi/ANSI
                # stripped, NFKC-folded). Injection spans are ANNOTATED, NOT removed — ``sanitize`` records them
                # in ``.findings`` and LEAVES the flagged text in place; the serve-time
                # ``<untrusted_tool_output>`` envelope is the actual defense (d3). Only the agent-writable MEMORY
                # path (``guard_memory_content``) strips spans outright, because persisted memory is re-read into
                # the prompt later. Do not read this as "the text is now safe". ``_g.findings`` / ``_g.truncated`` are the
                # ingest-time guard attributes re-attached at the serve-time envelope. Errors are SCIGENT-authored
                # (the except branch) and are deliberately NOT sanitized/enveloped. GOVERNANCE GATE: only a
                # governed non-meta turn sanitizes (matches the serve-time envelope gate below) — an ungoverned
                # direct/test call keeps the raw bytes (pre-refactor behavior + byte-stability for unit tests).
                _g = sanitize(text) if governed else None
                if _g is not None:
                    text = _g.cleaned
            # sanitize@ingest (Stage 1b), SOFT-3395: defang skill-manual frame markers in the TOOL's
            # own bytes. The kernel appends a governing manual to a tool result as a framed suffix and
            # every human-facing projection removes that frame — so a marker the tool emitted would
            # delete the tool's own tail from the user's card while the model still read it, and would
            # hand forged text to the model under a kernel "follow this manual" framing. It also fires
            # innocently: SCIGENT greps its own repo, and a hit on the sentinel would truncate the card.
            # Escaping the reserved delimiter out of untrusted bytes is what makes the strip sound.
            #
            # Placed here so the cache put below carries defanged bytes — this MISS and every later
            # HIT / k8 drill. Byte-stable in practice: the literal does not occur in real tool output.
            #
            # NOT gated on ``governed`` (the hazard is a rendering one, no less present in an ungoverned
            # session) but DELIBERATELY skipped for a META tool, which is not an external-bytes producer
            # at all: its result is another tool's result, already neutralized at that tool's own ingest.
            # ``request_tool`` is the representative case: its result is another tool's result, already
            # neutralized by the inner ``_invoke_tool``. The outer dispatch appends any kernel-authored
            # governing manual only after this method returns.
            if not _is_composite_tool(name):
                text = _neutralize_tool_bytes(text)
            error: str | None = None
            # A background dispatch keeps the span OPEN (the child closes it once its agent span latches);
            # don't close inline.
            _bg_span_deferred = _publish_span_closer and isinstance(result, dict) and result.get("background") is True
            # SOFT-2123: payload-level ok via the single shared reader of the @bio_tool {ok} contract
            # (wrap.payload_ok) — the claude_code seam (mcp_server._handler) calls the SAME function, so
            # both backends derive payload success identically (symmetric by construction, not by comment).
            payload_ok = _payload_ok(result)
        except Exception as exc:  # noqa: BLE001 — kernel must contain tool errors
            success = False
            text = neutralize_skill_markers(f"Tool {name} failed: {exc!r}")
            error = repr(exc)
            payload_ok = False
        if _publish_span_closer:
            # Clear the ContextVar so it can't leak to the next tool. A background dispatch already read it
            # into a local inside _spawn_background_child, so clearing here is safe.
            set_delegation_span_closer(None)
        # SOFT-2123: ``success`` (boundary_ok — did it raise) drives the SOFT-1795 guard, ToolPostSpan,
        # tool_audit, and batch_log; ``payload_ok`` drives the model's is_error + the LT2-1 trace + the web
        # card, folded here as ``effective_ok``.
        effective_ok = success and payload_ok
        latency_ms = int((time.perf_counter() - t0) * 1000)
        ended_at = time.time()
        # SOFT-1857: result (or failure text) on the terminal beat, bounded ONCE here so a backed-up bus
        # queue never holds an unbounded body; the web layer renders it verbatim (no re-truncation).
        # D10 (SOFT-2164) Part B: an image content-block result is a list, not text — summarize it for the
        # activity beat / previews (the raw base64 is not a useful body). A string result renders verbatim.
        _preview_str = text if isinstance(text, str) else f"<image content: {len(text)} block(s)>"
        # SOFT-3395: this beat IS the live web card's output. The dispatcher appends every governing
        # manual after this point, so the card is clean by ordering; keep the structural strip as
        # defense-in-depth for any future internal carrier.
        _preview_str = strip_skill_manuals(_preview_str)
        self._on_tool_progress(
            beat_label,
            "done" if effective_ok else "error",
            call_id=beat_call_id,
            result=truncate_beat_body(_preview_str),
            tool_use_id=tool_use_id,
        )

        # k4: cache the freshly-executed RAW result — successes only (never cache a failure), and only on a
        # real MISS (cache is not None). The put renders the top stub sync + prefetches/persists async.
        # stub-live (SOFT-1717): what the model then sees is the TOP STUB, not the raw — the raw is byte-
        # exact in the cache for k8 drilling. ``served`` defaults to raw for the uncacheable / volatile /
        # cache-degraded / failed paths (where there's no stub to serve).
        served = text
        _cache_truncated = False  # F8 cap truncation on the cache path — rides the serve-time envelope below
        _result_chars_original = 0  # D10 (SOFT-2164) Part A: pre-cap char count, set only when the cap fires
        # BLOCKER (review): never cache a NON-RAISING error. bio_tools use a never-raise ``{"ok": false}``
        # contract, so a transient failure returns success=True with an error payload — caching it would
        # re-serve the failure for the whole TTL. Skip the put (still serve the raw text) when the payload is
        # an ``{"ok": false}`` error. ``is_error_payload`` is owned by mcp_server (imported locally: agent
        # imports mcp_server -> avoid circular).
        from scigent.bio_tools.mcp_server import is_error_payload

        # HP-6 (SOFT-2227): computed ONCE, pre-cap, and reused by both the cache-put gate below and the
        # provenance-advisory gate at the serve envelope. ``payload_ok`` alone is not enough: a tool that
        # returns a STRING-encoded ``{"ok": false}`` reads opaque-True there, so a failure would otherwise
        # advertise a playbook. Same "two readers, one gate" pairing the cache put already relies on.
        # D10 (SOFT-2164) Part B: an image content-block result is a LIST, not a str — ``is_error_payload``
        # expects a str, so type-guard it (an image is never a payload error); the ``not is_image_result``
        # gate below also keeps the image off the collapse cache + F8 cap.
        _payload_is_error = is_error_payload(text) if isinstance(text, str) else False

        if cache is not None and success and not is_image_result and not _payload_is_error:
            # F8: cap the (already-sanitized) result to the owning tool's per-tool size limit BEFORE
            # cache.put, exactly like the worker seam (execute_and_stub), so the cache stores the capped
            # result and the served stub + every k8 drill inherit it. CACHE-PATH ONLY (review): an uncached /
            # ungoverned _invoke_tool (e.g. request_tool execute-on-behalf with no spec cap, or a direct
            # unit-test call) must NOT be silently truncated — pre-cache behavior applied no cap here.
            # Explicit None-check (NOT ``or``): a manifest may set 0 to DISABLE the cap; getattr default
            # handles a spec lacking the attr → module DEFAULT. Only max_chars > 0 caps.
            from scigent.kernel.content_guard import DEFAULT_MAX_RESULT_SIZE_CHARS

            max_chars = (
                spec.max_result_size_chars
                if getattr(spec, "max_result_size_chars", None) is not None
                else DEFAULT_MAX_RESULT_SIZE_CHARS
            )
            if max_chars and max_chars > 0 and len(text) > max_chars:
                # D10 (SOFT-2164) Part A: the cap is LOSSY. Log it + record the pre-cap length so the
                # ToolPostSpan carries ``result_truncated`` / ``result_chars_original``; the capped body
                # itself discloses the exact retained and omitted character counts to the model.
                logger.warning("tool result for %r exceeded cap: %d > %d chars", name, len(text), max_chars)
                _result_chars_original = len(text)
                text, _cache_truncated = cap_tool_output(text, max_chars)
            served = text  # the cache path serves the capped body even if the put below degrades
            # k4: carry the ingest-time guard attributes into the cache so a later HIT / k8 drill re-attaches
            # them at its own serve-time envelope. ``guard_truncated`` folds the F8 cap here with any
            # sanitize-time cap (``_g.truncated``); ``guard_findings`` are the sanitize@ingest findings.
            _g_findings = _g.findings if _g is not None else ()
            _g_truncated = _cache_truncated or (_g.truncated if _g is not None else False)
            try:
                entry = cache.put(
                    name,
                    args,
                    text,
                    volatile=spec.volatile,
                    guard_findings=_g_findings,
                    guard_truncated=_g_truncated,
                )
            except Exception:  # noqa: BLE001 — a cache fault must never break a tool call
                logger.warning("tool-cache put failed for tool %r", name, exc_info=True)
                entry = None
            if entry is not None:
                served = serve_view(cache, entry, self.session_id)
                cache_key = entry.key  # the put's entry already holds the key — rides the ToolPost below
                # C4#4: the stub-live saving on a MISS (the dominant path) — raw kept out of context MINUS the
                # top stub we did send — rides the ToolPost too, not just the HIT path above. Use the raw
                # (capped, pre-stub) length vs the served stub length.
                tokens_saved = max(0, (len(text) - len(served)) // 4)

        # _finish_tool_call bookkeeps on the UN-enveloped served body (stub on a cached MISS, raw otherwise);
        # then we envelope its return value ONCE (the single boundary). Findings/truncated are the
        # sanitize@ingest attributes (``_g``, None on the error path) folded with the F8 cache cap. The
        # gate below no-ops for errors (success=False) and ungoverned/meta calls, so those return un-enveloped.
        _miss_ok, _miss_eff, _miss_text = self._finish_tool_call(
            inst,
            call_id,
            name,
            args,
            success,
            served,
            latency_ms,
            error,
            # SOFT-2123: effective_ok (boundary AND payload) drives the model is_error + the LT2-1 trace; a
            # soft {ok:false} rides here (success=True, effective_ok=False). SOFT-2095: a backgrounded
            # delegate_task keeps its host span OPEN (the child closes it), so suppress the inline ToolPost.
            effective_ok=effective_ok,
            bg_span_deferred=_bg_span_deferred,
            ordinal=ordinal,
            started_at=started_at,
            ended_at=ended_at,
            # The obs ToolPost + return value carry the served STUB (+ cache facts); the LT2-1 tool_exec
            # preview and the tool_call audit summary describe what the EXECUTION produced, so they preview
            # the raw (capped) result here — not the cache envelope. D10 (SOFT-2164): an image result has no
            # text preview, so pass the ``<image …>`` summary (``_preview_str`` is the raw for a string result).
            preview_text=(text if isinstance(text, str) else _preview_str),
            cache_hit=cache_hit,
            tokens_saved=tokens_saved,
            cache_key=cache_key,
            # D10 (SOFT-2164) Part A: the lossy-cap facts ride the tool's own ToolPost span.
            result_truncated=_cache_truncated,
            result_chars_original=_result_chars_original,
        )
        # Envelope ONCE on BOUNDARY-success (_miss_ok) — a soft {ok:false} is still untrusted external text,
        # so it IS enveloped; only an error (success=False) or an ungoverned/meta call returns un-enveloped.
        # HP-6 (SOFT-2227): the provenance advisory needs EFFECTIVE success, which is strictly stronger than
        # the boundary success that gates the envelope — a soft {ok:false} is still enveloped (it is untrusted
        # text) but must never advertise a playbook for a failure.
        # D10 (SOFT-2164) Part B: an image content-block result is a list, not text — it is passed through raw
        # (no ``<untrusted_tool_output>`` text envelope); the block list rides straight into tool_result.content.
        if _miss_ok and governed and isinstance(_miss_text, str):
            _miss_text = envelope(
                _miss_text,
                source=name,
                findings=_g.findings if _g is not None else (),
                truncated=(_cache_truncated or (_g.truncated if _g is not None else False)),
                consult_skill=(
                    consult_skill_for(getattr(spec, "data_class", None))
                    if (effective_ok and not _payload_is_error)
                    else None
                ),
            )
        return _miss_ok, _miss_eff, _miss_text

    def _finish_tool_call(
        self,
        inst: Any,
        call_id: str,
        name: str,
        args: dict[str, Any],
        success: bool,
        text: str | list[dict[str, Any]],
        latency_ms: int,
        error: str | None,
        *,
        effective_ok: bool,
        ordinal: int = 0,
        started_at: float | None = None,
        ended_at: float | None = None,
        preview_text: str | None = None,
        bg_span_deferred: bool = False,
        cache_hit: bool | None = None,
        tokens_saved: int = 0,
        cache_key: str = "",
        result_truncated: bool = False,
        result_chars_original: int = 0,
    ) -> tuple[bool, bool, str | list[dict[str, Any]]]:
        """Shared tail of an invocation: ToolPostSpan + rationale trace + LT2-1 tool_exec + tool_call row.

        Factored out so a k4 cache HIT (execution skipped) goes through the EXACT SAME post-span, trace,
        and tool_call log as a normal execution — a served result is a fully-recorded tool call, just with
        the lookup latency and no spec.func run.

        Returns ``(boundary_ok, effective_ok, text)`` (SOFT-2123): ``success`` is the BOUNDARY signal
        (tool_audit.success + ToolPostSpan.success), while ``effective_ok`` (boundary AND payload) is
        threaded from the caller and drives the LT2-1 ``tool_exec`` ``ok`` + the model ``is_error``.

        ``ordinal`` / ``started_at`` / ``ended_at`` (LT2-1, SOFT-1916) feed the structured ``tool_exec``
        boundary record; both call sites (HIT + MISS) thread the real values so a served hit is ordered in
        the batch exactly like an executed call.

        ``text`` is the model-facing body (the served STUB on a k4 MISS/HIT) — it drives the obs ToolPost
        (``result`` / ``result_chars``) and is returned to the caller. ``preview_text`` is the source for the
        LT2-1 ``result_preview`` + the ``tool_call`` audit ``result_summary``: on a MISS the kernel passes the
        raw (capped) EXECUTION output so those records describe what the tool produced, not the cache
        envelope; a HIT (no fresh execution) leaves it None and both fall back to the served stub.

        ``bg_span_deferred`` (SOFT-2095): a backgrounded delegate_task keeps its host span OPEN (the child
        closes it once its agent span latches), so the inline ToolPostSpan here is SUPPRESSED — the rationale
        trace / LT2-1 tool_exec / tool_call row still record normally.

        k4/k8 (SOFT-1721/1725): the cache facts (``cache_hit`` / ``tokens_saved`` / ``cache_key``) ride
        THIS ToolPost — the cache event IS an attribute of the tool call, so there is no separate
        ToolCacheSpan. Default None/0/"" for a non-cached call keeps a plain tool call byte-identical.
        """
        # D10 (SOFT-2164) Part B: an image content-block return arrives here as a list, not a str. It is
        # exempt from result_chars telemetry (an image isn't text) and the obs5 verbose ``result`` capture
        # (a base64 blob is not a useful body) — so a list result reports 0 chars / no body. ``preview`` is
        # always the string ``preview_text`` on this path (the callers pass an ``<image …>`` summary), so the
        # rationale/tool_exec/tool_call previews below stay string-safe with no per-site guard.
        _text_is_str = isinstance(text, str)
        preview = preview_text if preview_text is not None else (text if _text_is_str else "")
        if inst.has_sinks and not bg_span_deferred:
            inst.emit(
                ToolPostSpan(
                    call_id=call_id,
                    tool_name=name,
                    success=success,
                    latency_ms=latency_ms,
                    result_chars=len(text) if _text_is_str else 0,
                    error=error,
                    trace_id=self._trace_id,
                    parent_span_id=self._active_llm_call_id or None,
                    result=text
                    if _text_is_str
                    else None,  # obs5: full body (by ref); sink persists it only when verbose
                    cache_hit=cache_hit,
                    tokens_saved=tokens_saved,
                    cache_key=cache_key,
                    result_truncated=result_truncated,
                    result_chars_original=result_chars_original,
                )
            )

        capture_rationale(
            self._trace_buffer,
            self._turn_id,
            f"invoked {name} with {json.dumps(args)[:200]} → success={success}",
        )
        # LT2-1 (SOFT-1916) + SOFT-2123: ``ok`` is now EFFECTIVE (boundary AND payload). On a soft failure
        # (boundary ok, payload not ok) ``error`` extracts the structured payload's failure detail
        # and result_preview is dropped — mirroring the boundary-raise branch and the claude_code seam.
        self._capture_tool_exec(
            tool_name=name,
            ok=effective_ok,
            latency_ms=latency_ms,
            ordinal=ordinal,
            call_id=call_id,
            started_at=started_at,
            ended_at=ended_at,
            # SOFT-2123: error + result_preview both branch on the same predicate (effective_ok): a raise →
            # repr(exc) (truthy, wins the `or`); a soft {ok:false} → its structured error detail; a success
            # → None/preview. ``preview`` = the raw (capped) EXECUTION output on a MISS (preview_text), else
            # the served body — so the trace describes what the tool produced, not the cache envelope.
            error=((error or failure_detail(preview)) if not effective_ok else None),
            result_preview=(preview[:200] if effective_ok else None),
        )
        self.state_db.log_tool_call(
            session_id=self.session_id,
            turn_id=self._turn_id,
            user_id_int=self.profile.user_id_int,
            tool_name=name,
            args=args,
            result_summary=(_summarize_tool_audit_result(preview) if preview else None),
            success=success,  # SOFT-2123: BOUNDARY — the tool_audit.success column keys on this
            latency_ms=latency_ms,
            error=error,
            # livetest pre-flight: the SAME effective_ok already threaded to the LT2-1 trace above —
            # see ToolAudit.effective_ok in scigent/state/models.py for the nullability/correctness-verdict rationale.
            effective_ok=effective_ok,
        )
        # Return boundary + EFFECTIVE (not raw payload_ok): no consumer needs payload_ok alone — the guard/
        # batch_log/audit key on boundary, the model is_error + trace key on effective — so fold once here.
        return success, effective_ok, text

    def _reachable_specs(self, query_or_name: str) -> list[ToolSpec]:
        """The ONE reach-resolution entry point for this session (SOFT-2360).

        Threads this session's two authorization axes into the T3 chokepoint: the persona
        manifest and the ``AccessContext`` resolved once at construction (``self._access``),
        so escalation narrows on BOTH exactly as construction does. Every
        ``find_tools`` / ``request_tool`` seam on BOTH worker backends routes through here —
        the api meta-tool specs, the claude_code ``registry_lookup``, and the api
        execute-on-behalf resolve.

        Deliberately a bound method rather than a module-level function with an ambient
        context: the session's authority is fixed at construction, and re-resolving it per
        call would let ``$SCIGENT_ROLE`` or the marker file change the answer mid-session.
        ``tests/test_kernel_reach_tripwire.py`` asserts this is the only production caller of
        :func:`_reachable_lookup`, which is what stops a fourth seam from drifting back to the
        unauthorized form.
        """
        return _reachable_lookup(self._agent_manifest, query_or_name, ctx=self._access)

    def _effective_call(self, call_name: str, call_args: Any) -> tuple[str, Mapping[str, Any]]:
        """The tool a call will actually RUN and the args it will run WITH, seeing through a
        ``request_tool`` envelope.

        Both halves are needed, not just the name: an escalated ``request_tool`` call carries the
        real tool's args one level down.

        The dispatcher only ever sees the outer name. ``request_tool`` is allow-listed precisely
        because the escalated call re-enters the enforcement boundary under the real tool's name
        — but a pre-dispatch classifier runs BEFORE that
        re-entry, so it has to unwrap the envelope itself or it sees ``request_tool`` and nothing
        else. Three reachable shapes depend on this: a direct mutation beside an escalated gated
        call, an escalated mutation beside a direct gated call, and both escalated.

        Malformed envelopes classify as the OUTER name rather than raising. ``_normalize_tool_name``
        calls ``.removeprefix`` unconditionally and the ``request_tool`` wrapper does not coerce its
        ``name``, so a non-string here would raise — and, because this runs before ``_invoke_tool``,
        that raise would escape the per-call exception boundary and take the whole batch down. A bad
        argument must fail one call, inside the boundary that already handles it.
        """
        normalized = normalize_tool_name(call_name)
        outer_args = call_args if isinstance(call_args, Mapping) else {}
        if normalized != self._REQUEST_TOOL_NAME or not outer_args:
            return normalized, outer_args
        inner = outer_args.get("name")
        if not isinstance(inner, str):
            return normalized, outer_args
        inner_args = outer_args.get("args")
        return normalize_tool_name(inner), inner_args if isinstance(inner_args, Mapping) else {}

    def _run_tool_on_behalf(self, name: str, args: dict[str, Any]) -> str | list[dict[str, Any]]:
        """SOFT-1979: the kernel execute-on-behalf backing ``request_tool``.

        Used by the kernel tool loop's ``request_tool`` spec and by the fan-out child escalation
        (``delegation.spawn``). The in-provider twin is the provider's own ``_run_tool_on_behalf``
        (resolve -> ``can_use_tool`` -> execute). This seam resolves exact-name via
        ``_reachable_lookup`` (tool_reachable-scoped, the SAME lookup ``find_tools`` uses), gates via
        the kernel ``ToolGate`` published in ``_TOOL_GATE_CONTEXT`` (or ``self._kernel_tool_gate``),
        and executes via ``_invoke_tool`` so the escalated call gets the SAME telemetry / audit /
        tool_call logging as any advertised tool.

        The batch gate in ``_dispatch_tools_concurrent`` only sees ``request_tool`` itself —
        the escalated tool is gated HERE or not at all. RAISES on unreachable name
        (``LookupError``), gate deny (``PermissionError``), or execution failure
        (``RuntimeError``); the ``request_tool`` ToolSpec lets the raise propagate so
        ``_invoke_tool`` marks the result ``is_error`` for the model.
        """
        args = args or {}
        spec = next((s for s in self._reachable_specs(name) if s.name == name), None)
        if spec is None:
            raise LookupError(f"request_tool: no reachable tool named {name!r}")
        tool_gate = _TOOL_GATE_CONTEXT.get() or self._kernel_tool_gate
        if tool_gate is not None:
            # SOFT-2344: tag the re-entry so this seam passes the same ``on_behalf=True`` marker as
            # its claude_code twin (``_run_tool_on_behalf`` -> ``can_use_tool(..., on_behalf=True)``).
            # The two calls are NOT otherwise identical — that one goes through the SDK permission
            # callback, this one calls ``ToolGate.decide`` directly; only the marker is shared.
            # On THIS path the tag is currently INERT and cannot be observed: ``on_behalf`` reaches
            # neither the ``tool_audit`` row (``log_tool_call`` takes no such column) nor a span — its
            # only consumer is ``_audit_worker_call``'s ``drain_covered``, which feeds the obs2b span
            # that the kernel gate's ``_audit`` suppresses via ``emit_span=False``. Passed anyway so the two
            # seams cannot drift at the call site, and so the tag is already correct if the row or the
            # span ever carries it. The ``reviewer:*`` rows this seam now writes are a consequence of
            # Layer 2 arming here (``_expensive_lookup`` above), NOT of this tag.
            decision = tool_gate.decide(name, args, on_behalf=True)
            # SOFT-3395: an escalated call resolves its governing manual through the same gate. Publish
            # the full decision as dispatcher metadata BEFORE either raise site; the outer result is the
            # only place that attaches and tags the manual, so exception repr and late-result bytes stay
            # ordinary tool content.
            # This private seam should run under the outer dispatcher; a direct caller that bypasses it
            # has no result to carry/tag the body, so the publisher re-arms instead of burning it.
            self._publish_escalated_skill_decision(decision, getattr(self._escalation_tls, "gate_decisions", None))
            if not decision.allow:
                denial_text = f"request_tool: {name} denied: {decision.message}"
                raise PermissionError(denial_text)
        # SOFT-2123: raise only on a BOUNDARY failure. A soft {ok:false} payload (boundary_ok True) is
        # FORWARDED as text — request_tool's result rides back opaquely (a string), symmetric with the
        # claude_code _run_tool_on_behalf.
        boundary_ok, _effective_ok, text = self._invoke_tool(name, args, spec=spec, on_behalf=True)
        if not boundary_ok:
            raise RuntimeError(text)
        # SOFT-1308 Phase B: the ESCALATED tool's result is already enveloped EXACTLY ONCE by the inner
        # ``_invoke_tool(name, args, spec=spec)`` above — ``name`` is the real escalated tool (NOT the meta
        # ``request_tool``), so _invoke_tool's serve-time envelope fired on it, keyed on the escalated tool's
        # own cap via sanitize@ingest. request_tool ∈ META_TOOL_NAMES, so when the outer
        # _invoke_tool("request_tool", …) returns this text it does NOT re-envelope → enveloped once. The
        # old escalation-seam guard here would have double-enveloped; removed.
        return text

    def _capture_tool_exec(
        self,
        *,
        tool_name: str,
        ok: bool,
        latency_ms: int,
        ordinal: int,
        call_id: str = "",
        started_at: float | None = None,
        ended_at: float | None = None,
        error: str | None = None,
        result_preview: str | None = None,
    ) -> None:
        """Append a structured ``tool_exec`` execution-boundary trace (SOFT-1916 / LT2-1).

        Shared by both worker seams — the kernel ``_invoke_tool`` (api backend) and ``WorkerSession``
        (claude_code).

        ``ordinal`` is the tool's index within its dispatch batch (api) / SDK tool_use stream
        (claude_code). It is scoped to ONE ``turn_id`` — which on the api backend is one kernel
        iteration / one dispatch batch, so it restarts at 0 each iteration. Order tool executions across a
        multi-iteration user turn by ``(turn_id, ordinal)``, never by ``ordinal`` alone. ``call_id`` falls
        back to a deterministic ``t{turn}-c{ordinal}`` when no telemetry call_id is available; that pair is
        unique because ``turn_id`` differs per batch.

        ``ok`` is the EFFECTIVE outcome — ``boundary_ok AND payload_ok`` (SOFT-2123). A tool that RAISES
        (api ``_invoke_tool`` catching an exception, or a claude_code ``ToolResultBlock`` marked
        ``is_error``) AND a tool that returns a soft ``{"ok": false, ...}`` payload WITHOUT raising both
        record ``ok=false``, with the failure detail in ``error`` (``repr(exc)`` for a raise; the serialized
        payload for a soft failure) and ``result_preview`` populated only on success. The pure BOUNDARY
        signal — did the call raise — lives on ``ToolPostSpan.success`` / ``tool_audit.success`` / the JSONL
        logger, which stay boundary-based (so the SOFT-1795 guard + failure dashboards are unaffected).

        BEST-EFFORT: any failure here is logged and swallowed — it must never abort the tool call or the
        turn, and the gate-verdict ``tool_audit`` row still fires (its own path is independent).
        """
        try:
            cid = call_id or f"t{self._turn_id}-c{ordinal}"
            meta: dict[str, Any] = {
                "call_id": cid,
                "ordinal": ordinal,
                "tool_name": tool_name,
                "ok": ok,
                "latency_ms": latency_ms,
                "started_at": started_at,
                "ended_at": ended_at,
            }
            if error:
                meta["error"] = error
            if result_preview is not None:
                meta["result_preview"] = result_preview
            capture_tool_exec(self._trace_buffer, self._turn_id, f"{tool_name} → ok={ok} ({latency_ms}ms)", **meta)
        except Exception:  # noqa: BLE001 — capture is best-effort; never fail a tool call/turn
            logger.warning(
                "tool_exec capture failed for tool %r (turn=%s ordinal=%s)",
                tool_name,
                self._turn_id,
                ordinal,
                exc_info=True,
            )

    def _capture_skill_load(self, *, name: str, root: str | None = None, ok: bool = True, source: str) -> None:
        """Append a per-turn ``skill_load`` trace for a SUCCESSFUL skill load (SOFT-1917 / LT2-2).

        Three callers, two structural branches:

        * **Worker ``load_skill`` (``source="tool"``)** — reached via the ContextVar skill-load sink from
          ``load_skill`` itself (api dispatch / claude_code native / ``request_tool``). ``root`` is unknown
          here, so it is resolved from the skills index; ``ok`` is ``load_skill``'s structural outcome
          (body actually loaded). A non-existent skill or a body-read failure ⇒ no trace.
        * **Host body load (``source="command"`` / ``"label"`` / ``"auto"``)** — called directly
          with the known ``entry.root``; the body already loaded, so ``ok`` is ``True``. ``auto``
          identifies the required-tool-coupled bundled-skill path.

        BEST-EFFORT: any failure here is logged and swallowed — it must never abort the load or the turn,
        and the aggregate ``record_skill_load`` lane (separate) still fires.
        """
        try:
            if not ok:
                return
            if root is None:
                entry = self._skills_index().get(name)
                if entry is None:  # unknown skill — nothing loaded, nothing to attribute
                    return
                root = entry.root
            capture_skill_load(
                self._trace_buffer,
                self._turn_id,
                f"loaded {name} (root={root})",
                name=name,
                root=root,
                source=source,
            )
        except Exception:  # noqa: BLE001 — capture is best-effort; never fail a load/turn
            logger.warning(
                "skill_load capture failed for %r (turn=%s source=%s)", name, self._turn_id, source, exc_info=True
            )

    def _on_worker_skill_load(self, *, name: str, root: str | None, ok: bool) -> None:
        """Sink callback bound to this turn; a worker ``load_skill`` reports its outcome here."""
        if not ok:
            return
        # ``ok=True`` is emitted only after load_skill's scoped resolution and complete body
        # read. Treat that structured outcome as authoritative instead of resolving again in a
        # potentially different worker thread/partition snapshot.
        self._skill_gate.mark_loaded(name)
        if root in ("user", "project"):
            self._turn_loaded_skills.add((root, name))
        self._capture_skill_load(name=name, root=root, ok=True, source="tool")

    def _on_gate_skill_load(self, entry: Any, source: str) -> None:
        """Attribute a complete body delivered by the pre-execution gate."""
        self._record_turn_skill(entry)
        self._capture_skill_load(name=entry.name, root=entry.root, ok=True, source=source)

    def _capture_delegation(
        self,
        *,
        tool_name: str,
        children: list[dict[str, Any]],
        ok: bool,
        background_task_id: str | None,
        background_task_ids: list[str] | None = None,
    ) -> None:
        """Append a per-turn ``delegation`` trace for a delegate_task / delegate_parallel call (SOFT-2060).

        Reached via the ContextVar delegation sink from ``spawn.delegate_task`` / ``delegate_parallel``,
        which report their STRUCTURED outcome (child session ids, per-child ok, background task id) BEFORE
        the claude_code MCP guard/truncation hides the child id in the tool result. The read seam
        (``report.child_delegations``) consumes this instead of regexing the 200-char ``result_preview``.

        BEST-EFFORT: any failure here is logged and swallowed — it must never abort the delegation, the tool
        call, or the turn (mirrors ``_capture_skill_load``).
        """
        try:
            capture_delegation(
                self._trace_buffer,
                self._turn_id,
                f"delegated via {tool_name} ({len(children)} child(ren), ok={ok})",
                tool_name=tool_name,
                children=children,
                ok=ok,
                background_task_id=background_task_id,
                # SOFT-2871: a delegate_parallel LAUNCH carries N handles and no single id. Additive;
                # ``capture_delegation`` takes **meta, so the row simply gains a key.
                background_task_ids=background_task_ids,
            )
        except Exception:  # noqa: BLE001 — capture is best-effort; never fail a delegation/tool call/turn
            logger.warning("delegation capture failed for %r (turn=%s)", tool_name, self._turn_id, exc_info=True)

    # (No _on_delegation_outcome shim: emit_delegation already calls the sink with exactly
    # _capture_delegation's kwargs, so the kernel publishes _capture_delegation directly as the sink —
    # unlike _on_worker_skill_load, which exists to inject source="tool".)

    # ---------- PERSIST ----------

    def _advance_protocol_safe_locked(self) -> int:
        prior = self._protocol_safe_cursor()
        safe = protocol_safe_prefix_index(self._messages, prior)
        assert self._last_flushed_db_idx <= safe <= len(self._messages)
        self._last_protocol_safe_idx = safe
        return safe

    def _protocol_safe_cursor(self) -> int:
        """Read the safe cursor, supporting legacy lightweight unit shells."""
        return getattr(self, "_last_protocol_safe_idx", self._last_flushed_db_idx)

    def _flush_messages_locked(self) -> list[int]:
        safe = self._protocol_safe_cursor()
        assert self._last_flushed_db_idx <= safe <= len(self._messages)
        row_ids = self.state_db.append_messages(
            self.session_id,
            self._messages[:safe],
            flush_from=self._last_flushed_db_idx,
        )
        self._last_flushed_db_idx += len(row_ids)
        if row_ids and self._turn_fold_pending:
            self.last_fold_disposition = "durable"
        return row_ids

    def _flush_messages(self) -> list[int]:
        """Flush unwritten messages to State DB and advance the cursor; return the durable ``messages.id``
        row ids of the slice written, in order. Message-only — no turn-id / trace writes (see ``_persist``).
        The single owner of the ``_last_flushed_db_idx`` high-water advance, so both the full end-of-turn
        persist and the append-time ack share ONE cursor path.

        The safe cursor is advanced separately: this primitive can never write beyond the most
        recently proven provider-valid boundary."""
        with self._transcript_lock():
            return self._flush_messages_locked()

    def _safe_prefix_barrier(self) -> list[int]:
        """Synchronously commit every currently safe model message."""
        with self._transcript_lock():
            prior_safe = self._protocol_safe_cursor()
            self._advance_protocol_safe_locked()
            try:
                return self._flush_messages_locked()
            except BaseException:
                self._last_protocol_safe_idx = prior_safe
                raise

    def checkpoint_completed_iteration(self) -> list[int]:
        """Hard durability boundary for one completed provider-valid iteration."""
        row_ids = self._safe_prefix_barrier()
        if row_ids:
            self.callbacks.iteration_durable(self._turn_id)
        self._record_session_ledger("tool_batch")
        return row_ids

    def _record_session_ledger(self, stage: str) -> None:
        """Invoke the never-raises observer without making ledger health turn authority."""
        session_id = getattr(self, "session_id", "unavailable")
        try:
            from scigent.kernel.session_ledger import record_session_ledger

            record_session_ledger(self.state_db, session_id, stage=stage)
        except Exception as exc:  # noqa: BLE001 - import/caller belt around the collector boundary
            logger.warning(
                "session ledger observer unavailable session_id=%s stage=%s error_type=%s",
                session_id,
                stage,
                type(exc).__name__,
            )

    def _apply_reply_envelopes(self, response: Any) -> None:
        """Ledger v2: feed a completed turn's reply envelopes to the unit state machine; never raises.

        ``response.reply_envelopes`` (validated dicts, possibly empty) are re-parsed with
        ``parse_envelope``; anything invalid is dropped (a plain reply has no ledger effect). A
        switch-over that closes a unit, or a result / sub_result attached to the open unit, schedules
        the async contract check of that unit.
        """
        raw = getattr(response, "reply_envelopes", None)
        if not raw:
            return
        try:
            from scigent.model.reply_envelope import parse_envelope

            envelopes = [env for env in (parse_envelope(item) for item in raw) if env is not None]
        except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
            logger.warning(
                "reply envelope parse failed session_id=%s error_type=%s",
                getattr(self, "session_id", "unavailable"),
                type(exc).__name__,
            )
            return
        self._record_reply_envelopes(envelopes)

    def _record_reply_envelopes(self, envelopes: Sequence[Any]) -> None:
        """Apply parsed envelopes to the session's ledger units; never raises."""
        if not envelopes:
            return
        session_id = getattr(self, "session_id", "unavailable")
        try:
            from scigent.kernel import ledger_units

            ledger_units.apply_reply_envelopes(
                self.state_db,
                self.session_id,
                envelopes,
                turn_id=self._turn_id,
                message_id=self._turn_user_message_id,
                user_turn=not getattr(self, "_turn_unattended", False),
                on_unit_closed=self._schedule_contract_check,
                on_result_attached=self._schedule_contract_check,
            )
        except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
            logger.warning(
                "reply envelope apply failed session_id=%s error_type=%s",
                session_id,
                type(exc).__name__,
            )

    def _evidence_roots(self) -> list[Path]:
        """Roots that evidence pointers resolve against: the session's ``active_dir`` (when set),
        then the session artifact dir. Best-effort: a failed row read leaves just the artifact dir."""
        roots: list[Path] = []
        try:
            row = self.state_db.get_session(self.session_id)
            active_dir = row.get("active_dir") if row else None
            if active_dir:
                roots.append(Path(str(active_dir)))
        except Exception:  # noqa: BLE001 - a missing row only narrows the roots
            logger.debug("active_dir read failed for %s", self.session_id, exc_info=True)
        artifact_dir = getattr(self, "session_artifact_dir", None)
        if artifact_dir is not None and Path(artifact_dir) not in roots:
            roots.append(Path(artifact_dir))
        return roots

    def _schedule_contract_check(self, unit_id: str) -> None:
        """Queue the async met/unmet check of a just-closed unit, or of the open unit (its contract id)
        a result just attached to; returns at once, never raises."""
        try:
            from scigent.kernel import contract_checker

            contract_checker.schedule_unit_check(
                state_db=self.state_db,
                router=self.router,
                session_id=self.session_id,
                unit_id=unit_id,
                evidence_roots=self._evidence_roots(),
            )
        except Exception as exc:  # noqa: BLE001 - a check that cannot be queued stays pending
            logger.warning(
                "contract check scheduling failed session_id=%s unit_id=%s error_type=%s",
                getattr(self, "session_id", "unavailable"),
                unit_id,
                type(exc).__name__,
            )

    def _sweep_contract_checks(self) -> None:
        """Re-queue closed units still lacking a contract verdict (restart sweep); never raises."""
        try:
            from scigent.kernel import contract_checker

            contract_checker.sweep_pending(
                state_db=self.state_db,
                router=self.router,
                session_id=self.session_id,
                evidence_roots=self._evidence_roots(),
            )
        except Exception as exc:  # noqa: BLE001 - unswept units stay pending (shown as such)
            logger.debug(
                "contract check sweep skipped session_id=%s error_type=%s",
                getattr(self, "session_id", "unavailable"),
                type(exc).__name__,
            )

    def flush_safe_prefix_for_shutdown(self) -> list[int]:
        """Best-effort emergency persistence that never writes an unsafe tool tail."""
        try:
            return self._safe_prefix_barrier()
        except Exception as exc:  # noqa: BLE001 — shutdown must continue closing other agents
            logger.warning(
                "shutdown safe-prefix flush failed for session %s (%s)",
                self.session_id,
                type(exc).__name__,
            )
            return []

    def _recover_turn_failure(self, exc: BaseException) -> None:
        """Best-effort safe-prefix recovery that never replaces ``exc``."""
        try:
            self._safe_prefix_barrier()
        except Exception as recovery_exc:  # noqa: BLE001 — original exception retains precedence
            logger.warning(
                "turn failure safe-prefix flush failed for session %s (%s)",
                self.session_id,
                type(recovery_exc).__name__,
            )

        try:
            with self._checkpoint_lock:
                with self._transcript_lock():
                    safe = getattr(self, "_last_protocol_safe_idx", self._last_flushed_db_idx)
                    if safe < len(self._messages):
                        self._commit_context(
                            self._messages[:safe],
                            boundary=min(self._context_boundary_idx, safe),
                            last_extract=min(self._last_extract_idx, safe),
                            last_flushed=min(self._last_flushed_db_idx, safe),
                            last_protocol_safe=safe,
                            first_raw=(None if self._first_raw_idx is None else min(self._first_raw_idx, safe)),
                        )
        except Exception as recovery_exc:  # noqa: BLE001 — original exception retains precedence
            logger.warning(
                "turn failure unsafe-tail trim failed for session %s (%s)",
                self.session_id,
                type(recovery_exc).__name__,
            )

        try:
            self.state_db.append_turn_failure(
                self.session_id,
                self._turn_id,
                normalize_public_turn_failure(exc),
            )
        except Exception as recovery_exc:  # noqa: BLE001 — original exception retains precedence
            logger.warning(
                "turn failure marker write failed for session %s (%s)",
                self.session_id,
                type(recovery_exc).__name__,
            )

    def _persist(self) -> list[int]:
        """Flush new messages, the durable turn high-water, and reasoning traces to State DB. Returns the
        ``messages.id`` row ids of the just-flushed slice, in order."""
        row_ids = self._safe_prefix_barrier()
        # Durable turn high-water (resume point): the reconstituted loaded layer carries turn_id=-1, so
        # the messages table can't supply this on a chain resume — persist it on the session row instead.
        self.state_db.set_last_turn_id(self.session_id, self._turn_id)
        traces = self._trace_buffer.drain()
        if traces:
            self.state_db.append_traces(self.session_id, [t.to_row() for t in traces])
        self._record_session_ledger("turn_end")
        return row_ids

    def _bind_ledger_anchor(self, message_id: int | None) -> None:
        """Bind the session-ledger source anchor for the rest of this turn (SESSION_LEDGER.md section 3).

        ``(session_id, _turn_id, the durable user-row id, CLI uuid)``. The CLI transcript uuid stays
        ``None``: no verified uuid is surfaced by the claude_code worker yet (open question), so a fork from
        a node reseeds from the scigent transcript. Best-effort — an anchor failure never breaks a turn.
        """
        try:
            from scigent.state.session_ledger import LedgerAnchor

            set_active_ledger_anchor(
                LedgerAnchor(
                    session_id=self.session_id, turn_id=self._turn_id, message_id=message_id, message_uuid=None
                )
            )
        except Exception:  # noqa: BLE001
            logger.debug("ledger anchor bind failed for %s", self.session_id, exc_info=True)

    def _ledger_ref_prefix(self, text: str) -> str:
        """The hidden ``@ledger:<id>`` reference block (+ separator) for ``text``, or ``""``."""
        if not text or "@ledger:" not in text:
            return ""
        try:
            from scigent.kernel.ledger_refs import render_ledger_refs

            block = render_ledger_refs(self.state_db, self.session_id, text)
        except Exception:  # noqa: BLE001 — a reference that cannot render must not fail the turn
            logger.warning("ledger reference rendering failed for %s", self.session_id, exc_info=True)
            return ""
        return f"{block}\n\n" if block else ""

    def _persist_and_ack(self) -> int | None:
        """Persist the just-appended user message NOW (append granularity) so it gets a durable
        ``messages.id``, then ack it via ``on_input_consumed`` — the ``session.input.consumed`` signal a
        frontend waits on to promote its optimistic bubble (SOFT-1776).

        Returns that durable ``messages.id``, or ``None`` when the flush produced no rows or failed.

        **``None`` is a real outcome, not an error** (SOFT-2569): this method is best-effort by
        contract — see the paragraph below — so a caller that needs the id must treat ``None`` as
        "no durable answer id this turn".

        The id is stored on ``_turn_user_message_id`` and anchors this turn's ledger writes.

        Must be called immediately after appending a user input (the initial ask, a drained QUEUE item, or a
        folded STEER), so the flushed slice's LAST row is always that user row → ``row_ids[-1]`` is its id
        even when completed assistant/tool rows from an earlier loop iteration flush alongside it.
        ``turn_id`` is the just-appended row's ``self._turn_id`` (nothing advances it between the append and
        here).

        Uses the message-only ``_flush_messages`` (not the full ``_persist``): the turn-id UPDATE + trace
        drain belong to the end-of-turn ``_persist``, and keeping them off this path means an auxiliary-write
        failure can't block the ack once the row is durable. **Best-effort:** a transient write error here
        must not abort the running turn — the row (its cursor un-advanced on failure) is re-flushed by the
        end-of-turn ``_persist``; only the timely ack is skipped."""
        pending_message = self._messages[-1] if self._messages else None
        try:
            with self._transcript_lock():
                prior_safe = self._protocol_safe_cursor()
                self._advance_protocol_safe_locked()
                try:
                    row_ids = self._flush_messages()
                except BaseException:
                    self._last_protocol_safe_idx = prior_safe
                    raise
        except Exception as exc:  # noqa: BLE001 — an append-time ack must never break the running turn
            # Log the exception TYPE only, not the traceback: a SQLAlchemy StatementError renders its bound
            # params, which would spill the user's message content into daemon logs. The end-of-turn _persist
            # re-attempts the same write and surfaces a persistent failure with full detail.
            logger.warning("append-time persist/ack failed (%s); deferring to end-of-turn persist", type(exc).__name__)
            return None
        if not row_ids:
            return None
        ingress_text = pending_message.get("ingress_text") if isinstance(pending_message, dict) else None
        coordinator = getattr(self, "_ingress_coordinator", None)
        if isinstance(ingress_text, str) and coordinator is not None:
            coordinator.capture_durable(ingress_text, row_ids[-1])
        self.callbacks.input_consumed(InputConsumed(item_id=row_ids[-1], turn_id=self._turn_id))
        self._record_session_ledger("ingress")
        return row_ids[-1]

    def _persist_refused_turn(self, user_message: str, refusal: str) -> None:
        """Write a gate-REFUSED human turn to the transcript as a real exchange (SOFT-2668).

        The entry gate's verdict is correct; its INVISIBILITY was the bug. This appends the user's
        own words, acks them via :meth:`_persist_and_ack` — the ``session.input.consumed`` signal the
        web client waits on to promote its optimistic bubble under a PERSISTED id (SOFT-1776 /
        SOFT-1865) — then appends ``refusal`` as the turn's assistant reply and flushes.

        Deliberately the SAME two helpers the worker path uses (``_persist_and_ack`` for the ack,
        ``_persist`` for the end-of-turn flush), not a private write: that is what makes a refused
        turn's rows, wire ids and ack frame byte-identical in shape to an ordinary turn's, so every
        downstream reader — ``/items``, the post-turn tail read in the web adapter, a resumed
        session's transcript — sees one uniform thing rather than a special case.

        Both rows carry this turn's ``_turn_id`` (bumped by the caller). The web still groups
        them into ONE response anchored on the user row, but not because they share ``turn_id``:
        ``messages_to_items`` groups via ``translate.group_ids_by_row``, which walks rows by id
        and opens a new group on each user-row anchor. ``turn_id`` is not the grouping key.

        The FOLD BLOCK is not relayed here, and this method must not claim that it was. A refused
        turn shows the user nothing but the refusal, so any pending ``[supervisor: …]`` /
        background-child narration is still undelivered and has to ride the next turn. Clearing
        ``_turn_fold_pending`` before the flush keeps ``_flush_messages`` from flipping
        ``last_fold_disposition`` to ``"durable"`` off a row that does not contain the block —
        which would let the gateway stamp ``history_injected`` for an event nobody ever saw. Left
        as "dropped", the gateway re-queues it (SOFT-2609: narrate XOR re-queue).

        BEST-EFFORT, like the ack it wraps: a store failure must not turn a refusal into a crash.
        The caller still returns the refusal text, so the user sees the verdict even when nothing
        could be written; the un-advanced flush cursor means the rows are re-attempted by the next
        turn's ``_persist``.
        """
        self._turn_fold_pending = False
        self._append_message(
            {
                "role": "user",
                "turn_id": self._turn_id,
                "content": user_message,
                "ingress_text": user_message,
            }
        )
        self._turn_user_message_id = self._persist_and_ack()
        self._append_message({"role": "assistant", "turn_id": self._turn_id, "content": refusal})
        try:
            self._persist()
        except Exception as exc:  # noqa: BLE001 — a refusal must reach the user even if the store is sick
            # Type only, not the traceback: a SQLAlchemy StatementError renders its bound
            # params, which would spill the refused user message into daemon logs.
            logger.warning(
                "could not persist the refused turn for session %s (%s); the refusal is still returned",
                self.session_id,
                type(exc).__name__,
            )

    def _persist_deterministic_turn(self, user_message: str, assistant_text: str) -> None:
        """Persist a model-free assistant reply, with a genuine user row only when one exists."""
        if user_message:
            self._append_message(
                {
                    "role": "user",
                    "turn_id": self._turn_id,
                    "content": user_message,
                    "ingress_text": user_message,
                }
            )
            self._turn_user_message_id = self._persist_and_ack()
        self._append_message({"role": "assistant", "turn_id": self._turn_id, "content": assistant_text})
        try:
            self._persist()
        except Exception as exc:  # noqa: BLE001 — the deterministic reply must still reach the caller
            logger.warning(
                "could not persist deterministic turn for session %s (%s); the reply is still returned",
                self.session_id,
                type(exc).__name__,
            )

    def _session_cost_or_zero(self) -> float:
        """This session's cost, or ``0.0`` when the store cannot answer.

        Only for terminal paths that exist BECAUSE the store is unhealthy. Everywhere else a cost
        read should surface its failure; here the alternative is turning a handled stop into an
        unhandled exception, and an under-reported cost on a turn that ran no worker is the
        cheaper wrong answer.
        """
        try:
            return self.state_db.session_cost_usd(self.session_id)
        except Exception:  # noqa: BLE001 — a dead store must not turn a stop into a crash
            logger.warning("could not read session cost for %s; reporting 0.0", self.session_id, exc_info=True)
            return 0.0

    def _narrate_fold(self, fold_prefix: str, text: str) -> str:
        """Compose a non-persisting early return's text and claim delivery-by-display.

        The single seam where narrate-XOR-requeue is decided for display-only branches
        (SOFT-2609): composing the block into the returned text and reporting "narrated"
        happen together, so a future branch cannot show the block yet report "dropped" —
        which would re-narrate it on every later turn. Claims nothing when there is no
        block to narrate.
        """
        if fold_prefix:
            self.last_fold_disposition = "narrated"
        return fold_prefix + text

    def _rehydrate_from_db(self) -> None:
        """Resume a persisted session through its durable CONTEXT CHAIN — equivalent to a fresh session
        that loads its OWN context (``/new`` + ``/load-context`` on self).

        ``load_session_context`` reconstitutes the chain (summaries + raw tip) as the loaded layer,
        advances the boundary, and BOUNDS it to the window — collapsing via the LLM when the chain is over
        budget — so ``_messages`` can never overflow on resume. ``_turn_id`` then continues past the
        highest persisted turn (the reconstituted layer carries the ``turn_id=-1`` sentinel, so it can't
        supply that). Best-effort: a failure leaves the agent empty rather than failing construction.

        Crash net: a session killed before its FIRST checkpoint has per-turn ``messages`` rows but NO
        chain (the chain write is async / at close), so ``load_session_context`` returns "". The
        transcript's size then decides: at-or-under the compression threshold it's a single raw tip —
        loaded VERBATIM into ``_messages`` with no chain (it would never trigger compaction anyway);
        over the threshold (~impossible, since compression fires AT the threshold) it falls to
        ``_rebuild_chain_from_transcript``, which rebuilds the chain group-by-group before reconstituting.
        """
        # h3 PR1 (SOFT-1514): restore the persisted worker SDK session id so it survives a process
        # restart that reconstructs the agent (kill-9 / gateway LRU re-resolve / cold `scigent serve`
        # reconnect after eviction — a warm reconnect to a resident session reuses the in-memory
        # agent and never hits __init__). Above the transcript load so it runs even for an empty
        # transcript; best-effort — a missing column/row never fails construction. Logs at debug
        # (vs the transcript load's warning) by design: a missing as-yet-unused continuity hint is
        # far lower-consequence than a silently-emptied transcript.
        sess: dict[str, Any] | None = None
        try:
            sess = self.state_db.get_session(self.session_id)
            if sess:
                if sess.get("worker_sdk_session_id"):
                    self._worker_sdk_session_id = sess["worker_sdk_session_id"]
                # Resume the live turn counter from the session's durable high-water mark — works on BOTH
                # resume paths: the chain reconstitution carries the turn_id=-1 sentinel (can't supply it),
                # and the messages table may not even be this session's (a forked peer), so the row is truth.
                if sess.get("last_turn_id"):
                    self._turn_id = int(sess["last_turn_id"])
                # h3 PR2 (SOFT-1514): we restore the id but deliberately leave _worker_session_live
                # False (its __init__ default) — a cold restart never RESUMES. The SDK process is gone,
                # a crash can leave the worker JSONL ahead of this transcript, and resuming an absent
                # JSONL hard-errors. So the first post-restart worker turn reseeds; durable cross-restart
                # resume (a session_store sync) is the SOFT-1184/1228 follow-up.
        except Exception:  # noqa: BLE001 — resume is best-effort; never fail construction
            logger.debug("rehydrate: worker_sdk_session_id load failed for %s", self.session_id, exc_info=True)
        # SOFT-3289: reopen the ROW, not just the transcript. Rebuilding the messages is only half of
        # resuming a session a sweep closed (a gateway restart, an LRU eviction): until the row says
        # active again, every turn served from here is attributed to a session whose status and
        # ended_at say it is over — which is what the web restart incident produced (35 minutes of
        # live turns, all report generation included, on an `ended` row). This is the right seam
        # because it is the SAME one that decides a resume is happening at all (SOFT-1366): reaching
        # here means an existing session id is being rebuilt to be served.
        #
        # WHICH ends may be superseded is `resume_session`'s call, not this one's — the gate here is
        # only to skip the UPDATE round-trip for the overwhelming majority of constructions (a
        # brand-new session, or a resume of one that was never closed), which is why it keys on
        # "carries an end time at all" rather than restating the status predicate and giving it a
        # second place to drift. Every closed row has both halves: `end_session` writes status and
        # `ended_at` in one statement. Loud on failure — a row left `ended` under a live session is
        # exactly the misattribution this exists to stop, and it is silent by nature otherwise.
        try:
            if self._reopen_closed_session and sess and sess.get("ended_at") is not None:
                self.state_db.resume_session(self.session_id)
        except Exception:  # noqa: BLE001 — never fail construction over a status write
            logger.warning(
                "rehydrate: could not reopen closed session %s — its live turns will be attributed "
                "to a row that reads as ended",
                self.session_id,
                exc_info=True,
            )
        try:
            # PRIMARY: an existing chain (prior checkpoints) → reconstitute via the bounded load_context.
            if self.load_session_context(self.session_id) == "":
                rows = self.state_db.load_transcript(self.session_id)
                if rows:
                    msgs = [_message_from_row(r) for r in rows if is_model_history_row(r)]
                    if estimate_tokens(msgs) <= self._compression_threshold_tokens:
                        # Fits under the compression threshold → it's a single raw tip; load it VERBATIM
                        # into _messages and do nothing else (no chain — it would never trigger compaction).
                        # SOFT-1833 funnel: load the verbatim tip as ONE geometry commit. Reached here only
                        # because load_session_context returned "" (EMPTY chain — the early `if not chain`
                        # bail, before any cursor is touched), so the geometry is STATICALLY known: no loaded
                        # layer (boundary 0), nothing pre-mined (extract 0), no reach-back marker (None).
                        # Only the persistence high-water advances past the loaded rows.
                        # SOFT-1833 C1: under _checkpoint_lock like the other geometry commits — construction
                        # is single-threaded today (no checkpoint daemon can target an unregistered agent), so
                        # this is defensive, but it keeps every _commit_context site uniformly lock-guarded.
                        with self._checkpoint_lock:
                            self._commit_context(
                                msgs,
                                boundary=0,
                                last_extract=0,
                                last_flushed=len(msgs),
                                last_protocol_safe=len(msgs),
                                first_raw=None,
                            )
                        # Advance the turn counter past any loaded row. append-time persist (SOFT-1776) can
                        # durably write a user row whose turn_id is AHEAD of the session's last_turn_id (that
                        # high-water is only set by the end-of-turn _persist), so a crash between the two
                        # leaves a dangling row the restored last_turn_id doesn't cover. Without this the next
                        # turn reissues that turn_id, leaving two transcript rows sharing one turn_id. No web
                        # wire id keys on turn_id today (response ids are resp_row_<msg.id> / resp_<uuid>), so
                        # this is transcript hygiene + safety for a future turn_id-keyed consumer, not a live
                        # wire collision. The list literal ALWAYS includes the current _turn_id (so this only
                        # ever advances, never regresses below last_turn_id) and is never empty (so no star-arg
                        # fragility if the `if rows:` guard is ever refactored).
                        self._turn_id = max([self._turn_id, *(int(m.get("turn_id") or 0) for m in msgs)])
                    else:
                        # Over the threshold but no chain — ~impossible (compression fires AT the threshold,
                        # well before this), so a defensive crash-net: rebuild the chain from the transcript.
                        self._rebuild_chain_from_transcript(msgs)
        except Exception:  # noqa: BLE001 — resume is best-effort; never fail construction
            logger.warning("rehydrate: resume failed for %s", self.session_id, exc_info=True)

    def _rebuild_chain_from_transcript(self, messages: list[dict[str, Any]]) -> None:
        """Crash-net for a transcript that exceeds the compression threshold but has no chain (~impossible
        in practice). Split it into groups of user→assistant pairs each just above the threshold; for each
        group call ``extract_checkpoint_payload(summarize=True)`` — one SYNC call yielding both the group's
        compact_context (its summary delta) AND its findings/facts — keeping the LAST group VERBATIM as a
        RAW tip when it fits the threshold. Reconstitute ``_messages`` from those in-memory deltas via
        ``load_session_context(chain=…)`` (no DB read). Then persist the deltas (``session_contexts``) + the
        mined findings/facts ASYNC, off the resume critical path. Best-effort: a failure leaves the agent
        with whatever was reconstituted; never raises into construction."""
        from scigent.kernel.bg_review import extract_checkpoint_payload

        threshold = self._compression_threshold_tokens
        budget = compression.summary_budget_chars(threshold)
        groups: list[list[dict[str, Any]]] = []
        cur: list[dict[str, Any]] = []
        cur_tokens = 0
        for m in messages:
            cur.append(m)
            cur_tokens += estimate_tokens([m])
            if cur_tokens > threshold and m.get("role") == "assistant":  # close at a pair boundary, just over
                groups.append(cur)
                cur, cur_tokens = [], 0
        if cur:
            groups.append(cur)

        deltas: list[dict[str, Any]] = []
        findings: list[dict[str, Any]] = []
        facts: list[dict[str, Any]] = []
        for i, group in enumerate(groups):
            raw_tip = (i == len(groups) - 1) and estimate_tokens(group) <= threshold
            payload = extract_checkpoint_payload(
                router=self.router, messages=group, summarize=not raw_tip, summary_char_budget=budget
            )
            findings.extend(payload["findings"])
            facts.extend(payload["facts"])
            if raw_tip:
                deltas.append({"content": _serialize_messages_jsonl(group), "is_raw": True})
            elif payload.get("compact_context"):
                deltas.append({"content": payload["compact_context"], "is_raw": False})
        if not deltas:
            return
        # SYNC: reconstitute _messages from the in-memory deltas (the persist below is async).
        self.load_session_context(self.session_id, chain=deltas)
        # ASYNC: persist the chain + the mined memory off the critical path.
        self._persist_rehydrate_async(deltas, findings, facts)

    def _persist_rehydrate_async(
        self, deltas: list[dict[str, Any]], findings: list[dict[str, Any]], facts: list[dict[str, Any]]
    ) -> None:
        """Fire-and-forget the rebuilt chain's DB writes on a daemon thread (off the resume critical path)."""
        t = threading.Thread(
            target=self._do_persist_rehydrate,
            args=(deltas, findings, facts),
            name="ScigentRehydratePersist",
            daemon=True,
        )
        self.state_db.register_bg(t)  # awaited by close_all's flush_background at process exit
        t.start()

    def _do_persist_rehydrate(
        self, deltas: list[dict[str, Any]], findings: list[dict[str, Any]], facts: list[dict[str, Any]]
    ) -> None:
        """Anchor the rebuilt deltas at the root of the durable chain (grafting any newer chain a
        concurrent first-compression wrote on top of them) and write the mined findings/facts. Best-effort."""
        try:
            self.state_db.seed_chain_deltas(self.session_id, deltas)
            if findings or facts:
                self.state_db.write_checkpoint(
                    session_id=self.session_id,
                    user_id_int=self.profile.user_id_int,
                    project_id_int=self.profile.project_id_int,
                    findings=findings,
                    facts=facts,
                )
        except Exception:  # noqa: BLE001 — best-effort; never crash the resume thread
            logger.warning("rehydrate: async persist failed for %s", self.session_id, exc_info=True)

    # ---------- LOADED CONTEXT (j10) ----------

    def load_session_context(self, session_id: str, *, chain: list[dict[str, Any]] | None = None) -> str:
        """Load a prior session's compact context into THIS session (j10 ``/load-context``).

        ``chain`` (optional): reconstitute from these IN-MEMORY deltas (each ``{content, is_raw}``) instead
        of reading the DB — used by the crash-net rehydrate, which has just computed the deltas in memory
        and persists them async, so ``_messages`` is built sync without waiting on the DB write.

        Walks ``session_id``'s full ``session_contexts`` chain — crossing session boundaries,
        so a fork's chain includes its ancestors' deltas — and injects it as a role-alternating
        ``<loaded-context>`` pair (see ``inject_prior_context``). Cross-project loads are
        permitted (the CLI gates on the user); ``session_id`` may be any session.

        TRACKING (``_context_boundary_idx``): a load is "tracked" — it extends the boundary —
        ONLY while the user is still stacking loads on a fresh session and has not yet talked,
        i.e. ``len(_messages) == _context_boundary_idx`` (everything so far IS the loaded layer).
        Once the user talks, ``len`` diverges from the boundary and any later load is UNTRACKED:
        still injected (so the LLM sees it), but the boundary stays put. The tracked loaded layer
        is what compression protects (``compression.maybe_compress`` skips ``[0, boundary)``), so EVERYTHING
        loaded in tracked mode — verbatim chain OR collapsed narrative — advances the boundary,
        keeping it out of the delta-mining / summary slice.

        COLLAPSE TRIGGER — both modes compare the maintained ``_messages_tokens`` + the incoming
        chain; only the ceiling differs:
        * **tracked** — bound the LOADED LAYER to the current turn's impossible-limit budget (in tracked mode the
          whole transcript IS the loaded layer, so ``_messages_tokens`` is exactly the layer size).
        * **untracked** — the user has talked, so bound the whole transcript to the real window
          effective runtime model's context window.

        On collapse: one LLM call → a narrative, written back as a chain-breaking row
        (``parent_id = NULL``) so future loads start there; a collapse FAILURE falls back to the
        verbatim chain. ``inject_prior_context`` INSERTS the pair at the boundary (front of the
        live region).

        RAW blocks (lazy RAW-transcript checkpoint): the chain is now ``list[dict]`` with
        ``{id, content, is_raw}``. A summary block injects as today (an opaque narrative string); a
        RAW block holds a JSON-lines transcript that is RECONSTITUTED as real messages instead of a
        narrative. The token estimate counts a raw block by its PARSED messages (JSON-lines
        overcounts). On a SELF-load (loading this session's own chain) the reconstituted RAW marks
        ``_first_raw_idx`` so the next checkpoint folds its un-summarised content forward exactly
        once; cross-loads stay in-memory only (no fold, no source-row delete).

        Returns the injected text — the narrative on collapse, else the readable chain text (summaries +
        reconstituted raw turns); "" only for an EMPTY chain. The CLI uses truthiness/length to report.

        Reconstituted RAW turns (and the injected loaded-context pair) carry ``turn_id = -1`` — a sentinel
        marking injected/loaded context, NOT a live turn, so ``_turn_id`` tracking never treats them as one.
        """
        if chain is None:
            chain = self.state_db.get_session_context_chain(session_id)
        if not chain:
            return ""

        chain_deltas = chain[:-1]
        chain_tip = chain[-1]
        tip_parsed = _parse_messages_jsonl(chain_tip["content"]) if chain_tip.get("is_raw") else None
        # chain_parsed is the text view used for the token estimate, the over-budget collapse, and the
        # readable-text return — so its content must be str. Reconstituted RAW turns can carry LIST
        # content (tool_use/tool_result blocks), so flatten those. (The verbatim append below keeps the
        # ORIGINAL content for the worker — only this text view is flattened.)
        chain_parsed = [{"role": "user", "content": t["content"]} for t in chain_deltas]
        chain_parsed.extend(
            [{"role": m["role"], "content": compression.flatten_content(m["content"])} for m in tip_parsed]
            if tip_parsed
            else [{"role": "user", "content": chain_tip["content"]}]
        )

        incoming = estimate_tokens(chain_parsed)

        is_self = session_id == self.session_id
        # A SELF-load owns the reach-back marker (a cross-load NEVER touches it, so a pending self-load
        # marker survives a later /load-context of another session — its reconstituted raw still folds
        # forward at the next checkpoint, carrying the interleaved cross-loaded content along, intentional
        # cross-pollination). The marker write (and every in-memory mutation below) is a geometry mutation
        # that a concurrent checkpoint()/close/compression must not read torn (SOFT-1833 C1) — so it is done
        # under _checkpoint_lock at the mutation sites below, NOT here. ``tracked`` is a stable read: loads
        # are serialized after the turn via ScigentGateway.lock_for and a checkpoint only bumps cursors /
        # the marker, never the boundary or len — so len==boundary can't flip under us.
        tracked = len(self._messages) == self._context_boundary_idx
        limit = self._turn_impossible_limit_tokens if tracked else self._active_context_budget_tokens
        over = bool(limit) and self._messages_tokens + incoming > limit

        if over:
            # Over budget → compact the chain to ONE narrative (via compress_context_chain) and inject it
            # IN-MEMORY ONLY. We do NOT persist a collapsed root: that would orphan the source's delta
            # chain and mutate a session we may only be reading (cross-load).
            # Shared collapser (compression.collapse_to_narrative): compress_context_chain primary with a
            # deterministic compress_middle fallback — the same logic j8 path 3 uses to fold the in-memory
            # loaded layer. inject_prior_context wraps the result in its own loaded-context pair.
            # _first_raw_idx INTENTIONALLY stays None here for a self-load: this collapse is IN-MEMORY only
            # (never persisted), so there is no durable summary to supersede the source RAW row — it must
            # remain the durable record. (The non-over self-load path below DOES set _first_raw_idx, where a
            # later checkpoint produces that durable replacement and splices the raw.)
            # SOFT-1833 C1: the LLM collapse runs OUTSIDE _checkpoint_lock (never hold it across a long
            # call); the marker-clear + inject (_append_message) + commit run UNDER the lock so a concurrent
            # checkpoint/close/compression geometry commit can't interleave with these in-memory mutations
            # and tear the cursors.
            narrative = compression.collapse_to_narrative(
                router=self.router, blocks=chain_parsed, threshold_tokens=self._compression_threshold_tokens
            )
            with self._checkpoint_lock:
                if is_self:
                    self._first_raw_idx = None
                if narrative:
                    self.inject_prior_context(narrative, source_session_id=session_id)
                if tracked:
                    # SOFT-1833 funnel: the loaded layer is the whole transcript → boundary=extract=flushed=len
                    # (loaded content was mined at its source). A self-load cleared the marker above; a
                    # cross-load carries a pending self-load marker forward — so pass through the current value.
                    self._commit_context(
                        self._messages,
                        boundary=len(self._messages),
                        last_extract=len(self._messages),
                        last_flushed=len(self._messages),
                        last_protocol_safe=len(self._messages),
                        first_raw=self._first_raw_idx,
                    )
            if tracked:
                compression.refresh_ledger_pair(self)  # the loaded layer was (re)built: re-inject the ledger
            return narrative

        # NOT over. Raw can only ever sit at the tip (written at close as the tip; forks/reopens never
        # chain past it), so chain_deltas are ALL summaries. Inject the summaries as ONE <loaded-context>
        # pair; handle the tip on its own.
        # SOFT-1833 C1: all the in-memory geometry mutation (marker clear/set + inject + reconstitute-RAW
        # appends + the tracked commit) runs under _checkpoint_lock so a concurrent checkpoint/close/
        # compression geometry commit can't read a torn _messages / half-updated cursors. No LLM call here
        # (the over-budget collapse above is the only one), so holding the lock across this block is cheap.
        with self._checkpoint_lock:
            if is_self:
                self._first_raw_idx = None  # cleared, then re-set below iff this self-load reconstitutes a raw tip
            if tip_parsed is None:
                # All-summary chain → one coalesced pair over the whole chain.
                self.inject_prior_context("\n\n".join(b["content"] for b in chain), source_session_id=session_id)
            else:
                # Summaries (chain_deltas) → one pair, then reconstitute the RAW tip as real messages. On a
                # self-load, record where it starts so the next checkpoint folds it forward once
                # (_first_raw_idx); a cross-load leaves _first_raw_idx None and the source's rows untouched.
                if chain_deltas:
                    self.inject_prior_context(
                        "\n\n".join(d["content"] for d in chain_deltas), source_session_id=session_id
                    )
                if is_self:
                    self._first_raw_idx = len(self._messages)
                for m in tip_parsed:
                    self._append_message(
                        {"role": m["role"], "turn_id": -1, "content": m["content"], "loaded_context": True}
                    )

            if tracked:
                # Stacked on a fresh session → this IS the loaded layer compression protects. Advance
                # the boundary and keep the pristine layer OUT of the persisted transcript (safe here
                # because tracked means nothing lives after it). Untracked loads just append as
                # ordinary mid-conversation context and persist normally.
                # SOFT-1833 funnel: boundary=extract=flushed=len as ONE commit; carry the reach-back marker set
                # above (len-at-tip for a self-load reconstituting its RAW; None / unchanged otherwise).
                self._commit_context(
                    self._messages,
                    boundary=len(self._messages),
                    last_extract=len(self._messages),
                    last_flushed=len(self._messages),
                    last_protocol_safe=len(self._messages),
                    first_raw=self._first_raw_idx,
                )
        # Session ledger (SESSION_LEDGER.md section 3, path B): a TRACKED load (re)built the protected loaded
        # layer — a cold rehydrate, the crash-net rebuild (``_rebuild_chain_from_transcript`` reaches here via
        # ``chain=``), or loads stacked on a fresh session — so splice THIS session's ledger in after the
        # loaded-context pair. An untracked mid-conversation load does not compact this session's own
        # history, and any ledger pair already in the loaded layer stays put.
        if tracked:
            compression.refresh_ledger_pair(self)
        # Return the readable chain text (summaries + reconstituted raw turns) so the CLI reports a
        # non-empty load for any non-empty chain (incl. raw-only).
        return "\n\n".join(b["content"] for b in chain_parsed)

    def inject_prior_context(self, body: str, *, source_session_id: str) -> None:
        """Inject ``body`` as the loaded-context user→assistant pair (used by load_session_context).

        APPENDS the pair via ``_append_message``: in tracked mode ``_context_boundary_idx == len``
        so the front of the (empty) live region IS the end — a plain append; in untracked mode the
        pair lands at the end as extra mid-conversation context. The pair (not a lone user message)
        keeps ``_messages`` role-alternating: a bare leading user message would make the next live
        user-ask the second consecutive user message — harmless to the worker (it flattens
        _messages to a prompt) but breaks compress_middle's role-alternating splice, the j8 path-2
        splice, and any strict-alternation consumer. Shaped so the context reads as the assistant's
        OWN prior knowledge: a short user "resume from this" REQUEST, then the tagged
        ``<loaded-context>`` body in the ASSISTANT turn.

        Does NOT touch the boundary or the flush cursor — ``load_session_context`` owns those
        (advance the boundary + not-persist the layer only when tracked). ``_append_message``
        maintains ``_messages_tokens``.
        """
        request = f'Load the compact context from source-session="{source_session_id}"'
        recall = f"<loaded-context>\n{body}\n</loaded-context>\n\n"
        self._append_message({"role": "user", "turn_id": -1, "content": request, "loaded_context": True})
        self._append_message({"role": "assistant", "turn_id": -1, "content": recall, "loaded_context": True})

    def carry_messages(self, messages: list[dict[str, Any]]) -> None:
        """Seed this fresh session's transcript with messages carried from another (the ``/detach``
        fork-forward: the OLD session's entire ``_messages``, verbatim).

        In-memory only (not re-persisted — the OLD session keeps the durable copy), mirroring how
        loaded context is treated; a fresh ``_persist`` therefore writes only this session's own
        subsequent turns. Does NOT move the boundary — the carried messages mirror nothing in THIS
        (fresh) session's session_contexts, so the new session's loaded layer is empty (boundary 0).
        ``_turn_id`` is advanced past the carried turns so the next live turn keeps incrementing."""
        # SOFT-1833 C1: the carried-message appends + geometry commit are in-memory mutations that a
        # concurrent checkpoint()/close/compression must not read torn — hold _checkpoint_lock across them
        # (no long call here; the appends are cheap). Matches the pattern _do_close / compression use.
        with self._checkpoint_lock:
            for m in messages:
                self._append_message(m)
            # SOFT-1833 funnel: seeds a FRESH session (this method's contract), so the geometry is STATICALLY
            # known — carried messages mirror nothing in THIS session's contexts: empty loaded layer
            # (boundary 0), nothing pre-mined (extract 0), no reach-back marker (None). Carried rows aren't
            # re-persisted, so the persistence high-water jumps past them.
            self._commit_context(
                self._messages,
                boundary=0,
                last_extract=0,
                last_flushed=len(self._messages),
                last_protocol_safe=len(self._messages),
                first_raw=None,
            )
            self._turn_id = max((int(m.get("turn_id", 0) or 0) for m in self._messages), default=0)

    def live_context_chain(self) -> list[dict[str, Any]]:
        """The source's CURRENT in-memory transcript as an in-memory context 'chain' for
        /load-context's hot-source path — a single RAW delta serialized exactly like a lazy-RAW
        close would persist (``_serialize_messages_jsonl``), so ``load_session_context(chain=…)``
        reconstitutes it (collapsing if over budget) WITHOUT a DB read. Empty when there are no
        messages."""
        # The synthetic session-ledger pair is THIS session's, never carried into another one.
        messages = [m for m in self._messages if not compression.is_ledger_message(m)]
        if not messages:
            return []
        return [{"content": _serialize_messages_jsonl(messages), "is_raw": True}]

    # ---------- KERNEL loop ----------

    def _make_continuation_policy(self) -> ContinuationPolicy:
        """Single construction point for the loop's stop/continue policy (SOFT-1514 h5).

        ``goal_eval`` stays None here — the dormant seam for a future goal-satisfaction
        self-eval (wired in ``ContinuationPolicy.on_completion``, off by default). Enabling it
        later is a real code change here, not a manifest/config flag that would gate nothing.
        """
        return ContinuationPolicy()

    def _log_exit(self, exit_reason: str, budget: IterationBudget) -> None:
        """Loud, structured record of why the loop stopped (feeds h7 observability)."""
        level = logging.INFO if exit_reason == "completion" else logging.WARNING
        logger.log(
            level,
            "kernel exit: agent=%s turns_used=%d exit_reason=%s",
            self.active_agent_id,
            budget.used,
            exit_reason,
        )

    def _post_budget_update(self, last_response: Any, final_text: str, turns_used: int) -> str:
        """Record the exhausted turn's last update and return the turn's text; no model call, never raises.

        DECISIONS 2026-12-24 "No wrap-up": the last reply envelope of the turn is recorded as
        ``kind=update``; when the turn left none, a deterministic one-line update is recorded instead
        (:func:`scigent.runtime.park.budget_pause_update`). The returned text is the turn's own last
        text, or that update line when the turn ended on tool calls with no prose.
        """
        from scigent.runtime.park import budget_pause_update

        update_line = budget_pause_update(turns_used)
        envelope: Any = None
        try:
            from scigent.model.reply_envelope import ReplyEnvelope, parse_envelope

            raw = getattr(last_response, "reply_envelopes", None) or []
            parsed = [env for env in (parse_envelope(item) for item in raw) if env is not None]
            text = (final_text or "").strip()
            if parsed:
                envelope = _as_update_envelope(parsed[-1])
            else:
                envelope = ReplyEnvelope(kind="update", msg=final_text if text else update_line, info=())
        except Exception as exc:  # noqa: BLE001 - the pause must not depend on the ledger
            logger.warning(
                "budget update envelope failed session_id=%s error_type=%s",
                getattr(self, "session_id", "unavailable"),
                type(exc).__name__,
            )
        if envelope is not None:
            self._record_reply_envelopes([envelope])
        return final_text if (final_text or "").strip() else update_line

    def _pause_for_budget(self, in_progress: str) -> None:
        """Park this session as ``paused_budget`` (checkpoint + status, no model call); never raises.

        Runs after the exhausted turn persisted. Nothing resumes it automatically: the user's next
        message unparks it (the runner), and a delegated child's parent resumes it with
        ``resume_delegation``; headless wakes are refused while it is parked."""
        try:
            from scigent.runtime import park

            result = park.pause_for_budget(self.state_db, self.session_id, in_progress=in_progress)
            if result.outcome not in ("parked", "already_parked"):
                logger.warning(
                    "budget pause not applied session_id=%s outcome=%s status=%s",
                    self.session_id,
                    result.outcome,
                    result.status,
                )
        except Exception as exc:  # noqa: BLE001 - a failed pause leaves the session as it was
            logger.warning(
                "budget pause failed session_id=%s error_type=%s",
                getattr(self, "session_id", "unavailable"),
                type(exc).__name__,
            )

    def _kernel(
        self, budget: IterationBudget, *, fold_busy_messages: bool = True
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """The kernel loop. Returns (final_text, exit_reason, tool_calls_log).

        ``fold_busy_messages`` gates the HUMAN busy-mode rails — the QUEUE fold at the loop head and
        the plan §5 steer window around the worker call (SOFT-2278 step 2). ``False`` for a headless autonomous wake
        (``inject_turn`` / ``inject_child_turn``), which must narrate a finished job WITHOUT
        consuming a message the user typed for their own turn: such a turn runs under
        ``Callbacks.noop()``, so a message folded here would be persisted but never streamed, and
        ``has_pending`` would then go False so SOFT-2268's turn-end drain finds nothing to stream.
        ``interrupt`` is deliberately unaffected — it is the third ``BusyMode`` but not a fold rail,
        and stopping a turn early is correct on any turn.
        """
        tool_calls_log: list[dict[str, Any]] = []
        final_text = ""
        exit_reason = "completion"
        last_response: Any = None
        policy = self._make_continuation_policy()

        # SOFT-1795, X1: a worker provider that does not own its tool loop returns real tool_calls that
        # THIS loop dispatches through _dispatch_tools_concurrent → _invoke_tool. Build the governance
        # gate ONCE per request here (so the reviewer's per-tool dedup + revise-round state persists
        # across the loop's iterations). A provider that owns its loop gates in-provider via
        # _call_llm's can_use_tool. Cleared before returning below.
        if not self._worker_contract.owns_tool_loop:
            self._kernel_tool_gate = self._build_tool_gate()

        while budget.remaining > 0:
            if self._interrupt_requested:
                exit_reason = "interrupted_by_user"
                # SOFT-3152: this check now fires for a DELEGATED CHILD too — ``stop_registry.signal_stop``
                # latches the flag alongside the Event, which is what lets a stopped child leave its tool
                # batch instead of owing K x ``tool_dispatch_timeout_s``. A consequence worth stating,
                # because it is a real change: a cooperatively stopped child used to exit through
                # ``_delegation_stop`` below as ``cancelled``, and now exits HERE as
                # ``interrupted_by_user``. Both are members of ``_STOPPED_EXIT_REASONS``, so
                # ``classify_exit`` buckets them identically (``completed`` + ``delivered_ok=False``) and
                # nothing downstream distinguishes them. What WOULD have been lost is the marker below:
                # a stopped child with nothing to say folded up to its parent as empty text rather than
                # as visibly stopped, so it is restored here for the delegate shape only (a host that
                # interrupts itself is not "delegation stopped").
                if self._session_is_delegate and not final_text:
                    final_text = f"(delegation stopped: {exit_reason})"
                break
            # h6 (SOFT-1514): delegation seatbelts — cooperative wall-clock / cancel check, same shape
            # as the interrupt check above. Fires between turns. NOTE: the claude_code worker returns
            # no tool_calls, so a child on that (dominant) path runs ONE iteration — this is checked
            # only before that single opaque _call_llm and does NOT bound mid-child work; the real
            # cross-process leash there is delegate_child_timeout_s (the join / worker.join reap). This
            # truly bounds MULTI-TURN children + carries the cancel rail. Mid-call cut is SOFT-1368.
            # No-op on the host: the seatbelt state is all None there.
            stop = self._delegation_stop()
            if stop:
                exit_reason = stop
                if not final_text:
                    final_text = f"(delegation stopped: {stop})"
                break
            # d7 (SOFT-1361): consult the resource governor before the next iteration —
            # same shape as the interrupt check. check() runs the disk-quota backstop; a
            # breach stops-with-message (the deny reason becomes the response text) +
            # audits, never crashes the loop.
            resource_decision = self._governor.check()
            if not resource_decision.allow:
                final_text = resource_decision.reason
                exit_reason = "resource_limit"
                self._audit_resource_stop(resource_decision)
                break
            # b3 (SOFT-1330): fold mid-turn busy-mode messages into the running turn — injected as user
            # messages at the loop head, checked here alongside interrupt/delegation/governor above. A
            # STEER is written into the running worker call instead (plan §5, see ``steer``) and lands
            # here only as a queued fallback. QUEUE is a FIFO inbox drained via popleft (see _drain_pending_queue) — CPython deque append()/popleft() are
            # each individually thread-safe, so the drain never races with a concurrent queue() from the
            # request thread (no lock — honoring PR2a's "run_conversation stays single-writer via the
            # runner's ScigentGateway.lock_for" — and no iterating a shared deque, which would raise
            # "deque mutated during iteration"). A message landing mid-drain is delivered this pass or the
            # next *of a folding turn* (see fold_busy_messages below).
            #
            # A blank entry is consumed but not folded (see _fold_user_message).
            #
            # SOFT-2278 step 2: under ``fold_busy_messages=False`` (a headless wake) the messages stay
            # put for a turn the user actually initiated, and are delivered by a LATER turn — see the
            # drain-task routing in session_host/host.py.
            if fold_busy_messages:
                self._drain_pending_queue()
            self._turn_id += 1

            self._safe_prefix_barrier()
            # Plan §5: a steer arriving while this call runs is written into it (see ``steer``).
            self._open_steer_window(fold_busy_messages)
            try:
                response = self._call_worker(budget)
            except BaseException:
                self._record_delivered_steers(self._close_steer_window(), quiet=True)
                raise
            delivered_steers = self._close_steer_window()
            # An interrupt may arrive while the worker call is in flight. Re-check before accepting
            # its now-stale completion or dispatching any requested tools; Stage-3 classifier removal
            # means the worker can be the first blocking send in a turn (SOFT-3563).
            if self._interrupt_requested:
                exit_reason = "interrupted_by_user"
                self._record_delivered_steers(delivered_steers)
                self.checkpoint_completed_iteration()
                break
            # k6 (SOFT-1723): make claude_code worker tool calls visible — replay response.tool_events as
            # assistant(tool_use)+user(tool_result=stub) pairs BEFORE the final assistant-text append below,
            # so the recorded transcript no longer hides what the SDK-internal worker did. No-op on the api
            # path (tool_events is empty; the kernel already recorded the pairs it dispatched).
            self._synthesize_worker_tool_messages(response)
            # Plan §5: steers the worker read mid-call, recorded before the answer that covers them.
            self._record_delivered_steers(delivered_steers)
            final_text = response.text
            last_response = response
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "turn_id": self._turn_id,
                "content": _assemble_assistant_content(response),
            }
            if response.thinking:
                assistant_msg["thinking"] = response.thinking
                # SOFT-3071: the thought's measured span rides WITH the prose, never without it — a
                # duration is an attribute of a thought, and a bare number would project a reasoning
                # card that expands into nothing. Set only when something was actually timed; an
                # absent key is the NULL column that renders as a plain "Thought".
                if response.thinking_duration_s is not None:
                    assistant_msg["thinking_duration_s"] = response.thinking_duration_s
            if response.tool_calls:
                assistant_msg["tool_calls"] = response.tool_calls
            self._append_message(assistant_msg)

            if not response.tool_calls:
                # No tools requested → the worker thinks it's done. The ContinuationPolicy
                # decides whether to accept that (h5). v1 (goal_eval=None) always accepts.
                decision = policy.on_completion(ContinuationContext(final_text=final_text, turns_used=budget.used))
                if decision.action is ContinuationAction.ACCEPT_COMPLETION:
                    exit_reason = decision.exit_reason
                    self.checkpoint_completed_iteration()
                    # Ledger v2: the completed turn's reply envelopes drive the contract units. Runs
                    # before the end-of-turn ``_persist`` so its artifact scan sees a new open contract.
                    self._apply_reply_envelopes(response)
                    break
                # CONTINUE — dormant in v1 (goal_eval=None never returns this); THIS is the
                # seam: a future goal-eval nudges the worker to keep going toward the goal.
                self._turn_id += 1
                self._append_message({"role": "user", "turn_id": self._turn_id, "content": decision.nudge or ""})
                self.checkpoint_completed_iteration()
                continue

            # Dispatch tools concurrently (Plan 02 Task 2.13). Order of
            # tool_result blocks must match the order of tool_use blocks the
            # LLM emitted — Anthropic uses tool_use_id to pair, but keeping the
            # order also matches the streaming/UI expectation. ``zip(calls,
            # futures)`` does both: parallel execution, sequential collection.
            tool_results, batch_log = self._dispatch_tools_concurrent(response.tool_calls)
            tool_calls_log.extend(batch_log)

            # Body-bearing gate denials and successful authorized explicit loads are volatile
            # tool content. The dispatcher records their exact tool-use ids structurally; this
            # tag stays in the stored transcript only (``_append_message`` strips it from wire
            # messages) and lets compression evict the right block without prose matching.
            tool_result_message: dict[str, Any] = {
                "role": "user",
                "turn_id": self._turn_id,
                "content": tool_results,
            }
            _tool_skill_bodies = dict(getattr(self, "_last_auto_skill_loads", {}))
            if _tool_skill_bodies:
                # k6 (SOFT-1723): auto-injected overlays keep their keyed-stub metadata so
                # result eviction can make the body reloadable without parsing prose.
                tool_result_message["tool_skill_bodies"] = _tool_skill_bodies
            if self._pending_tool_result_skill_bodies:
                tool_result_message["skill_body"] = {
                    "form": "tool_result",
                    "items": list(self._pending_tool_result_skill_bodies),
                }
            self._pending_tool_result_skill_bodies = []
            self._append_message(tool_result_message)

            self.checkpoint_completed_iteration()

        else:
            # Budget hit zero while the worker was still mid-task (the loop exited without a break).
            # DECISIONS 2026-12-24 "No wrap-up": no extra model call. The turn's last update is
            # recorded and the session pauses (a park, written by run_conversation after _persist).
            decision = policy.on_exhaustion(ContinuationContext(final_text=final_text, turns_used=budget.used))
            if decision.action is ContinuationAction.PAUSE:
                final_text = self._post_budget_update(last_response, final_text, budget.used)
                self._turn_budget_paused = True
            exit_reason = decision.exit_reason

        self._log_exit(exit_reason, budget)
        # SOFT-1795: drop the per-request kernel gate so it never governs a later request with stale
        # per-turn state (the next _kernel rebuilds it). No-op when the provider owns its loop.
        self._kernel_tool_gate = None
        return final_text, exit_reason, tool_calls_log

    def _rabbit_hole_budget_policy(self, tool_name: str, args: dict[str, Any], in_turn_denials: int) -> tuple[str, str]:
        return safe_evaluate_rabbit_hole_budget(
            self.state_db,
            session_id=self.session_id,
            tool_name=tool_name,
            args=args,
            turn_id=self._turn_id,
            in_turn_denials=in_turn_denials,
            config=self.config,
        )

    def _open_asks(self) -> tuple[OpenAsk, ...] | None:
        """SOFT-3163: this session's LIVE open workstreams for the Layer-2 reviewer packet.

        ``_render_plan`` frames the reviewer with the LATEST user message alone, so a session
        running two workstreams misreports the one a call serves. This is the read half of the
        fix; the assembly is pure (:func:`~scigent.kernel.reviewer_open_asks.build_open_asks`) and
        the framing belongs to the gate. Injected as the gate's ``open_asks`` callback because
        ``ToolGate`` holds no ``state_db`` and no ``session_id``; it takes NO arguments: an open
        ask is a property of the SESSION, not of the call being graded.

        The one source is ACTIVITY: this session's own delegate children, read DIRECTLY (not
        ``background_activity``, whose merged non-delegate rows could evict every delegate row
        before this source filters). Reversed to newest-first, the order the record cap should spend
        itself on.

        **TOTAL, and never silently partial.** A read fault is NAMED to the assembler, which turns
        it into an explicit ``[unavailable]`` record rather than an absence the reviewer would read
        as "nothing open". Returns ``None`` only when there is genuinely nothing to say. This runs
        inside the reviewer path, where an escaped exception is not a missing section but an
        unreviewed allow.
        """
        unavailable: list[str] = []
        activity: Sequence[Mapping[str, Any]] = ()
        try:
            children = self.state_db.list_child_sessions(self.session_id, spawn_kind="delegate")
            activity = [{**row, "kind": "delegate"} for row in reversed(children)]
        except Exception as exc:  # noqa: BLE001 — a dead source must be named, not hidden
            logger.warning(
                "reviewer open-ask activity read failed (%s: %s); reporting activity as unavailable",
                type(exc).__name__,
                exc,
            )
            unavailable.append("activity")

        try:
            from scigent.kernel.reviewer_open_asks import build_open_asks

            # ``build_open_asks`` is documented total; the guard is the outer net for an import
            # fault and for any future edit that breaks that promise, because the alternative at
            # THIS boundary is a leak into the gate's reviewer path.
            return build_open_asks(activity=activity, unavailable=tuple(unavailable)) or None
        except Exception as exc:  # noqa: BLE001 — a leak here would become an unreviewed fail-open
            logger.warning(
                "reviewer open-ask assembly failed (%s: %s); reviewing without open asks",
                type(exc).__name__,
                exc,
            )
            return None

    def _run_reviewer(self, plan: str, tool_name: str) -> Any:
        """The Class-A entry-gate reviewer callback, shared by BOTH tool gates (SOFT-2705).

        Verdict/coercion are exactly the stateless ``review_plan_with_llm`` — this adds only VISIBILITY:
        a live "reviewer is checking this" step in the activity/thinking panel, emitted as an
        ``ActivityEvent`` (starting → done/error) around the review. The beat's ``tool_name`` is
        ``"reviewing"`` (NOT the armed tool — the reviewer is not executing it; the armed tool rides in
        ``args`` for legibility, and a distinct name avoids cross-correlating with the worker's real call
        of the same tool). It carries a synthetic per-review span id and points ``parent_session_id``
        at the nearest web-visible host so the CLI nests it as ``└─ reviewer · reviewing`` and the web
        surfaces reviews fired by delegated agents — WITHOUT minting a durable ``sessions``
        row (a review is a transient verdict, not a child session). What the reviewer *said* is already
        durably recorded in the reasoning trace via the gate's ``on_gate_dialog`` hook.

        ``user_request=""`` because the gate's ``_render_plan`` already owns the full "USER REQUEST /
        WORKER IS ABOUT TO CALL" framing baked into ``plan``. SOFT-2514: ``tool_name`` selects the
        per-tool rubric.
        """
        # Synthetic span id — a live correlation key only (no DB row). parent_session_id != None makes
        # the CLI subscriber nest it as a child step. Point a delegate's reviewer beat at the delegate's
        # parent so the parent's web observer accepts it; a root reviewer points back at the root.
        # ``span_id`` gives each concurrent review exact start/end card pairing instead of the web
        # adapter's best-effort same-tool FIFO fallback.
        review_span = uuid.uuid4().hex[:12]
        review_parent_session_id = self.parent_session_id or self.session_id
        review_args = bounded_args_json({"tool": tool_name}) if tool_name else "{}"

        def _beat(status: str) -> None:
            try:
                self._activity_emitter(
                    ActivityEvent(
                        session_id=review_span,
                        agent_id="reviewer",
                        tool_name="reviewing",
                        status=status,
                        parent_session_id=review_parent_session_id,
                        trace_id=self._trace_id,
                        span_id=review_span,
                        args=review_args,
                    )
                )
            except Exception:  # noqa: BLE001 — a render slip must never break the gate's hot path
                pass

        _beat("starting")
        status = "done"
        try:
            return review_plan_with_llm(plan, router=self.router, user_request="", tool_name=tool_name)
        except Exception:
            status = "error"
            raise
        finally:
            _beat(status)

    def publish_worker_dispatch_context(self) -> None:
        """Publish this agent's per-send ContextVars (parent context, activity emitter, trace context,
        skill-load and delegation sinks) on the CURRENT context — the values a worker-initiated MCP
        tool call reads across the ``asyncio.to_thread`` hop.

        Called by ``_call_llm`` before every worker send and (wave 2) by the fan-out child dispatch
        path (``spawn._child_dispatch_ctx``) inside the child's own Context copy, so a fan-out /
        in-host child's MCP tools see the CHILD's values exactly as a legacy child's would.
        """
        # Publish parent context for delegation BEFORE invoking the worker (SOFT-1259 / h1).
        # The worker resolves delegate_task in its own process via the in-process scigent_tools MCP
        # server, which never flows through _invoke_tool — so the kernel-direct publish there
        # doesn't cover the worker path. Setting it here (on a ContextVar) means a worker-initiated
        # delegate_task, run via the MCP handler's asyncio.to_thread, resolves the parent's session
        # + inheritable tools. Local import avoids a delegation->agent import cycle.
        from scigent.delegation.spawn import set_activity_emitter, set_parent_context, set_trace_context

        set_parent_context(
            parent_session_id=self.session_id,
            parent_tools=self.tools,
            parent_declared_tool_scope=(
                list(self._agent_manifest.tool_scope) if self._agent_manifest is not None else None
            ),
            cancel_event=self._cancel_event or self._delegation_cancel,  # h6: forward the tree's cancel
            gateway=getattr(self, "_gateway", None),  # SOFT-2464: carry the owning gateway for delegate retention
            # SOFT-2707 WU-F + nested rail: EFFECTIVE unattended = this turn's own flag OR the root's
            # inherited-from-above unattended, so a NESTED delegation escalates one level down too.
            parent_unattended=self._turn_unattended or self._delegation_unattended,
        )
        # obs0.5 (SOFT-1715): publish this agent's emitter onto the ContextVar so a worker-initiated
        # delegate_task (MCP handler → asyncio.to_thread) inherits the enclosing turn's observer.
        set_activity_emitter(self._activity_emitter)
        # obs3 (SOFT-1708) + SOFT-2095: a worker-initiated delegate_task has NO open kernel tool span
        # to nest under — the worker (claude_code SDK) runs the tool in-process via the scigent_tools MCP
        # handler, and `_audit_worker_call` only emits its span POST-HOC (Pre+Post back-to-back, closed
        # instantly). The `_active_llm_call_id` LLM span is likewise already closed by the time a child
        # spawns. So we parent the delegated child under the HOST AGENT span (keyed by trace_id, open
        # for the whole turn) — the SAME parent `_audit_worker_call` gives every worker tool span, and
        # the sinks resolve it cross-sink (SOFT-2095). This gives BOTH worker backends one coherent
        # tree: api nests the child under the (kernel-instrumented) delegate_task tool span, claude_code
        # under the host agent — no double-root on either.
        set_trace_context(trace_id=self._trace_id, parent_span_id=self._trace_id)
        # LT2-2 (SOFT-1917): publish this turn's skill-load sink so a worker load_skill (claude_code
        # native tool OR request_tool execute-on-behalf) reports its outcome back across the to_thread hop.
        set_skill_load_sink(self._on_worker_skill_load)
        # SOFT-2060: publish this turn's delegation sink so a worker-initiated delegate_task/delegate_parallel
        # reports its structured outcome (child ids, per-child ok, background id) back across the same hop,
        # BEFORE the MCP guard hides the child id in the tool result.
        set_delegation_sink(self._capture_delegation)

    def worker_dispatch_kwargs(self) -> dict[str, Any]:
        """The in-provider worker dispatch extras ``_call_llm`` threads to ``router.send`` (§6.5).

        Sent only to a provider that accepts governance handles (X1 ``WorkerContract``).

        ``registry_lookup`` (only when the capability grants the meta pair), ``on_tool_exec``,
        ``tool_cache_resolver`` and ``on_expand``. ``_call_llm`` uses this builder; the fan-out child
        path (``DispatchContext``) reuses it so both seams carry the same handles. Builds closures only;
        never runs a turn.
        """
        kw: dict[str, Any] = {}
        # T3 gate (SOFT-1528): scope the worker's find_tools/request_tool reach to this persona's
        # tool_reachable. Default ["*"] (and a None manifest) is a passthrough.
        #
        # SOFT-2400 (PCAP-2, Task 6): on an in-provider loop, find_tools/request_tool are NOT builtins —
        # they are MCP extra_tools the provider constructs (WorkerSession._with_session_wiring)
        # gated on ONE thing only: whether registry_lookup is not None. Task 5's builtin
        # allowed_tools/disallowed_tools/tools derivation cannot reach that construction at all, so
        # a persona whose profile denies the meta pair (retrieval/inert/supervised/inspector) still
        # got both tools wired if this kwarg were threaded unconditionally. Kill the pair AT THE
        # SOURCE instead of trying to deny it by name downstream (adding
        # "mcp__scigent_tools__find_tools" to disallowed_tools would not help: the MCP server would
        # still be built with the handlers attached, and the mcp__{SERVER_NAME}__<name> prefix is a
        # second place for the name to drift) — simply don't hand the provider a lookup to build
        # the meta tools from. `self._capability is None` only arises for a manifest-less,
        # policy-less construction (test-only; see the constructor's own comment on
        # ``self._capability``) and stays permissive here, matching this module's other
        # None-capability passthroughs (e.g. the kernel-loop ``grants_meta = True`` in __init__) —
        # every real production agent already has a resolved, non-None capability.
        if self._capability is None or self._capability.meta:
            kw["registry_lookup"] = self._reachable_specs
        # LT2-1 (SOFT-1916): thread the per-execution tool_exec capture as a first-class send kwarg
        # (NOT worker_extra) — _call_llm's resume-reseed retry re-passes **send_kwargs, so it survives.
        # Pass the bound method directly: it is keyword-only and every seam calls it with keywords.
        kw["on_tool_exec"] = self._capture_tool_exec
        # Worker-seam tool cache (k4 / SOFT-1721): hand the worker a RESOLVER (the bound _get_tool_cache),
        # NOT a resolved instance. The worker re-resolves the shared ProjectToolCache per tool call, so it
        # always uses the SAME live instance the kernel-direct _invoke_tool seam resolves — even if this
        # partition is LRU-evicted from the registry mid-turn (a stale pinned handle would silently write
        # into an orphaned cache while the kernel wrote into the new one → host/worker divergence; review).
        # In-provider loop only: kernel-loop tools run through _invoke_tool, which already re-resolves
        # per call. None-safe: the resolver itself returns None when the cache is disabled.
        kw["tool_cache_resolver"] = self._get_tool_cache
        # k8 (SOFT-1725): the worker's expand_tool_result hot wire — reveals one more level of one-or-more
        # stubbed tool results from this session's partition cache. Threaded like registry_lookup; the
        # claude_code provider reads extra["on_expand"] and exposes it as an internal wire. Routes through
        # the ToolCacheObserver so the drill is audited (tool_audit row) even though it's allowlisted past
        # the gate.
        # expand returns (text, ok); the worker wire feeds only the text to the provider (its span is
        # rebuilt from the internal ToolEvent in drain_worker_events, not from this return).
        # Raw keys through — expand_for_session normalizes (single-str key, None, non-str items). Iterating
        # here would shred a bare-string single key into per-char keys (a str is char-iterable).
        kw["on_expand"] = lambda keys: self._cache_obs.expand(keys or [], seam="worker")[0]
        return kw

    def headless_tool_gate(
        self, *, user_request: str, user_message_id: int | None, unattended: bool = True
    ) -> ToolGate:
        """The child's synchronous ``ToolGate`` without running a turn (wave-2 §6.5).

        Sets the per-turn fields ``run_conversation`` would set for a delegated child turn (the
        reviewer's user request, the durable user-message id, attendedness, the sticky review bypass)
        and returns the ``_build_tool_gate`` wiring — the same Layer 0 / soul / reviewer / budget
        gate the legacy child consults. Used by the fan-out gate for a Claude Code subagent child.
        """
        self._turn_user_request = user_request
        self._turn_user_message_id = user_message_id
        self._turn_unattended = unattended
        self._turn_bypass_review = self._force_bypass_review
        return self._build_tool_gate()

    def _build_tool_gate(self) -> ToolGate:
        """SOFT-1795: build the synchronous governance gate for kernel-dispatched tools.

        Used by the kernel tool loop (a provider that does not own its loop), by ``request_tool``
        escalation, and by ``headless_tool_gate`` (fan-out children). Same ``ToolGate`` (gates.py)
        the in-provider ``can_use_tool`` path uses — Layer-0 write/command sandbox, soul gate
        on CONSEQUENTIAL calls, gpt-5 reviewer on expensive calls — but consulted directly (no SDK) via
        ``decide_batch`` in ``_dispatch_tools_concurrent``. Reads the same per-turn fields the SDK gate
        does.

        F11 (SOFT-1795 review): wired with the SAME observability/UX callbacks as the in-provider
        ``build_can_use_tool`` gate (see _call_llm) — ``audit`` records EVERY verdict (allow AND deny)
        in ``tool_audit`` (so the reviewer fail-open ``reviewer:unavailable`` row and every allow is
        logged, not only denials); ``on_gate_dialog`` surfaces the reviewer red/green verdict into the
        reasoning trace (SOFT-1197). Because the gate now owns ALL auditing, _dispatch_tools_concurrent no longer
        re-audits denials (that would double-write the row and double-flip _turn_gate_red)."""
        # SOFT-2344: REACHABLE ∪ ADVERTISED, not self.tools alone. The kernel escalation seam
        # (_run_tool_on_behalf) resolves via _reachable_lookup and gates HERE, so an
        # advertised-only set let a persona whose reach exceeds its scope (scigent_host, lit_search,
        # and the manifest-less ad-hoc child) run a non-local tool with no pre-exec review.
        expensive = _expensive_lookup(self._agent_manifest, self.tools)

        # SOFT-2705: the kernel gate routes through the SAME resident-reviewer helper as the
        # in-provider gate. #1037's disable used to null the callable here; it is threaded as a
        # POLICY VALUE now — see the twin comment in ``_call_llm``.
        reviewer = self._run_reviewer

        def _on_gate_dialog(rp: Any, tool_name: str) -> None:
            capture_gate_dialog(
                self._trace_buffer,
                self._turn_id,
                f"{rp.rationale}\n\n{rp.to_user_message()}",
                verdict=rp.verdict,
                tool=tool_name,
                issues=[i.model_dump() for i in rp.issues],
                round=getattr(rp, "rounds", 1),  # SOFT-1171: revise-round number
            )

        def _audit(**kw: Any) -> None:
            # F11: the gate audits EVERY verdict here (row + §6 gate_red), but on the kernel path an
            # EXECUTED tool already emits its obs2b span from _invoke_tool — so suppress the audit's
            # span (emit_span=False) to avoid a duplicate span per allowed call. A DENIED call never
            # reaches _invoke_tool, so _dispatch_tools_concurrent emits its span at the dispatch site.
            self._audit_worker_call(emit_span=False, **kw)

        return ToolGate(
            consequential=CONSEQUENTIAL,
            write_policy=self._write_policy,  # Layer 0 (d1): per-session write/command sandbox
            reviewer=reviewer,  # Layer 2 (SOFT-1172): expensive-tool LLM review
            # #1037: process-wide Layer-2 policy, applied inside decide().
            reviewer_enabled=self.config.reviewer_enabled,
            expensive=expensive,
            user_request=self._turn_user_request,
            user_message_id=self._turn_user_message_id,
            bypass_review=self._turn_bypass_review,  # --yolo
            dry_run=self._turn_dry_run,  # f7 curator read-only fork
            max_revise_rounds=self.config.max_revise_rounds,  # SOFT-1171
            budget_policy=self._rabbit_hole_budget_policy,
            audit=_audit,  # F11: every verdict (allow + deny) → tool_audit (span suppressed; see _audit)
            on_gate_dialog=_on_gate_dialog,  # F11 (SOFT-1197): reviewer verdict → reasoning trace
            unattended=self._turn_unattended,  # SOFT-2471 Part C: severity-aware headless-wake policy
            open_asks=self._open_asks,  # SOFT-3163: the session's live open workstreams for the packet
            skill_gate=self._skill_gate,
        )

    # ---------- public entry point ----------

    def run_conversation(
        self,
        user_message: str,
        fold_prefix: str = "",
        *,
        kickoff_prefix: str = "",
        origin: TurnOrigin = "human",
        fold_busy_messages: bool = True,
        human_present_to_answer: bool | None = None,
        user_message_authorized: bool = False,
        resolved_attachment_blocks: list[dict[str, Any]] | None = None,
        cancelled: Callable[[], bool] | None = None,
        load_only: bool = False,
    ) -> ResultDict:
        """Publish this session's skill authority for the turn, then run it (SOFT-2286).

        ``fold_busy_messages`` is forwarded to :meth:`_kernel` and remains the inbound-queue and
        reviewer-attendance policy. It is deliberately separate from ``human_present_to_answer``
        (whether a human is attending, published as the context's ``headless``) and
        ``user_message_authorized`` (whether a genuine user message backs this dispatch). All three
        values are per-call because this agent is LRU-resident and outlives a turn.

        ``origin``/:data:`~scigent.kernel.gates.TurnOrigin` answers a fourth question: who authored the
        prompt text. Delegated children pass ``origin="composed"`` yet can still be attended, so it
        is not an authority substitute either.

        ``kickoff_prefix`` is a runtime-authored segment that must reach the worker and durable
        history but is not researcher-authored text. It remains separate from ``fold_prefix`` so
        display offsets never consume supervisor/background notices.

        A thin scoped wrapper around :meth:`_run_conversation_inner`. The *turn* — not the
        individual tool call — is the right lifetime for authority: everything a turn does
        (api dispatch, the claude_code worker send, ``request_tool`` escalation, the in-process
        MCP server's ``asyncio.to_thread`` hop) runs inside this block, and a ``ContextVar``
        propagates into all of them.

        Deliberately a ``with`` block rather than a bare publish beside the sibling
        ``set_skill_load_sink`` / ``set_delegation_sink`` calls. Those are overwrite-only and
        never reset, which is right for best-effort telemetry but wrong for authorization: a
        publish that is never reset leaves this session's authority readable by a later
        nominally-unpublished call in the same context — and an unreset *host* scope reads as
        authorized, which is worse than having no filter. The ``finally`` inside
        :func:`~scigent.skills.scope_sink.skill_scope_bound` also covers a turn that raises,
        e.g. the claude_code resume failure that triggers a reseed.
        """
        # The runtime context is bound here, at a deliberately COARSER scope than the per-dispatch
        # publishes that override it inside. Those are unscoped ``.set()`` calls (see
        # ``set_brief_runtime_context``), so this ``with`` is what bounds their lifetime: at turn
        # exit the binding resets to None and a tool reached outside any dispatch fails closed
        # instead of reading the last dispatch's stale turn id.
        #
        # One durable read at turn entry freezes provider/model/effort and all context-window
        # budgets. The web PATCH deliberately does not take this turn lock.
        self._snapshot_worker_runtime()
        human_present = fold_busy_messages if human_present_to_answer is None else human_present_to_answer
        with session_run_registered(self.session_id, exclusive=self._session_is_delegate):
            # Attendance and user-message authority are independent.
            #
            # Kept OUT of instance state, for the reason that docstring gives about
            # `fold_busy_messages` itself: this agent is LRU-resident and outlives the turn, so a
            # latched value would be read by any dispatch reached outside a turn — and the latched
            # value after a human turn is the PERMISSIVE one, so the leak would be fail-open on an
            # authority field. The per-dispatch republish inherits from this scoped binding instead.
            turn_context = BriefRuntimeContext(
                active_agent_id=self.active_agent_id,
                turn_id=self._turn_id,
                spawn_kind=self.spawn_kind,
                headless=not human_present,
                user_message_authorized=user_message_authorized,
            )
            with (
                skill_scope_bound(self._skill_scope),
                brief_runtime_bound(turn_context),
                # SOFT-2567: token-scope the active session for the turn. `_run_conversation_inner`
                # sets it with a bare `set_active_session_id`, which is fine for a top-level turn and
                # wrong under re-entrancy: a synchronous delegate calls `child.run_conversation` on
                # THIS thread, so without a reset the parent's remaining dispatches would resolve the
                # CHILD's session — and every session-keyed tool reads exactly that.
                active_session_scope(self.session_id),
                # Session-ledger source anchor: unbound until this turn's user row is durable (bound in
                # _run_conversation_inner), token-reset on exit so a synchronous delegate's child turn
                # never leaks its anchor into the parent's remaining dispatches.
                ledger_anchor_scope(None),
            ):
                self._turn_failure_recovery_active = True
                self._turn_failure_recovery_eligible = False
                try:
                    result = self._run_conversation_inner(
                        user_message,
                        fold_prefix,
                        kickoff_prefix=kickoff_prefix,
                        origin=origin,
                        fold_busy_messages=fold_busy_messages,
                        resolved_attachment_blocks=resolved_attachment_blocks,
                        cancelled=cancelled,
                        load_only=load_only,
                    )
                    return result
                except Exception as exc:
                    if self._turn_failure_recovery_eligible:
                        self._recover_turn_failure(exc)
                    raise
                finally:
                    self._turn_failure_recovery_active = False
                    _end_code_dev_turn(self.session_id)

    def _run_conversation_inner(
        self,
        user_message: str,
        fold_prefix: str = "",
        *,
        kickoff_prefix: str = "",
        origin: TurnOrigin = "human",
        fold_busy_messages: bool = True,
        resolved_attachment_blocks: list[dict[str, Any]] | None = None,
        cancelled: Callable[[], bool] | None = None,
        load_only: bool = False,
    ) -> ResultDict:
        """Single-turn-or-multi-turn-tool-loop conversation.

        Call :meth:`run_conversation` instead — it publishes the turn's skill authority.

        For an interactive REPL, call this once per user message; the kernel
        manages its own internal multi-step tool loop within that call.

        ``fold_prefix`` (SOFT-2370, supersedes the SOFT-1514 ``gate_text`` seam): the machine
        narration BLOCK — a ``[supervisor: …]`` notice or a finished background child's result — that
        the host must relay this turn. It is kept in a SEPARATE channel from ``user_message`` (the
        genuine user text, or ``""`` on a machine-only wake) and is NEVER concatenated into it upstream.
        The kernel composes them once, forward-only, ahead of the user's words. Security rationale: the
        block is DATA, not the user's plan, and may legitimately quote ``_BAD_PATTERNS`` prose (e.g. an
        analyst synthesis discussing "single-cell wilcoxon"). Because ``soul_check`` and the Stage-3
        classifier read only the clean ``user_message``, machine text can neither false-``gate_red`` the
        turn nor skew the intent label — and nothing has to reverse-parse a concatenated buffer to
        recover the human part (the old cut-and-restore could drop a CAS-stamped fold on a slash turn).
        Defaults to ``""`` — children, tests, and any non-folded turn behave exactly as before.

        ``kickoff_prefix`` precedes ``fold_prefix`` on the worker wire. Its trailing separator is
        part of the value so persistence can calculate the exact hidden display boundary without
        parsing directive prose.

        ``origin`` (SOFT-2479) is the complementary axis: ``fold_prefix`` carries the machine block in
        its own lane, ``origin`` decides WHETHER the gate judges at all. They are not interchangeable —
        a separate lane never helped ``delegation/spawn.py`` or ``bg_review.py``, whose ENTIRE message is machine-
        composed and legitimately quotes the rules. Only the exact value ``"composed"`` skips the
        gate: an un-annotated caller, and equally a mistyped or unrecognised one, keeps the strict
        gate. See the call-site table in ``gates.py``.
        """
        # Each user message starts a fresh turn: clear any stale interrupt so a prior
        # interrupt() (e.g. an LRU-eviction signal) can't brick every subsequent turn
        # with an instant "interrupted_by_user" exit (SOFT-1367). The single-in-flight-
        # turn assumption holds for today's synchronous gateway; concurrent busy-mode
        # interrupt semantics are SOFT-1330.
        self._interrupt_requested = False
        if cancelled is not None and cancelled():
            # Force may have landed after the gateway admitted this turn but before kernel entry.
            # Restore cancellation immediately after the per-turn reset and before any user,
            # persistence, policy, model, or tool side effect.
            self._interrupt_requested = True
            self.last_fold_disposition = "dropped"
            self._turn_fold_pending = False
            return ResultDict(
                session_id=self.session_id,
                text="",
                iterations_used=0,
                cost_usd=0.0,
                exit_reason="interrupted_by_user",
            )
        # h6 (SOFT-1514): a FRESH cancel Event per turn (not .clear()). A background child from a prior
        # turn keeps its own Event reference (only set if THAT turn was interrupted); this turn's
        # interrupt/clear can't disturb it, and a stale set can't bleed into this turn.
        self._delegation_cancel = threading.Event()
        # step 9: reset per-message failure-attribution state (skills loaded + gate-red flag).
        self._turn_loaded_skills = set()
        self._turn_gate_red = False
        self._turn_review_escalations = []  # SOFT-2518: terminal-blocking reviewer outcomes this turn
        self._turn_stop_reason = None
        self._turn_output_tokens = None
        self._turn_max_tokens = None
        self._turn_budget_paused = False
        self._turn_memory_context = ""
        self._turn_autonomy_context = ""
        self._turn_ask_idx = -1
        self._turn_ask_turn_id = 0
        self._turn_user_message_id = None  # SOFT-2802: set by _persist_and_ack once this turn's row is durable
        # SOFT-2835 A3a: set directly from the param -- already resolved, immutable for the
        # turn, no per-send recomputation needed. A turn
        # called with no attachments must not see a PRIOR turn's stashed value.
        self._turn_resolved_attachment_blocks = resolved_attachment_blocks
        # b3 (SOFT-1330): advance the run generation so a pending async close from a prior run can
        # detect it's been superseded (see _do_close). Bumped alongside the other per-turn resets,
        # before the early returns below, so every new run — even one that early-outs — marks a generation.
        self._run_generation += 1
        # SOFT-2609: reset the per-turn fold disposition FIRST — gateway agents are reused, and a
        # stale "durable" from the previous turn would let the gateway stamp an event this turn
        # never delivered (see the class attribute for the contract).
        self.last_fold_disposition = "dropped"
        self._turn_fold_pending = bool(kickoff_prefix.strip() or fold_prefix.strip())

        # obs1 (SOFT-1706): mint this request's trace root. One trace_id spans the whole
        # run_conversation (across the kernel loop's turns) so every LLM + tool span of
        # the request shares it; a fresh id per request keeps it transient (never carried
        # across requests, never persisted). "" when no telemetry sink is registered
        # (mint-only-when-consumed, like call_id) → telemetry-disabled path unchanged.
        # obs3 (SOFT-1708): a DELEGATED child inherits its parent's trace_id (set across the
        # delegation hop) instead of minting — its spans then nest in the parent's trace tree.
        self._trace_id = self._inherited_trace_id or self.router._instrument.new_trace_id()
        self._active_llm_call_id = ""

        # SOFT-2471 Part C: is anyone WATCHING this turn? Set at the TOP, before any early return —
        # ``fold_busy_messages`` is a param (no ``intent`` dependency), so unlike the other per-turn
        # flags this one is derivable immediately, and setting it here means it is ALWAYS fresh for
        # whichever branch runs (and can never leak a prior warm-agent wake's value into a later
        # human turn). ``False`` is reserved for machine wake rails.
        # Deriving from callbacks instead (an earlier ``is_noop`` seam) was UNSAFE: headless callers
        # and delegated children also build ``Callbacks.noop()`` while a human IS present. Threaded
        # into both gate construction sites.
        self._turn_unattended = not fold_busy_messages

        # SOFT-2370: a machine-only wake (inject_turn / inject_child_turn) arrives with
        # user_message="" but a non-empty machine prefix and MUST still run so the host narrates
        # the block. Only a turn with neither user text nor either machine channel is truly empty.
        if not user_message.strip() and not kickoff_prefix.strip() and not fold_prefix.strip():
            return ResultDict(session_id=self.session_id, text="(empty input)", iterations_used=0, cost_usd=0.0)

        # Bind the session_id into a contextvar so MCP-dispatched tool calls
        # (web_fetch, linear_file_issue, memory, the code sandbox) can recover the
        # active session without the worker LLM passing it explicitly.
        set_active_session_id(self.session_id)

        # SOFT-2479: the entry gate judges a human REQUEST. `soul_check` is polarity-blind, so it
        # cannot tell text that FORBIDS a banned practice from text that asks for one — fine for a
        # user's ask, wrong for a machine-composed brief, which is mostly prose quoting the rules.
        # A correct specialist brief saying "single-cell Wilcoxon ... is forbidden" died
        # gate_red at 0 iterations because of it (host session cf2389ab).
        #
        # The test is `== "composed"`, NOT `!= "human"`, and the direction is the safety property:
        # one value opts out and every other STRING gets the strict gate — omitted, or mistyped as
        # "Human" / "compose". `TurnOrigin` is a type alias, so nothing rejects a bad string at
        # runtime; written the other way round, a typo at a call site would silently disable the
        # gate, which is the failure a gate must never have.
        #
        # It is equality, not identity: were `TurnOrigin` ever promoted to a `StrEnum`, a member
        # valued "composed" would keep skipping, which is what you want from that migration. Do
        # not "harden" this to `type(origin) is str` — that would silently start gating composed
        # turns strictly and reintroduce the very bug above.
        #
        # What a composed turn loses here it does not lose downstream, but be exact about how much
        # that is: Layer 0 reads the raw Bash command and Layer 1 the rendered CONSEQUENTIAL args.
        # Both read launchers and arguments, NOT bytes written earlier and executed later. See the
        # call-site table in gates.py, and SOFT-2480 for the reach of the execution gates.
        gate = GateResult(verdict="green", issues=[]) if origin == "composed" else soul_check(user_message)
        if not gate.passed:
            # SOFT-2668. The verdict above is CORRECT and unchanged — what was broken is that a
            # refused turn left no trace anywhere. It returned before the user row was ever
            # appended, so `_persist_and_ack` never fired (no `session.input.consumed` ⇒ the web
            # client dropped its optimistic bubble) and nothing was written to `messages`. The web
            # adapter's post-turn tail read then returned the PREVIOUS turn's rows, so it published
            # this turn's refusal under the previous ASSISTANT row's item id and re-committed the
            # bubble under the previous USER row's id — both of which the frontend dedupes against
            # rows it already holds. Net effect for the user: their message vanished and no reply
            # arrived. A refusal that is invisible is indistinguishable from a dropped message.
            #
            # So a refused turn is now a REAL turn: its own turn id, the user's words persisted and
            # acked through the same helpers the worker path uses, and the refusal persisted as the
            # turn's assistant reply. The gate still runs BEFORE intent dispatch, so this path
            # remains LLM-free (tests/test_gate_red_refused_turn.py::test_refused_turn_still_makes_no_llm_call).
            #
            # The turn id is bumped HERE rather than at the shared site below because this branch
            # returns before it — the two are mutually exclusive, and a persisted row needs a turn
            # id that is this turn's, not the previous turn's. No agent span is open yet at this
            # point (obs2a opens it below), so there is nothing for `_close_agent_span` to close on
            # this exit — the "closed on every exit path" invariant holds vacuously here, as it did
            # before this change.
            self._turn_id += 1
            refusal = "Refused: " + "; ".join(gate.issues)
            self._persist_refused_turn(user_message, refusal)
            return ResultDict(
                session_id=self.session_id,
                text=refusal,
                iterations_used=0,
                cost_usd=0.0,
                exit_reason="gate_red",
                gate_result=gate,
            )

        # obs2a/SOFT-1868: open the per-turn AGENT span before deterministic intent dispatch so every
        # later LLM + tool span, all keyed by self._trace_id, nests under one agent→[llm, tool, …]
        # tree instead of surfacing as its own top-level trace. The turn_id is bumped HERE so early
        # deterministic dispatch returns and the worker's per-iteration spans share one range (nesting
        # is by trace_id, not turn_id). Guarded on has_sinks + a real trace_id (both "" when telemetry
        # is off), so the disabled path allocates + emits nothing. Closed on EVERY exit via
        # _close_agent_span: the early-return branches call it, and the outer try/finally below closes
        # it on both the normal path and any setup-region exception — so no path leaks an open span.
        # input_text carries the user message → root input_data (redacted, capture-gated), and
        # fold_prefix carries this turn's machine narration in its OWN field (SOFT-2605) so the
        # sinks can render it distinctly instead of labelling it role="user". Both are EGRESS
        # ONLY — no gate or dispatcher reads a span back, so unlike user_message neither is part
        # of the SOFT-2370 clean channel; soul_check (below) and dispatch both read user_message.
        # Note the genuine egress delta: on a worker-running turn these bytes already leave via
        # LLMPreSpan.messages (worker_prompt is fold-prefixed); the new content is on the
        # non-worker early returns, where no LLM span carries the block at all.
        self._turn_id += 1
        # SOFT-2842: a fresh turn owns the live-span index for this session — prune anything an
        # earlier turn left open. A tool abandoned by ``_dispatch_tools_concurrent``'s dispatch bound
        # keeps running on its own thread (SOFT-1368: it cannot be cancelled) and a wedged one never
        # emits its terminal beat, so without this the orphan entry would be re-stamped
        # ``in_progress`` by every later turn's cold mount — a spinner nothing can resolve. Bounds any
        # leak to ONE turn; the per-entry ``turn_id`` stamp (above) then makes the within-turn case
        # decidable. Best-effort: an in-memory dict pop must never break the turn.
        try:
            live_span_index.begin_turn(self.session_id, self._turn_id)
        except Exception:  # noqa: BLE001 — live-index bookkeeping is a side channel
            pass
        self._turn_audited_tools = []
        # SOFT-1918 (LT2-3): a chat case is a RANGE of turn_ids — this entry bump is the case's
        # first turn_id; ``_kernel`` advances it per worker iteration. Capture the low
        # bound here and stamp every ResultDict below with [_turn_lo .. current] so the live-test harness
        # can attribute tool/cost rows to THIS case's range, not the whole shared session. (SOFT-1978:
        # per-case cost is no longer snapshotted here — the report derives it from cost_ledger at report
        # time via session_cost_usd_for_turns; the session-close embed now rides turn_id=None so it is
        # excluded from every range, removing the reason the snapshot existed.)
        _turn_lo = self._turn_id

        def _turn_range_fields() -> dict[str, Any]:
            return {
                "turn_id_start": _turn_lo,
                "turn_id_end": self._turn_id,
            }

        inst = self.router._instrument
        _emit_agent_span = inst.has_sinks and bool(self._trace_id)
        _agent_span_closed = False

        def _close_agent_span(
            *, output_text: str | None = None, iterations_used: int = 0, exit_reason: str | None = None
        ) -> None:
            nonlocal _agent_span_closed
            if _emit_agent_span and not _agent_span_closed:
                _agent_span_closed = True
                inst.emit(
                    AgentPostSpan(
                        call_id=self._trace_id,
                        session_id=self.session_id,
                        turn_id=self._turn_id,
                        trace_id=self._trace_id,
                        # obs (SOFT-2095): carries the delegation parent (None on the host root) for
                        # span-model symmetry with the Pre span; _finish keys on call_id, so it is the
                        # Pre span's parent_span_id that drives the DD/OTel cross-sink nesting.
                        parent_span_id=self._delegation_parent_span_id or None,
                        iterations_used=iterations_used,
                        exit_reason=exit_reason,
                        output_text=output_text,
                    )
                )

        if _emit_agent_span:
            inst.emit(
                AgentPreSpan(
                    call_id=self._trace_id,
                    session_id=self.session_id,
                    turn_id=self._turn_id,
                    trace_id=self._trace_id,
                    # obs (SOFT-2095): a delegated child's agent span is NOT a root — it nests under the
                    # parent's delegate_task span. This backend-neutral parent_span_id (set by obs3 on a
                    # delegated child, None on the host) is what the DD/OTel sinks resolve CROSS-SINK to
                    # nest the child agent under delegate_task; None keeps the host root byte-identical.
                    parent_span_id=self._delegation_parent_span_id or None,
                    input_text=user_message,
                    # SOFT-2605: machine narration rides its OWN span field, never merged into
                    # input_text — a machine-only wake carries user_message="" and would otherwise
                    # trace with no input while the worker received the whole block. Kept separate
                    # for the SOFT-2370 reason: the sinks label input_text role="user", and machine
                    # text is not something the user said.
                    fold_prefix=kickoff_prefix + fold_prefix,
                )
            )
            # obs (SOFT-2095/F3): this child's agent span has now LATCHED its parent (the host's
            # delegate_task span, kept open across the async hop). Release that span promptly — its parent
            # link is immutable, so closing it now gives it a ~dispatch duration instead of the child's whole
            # run. One-shot; None on the host + sync children. The bg-thread finally is an idempotent fallback.
            if self._delegation_span_closer is not None:
                self._delegation_span_closer()

        try:
            # Deterministic slash/flag dispatch. Ordinary free text is always chat and
            # therefore adds no hidden router call before the worker send (SOFT-3563).
            intent = dispatch(
                user_message,
                # SOFT-2286 (B4): the gateway builds known_skills ONCE, role-filtered, and hands
                # the same set object to every session — so it cannot carry per-persona scope and
                # must be narrowed here, at use. Intersection (not replacement) keeps the
                # gateway's role filter authoritative; slash_tokens returns a fresh set, so the
                # shared object is never mutated.
                known_skills=self._known_skills & self._skill_scope.slash_tokens(index=self._skills_index()),
                known_agents=self._known_agents,
            )

            # The Brainstorm chrome command installs one durable manual without beginning a
            # model turn.
            if load_only:
                if (
                    origin != "human"
                    or fold_prefix
                    or intent.label != "command"
                    or intent.skill != "brainstorm"
                    or user_message != "/brainstorm"
                ):
                    _close_agent_span(exit_reason="skill_load_only_refused")
                    return ResultDict(
                        session_id=self.session_id,
                        text="Brainstorm is unavailable",
                        iterations_used=0,
                        cost_usd=0.0,
                        exit_reason="skill_load_only_refused",
                        intent_label=intent.label,
                        **_turn_range_fields(),
                    )
                if "brainstorm" in self._loaded_skills:
                    _close_agent_span(exit_reason="skill_already_loaded")
                    return ResultDict(
                        session_id=self.session_id,
                        text="",
                        iterations_used=0,
                        cost_usd=0.0,
                        exit_reason="skill_already_loaded",
                        intent_label=intent.label,
                        suppress_output=True,
                        **_turn_range_fields(),
                    )
                index = self._skills_index()
                entry = self._skill_scope.resolve_slash("brainstorm", index=index)
                if entry is None or entry.name != "brainstorm":
                    _close_agent_span(exit_reason="skill_load_only_refused")
                    return ResultDict(
                        session_id=self.session_id,
                        text="Brainstorm is unavailable",
                        iterations_used=0,
                        cost_usd=0.0,
                        exit_reason="skill_load_only_refused",
                        intent_label=intent.label,
                        **_turn_range_fields(),
                    )
                body = index.load_body_for(entry)
                prefix = f"## Loaded skill: brainstorm\n\n{body}"
                content = f"{prefix}\n\n"
                offset = len(content)
                self._append_message(
                    {
                        "role": "user",
                        "turn_id": self._turn_id,
                        "content": content,
                        "content_offset": offset,
                        "skill_body": {"name": "brainstorm", "prompt_start": str(offset)},
                    }
                )
                self._loaded_skills.add(entry.name)
                self._record_turn_skill(entry)
                self._capture_skill_load(name=entry.name, root=entry.root, source="command")
                acknowledgement = "Brainstorm enabled"
                self._append_message({"role": "assistant", "turn_id": self._turn_id, "content": acknowledgement})
                self._persist()
                self._flush_turn_skill_loads()
                _close_agent_span(
                    output_text=acknowledgement,
                    iterations_used=0,
                    exit_reason="skill_load_only",
                )
                return ResultDict(
                    session_id=self.session_id,
                    text=acknowledgement,
                    iterations_used=0,
                    cost_usd=0.0,
                    exit_reason="skill_load_only",
                    intent_label=intent.label,
                    **_turn_range_fields(),
                )

            # command + agent => explicit stub; full activation is SOFT-1196. Never silent.
            if intent.label == "command" and intent.agent:
                _close_agent_span(exit_reason="command_stub")
                # SOFT-2370: a stub turn implies a human typed /agent (machine-only wakes carry no
                # slash). But a folded event could still be pending on that same human turn — the
                # stub returns without running the worker, so narrate the block here rather than
                # silently drop the fold. SOFT-2609: delivery-by-display — the gateway stamps
                # AFTER this return on the "narrated" disposition and never re-queues it
                # (narrate XOR re-queue).
                return ResultDict(
                    session_id=self.session_id,
                    text=self._narrate_fold(fold_prefix, f"Agent activation pending (SOFT-1196): /{intent.agent}"),
                    iterations_used=0,
                    cost_usd=0.0,
                    exit_reason="command_stub",
                    intent_label=intent.label,
                    **_turn_range_fields(),
                )

            # campaign (classified) => suggest the explicit launcher; never auto-launch
            # (SOFT-1280). launch_campaign is autonomous + cost-capped, so it stays an
            # explicit user action rather than something free text silently triggers.
            if intent.label == "campaign":
                _close_agent_span(exit_reason="campaign_suggest")
                # SOFT-2370: prepend any folded machine block (mirrors the command_stub branch).
                # SOFT-2609: the stamp now fires AFTER the turn, on this branch's "narrated"
                # disposition — delivery-by-display, stamped, never re-queued. campaign is
                # has no free-text producer, so this is defence-in-depth, but
                # the invariant "delivered ⇒ then stamped, narrate XOR re-queue" holds on every
                # branch.
                return ResultDict(
                    session_id=self.session_id,
                    text=self._narrate_fold(
                        fold_prefix,
                        "This looks like a campaign — an autonomous, cost-capped, "
                        "multi-iteration run. Launch it explicitly with `/campaign <brief>` "
                        "when you're ready, or tell me more and we'll shape it first.",
                    ),
                    iterations_used=0,
                    cost_usd=0.0,
                    exit_reason="campaign_suggest",
                    intent_label=intent.label,
                    **_turn_range_fields(),
                )

            # Resolve the worker prompt + an optional one-turn skill body.
            skill_body: str | None = None
            skill_name: str | None = None
            # ``@ledger:<id>`` references (human turns only): the referenced nodes (+ budgeted subtrees)
            # ride as a HIDDEN prefix of the user content — after the intent/skill prefix and the kickoff
            # segment, before the fold block — so they persist on the row, survive compaction, reach both
            # backends, and the bubble stays clean (``content_offset`` below covers them).
            ledger_ref_prefix = self._ledger_ref_prefix(user_message) if origin == "human" else ""
            worker_prefix = kickoff_prefix + ledger_ref_prefix + fold_prefix
            if intent.label == "command" and intent.skill:
                idx = self._skills_index()
                # SOFT-2286 (B3): resolve through the session's authority, not the global index.
                # This path injects a skill BODY without ever calling load_skill, so it needs the
                # same filter; resolve_slash also matches within the in-scope set, so a
                # higher-precedence out-of-scope entry cannot win the token.
                entry = self._skill_scope.resolve_slash(intent.skill, index=idx)
                if entry is not None:
                    try:
                        skill_body = idx.load_body_for(entry)
                        skill_name = entry.name
                        self._record_turn_skill(entry)  # step 9: attribute this turn's load
                        # LT2-2 (SOFT-1917): per-turn skill_load trace (all roots incl. bundled).
                        self._capture_skill_load(name=entry.name, root=entry.root, source="command")
                    except KeyError:
                        skill_body = None
                # SOFT-2370: fold_prefix is a uniform PREFIX of worker_prompt in EVERY branch —
                # including this /slash path. The old code cut the block out on slash turns and
                # relied on restore-later, which could drop a CAS-stamped fold; prefixing here means
                # the machine block is always narrated to the worker regardless of turn shape.
                worker_prompt = worker_prefix + (intent.args or "")
            else:
                # chat / unknown built-in command: drop the literal --yolo token
                # from the USER's text — the same rule AND the same input the dispatcher parsed,
                # so a flag a human typed never reaches the worker.
                worker_prompt, _ = strip_yolo(user_message)
                # SOFT-2605 scope note on SOFT-2370: fold_prefix is deliberately NOT stripped.
                # Machine narration is relayed VERBATIM — editing a "--yolo" out of a supervisor /
                # background block would silently alter text the user is meant to read, and
                # stripping the block on its own would additionally eat its trailing "\n\n" (via
                # strip_yolo's .strip()), breaking the \n\n chunk grammar the web transcript's
                # split_agent_notice peel depends on. A "--yolo" quoted inside a block is therefore
                # prose to the worker, not a control token: --yolo is interpreted ONLY by dispatch()
                # over the clean user_message, and _turn_effort / _turn_bypass_review derive from
                # intent.yolo below. Nothing downstream re-parses worker_prompt for flags. Pinned by
                # tests/test_fold_prefix_channel.py::test_fold_yolo_is_relayed_but_never_consumed.
                # NOTE the scope: this says machine text cannot escalate THROUGH THE FOLD CHANNEL.
                # It is not a global claim — a delegate's parent-composed task_brief IS user_message
                # and Stage 2 does parse it (SOFT-2621).
                worker_prompt = worker_prefix + worker_prompt  # SOFT-2370: blocks are a uniform prefix

            if not worker_prompt.strip() and skill_body is None:
                _close_agent_span(exit_reason="empty_input")
                return ResultDict(
                    session_id=self.session_id,
                    text="(empty input)",
                    iterations_used=0,
                    cost_usd=0.0,
                    intent_label=intent.label,
                    **_turn_range_fields(),
                )

            # --yolo => max worker effort for THIS turn only (per-call override; never
            # mutates the shared frozen config.role_effort). Reset every turn.
            self._turn_effort = _YOLO_WORKER_EFFORT if intent.yolo else None
            # SOFT-1172: the reviewer (Layer 2 of the can_use_tool gate) judges the
            # worker's expensive calls against the turn's request. worker_prompt is the
            # string the worker actually receives — yolo-stripped in its USER-authored half
            # only; a "--yolo" quoted inside a folded machine block is relayed verbatim and
            # never interpreted (SOFT-2605, see the scope note above). /yolo bypasses review,
            # as does _force_bypass_review — the sticky autonomous flag (SOFT-1487 PR4) set
            # by autonomous forks (no human to answer a plan dialog).
            self._turn_user_request = worker_prompt
            self._turn_bypass_review = intent.yolo or self._force_bypass_review
            # SOFT-2471 Part C: ``self._turn_unattended`` (the severity-aware headless-wake reviewer
            # policy) is set at the TOP of this method — before any early return — because it depends
            # only on ``fold_busy_messages``, not on ``intent``. See the note there.
            # The hypothesis lane is the loaded hypothesis_pipeline skill — reached via
            # the slash /hypothesis path (label="command") OR a dormant classified
            # "hypothesis" label (forced/test-only since SOFT-3041). Gate provenance
            # capture on this flag.
            self._turn_is_hypothesis = skill_name == "hypothesis_pipeline"

            # Compose the per-turn injection into the user message itself instead of
            # swapping it through L8 of the system prompt. Two reasons:
            #   1. The system prompt stays byte-identical across turns, so its cache
            #      breakpoint survives — no invalidate/rebuild per skill load.
            #   2. The body persists naturally in the transcript on the user message
            #      it was injected on. Dedupe by skill name so a later turn that
            #      loads the same skill doesn't re-pay the body's tokens.
            turn_prefix: str | None = None
            injected_skill: str | None = None
            if skill_body is not None and skill_name not in self._loaded_skills:
                turn_prefix = f"## Loaded skill: {skill_name}\n\n{skill_body}"
                injected_skill = skill_name
                self._loaded_skills.add(skill_name)

            # Always include the "\n\n" separator when there's a turn prefix — even when
            # worker_prompt is empty — so ``prompt_start = len(turn_prefix) + 2`` remains the
            # exact skill-eviction boundary. It intentionally points at the kickoff segment when
            # one exists; the independent display offset below advances past that segment.
            user_content = f"{turn_prefix}\n\n{worker_prompt}" if turn_prefix else worker_prompt

            # turn_id + _turn_audited_tools were reset above (before the agent span opened, SOFT-1868) so
            # the whole initial dispatch shares one turn_id; the user message just reads it.
            user_msg: dict[str, Any] = {
                "role": "user",
                "turn_id": self._turn_id,
                "content": user_content,
                # Exact edge text, before intent/skill injections and any content offset.
                "ingress_text": user_message,
            }
            # These are deliberately two boundaries. Skill eviction removes only the optional
            # turn prefix; display canonicalization additionally hides the exact kickoff segment
            # while leaving any following supervisor/background fold visible for notice peeling.
            prompt_offset = len(turn_prefix) + 2 if turn_prefix else None
            content_offset = (prompt_offset or 0) + len(kickoff_prefix) + len(ledger_ref_prefix)
            if content_offset:
                user_msg["content_offset"] = content_offset
            # Tag skill-body messages so compression.maybe_compress can evict the prefix
            # when nearing the budget — bodies average ~2.5K tokens (largest ~5.5K),
            # so stripping older bodies preserves more transcript than lossy mid-
            # summarisation would. ``prompt_start`` is the index where the user's
            # ask begins in ``content`` (just past the ``\n\n`` separator);
            # eviction = ``content[prompt_start:]``. A skill body may be much larger
            # and per-turn, so NOT tagged — no eviction win.
            if injected_skill is not None:
                user_msg["skill_body"] = {"name": injected_skill, "prompt_start": str(prompt_offset)}
            self._append_message(user_msg)

            # Preflight compression — if the transcript is already heavy, summarise
            # the middle BEFORE the LLM call so we don't waste a round-trip on a
            # 400 / context-overflow error.
            compression.maybe_compress(self)

            # Persist + ack the initial user message NOW (SOFT-1776). Placed AFTER compression so it does not
            # move this turn's prompt into the already-flushed region compression rewrites; at this point the
            # initial user row is the sole unflushed tail element, so it flushes as a single durable row.
            # The id anchors this turn's ledger writes (``_bind_ledger_anchor``).
            self._turn_user_message_id = self._persist_and_ack()
            self._bind_ledger_anchor(self._turn_user_message_id)

            # Task 1.12: prefetch query-relevant memory ONCE per turn (not per tool
            # call). Captured AFTER compression so the index points at the surviving
            # user-ask message; the tool loop only appends, so the index stays valid.
            # Wire-only injection happens in _api_messages — _messages stays clean.
            self._turn_memory_context = prefetch(
                worker_prompt,
                state_db=self.state_db,
                user_id_int=self.profile.user_id_int,
                project_id_int=self.profile.project_id_int,
            )
            # Throttling plan §C: the effective autonomy mode, read once per turn (persisted outside
            # SCIGENT_HOME, inherited down the delegation chain), overlaid wire-only like the above.
            self._turn_autonomy_context = self._autonomy_turn_overlay()
            # SOFT-2570: capture the overlay TARGET unconditionally — every wire-only overlay
            # shares it, independently of whether the memory prefetch returned anything. Captured HERE, after ``maybe_compress`` above, for the reason the
            # comment on the prefetch already gives: compression can replace the message list and
            # shift the preserved tail, so an index taken before it would point at the wrong
            # message — and ``_api_messages``' sanity check would then silently drop BOTH overlays.
            self._turn_ask_idx = len(self._messages) - 1
            self._turn_ask_turn_id = self._messages[-1].get("turn_id", 0)

            # Delegated children get a tighter budget via _child_iteration_cap.
            cap = getattr(self, "_child_iteration_cap", None) or self.config.max_iterations
            budget = IterationBudget(int(cap))

            # obs2a/SOFT-1868: the per-turn AGENT span was opened before intent dispatch (above). Close
            # it here in a finally so an interrupt/exception can't leak it, carrying the turn's final
            # text as root output_data (redacted + capture-gated in the
            # sink). Secondary calls (compression/prefetch/bg_review) still carry no trace_id, so they
            # stay out of this tree by construction — not children.
            try:
                final_text, exit_reason, tool_log = self._kernel(budget, fold_busy_messages=fold_busy_messages)
            finally:
                _close_agent_span(
                    output_text=locals().get("final_text"),
                    iterations_used=budget.used,
                    exit_reason=locals().get("exit_reason"),
                )
        finally:
            # Safety net: the setup region above (_append_message, maybe_compress,
            # _persist_and_ack, prefetch, skill-load) can raise AFTER the AgentPreSpan
            # opened. Idempotent — the inner finally + early returns already closed it on
            # their paths; this only fires on an unhandled setup exception so the
            # eviction-protected root span can't leak in the shared daemon sink (SOFT-1868).
            _close_agent_span(exit_reason=locals().get("exit_reason"))

        # Hypothesis-lane provenance (SOFT-1195 + feasibility): parse this turn's
        # worker output for the stage markers and persist them as plan traces. Soft
        # by design — a missing marker simply captures nothing (we encourage, not
        # enforce). Gate-dialog traces are written inline by the
        # _call_llm hooks; these two are the feasibility + committed-plan artifacts.
        if self._turn_is_hypothesis:
            markers = parse_hypothesis_markers(final_text)
            if markers.feasibility_verdict or markers.feasibility_text:
                capture_plan(
                    self._trace_buffer,
                    self._turn_id,
                    markers.feasibility_text or "",
                    phase="feasibility",
                    verdict=markers.feasibility_verdict,
                    skill="hypothesis_pipeline",
                )
            if markers.plan_text:
                capture_plan(
                    self._trace_buffer,
                    self._turn_id,
                    markers.plan_text,
                    phase="plan",
                    skill="hypothesis_pipeline",
                )

        result = ResultDict(
            session_id=self.session_id,
            text=final_text,
            iterations_used=budget.used,
            cost_usd=self.state_db.session_cost_usd(self.session_id),
            tool_calls=tool_log,
            exit_reason=exit_reason,
            intent_label=intent.label,
            tools_used=list(
                dict.fromkeys(n for n in (self._turn_audited_tools + [c.get("name", "") for c in tool_log]) if n)
            ),
            stop_reason=self._turn_stop_reason,
            output_tokens=self._turn_output_tokens,
            max_tokens=self._turn_max_tokens,
            # SOFT-2518: carry out any terminal-blocking reviewer outcomes so an unattended wake's
            # _deliver can escalate them (empty on the common path). Copied, not aliased — the list is
            # reset per turn, so handing out the live reference would let the next turn mutate a
            # returned result.
            review_escalations=list(self._turn_review_escalations),
            # Snapshot the per-case range + cost HERE (pre-_persist, pre session-teardown) — LT2-3.
            **_turn_range_fields(),
        )

        self._persist()

        # DECISIONS 2026-12-24 "No wrap-up": the budget is a soft checkpoint, so an exhausted turn
        # parks its session once the transcript is durable (checkpoint + ``paused_budget``).
        if self._turn_budget_paused:
            self._pause_for_budget(final_text)

        # step 9: attribute this message's skill loads (load_count++, failure_count++ if a
        # gate went red). After _kernel ran, regardless of exit_reason — the turn executed.
        self._flush_turn_skill_loads()

        # bg_review runs AFTER the main loop has persisted. It's best-effort —
        # never blocks the response, never fails the conversation. Child Minds
        # disable this (their findings flow up via the parent).
        if self.bg_review_enabled and exit_reason == "completion":
            self._spawn_bg_review()

        return result

    # ---------- COMPRESSION ----------

    def _evict_old_skill_bodies(self) -> int:
        """Strip skill-body prefixes from all tagged user messages except the most recent.

        Skill bodies are the largest single injection in the transcript
        (~2.5-5.5K tokens each). When the kernel nears the compression budget,
        evicting older bodies is preferable to lossy mid-transcript summarisation:
        the user prompt that followed the body is preserved verbatim (sliced from
        ``content`` at the stored ``prompt_start`` index), the active skill (the
        most recently tagged body) stays loaded, and the worker can re-load an
        evicted body via the ``load_skill`` tool if it needs the instructions
        back. Returns the number of bodies evicted.

        Each evicted ordinary skill's name is also discarded from
        ``self._loaded_skills`` so the dedup guard in ``run_conversation`` is
        reconciled with the transcript: once a body is gone, re-resolving that
        skill can re-inject it. Prompt-embedded names remain loaded because their
        body is still present in the cached system prefix. The active
        (most-recent) transcript skill is also left in the set — its body is
        untouched.
        """
        tagged = [i for i, m in enumerate(self._messages) if m.get("skill_body")]
        if len(tagged) <= 1:
            return 0
        evicted = 0
        for i in tagged[:-1]:
            msg = self._messages[i]
            meta = msg.pop("skill_body", None)
            if not isinstance(meta, dict):
                continue
            if meta.get("form") == "tool_result":
                raw_items = meta.get("items")
                items = raw_items if isinstance(raw_items, list) else []
                by_tool_use_id = {
                    item.get("tool_use_id"): item.get("name")
                    for item in items
                    if isinstance(item, dict)
                    and isinstance(item.get("tool_use_id"), str)
                    and isinstance(item.get("name"), str)
                }
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                replaced = 0
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    name = by_tool_use_id.get(block.get("tool_use_id"))
                    if name is None:
                        continue
                    # SOFT-3395 (silent parallel delivery): this tag has TWO producers and they need
                    # opposite treatment, which is why the shape is tested rather than assumed:
                    #
                    #  * a GATE-DELIVERED manual is a framed suffix on a real tool result — blanket
                    #    replacement would evict the executed tool's output along with the body;
                    #  * an explicit ``load_skill`` result IS the raw body, unframed, whole-block —
                    #    stripping a frame that is not there is a no-op that leaves the body in
                    #    context, GROWS the block by the breadcrumb, and still re-arms the gate below,
                    #    so the same manual is delivered again on top of one that never left.
                    #
                    # Removing a frame is therefore the test for "the remainder is real tool output".
                    note = f"(skill body for `{name}` evicted to free context — call load_skill if needed again)"
                    current = block.get("content")
                    if isinstance(current, str):
                        remainder = strip_skill_manuals(current)
                        framed = remainder != current
                        block["content"] = f"{remainder}\n\n{note}" if (framed and remainder) else note
                    elif isinstance(current, list):
                        kept = [
                            b
                            for b in current
                            if not (
                                isinstance(b, dict)
                                and b.get("type") == "text"
                                and SKILL_MANUAL_OPEN in str(b.get("text", ""))
                            )
                        ]
                        # Same rule as the string branch: if no framed block was dropped, the whole
                        # block list was the body, so replace it rather than annotating it.
                        block["content"] = (
                            [*kept, {"type": "text", "text": note}] if len(kept) != len(current) else note
                        )
                    else:
                        block["content"] = note
                    if name not in self._embedded_skill_names:
                        self._skill_gate.evict(name)
                    replaced += 1
                evicted += replaced
                continue
            # Reconcile transcript dedupe: an evicted ordinary body becomes
            # reloadable, while a prompt-embedded body remains present in the
            # cached system prefix and therefore remains permanently loaded.
            name = meta.get("name")
            if name not in self._embedded_skill_names:
                self._skill_gate.evict(name)
            content = msg.get("content", "")
            prompt_start = meta.get("prompt_start")
            recovered = (
                content[int(prompt_start) :] if isinstance(content, str) and isinstance(prompt_start, str | int) else ""
            )
            evicted_marker = (
                f"(skill body for `{meta.get('name')}` evicted to free context — call load_skill if needed again)"
            )
            new_content = f"{evicted_marker}\n\n{recovered}" if recovered.strip() else evicted_marker
            msg["content"] = new_content
            evicted += 1
        if evicted:
            self._reconcile_loaded_skills_from_messages()
            # In-place content edit (no splice) → re-derive the wire mirror + token estimate from _messages.
            self._resync_derived()
        return evicted

    def _release_tool_result_skill_body(self, msg: dict[str, Any], tool_use_id: str) -> None:
        """Drop one ``skill_body`` tool_result item whose block content is going away, and re-arm it.

        Kept structural (tool_use_id keyed) rather than prose-matched, for the same reason the tag
        exists at all: ``_reconcile_loaded_skills_from_messages`` rebuilds ``_loaded_skills`` from
        these tags, so a tag that outlives its body pins the name loaded against nothing.
        """
        meta = msg.get("skill_body")
        if not isinstance(meta, dict) or meta.get("form") != "tool_result":
            return
        raw_items = meta.get("items")
        if not isinstance(raw_items, list):
            return
        remaining: list[Any] = []
        for item in raw_items:
            if isinstance(item, dict) and item.get("tool_use_id") == tool_use_id:
                name = item.get("name")
                if isinstance(name, str) and name not in self._embedded_skill_names:
                    self._skill_gate.evict(name)
                continue
            remaining.append(item)
        if remaining:
            meta["items"] = remaining
        else:
            msg.pop("skill_body", None)

    def _evict_tool_result_stubs(self, *, keep_recent: int = 6) -> int:
        """k6 (SOFT-1723): strip aged tool-result STUBS to a key-bearing breadcrumb IN PLACE.

        Mirrors :meth:`_evict_old_skill_bodies` — a deterministic, non-LLM compaction pass run at the
        compression boundary before the lossy summary path. A keyed stub is recognized straight from the
        recorded content: :func:`~scigent.tool_cache.parse_served_key` pulls the key out of the
        ``[tool_result key=<k>]`` sentinel that ``render_top_stub`` (k4) already embedded — the seam's own
        output is the single source of truth, so there is no side metadata and no key re-derivation. Each
        such block's ``content`` is replaced by a breadcrumb ``[tool_result evicted — <name>, key=<key>]``
        (name resolved from the paired ``tool_use`` block). The message + block structure are KEPT —
        deleting the a/u pair would break the role alternation / tool pairing ``compress_middle`` relies on —
        and the breadcrumb retains the ``key`` so ``expand_tool_result(key)`` can still re-reveal the result
        (subject to cache TTL). The breadcrumb has no ``[tool_result key=`` sentinel, so a re-run is
        idempotent (it won't re-match an already-evicted block).

        Only KEYED stubs are touched. The ``expand_tool_result`` wire's promoted output (its distinct
        ``-------- tool_result key=… --------`` form) and volatile / raw results carry no sentinel → the
        parse misses → they survive and feed the compression delta (transcript hygiene: promoted expand
        content is exempt).

        ``keep_recent`` protects the live tail: stubs in the last ``keep_recent`` messages (the window the
        worker is still reasoning over this turn) are left intact; only older stubs are evicted. Returns the
        number of stub blocks evicted.
        """
        # tool_use_id -> tool name, for the breadcrumb (the served stub content carries the key, not the
        # name — the name lives on the paired assistant tool_use block).
        names: dict[str, str] = {}
        for m in self._messages:
            if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
                continue
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    names[b.get("id", "")] = b.get("name", "")
        cutoff = len(self._messages) - keep_recent
        evicted = 0
        for i, msg in enumerate(self._messages):
            if i >= cutoff:
                break  # the remainder sits in the protected live tail
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                body = block.get("content")
                if not isinstance(body, str):
                    continue
                key = parse_served_key(body)
                if key is None:
                    continue  # not a keyed stub (promoted expand / volatile / raw) — leave it
                name = names.get(block.get("tool_use_id"), "") or "tool"
                # In-place block edit is safe: each agent owns its own message structure (fork_session deep-
                # copies the transcript, so a forked peer's blocks are never aliased to ours).
                block["content"] = f"[tool_result evicted — {name}, key={key}]"
                tool_skill_bodies = msg.get("tool_skill_bodies")
                if isinstance(tool_skill_bodies, dict):
                    tool_skill_bodies.pop(block.get("tool_use_id", ""), None)
                    if not tool_skill_bodies:
                        msg.pop("tool_skill_bodies", None)
                # SOFT-3395 (silent parallel delivery): a governed call now EXECUTES, so its cached
                # result is a keyed stub — reachable here for the first time — carrying its manual as
                # a suffix. Dropping the stub drops the manual, so the ``skill_body`` tag must go with
                # it; leaving the tag behind would keep the name loaded forever against a body that no
                # longer exists in the transcript, and the gate would never re-offer it.
                self._release_tool_result_skill_body(msg, block.get("tool_use_id", ""))
                evicted += 1
        if evicted:
            self._reconcile_loaded_skills_from_messages()
            # In-place content edit (no splice) → re-derive the wire mirror + token estimate from _messages.
            self._resync_derived()
        return evicted

    # ---------- BG_REVIEW ----------

    def _spawn_bg_review(self) -> None:
        """Best-effort post-turn review: skill synthesis (every ``skill_synth_interval``-th
        completion — f6, SOFT-1324) + curator consolidation (f7). Findings and facts
        extraction moved to compression.maybe_compress (compression boundary) and close()
        (session end)."""

        # f6: every Nth completion, propose a reusable skill as a draft (created_by=agent,
        # status:draft — hidden until a human skill_promote's it). Opus 'curator' role.
        self._bg_review_completions += 1
        interval = self.config.skill_synth_interval
        if interval > 0 and self._bg_review_completions % interval == 0:
            try:
                from scigent.kernel.bg_review import synthesize_skill

                synthesize_skill(
                    router=self.router,
                    config=self.config,
                    user_id=self.profile.user_id,
                    project_id=self.profile.project_id,
                    messages=self._messages,
                )
            except Exception:  # noqa: BLE001 — synthesis is fire-and-forget
                # Debug breadcrumb so a silently-disabled synthesis path (e.g. a future
                # signature drift) is diagnosable — it never affects the user turn.
                logger.debug("bg_review skill synthesis failed", exc_info=True)

        # f7 (SOFT-1325): the no-daemon consolidation trigger. Every completed host turn we
        # ask the per-project scheduler if a 7-day-cadence pass is due; if so, run the curator
        # ALWAYS read-only (apply=False — the host turn never auto-applies; a human applies via
        # `scigent skills curator run --apply`). Best-effort: wrapped so a failure leaves only a
        # debug breadcrumb and never affects the user turn. Host-only by virtue of living in
        # _spawn_bg_review (children set bg_review_enabled=False, so they never reach here).
        try:
            from scigent.skills import curator, curator_schedule

            if curator_schedule.should_run_now(config=self.config, project_id=self.profile.project_id):
                curator.run_consolidation_pass(
                    config=self.config,
                    user_id=self.profile.user_id,
                    project_id=self.profile.project_id,
                    host_session_id=self.session_id,
                    apply=False,
                )
        except Exception:  # noqa: BLE001 — the curator trigger is fire-and-forget
            logger.debug("bg_review curator consolidation pass failed", exc_info=True)

    # ---------- close ----------

    def close(self, *, blocking: bool = False) -> None:
        """Session-end hook: run _do_close (extraction + end_session).

        Default is fire-and-forget on a daemon thread, so callers — _on_evict,
        gateway.close_session, CLI exit — needn't manage threads. ``blocking=True`` runs
        _do_close inline and waits: a daemon close-thread is killed at process exit, so the
        process-exit sweep (gateway.close_all) needs the work to finish before the process
        dies — otherwise abandoned fork branches never get their context/tags written.
        """
        # b3 (SOFT-1330): stamp the ending run's generation so an async _do_close can detect being
        # superseded by a newer run before it clobbers the session (see _do_close's guard).
        gen = self._run_generation
        if blocking:
            self._do_close(generation=gen)
        else:
            t = threading.Thread(target=lambda: self._do_close(generation=gen), daemon=True, name="ScigentSessionClose")
            self.state_db.register_bg(t)  # awaited by close_all's flush_background (covers evicted-session closes)
            t.start()

    def _do_close(self, generation: int | None = None) -> None:
        """Run the session-end checkpoint over the live region, then stamp ended.

        ``generation`` (b3, SOFT-1330): the run generation captured when close() spawned this. If a
        newer run has since advanced ``_run_generation``, this close is stale — a later run now owns the
        session — so it bows out entirely rather than clobbering the newer run's state (checkpoints +
        end_session). Both close() paths pass a concrete generation; the process-exit blocking sweep
        (``close_all``) therefore relies on the guard *equality* still holding (no newer run starts at
        exit), not on bypassing it. ``generation=None`` is the unguarded path for a bare ``_do_close()``
        call (no production caller today) — it always writes.

        j8 path 1 + lazy RAW-transcript checkpoint (session end), two best-effort writes:

        1. Mine findings + facts (durable memory) from the LIVE region (``_messages[boundary:]``, NOT
           the already-extracted loaded layer) via ``extract_checkpoint_payload(summarize=False)`` and
           write them. No LLM summary (the raw row below captures context verbatim), so no context row.
        2. ``append_raw_checkpoint``: stores the live region VERBATIM (JSON-lines, no LLM). When a
           self-loaded reconstituted RAW is still pending (``_first_raw_idx``), reach back over it
           so its un-summarised content carries forward. ``append_raw_checkpoint``'s at-most-1
           splice supersedes any prior raw row (the defer-delete from a fallback compress is
           fulfilled here on the close path).

        Fully async at normal session end (daemon thread spawned by close()); the process-exit
        sweep runs it inline via close(blocking=True). Best-effort — errors are logged + swallowed;
        end_session is always attempted. Child agents (bg_review_enabled=False) skip both writes and
        just end_session, as before.
        """
        if generation is not None and generation != self._run_generation:
            # A newer run has superseded this close — it now owns the session. Bow out rather than
            # clobber its state (b3, SOFT-1330). Loud, not silent: a skipped close means deferred writes.
            logger.warning(
                "close superseded for %s (gen %s != current %s) — skipping stale checkpoint/end",
                self.session_id,
                generation,
                self._run_generation,
            )
            return
        # SOFT-2436: sweep residual QUEUE entries directly into transcript rows before continuing close.
        # The rows intentionally bypass the live message list and therefore do not enter this close's
        # RAW/extraction window. Deliberately AFTER the generation guard — a stale close does not own the
        # session, and the newer run's loop head will drain the very same deque.
        self._sweep_pending_queue_on_close()
        if self.bg_review_enabled and self._messages:
            boundary = self._context_boundary_idx
            # Mine findings/facts (durable memory) from the UN-EXTRACTED tail [_last_extract_idx:] — a
            # prior /checkpoint or compression may already have mined part of the live region, so we never
            # re-run the extractor over it. summarize=False: close captures context verbatim via the raw
            # row below, not an LLM summary. Advancing the cursor keeps a no-op close from re-extracting.
            close_tags: str | None = None
            close_sentences: list[str] = []
            if len(self._messages) > self._last_extract_idx:
                old_tags, old_pct, new_pct = self._reconcile_inputs()
                close_tags, close_sentences = self._flush_memory(
                    self._messages[self._last_extract_idx :],
                    old_tags=old_tags,
                    old_coverage_pct=old_pct,
                    new_coverage_pct=new_pct,
                )
                # SOFT-1833 funnel: advancing the extraction cursor keeps a no-op close from re-extracting.
                # Under _checkpoint_lock — a lingering leave-flush checkpoint daemon's re-fire commits geometry
                # under the same lock, so close's commit can't interleave with it and tear the cursors.
                with self._checkpoint_lock:
                    self._commit_context(
                        self._messages,
                        boundary=self._context_boundary_idx,
                        last_extract=len(self._messages),
                        last_flushed=self._last_flushed_db_idx,
                        last_protocol_safe=self._protocol_safe_cursor(),
                        first_raw=self._first_raw_idx,
                    )
            rid: int | None = None
            try:
                # RAW context: store the live region verbatim (NO LLM summary). Reach back over a
                # self-loaded reconstituted RAW so its un-summarised content carries forward.
                raw_start = min(boundary, self._first_raw_idx) if self._first_raw_idx is not None else boundary
                raw_window = self._messages[raw_start:]
                if raw_window:
                    rid = self.state_db.append_raw_checkpoint(
                        self.session_id, _serialize_messages_jsonl(raw_window), tags=close_tags
                    )
            except Exception:  # noqa: BLE001 — best-effort, but the RAW row is the durable resume source:
                # a failure means this session won't reload its context, so surface it (not silent debug).
                logger.warning(
                    "close append_raw_checkpoint failed for %s — session context not persisted",
                    self.session_id,
                    exc_info=True,
                )
            # emb2 (SOFT-1730): embed the sentences the RAW tip ACTUALLY landed with — read via
            # get_context_tags so a carry-forward row (close_tags=None) is embedded, not skipped.
            # OUTSIDE the durable-write try: embed_and_store owns its own best-effort try/except and a
            # bounded (timeout=5s) call, so a slow/failed embed can't delay the durable path or be
            # mislabeled as a RAW-write failure.
            if rid is not None:
                embed_and_store(
                    router=self.router,
                    state_db=self.state_db,
                    context_id=rid,
                    session_id=self.session_id,
                    # SOFT-1978: the session-teardown embed is a session-level artifact, not part of any user
                    # turn's compute — file it under the NULL-turn convention (session_cost_usd_for_turns
                    # sums turn_id BETWEEN lo AND hi, so a NULL turn is excluded from every per-case range)
                    # rather than onto the last live turn, where it would inflate the last case's report cost.
                    # The session-cumulative session_cost_usd (turn-agnostic) still counts it.
                    turn_id=None,
                    sentences=close_sentences,
                )
            # SOFT-1833 funnel: consume the one-shot reach-back marker (the RAW tip above is now durable).
            # Under _checkpoint_lock (see above) so a racing leave-flush re-fire can't tear the commit.
            with self._checkpoint_lock:
                self._commit_context(
                    self._messages,
                    boundary=self._context_boundary_idx,
                    last_extract=self._last_extract_idx,
                    last_flushed=self._last_flushed_db_idx,
                    last_protocol_safe=self._protocol_safe_cursor(),
                    first_raw=None,
                )
        # k5 (SOFT-1722): flush+reconcile this session's (user, project) tool-result cache before it
        # goes cold. In the ALWAYS-run part (NOT gated by bg_review): the tool cache is partition-scoped
        # and independent of memory mining, so BOTH host and worker sessions must flush their partition.
        # flush_project_cache is lookup-only + a no-op when the partition isn't resident, so a session
        # that never touched a tool costs effectively nothing. Best-effort — never breaks close.
        try:
            flush_project_cache(self.profile.user_id, self.profile.project_id, state_db=self.state_db)
        except Exception:  # noqa: BLE001
            logger.debug("tool-cache flush on close failed for %s", self.session_id, exc_info=True)
        # SOFT-3289: do NOT stamp the row ended if a NEWER agent is already serving this session.
        # The old evicted agent's daemon close can reach here while the replacement constructs under
        # `run_turn`'s `lock_for`; the daemon itself holds no `lock_for`. A close that checks after
        # `_insert` sees the replacement and skips this write. A close that stamps during construction
        # is healed by the cold branch's post-insert `resume_session`. The residual is the microsecond
        # window where this check returns false immediately before `_insert` completes and this write
        # can land after the post-insert heal, plus a process crash between `_insert` and that heal.
        # The generation guard at the top cannot see any of these schedules: it compares one object's
        # counter, and the replacement is a different object that never touches it. Checked HERE
        # rather than at the top because the supersede can happen DURING the extract; the memory writes
        # above are additive mining of the region this object held and are harmless if they land late,
        # whereas a stale end stamp is a lie.
        gateway = getattr(self, "_gateway", None)
        superseded = False
        if gateway is not None:
            try:
                superseded = bool(gateway.is_superseded(self.session_id, self))
            except Exception:  # noqa: BLE001 — a residency lookup must never break teardown
                logger.debug("close residency check failed for %s", self.session_id, exc_info=True)
        if superseded:
            logger.info(
                "close: skipping end_session for %s — a newer agent is serving it (stale close)",
                self.session_id,
            )
        else:
            try:
                self.state_db.end_session(self.session_id)
            except Exception:  # noqa: BLE001
                logger.debug("close end_session failed for %s", self.session_id, exc_info=True)
        # j12 (SOFT-1597): opt-in vault push. No-op unless config.vault_path is set; internally
        # best-effort (warns + swallows), but guarded here too so it can never affect close. Runs
        # after end_session so the note reflects final state.
        try:
            from scigent.state.vault import export_session_to_vault

            export_session_to_vault(self.state_db, self.session_id, vault_path=self.config.vault_path)
        except Exception:  # noqa: BLE001
            logger.debug("vault export call failed for %s", self.session_id, exc_info=True)

    # ---------- checkpoint ----------

    def _flush_memory(
        self,
        messages: list[dict[str, Any]],
        *,
        old_tags: str | None = None,
        old_coverage_pct: float | None = None,
        new_coverage_pct: float | None = None,
    ) -> tuple[str | None, list[str]]:
        """Mine findings/facts (durable memory) from ``messages`` and write them — no LLM summary, no
        context row (``write_checkpoint`` with ``compact_context`` omitted persists only the memory).
        Shared by ``_do_close`` and ``checkpoint``. RETURNS ``(tags, sentences)``: the reconciled keyword
        string to ride onto the RAW tip, and the descriptive sentences to embed. The ``old_tags`` /
        ``old_coverage_pct`` / ``new_coverage_pct`` kwargs feed the summarize=False tag reconciliation in
        ``extract_checkpoint_payload``. Best-effort: returns ``(None, [])`` on the empty-``messages`` guard
        or extraction failure (errors logged and swallowed)."""
        # The synthetic session-ledger pair is never mined (it is ledger state, not conversation).
        messages = [m for m in messages if not compression.is_ledger_message(m)]
        if not messages:
            return None, []
        try:
            from scigent.kernel.bg_review import extract_checkpoint_payload

            payload = extract_checkpoint_payload(
                router=self.router,
                messages=messages,
                summarize=False,
                old_tags=old_tags,
                old_coverage_pct=old_coverage_pct,
                new_coverage_pct=new_coverage_pct,
            )
            if payload["findings"] or payload["facts"]:
                self.state_db.write_checkpoint(
                    session_id=self.session_id,
                    user_id_int=self.profile.user_id_int,
                    project_id_int=self.profile.project_id_int,
                    findings=payload["findings"],
                    facts=payload["facts"],
                )
            return payload["tags"], payload.get("sentences", [])
        except (TypeError, KeyError):
            # CONTRACT DRIFT: the extractor's payload/fact-dict shape no longer matches what the writer
            # (write_checkpoint -> get_or_create_project_memory) or this method's payload access accepts —
            # e.g. a fact-dict key the writer dropped (the tags/trust TypeError, SOFT-2090). This is a
            # programming error, not a transient LLM failure. Still swallowed so teardown/checkpoint never
            # breaks, but surfaced at WARNING with a distinct message: the previous blanket debug log let
            # exactly this drift hide while memory silently stopped persisting (review #7).
            logger.warning(
                "checkpoint memory extraction failed for %s — likely extractor/writer contract drift "
                "(payload/fact-dict shape mismatch); no memory written this boundary",
                self.session_id,
                exc_info=True,
            )
            return None, []
        except Exception:  # noqa: BLE001
            # TRANSIENT / environmental: the extraction LLM call timed out, the router/provider was
            # unavailable, a 5xx, etc. Expected and degradable — skip this boundary, mine again at the
            # next. Escalated debug->WARNING so a run that never mines memory doesn't fail silently.
            logger.warning(
                "checkpoint memory extraction hit a transient error for %s — skipping this boundary",
                self.session_id,
                exc_info=True,
            )
            return None, []

    def _reconcile_inputs(self) -> tuple[str | None, float, float]:
        """Read the ``(old_tags, old_coverage_pct, new_coverage_pct)`` reconciliation inputs threaded into
        ``_flush_memory`` at BOTH lifecycle boundaries — session end (:meth:`_do_close`) and the
        ``/new`` / ``/switch`` leave-flush (:meth:`_flush_checkpoint_raw` via :meth:`checkpoint`).

        Review HIGH #4 fix: the leave-flush previously called ``_flush_memory`` with NO reconciliation
        inputs, so the whole delta-tags / coverage-scaled-sentences behaviour — the point of this PR —
        was bypassed at every boundary except close. Factored into one helper so the two paths can't
        drift apart again.

        ``old_tags`` is the union of the session's current context-chain tags, joined into the
        whitespace-separated lowercase string the extractor expects (``get_session_context_tags`` returns
        a sorted ``list[str]``; the reconciliation prompt takes a ``str | None``). Fully guarded: a read
        failure NEVER aborts the flush / close / REPL — it degrades to the ``(None, 0.0, 0.0)`` default
        and logs at warning."""
        try:
            tag_list = self.state_db.get_session_context_tags(self.session_id)
            old_tags = " ".join(tag_list) if tag_list else None
            old_pct, new_pct = self._coverage_pcts()
            return old_tags, old_pct, new_pct
        except Exception:  # noqa: BLE001 — reconciliation reads must never skip the flush / end_session
            logger.warning(
                "reconciliation-input reads failed for %s — proceeding with defaults",
                self.session_id,
                exc_info=True,
            )
            return None, 0.0, 0.0

    @property
    def _extracted_tokens(self) -> int:
        """Token size of the already-extracted PREFIX ``_messages[:_last_extract_idx]``.

        Review P0 #2 fix: this was previously read as a plain field that was NEVER assigned, so every
        read raised ``AttributeError`` — swallowed by the ``_coverage_pcts`` prologue guard, collapsing
        the whole coverage-scaled-sentences / reconciled-tags feature to the ``(0.0, 0.0)`` default.
        Deriving it from ``_last_extract_idx`` (the single source of truth for the extraction cursor,
        maintained here AND in ``compression.py`` at every cursor move) makes it impossible to leave
        unsynced: any code that moves the cursor moves this value with it, and no read can ever hit an
        uninitialized field. Computed on demand — but ``_coverage_pcts`` (its only caller) runs only at
        the close / checkpoint lifecycle boundaries, never per-append, so the ``estimate_tokens`` walk
        over the (window-bounded) prefix is not on any hot path."""
        idx = min(self._last_extract_idx, len(self._messages))
        return estimate_tokens(self._messages[:idx]) if idx > 0 else 0

    def _coverage_pcts(self) -> tuple[float, float]:
        """(old_pct, new_pct): fraction of the context window represented by the already-extracted
        prefix and the new tail (``_messages[_last_extract_idx:]``). Weakly-proportional weights for the
        summarize=False tag reconciliation.

        ``old`` is the extracted-prefix size (``_extracted_tokens``, derived from ``_last_extract_idx``);
        ``new`` is what has been added since. Both are clamped to ``[0, 1]``: the extracted prefix can
        exceed the window across compressions (the prefix is re-tokenised, not the folded summary), which
        would otherwise feed a nonsense >1.0 signal into the reconciliation prompt."""
        window = max(1, self._active_context_budget_tokens)
        old = self._extracted_tokens
        new = max(0, self._messages_tokens - old)
        return min(1.0, old / window), min(1.0, new / window)

    def _flush_checkpoint_raw(
        self,
        memory_snapshot: list[dict[str, Any]],
        raw_window: list[dict[str, Any]],
        *,
        old_tags: str | None = None,
        old_coverage_pct: float | None = None,
        new_coverage_pct: float | None = None,
    ) -> None:
        """Flush durable MEMORY + a RAW context tip from :meth:`checkpoint`. Runs synchronously
        (``blocking=True``) or on the fire-and-forget daemon thread.

        1. Mine findings/facts (durable memory) from ``memory_snapshot`` via :meth:`_flush_memory`
           (summarize=False) and write them — no LLM summary, no context row (the raw row below is the
           durable context checkpoint).
        2. ``append_raw_checkpoint``: store ``raw_window`` VERBATIM (JSON-lines, is_raw=1). At-most-1 raw
           per session (it splices any prior raw first), so this becomes the durable tip until the next
           compression supersedes it (the atomic splice in ``write_checkpoint`` when ``supersede_raw=True``).

        The ``old_tags`` / ``old_coverage_pct`` / ``new_coverage_pct`` reconciliation inputs are READ BY
        THE CALLER (:meth:`checkpoint`) before the cursor bump / thread spawn and passed in, so the delta-
        tags / coverage-scaled-sentences behaviour fires at the ``/new`` / ``/switch`` leave-flush too —
        not only at close (review HIGH #4). They're threaded straight into ``_flush_memory``, exactly as
        :meth:`_do_close` does.

        Best-effort: the two writes are independent — one failing does not skip the other. The RAW write
        is the durable context source, so a failure is surfaced at warning (mirrors :meth:`_do_close`).
        """
        # Memory extraction first (independent best-effort): _flush_memory swallows its own errors and
        # returns the extractor's tags + sentences so they ride onto the RAW tip / embedding below.
        tags, sentences = (
            self._flush_memory(
                memory_snapshot,
                old_tags=old_tags,
                old_coverage_pct=old_coverage_pct,
                new_coverage_pct=new_coverage_pct,
            )
            if memory_snapshot
            else (None, [])
        )
        # RAW context: store the live region verbatim (NO LLM summary). The at-most-1 splice supersedes
        # any prior raw row atomically. This is the durable resume source — surface a failure (warning),
        # though resume still falls back to the transcript table.
        if raw_window:
            rid: int | None = None
            try:
                rid = self.state_db.append_raw_checkpoint(
                    self.session_id, _serialize_messages_jsonl(raw_window), tags=tags
                )
            except Exception:  # noqa: BLE001 — best-effort RAW write (mirrors _do_close)
                logger.warning(
                    "checkpoint append_raw_checkpoint failed for %s — session context not persisted",
                    self.session_id,
                    exc_info=True,
                )
            # emb2 (SOFT-1730): embed the descriptive sentences from the extractor payload, OUTSIDE the
            # durable-write try — see _do_close for the rationale.
            if rid is not None:
                embed_and_store(
                    router=self.router,
                    state_db=self.state_db,
                    context_id=rid,
                    session_id=self.session_id,
                    turn_id=self._turn_id,
                    sentences=sentences,
                )

    def _run_checkpoint_flush(
        self,
        memory_snapshot: list[dict[str, Any]],
        raw_window: list[dict[str, Any]],
        *,
        old_tags: str | None = None,
        old_coverage_pct: float | None = None,
        new_coverage_pct: float | None = None,
    ) -> None:
        """Run one checkpoint flush, then release the single-in-flight gate (SOFT-1833 coalesce).

        A leave-flush request that arrived while this one ran was SKIPPED — it returned without advancing
        ``_last_extract_idx``, so its tail is still un-mined. We do NOT re-fire it here: doing so was a
        SECOND, ungated re-entry into ``checkpoint()`` on this daemon thread that bypassed the gateway's
        ``is_running`` guard (SOFT-1833 C1/C2 review) — it could tear a concurrent load/carry geometry
        commit and race compression's RAW writer out of order. Dropping it is lossless: the deferred tail
        ``_messages[_last_extract_idx:]`` is recaptured by the NEXT idle-leave ``checkpoint()`` or by
        ``close()`` (via ``_on_evict`` / ``close_all`` / ``close_session``), all of which mine that same
        tail. So a deferred checkpoint tail is caught at the next leave/close, never lost."""
        # SOFT-1833 review (wedged-flush, consciously accepted): the single-in-flight gate is cleared ONLY
        # in this finally, so a flush that never returns would pause all future leave-flushes for this agent.
        # Accepted because the flush body is bounded in practice — the router LLM/extract call carries a
        # timeout, and append_raw_checkpoint (DB write) + embed_and_store (timeout=5s) are bounded — so the
        # finally reliably runs. And even a pathological unbounded hang degrades ONLY best-effort leave-flush
        # mining for this one agent: core turn durability (transcript via _persist) is independent, and the
        # next process boot's rehydrate + embed-backfill recover the findings/RAW tip. A watchdog/timeout
        # would trade this for reintroducing overlapping flushes (the recoverable tip-regression the coalesce
        # exists to avoid), so it isn't worth it for a pathological trigger.
        try:
            self._flush_checkpoint_raw(
                memory_snapshot,
                raw_window,
                old_tags=old_tags,
                old_coverage_pct=old_coverage_pct,
                new_coverage_pct=new_coverage_pct,
            )
        finally:
            with self._checkpoint_lock:
                self._checkpoint_in_flight = False

    def checkpoint(self, *, blocking: bool = False) -> None:
        """Flush durable MEMORY (findings/facts) AND a RAW context tip from the live region WITHOUT ending
        the session — the ``/switch`` · ``/new`` leave-flush hook (the standalone ``/checkpoint`` command
        was removed; ``ScigentGateway._flush_outgoing`` is the sole caller, and only on an idle session).

        Unlike :meth:`close`, the session stays live/resumable. In ADDITION to mining memory
        (findings/facts), this now ALSO writes a RAW context tip for the snapshotted live region and sets
        ``_first_raw_idx`` so the NEXT compression atomically SUPERSEDES that RAW (replaces it with the
        summary) instead of leaving it as a stale interior node. This mirrors the self-load path
        (:meth:`load_session_context`), where a reconstituted RAW is marked via ``_first_raw_idx``. The
        marker is one-shot: consumed when ``delete_raw=True`` in :func:`compression.maybe_compress`, which
        splices the raw ATOMICALLY in the same transaction as the summary INSERT. A same-session resume
        rehydrates from the transcript table; the RAW tip is the durable checkpoint/context-chain backstop
        (and closes the compress-then-crash-before-close durability gap).

        Mines only the UN-EXTRACTED tail [_last_extract_idx:] and snapshots it synchronously so a later
        turn can't race the (default async) extraction. The RAW window reaches back over a pending
        checkpoint-/self-loaded RAW (``_first_raw_idx``) so its un-summarised content carries forward,
        exactly as :meth:`_do_close` does. No-op for child agents (``bg_review_enabled=False``) and when
        nothing new has been added since the last extraction (the ``_last_extract_idx`` cursor) — so a
        repeated leave-flush, or /exit right after one, doesn't re-run the extractor or re-write the RAW.

        Fire-and-forget on a daemon thread by default (keeps the prompt snappy); ``blocking=True`` runs
        inline (tests / a future process-exit caller)."""
        if not self.bg_review_enabled:
            return  # child agents never checkpoint — cheap, lock-free bail (no compression races them)
        # SOFT-1833: take the per-agent checkpoint lock for the ENTIRE in-memory critical section — the
        # early-return recheck, both window snapshots, the reconciliation reads (which walk _messages via
        # _coverage_pcts), and the two cursor advances — so a concurrent maybe_compress() splice of
        # agent._messages can't interleave between the snapshot and the cursor bump (tearing the read or
        # leaving the cursors pointing past a rewritten list). The lock does NOT extend over the durable
        # write / async thread launch below (see the release before _flush_checkpoint_raw) — that would
        # serialize the whole flush and defeat the async design; only the list read + cursor mutation are
        # protected. The early-return guard is re-checked INSIDE the lock: a compression that ran between
        # the outer check and lock acquisition may have moved _last_extract_idx up to len(_messages),
        # leaving nothing new to mine.
        with self._checkpoint_lock:
            if len(self._messages) <= self._last_extract_idx:
                return  # nothing new to mine since the last extraction (possibly a racing compression)
            # SOFT-1833 single-in-flight coalesce: if a checkpoint flush is already running, DON'T spawn a
            # second (out-of-order completion would let its older/prefix RAW window clobber the newer tip).
            # SKIP this request and return WITHOUT advancing the cursor — the un-mined tail [_last_extract_idx:]
            # is left intact and recaptured by the NEXT idle-leave checkpoint or by close()/_on_evict/close_all
            # (all mine that same tail), so deferring is lossless. We do NOT re-fire on completion: that was a
            # second, ungated re-entry into checkpoint() on a daemon thread that bypassed the gateway is_running
            # guard and could race a load/carry geometry commit + compression's RAW writer (SOFT-1833 C1/C2).
            if self._checkpoint_in_flight:
                return
            boundary = self._context_boundary_idx
            # raw_start: where the durable RAW window begins. Mirrors _do_close — reach back over a pending
            # self-loaded / prior-checkpoint RAW (_first_raw_idx) so its un-summarised content carries
            # forward; otherwise the live region starts at the protected boundary.
            raw_start = min(boundary, self._first_raw_idx) if self._first_raw_idx is not None else boundary
            # Snapshot both windows at call time (dicts copied for the memory window) so a later turn
            # mutating _messages can't corrupt the (default async) extraction or the verbatim raw
            # serialization.
            memory_snapshot = [dict(m) for m in self._messages[self._last_extract_idx :]]
            raw_window = self._messages[raw_start:]
            # Reconciliation inputs (old_tags + coverage) — read HERE, on the caller, BEFORE the cursor bump
            # below and before the (default async) thread spawn, so the coverage signal reflects the
            # pre-flush split (old = extracted prefix, new = the tail we're about to flush) and threads into
            # _flush_memory exactly as _do_close does — the leave-flush must NOT bypass the delta-tags
            # reconciliation (review HIGH #4). Guarded internally: a read failure degrades to defaults,
            # never aborts the flush. Held under the lock too since it walks _messages (_coverage_pcts).
            old_tags, old_pct, new_pct = self._reconcile_inputs()
            # Mark the in-memory state BEFORE launching the async write: _first_raw_idx now points at where
            # the next compression will find this RAW. One-shot — consumed when compression sets
            # delete_raw=True (clears it via agent._first_raw_idx = None in maybe_compress).
            # SOFT-1833 funnel: advance the reach-back marker + extraction cursor as ONE geometry commit
            # (a _flush splits the cursor forward; messages unchanged → carry the current boundary/flushed).
            self._commit_context(
                self._messages,
                boundary=self._context_boundary_idx,
                last_extract=len(self._messages),
                last_flushed=self._last_flushed_db_idx,
                last_protocol_safe=self._protocol_safe_cursor(),
                first_raw=raw_start,
            )
            self._checkpoint_in_flight = True  # gate released by _run_checkpoint_flush's finally
        # Lock released: the durable write / async thread launch runs OUTSIDE the critical section over the
        # already-captured snapshots (immutable to a later splice — dicts were copied for the memory
        # window, and the cursors are committed), so the async flush never serializes against compression.
        if blocking:
            self._run_checkpoint_flush(
                memory_snapshot,
                raw_window,
                old_tags=old_tags,
                old_coverage_pct=old_pct,
                new_coverage_pct=new_pct,
            )
        else:
            t = threading.Thread(
                target=self._run_checkpoint_flush,
                args=(memory_snapshot, raw_window),
                kwargs={
                    "old_tags": old_tags,
                    "old_coverage_pct": old_pct,
                    "new_coverage_pct": new_pct,
                },
                daemon=True,
                name="ScigentCheckpoint",
            )
            self.state_db.register_bg(t)  # awaited by close_all's flush_background at process exit
            t.start()

    # ---------- interrupt ----------

    def interrupt(self, *, cancel_children: bool = True) -> None:
        """Set the interrupt flag — kernel checks at loop head. Also fires the delegation cancel so
        any children this session spawned stop cooperatively too (h6, SOFT-1514).

        SOFT-2844 (D1): a BACKGROUND child no longer shares this session's cancel Event by reference —
        it owns a fresh one (see ``scigent.delegation.spawn``), because this Event is TURN-scoped while a
        background child deliberately outlives its launching turn. Tree-cancel therefore reaches those
        children by an EXPLICIT fan-out over the live-children registry rather than implicitly.

        ``cancel_children=False`` interrupts only THIS session's in-flight turn and leaves detached
        background children running. The gateway passes it for LRU eviction, which is a cache decision
        — the session was merely least-recently-used — and must not destroy work the user is still
        waiting on. Since SOFT-2871 a fan-out child is itself a background child (its own Event, reached
        by the explicit fan-out), so it too survives ``cancel_children=False``; only a truly INLINE
        child — a ``background=False`` delegation (e.g. ``launch_campaign``) that cannot outlive the
        turn — still stops via the shared Event regardless.

        SOFT-3152: that fan-out now also latches each child's own ``_interrupt_requested`` (via
        ``stop_registry.signal_stop``), so a signalled child leaves its in-flight tool BATCH at the
        next collected result instead of only at its next kernel loop head. It is still only the
        COOPERATIVE half of a stop; the enforceable half (cluster runs, in-flight model IO) belongs to
        ``spawn.stop_child_execution``, which ``ScigentGateway.interrupt`` drives beside this call.
        """
        self._interrupt_requested = True
        self._delegation_cancel.set()
        if cancel_children:
            try:
                from scigent.delegation.spawn import cancel_background_children

                cancel_background_children(self.session_id)
            except Exception:  # noqa: BLE001 — cancel fan-out is best-effort; never break interrupt()
                logger.debug("background-child cancel fan-out failed", exc_info=True)

    def clear_interrupt(self) -> None:
        self._interrupt_requested = False

    def steer(self, message: str) -> SteerOutcome:
        """Plan §5: deliver a user message to the RUNNING turn without restarting it.

        Unlike interrupt() (stop the turn, the new message wins) steer() lets the in-flight worker
        adjust course. While a worker call is in flight the message is written into it through the
        model router's provider contract (``ModelRouter.steer``); the call's response then covers it
        and the kernel records it as a user row when the call returns. Returns:

        * ``"delivered"``: the running call took the message;
        * ``"queued"``: it went to the QUEUE rail, which the kernel loop head folds before the next
          model call (a provider whose tool loop the kernel drives calls the model per step, so
          this still lands in the running turn);
        * ``"degraded"``: it went to the QUEUE rail but the provider owns the tool loop, so the
          queue is read only by the next turn (``has_pending`` covers it, nothing is lost).

        Every message is kept (no latest-wins slot). Blocks at most the router's steer timeout."""
        with self._steer_guard():
            if getattr(self, "_steer_window_open", False) and message.strip():
                delivered = False
                steer_fn = getattr(self.router, "steer", None)
                if callable(steer_fn):
                    try:
                        delivered = bool(steer_fn(self.session_id, message))
                    except Exception:  # noqa: BLE001 - a failed steer falls back to the queue
                        logger.debug("steer write for %s failed", self.session_id, exc_info=True)
                if delivered:
                    self._delivered_steers.append(message)
                    return "delivered"
        coordinator = getattr(self, "_ingress_coordinator", None)
        if coordinator is not None:
            coordinator.legacy_append(message, self._pending_queue)
        else:
            self.queue(message)
        contract = getattr(self, "_worker_contract", None)
        if getattr(contract, "owns_tool_loop", False):
            logger.info("steer for %s degraded to the queue (no running call took it)", self.session_id)
            return "degraded"
        return "queued"

    def _steer_guard(self) -> threading.Lock:
        """The steer/window mutex, created lazily for lightweight unit shells."""
        lock = getattr(self, "_steer_lock", None)
        if lock is None:
            lock = self._steer_lock = threading.Lock()
        return lock

    def _open_steer_window(self, enabled: bool = True) -> None:
        """Plan §5: steers may now be written into the worker call about to run.

        ``enabled`` False (a headless wake, ``fold_busy_messages=False``) keeps the window shut: a
        message the user typed must not be consumed by a turn nobody streams."""
        with self._steer_guard():
            self._delivered_steers = []
            self._steer_window_open = bool(enabled)

    def _close_steer_window(self) -> list[str]:
        """Shut the window and take the steers the call accepted (in arrival order)."""
        with self._steer_guard():
            self._steer_window_open = False
            delivered = list(getattr(self, "_delivered_steers", ()) or ())
            self._delivered_steers = []
        return delivered

    def _record_delivered_steers(self, texts: list[str], *, quiet: bool = False) -> None:
        """Record steers the worker already read as user rows (persisted and acked like a fold).

        ``quiet``: the call raised; recording is best-effort and never masks that error."""
        for text in texts:
            try:
                self._turn_id += 1
                self._append_message({"role": "user", "turn_id": self._turn_id, "content": text, "ingress_text": text})
                self._bind_ledger_anchor(self._persist_and_ack())
            except Exception:
                if not quiet:
                    raise
                logger.warning("recording a delivered steer failed for %s", self.session_id, exc_info=True)

    def queue(self, message: str) -> None:
        """b3 (SOFT-1330) PR2a: enqueue a user message to fold into the RUNNING turn, FIFO.

        Unlike steer() (single slot, latest-wins) queue() preserves EVERY message in arrival order:
        the kernel loop head drains the whole queue as user messages before the next LLM call, one per
        entry. This is the default busy-mode for concurrent mid-turn sends (e.g. a web client firing
        several messages while a turn streams) — each is delivered to the model rather than collapsed.
        Appending to the deque is atomic under the GIL; the loop-head drain swaps in a fresh deque so a
        message landing mid-drain folds on the next iteration rather than being lost."""
        self._pending_queue.append(message)

    def _fold_user_message(self, text: str) -> None:
        """Inject a mid-turn busy-mode message (QUEUE drain or STEER fold) as a ``user`` message on the
        running turn. A blank/whitespace-only ``text`` is skipped, mirroring run_conversation's empty
        guard so a caller bug can't append an empty user turn. QUEUE and STEER share this fold and differ
        only in their capture semantics (FIFO deque vs single latest-wins slot) at the loop head."""
        if text.strip():
            self._turn_id += 1
            msg: dict[str, Any] = {
                "role": "user",
                "turn_id": self._turn_id,
                "content": text,
                "ingress_text": text,
            }
            # SOFT-2848 (BUG 3): a slash command that arrives MID-TURN (gateway.submit -> queue()
            # -> this fold) used to be appended as literal prose. ``intent.dispatch`` runs once per
            # run_conversation entry, never per folded message, so the SAME "/skill ..." text
            # resolved its skill when sent idle and silently did nothing when sent while a turn was
            # running — identical input, different behaviour on millisecond timing. Resolve the
            # skill body HERE so the mid-turn arrival gets the same injection.
            body = self._resolve_folded_skill_body(text)
            if body is not None:
                name, skill_body, args = body
                # Same shape as the turn-entry injection (see run_conversation): the body is a
                # prefix, "\n\n" separates it from the user's ask, ``content_offset`` lets the web
                # bubble strip it, and the ``skill_body`` tag lets compression evict it later.
                prefix = f"## Loaded skill: {name}\n\n{skill_body}"
                msg["content"] = f"{prefix}\n\n{args}"
                msg["content_offset"] = len(prefix) + 2
                msg["skill_body"] = {"name": name, "prompt_start": str(len(prefix) + 2)}
            self._append_message(msg)
            # Persist this folded/drained row now so it gets a durable id, and ack it (SOFT-1776). Kept
            # INSIDE the guard: a blank fold must neither persist nor ack. The folded row is the newest
            # source point of the running turn, so ledger nodes written from here anchor on it.
            self._bind_ledger_anchor(self._persist_and_ack())

    def _resolve_folded_skill_body(self, text: str) -> tuple[str, str, str] | None:
        """SOFT-2848 (BUG 3): resolve a MID-TURN ``/slash`` to ``(skill_name, body, args)``, or None.

        Scope, deliberately narrow — this runs at the kernel loop head, mid-turn, while the
        turn-entry machinery (agent span, ``_turn_effort``/``_turn_bypass_review``,
        ``_turn_user_request``, the command/agent stub returns) is turn-SHAPED and cannot be
        re-run per folded message. What is fixed is the one thing that failed SILENTLY and
        unrecoverably: the skill BODY was never injected, so the model saw literal
        "/deslop ..." prose. Everything a folded slash still does NOT get is listed under
        "remaining" below.

        Dispatch is deterministic, so a queued message never adds a hidden model call. A fold is
        an addition to the running turn.

        Authority is unchanged: resolution goes through the same ``self._known_skills`` ∩
        ``_skill_scope.slash_tokens()`` intersection and the same ``_skill_scope.resolve_slash``
        recheck as the turn-entry path (SOFT-2286), so a mid-turn slash can never reach a skill
        an idle slash could not. Dedupe against ``_loaded_skills`` mirrors turn entry: a body
        already in this transcript is not re-paid.

        Remaining (NOT fixed here, by design — reported with SOFT-2848): a folded
        ``/agent`` resolves to no body (the turn-entry path answers it with a stub RETURN,
        which is meaningless mid-turn), an unknown ``/command`` is still relayed verbatim as
        prose, and a mid-turn ``--yolo`` does not re-arm this turn's effort/review dials
        (those were latched at turn entry and re-latching them mid-flight would retroactively
        change a turn the reviewer has already been judging).
        """
        try:
            idx = self._skills_index()
            intent = dispatch(
                text,
                known_skills=self._known_skills & self._skill_scope.slash_tokens(index=idx),
                known_agents=self._known_agents,
            )
            if intent.label != "command" or not intent.skill:
                return None
            entry = self._skill_scope.resolve_slash(intent.skill, index=idx)
            if entry is None or entry.name in self._loaded_skills:
                return None
            body = idx.load_body_for(entry)
            self._loaded_skills.add(entry.name)
            self._record_turn_skill(entry)
            self._capture_skill_load(name=entry.name, root=entry.root, source="command")
            return entry.name, body, intent.args or ""
        except Exception:  # noqa: BLE001 — a fold must never fail the running turn
            # Fail OPEN to the pre-SOFT-2848 behaviour (relay the text verbatim): losing a skill
            # body is bad, killing the in-flight turn over a skills-index fault is worse.
            logger.debug("SOFT-2848: mid-turn slash resolution failed; folding text verbatim", exc_info=True)
            return None

    def _drain_pending_queue(self) -> None:
        """FIFO-drain the QUEUE inbox at the loop head, folding each message into the running turn.

        Uses ``popleft`` rather than swap-and-iterate: CPython ``deque.append``/``popleft`` are each
        individually thread-safe, so this never races with a concurrent :meth:`queue` from the request
        thread — no lock, and no iterating a deque a producer might mutate (which raises "deque mutated
        during iteration"). A message enqueued mid-drain is popped this pass if it lands before the queue
        empties, else it folds on the next loop iteration; none is lost or double-folded (SOFT-1775)."""
        coordinator = getattr(self, "_ingress_coordinator", None)
        while True:
            if coordinator is None:
                try:
                    queued_msg = self._pending_queue.popleft()
                except IndexError:
                    break
            else:
                queued_msg = coordinator.pop_pending(self._pending_queue)
                if queued_msg is None:
                    break
            try:
                self._fold_user_message(queued_msg)
            except BaseException:
                if coordinator is not None:
                    coordinator.legacy_append(queued_msg, self._pending_queue)
                raise

    def _sweep_pending_queue_on_close(self) -> None:
        """SOFT-2436: at close, write still-queued QUEUE entries as standalone transcript rows.

        A message POSTed while a turn is in flight is acked ``{"queued": true}`` but lives ONLY in the
        in-RAM ``_pending_queue`` until a later turn's loop head drains it. If the session closes first,
        it vanished with no row, no reply and no log line. The close sweep preserves each nonblank claim
        in the authoritative transcript even though no turn ever replied to it.

        Deliberate differences from :meth:`_fold_user_message`:

        * **No ack.** ``_persist_and_ack`` fires ``on_input_consumed``, the signal a frontend uses to
          promote its optimistic bubble to "accepted, a turn is running on it". At close time that is a
          lie — the client is gone and no turn will run these. The direct StateDB append keeps the ack
          untold.
        * **No ``_turn_id`` bump.** No turn is starting; the rows are attributed to the last turn that
          existed. (``_persist``'s ``set_last_turn_id`` is likewise not called — nothing advanced.)
        * **No turn-owned state.** The standalone rows bypass ``_messages``, derived views/tokens,
          geometry cursors, and fold disposition. They are transcript-only at close: absent from close
          RAW/memory extraction and the continuing in-memory model chain. A later chainless crash resume
          may reload transcript rows into model context; replay belongs to the deferred durable inbox.

        Blank/whitespace-only entries are consumed and discarded, mirroring ``_fold_user_message``'s
        guard and ``pop_pending_seed``.

        Drains destructively with ``popleft``, preserving :meth:`_drain_pending_queue`'s GIL-atomicity
        discipline (no lock, no iterating a deque a producer may mutate): a swept entry can never also be
        folded by a concurrent drain, and one landing mid-sweep is swept this pass or left for whoever
        owns the session next — never double-written.

        Best-effort, like every other write on the close path: close runs on a daemon thread and at
        process exit, so a failure here is logged and swallowed rather than aborting teardown. There is
        no in-memory/RAW fallback; after destructive pops, a DB failure leaves the warning (including
        message char-lengths) as the only surviving artifact.
        """
        swept: list[str] = []
        coordinator = getattr(self, "_ingress_coordinator", None)
        try:
            if coordinator is not None:
                swept = coordinator.claim_close(self._pending_queue)
            else:
                while True:
                    try:
                        msg = self._pending_queue.popleft()
                    except IndexError:
                        break
                    if msg.strip():
                        swept.append(msg)
            if not swept:
                return
            rows = [{"role": "user", "turn_id": self._turn_id, "content": text, "ingress_text": text} for text in swept]
            row_ids = self.state_db.append_messages(self.session_id, rows, flush_from=0)
            if len(row_ids) != len(rows):
                raise RuntimeError(f"close queue-sweep wrote {len(row_ids)} of {len(rows)} transcript row(s)")
            if coordinator is not None:
                coordinator.settle_close(dict(zip(swept, row_ids, strict=True)))
            # The whole point of SOFT-2436 is that these losses were silent. Name the session + count.
            logger.warning(
                "swept %d unanswered queued message(s) into the transcript at close for %s (persisted, never answered)",
                len(swept),
                self.session_id,
            )
        except Exception:  # noqa: BLE001 — the sweep must never break close (daemon thread / process exit)
            if coordinator is not None:
                coordinator.settle_close(None)
            logger.warning(
                "close queue-sweep failed for %s — %d queued message(s) are lost; no in-memory fallback "
                "remains (message char-lengths=%s)",
                self.session_id,
                len(swept),
                [len(text) for text in swept],
                exc_info=True,
            )

    def _delegation_stop(self) -> str | None:
        """h6 (SOFT-1514): cooperative delegation seatbelt, checked at the kernel loop head. Returns
        an exit_reason when this (child) run should stop, else None. All state is None on the host, so
        this is a no-op there (host is never bounded). Cancel takes precedence over the deadlines.
        """
        if self._cancel_event is not None and self._cancel_event.is_set():
            return "cancelled"
        now = time.monotonic()
        if self._child_deadline is not None and now >= self._child_deadline:
            return "wall_clock_timeout"
        if self._tree_deadline is not None and now >= self._tree_deadline:
            return "tree_timeout"
        return None


def _decode_db_content(value: Any) -> Any:
    """Decode a persisted ``content`` cell: a JSON block-list/dict back to its structure,
    else the raw string (a plain user prompt round-trips as-is). The inverse of the
    JSON-encode-when-not-str rule in ``StateDB.append_messages``."""
    if not isinstance(value, str):
        return value
    try:
        decoded = json.loads(value)
    except (ValueError, TypeError):
        return value
    return decoded if isinstance(decoded, (list, dict)) else value


def _message_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct an in-memory message dict from a persisted ``messages`` row.

    Inverse of the encoding ``StateDB.append_messages`` applies: content block-lists and
    ``tool_calls`` are JSON-decoded; ``thinking`` / ``tool_calls`` are only attached when
    present, mirroring how the kernel builds messages in the first place.
    """
    msg: dict[str, Any] = {
        "role": row.get("role", "user"),
        "turn_id": row.get("turn_id", 0),
        "content": _decode_db_content(row.get("content")),
    }
    if row.get("thinking"):
        msg["thinking"] = row["thinking"]
    offset = row.get("content_offset")
    content = msg["content"]
    if isinstance(offset, int) and isinstance(content, str) and 0 <= offset <= len(content):
        msg["content_offset"] = offset
        match = re.match(r"^## Loaded skill: ([a-z][a-z0-9_-]*)\n\n", content)
        if match is not None:
            msg["skill_body"] = {"name": match.group(1), "prompt_start": str(offset)}
    raw_calls = row.get("tool_calls")
    if raw_calls:
        try:
            msg["tool_calls"] = json.loads(raw_calls) if isinstance(raw_calls, str) else raw_calls
        except (ValueError, TypeError):
            pass
    return msg


def callable_takes_kwargs(func: Any) -> bool:
    """Cheap heuristic: does ``func`` accept ``**kwargs``?"""
    try:
        import inspect

        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind is inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def _assemble_assistant_content(response: ModelResponse) -> list[dict[str, Any]]:
    """Re-package a router response into Anthropic message-content blocks.

    We have to round-trip tool_use blocks correctly so the next turn's
    tool_result messages match by id (Anthropic enforces id pairing).

    Signed thinking blocks (adaptive thinking) come FIRST, before text/tool_use: when thinking and
    tool use are combined the Anthropic API requires the preceding turn's signed thinking block to be
    present on the next request, or it rejects the message. They ride ``response.raw["thinking_blocks"]``
    (the provider passthrough) — the flat ``response.thinking`` stays plain prose for display. Empty for
    non-thinking roles/turns.
    """
    blocks: list[dict[str, Any]] = []
    for tb in (response.raw or {}).get("thinking_blocks") or []:
        blocks.append({**tb})
    if response.text:
        blocks.append({"type": "text", "text": response.text})
    for call in response.tool_calls:
        blocks.append(
            {
                "type": "tool_use",
                "id": call["id"],
                "name": call["name"],
                "input": call["input"],
            }
        )
    return blocks or [{"type": "text", "text": ""}]
