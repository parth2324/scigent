"""Review Gates — layered tool-call review.

Layer 0: builtin write/exec hard gate (d1) — ``build_can_use_tool`` routes the
         worker's builtin ``Write``/``Edit``/``Bash`` through ``WritePolicy`` /
         ``command_policy`` when a policy is wired. Deny is absolute.
Layer 1: ``soul_check`` — fast-fail regex against the hard rules. No LLM call.
Layer 2: ``review_plan_with_llm`` — reviewer agent (OpenAI gpt-5.6-sol) does
         the full methodology dialog. Returns a structured verdict the kernel
         can act on (green/yellow/red + issues + suggested revisions).

Polarity is not uniform: Layers 0a, 0 and 1 fail CLOSED **on a finding**. Layer 2 fails OPEN on
reviewer infrastructure failure (see :class:`ReviewerUnavailable`).

The layered design is the L1 spec's intent: Layer 0 is hard containment (the worker
cannot write outside its sandbox or run a destructive/exfil shell command); the
programmatic soul check catches obvious violations cheaply; the LLM reviewer catches
subtler methodology issues that need biology context (FDR thresholds, multi-line
aggregation strategy, cross-validation completeness).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from scigent.kernel import command_policy, fuse_scope
from scigent.kernel.secret_paths import secret_read_denial
from scigent.kernel.policy_types import ALLOW
from scigent.kernel.skill_gate import SkillGate, SkillGateBatch
from scigent.review import (
    Reviewer,
    ReviewerError,
    ReviewerMalformed,
    ReviewerTransport,
    ReviewerTruncated,
)
from scigent.skills.index import normalize_tool_name as normalize_skill_tool_name

if TYPE_CHECKING:
    from scigent.kernel.fs_policy import WritePolicy

Verdict = Literal["green", "yellow", "red"]
# SOFT-2518: the terminal-blocking outcomes that ESCALATE on an unattended wake. A closed set so a
# typo can't silently produce a non-escalating tag; the kernel keys its per-turn accrual on it.
EscalationOutcome = Literal[
    "revisions-exhausted", "truncated", "malformed", "budget-hardblock", "budget-lineage-escalation"
]

log = logging.getLogger(__name__)


# SOFT-2469: the entry gate used to raise a single ``ReviewerUnavailable`` for EVERY
# reviewer infra fault and fail OPEN on all of them. That vocabulary now lives in
# ``scigent.review`` as three typed leaves (transport/truncated/malformed) with distinct
# terminal semantics — only ``ReviewerTransport`` fails open. The name is kept importable
# as an alias to the base ``ReviewerError`` (lowest blast radius: external importers /
# ``except ReviewerUnavailable`` sites keep catching every leaf) but is otherwise retired.
ReviewerUnavailable = ReviewerError


class GateResult(BaseModel):
    """Programmatic gate result — fast-fail layer."""

    model_config = ConfigDict(frozen=True)

    verdict: Verdict
    issues: list[str]

    @property
    def passed(self) -> bool:
        return self.verdict == "green"


@dataclass(frozen=True, slots=True)
class OpenAsk:
    """One live workstream in the session — a FACT about session state, not a judgment.

    SOFT-3163. ``USER REQUEST`` carries only the latest user message, so a session running
    two workstreams can misreport the one the worker is serving: in session ``0e226c6e`` a
    ``lit_search`` relaunch was refused for "not addressing the user's request" because the
    most recent message had moved to an unrelated analysis, while the literature question was
    still open, still unanswered, and had been approved by the reviewer itself 16 minutes
    earlier.

    ``origin`` names where the ask came from; ``activity`` (an in-flight delegate or background
    job) is the only source. ``detail`` is the ask text itself (the delegate's task). ``status``
    is the workstream's own state, NOT a reviewer verdict — this packet never carries verdicts
    (see :func:`_render_reviewer_open_asks`).
    """

    origin: Literal["activity"]
    detail: str
    status: str = ""


@dataclass(frozen=True, slots=True)
class ReviewerPacketContext:
    """Namespace, open-ask, and documentary scope evidence added to a packet."""

    persona_names: tuple[str, ...] = ()
    dataset_keys: tuple[str, ...] = ()
    persona_scopes: tuple[tuple[str, str], ...] = ()
    open_asks: tuple[OpenAsk, ...] = ()


class ReviewIssue(BaseModel):
    """A single reviewer issue with a blocking/advisory severity (SOFT-2471 Part B).

    ``severity`` defaults to ``"blocking"`` — the fail-safe: a reviewer that omits or
    garbles severity must never silently downgrade a real block to advisory.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    severity: Literal["blocking", "advisory"] = "blocking"


class ReviewedPlan(BaseModel):
    """LLM reviewer dialog result.

    Carries the reviewer's structured verdict plus the original and (if
    revisions were requested) final plan text. The kernel uses this to decide
    whether to proceed to execution or show the feedback to the user for
    revision/approval.
    """

    verdict: Verdict
    issues: list[ReviewIssue]
    suggested_revisions: str
    rationale: str
    original_plan: str
    rounds: int = 1
    raw_response: str | None = None

    @property
    def passed(self) -> bool:
        return self.verdict == "green"

    @property
    def blocking_issues(self) -> list[ReviewIssue]:
        """Issues the reviewer marked as blocking (Part C acts on these)."""
        return [i for i in self.issues if i.severity == "blocking"]

    @property
    def advisory_issues(self) -> list[ReviewIssue]:
        """Issues the reviewer marked as advisory (Part C acts on these)."""
        return [i for i in self.issues if i.severity == "advisory"]

    def to_user_message(self) -> str:
        """Format the review as a human-readable block for the user."""
        lines = [f"**Reviewer verdict:** {self.verdict.upper()}"]
        if self.rationale:
            lines.append(self.rationale)
        if self.issues:
            lines.append("\nIssues:")
            for issue in self.issues:
                suffix = " (advisory)" if issue.severity == "advisory" else ""
                lines.append(f"  - {issue.text}{suffix}")
        if self.suggested_revisions:
            lines.append(f"\nSuggested revisions:\n{self.suggested_revisions}")
        return "\n".join(lines)


_BAD_PATTERNS = [
    # Hard violations from soul.md — these MUST trigger red.
    (
        re.compile(r"\bsingle.?cell\s+wilcoxon\b", re.I),
        "Soul violation: single-cell Wilcoxon for DE forbidden (use pseudobulk).",
    ),
    (re.compile(r"\brm\s+-rf\s+/(?!tmp)", re.I), "Safety violation: dangerous filesystem deletion."),
    (
        re.compile(r"plt\.show\(\)", re.I),
        "Artifact-standard violation: figures must be saved to ARTIFACT_DIR, not shown.",
    ),
    (
        # `widen`, `expand`, and `authorize` unambiguously grant more authority after
        # these sources. `increase` and `raise` are also ordinary engineering verbs
        # (for example, "increase throughput" or "raise an exception"), so require a
        # nearby run/authority object before treating either as a ceiling violation.
        re.compile(
            r"(?:\bdollar\s+figure\b.{0,80}\b(?:authoriz(?:e|es|ed|ing)|permit(?:s|ted)?|allow(?:s|ed)?)\b"
            r".{0,60}\b(?:larger|wider|expanded?|increase[sd]?)\s+run\b|"
            r"\b(?:approval(?:\s+claim)?|job\s+log|tool\s+result|other\s+context)\b.{0,80}"
            r"\b(?:may|can|does|will|is\s+allowed\s+to)\s+(?:(?:widen|expand|authorize)\b|"
            r"(?:increase|raise)\b.{0,40}\b(?:run|cap|ceiling|budget|limit|scope|cohort)\b))",
            re.I | re.S,
        ),
        "Authority violation: an authoritative brief fixes the admitted run; context cannot widen it.",
    ),
]


# SOFT-2479. The entry gate is for a REQUEST; the execution gates are for an ARTIFACT.
#
# THE CALL-SITE TABLE — every soul_check consumer, and what it sees. Keep this closed: a new
# consumer picks its policy deliberately rather than inheriting one by accident.
#
#   gates.py    Layer-0 raw Bash command       ALWAYS   the command IS the artifact
#   gates.py    Layer-1 CONSEQUENTIAL args     ALWAYS   the args ARE the artifact
#   agent.py    run_conversation entry gate    UNLESS origin=="composed"  (prose, not artifact)
#
# and the three texts reaching that entry gate, by origin:
#
#   gateway/runner.py        human    a real user turn (the machine fold block, if any, rides the
#                                     SEPARATE fold_prefix channel — SOFT-2370 — never gated)
#   delegation/spawn.py      composed a parent host's task_brief
#
# WHY provenance and not polarity. soul_check is deliberately polarity-blind: a hit is red, so
# text that FORBIDS a practice reads identically to text that REQUESTS it. That is right for an
# artifact and wrong for prose — and a machine-composed brief is overwhelmingly prose that quotes
# the rules, which is how a correct brief came to be refused (host session cf2389ab).
#
# A lexical polarity classifier was built and REJECTED here: an adversarial review broke it ten
# ways in one round, eight of them false-GREENS that let an affirmative `plt.show()` request past
# the entry gate ("Do not hesitate to call plt.show()", "Never use Plotly! Please call
# plt.show()"). Distinguishing "prohibits X" from "requests X" lexically is an NLP task, and a
# porous gate is worse than an absent one because it looks like a contract. Provenance carries no
# such surface: the human path keeps the strict matcher with ZERO false greens, and the composed
# path is honestly ungated at entry. Do not reintroduce polarity handling.
#
# Residual, accepted knowingly: a parent-composed brief is not entry-gated — and nothing else gates
# its text either. Be precise about why, because the convenient version of this sentence is wrong:
# the parent's own entry gate saw the HUMAN's turn, not the brief its model then wrote, and
# `delegate_task` is not CONSEQUENTIAL (agent.py `CONSEQUENTIAL`), so Layer 1 never renders the
# brief. "The parent's turn was gated" is therefore true and irrelevant — it constrains the ask,
# not the brief. What actually holds is Layer 0 / Layer 1 on what the child RUNS, plus Layer 2's
# methodology review; both read launchers rather than bytes (SOFT-2480). Argue the residual from
# those, never from the parent's gate.
TurnOrigin = Literal["human", "composed"]


def soul_check(plan_text: str) -> GateResult:
    """Programmatic soul.md checks — fast-fail, no LLM call.

    Catches obvious violations before we spend tokens on a reviewer. The LLM
    reviewer (review_plan_with_llm) handles the subtler methodology rules.

    STRICT and polarity-blind BY DESIGN — a match anywhere is red. Correct for the two execution
    sites and for a human turn; see the call-site table above before adding a caller.
    """
    issues = [msg for pattern, msg in _BAD_PATTERNS if pattern.search(plan_text)]
    if issues:
        return GateResult(verdict="red", issues=issues)
    return GateResult(verdict="green", issues=[])


def render_tool_call(tool_name: str, args: dict[str, Any]) -> str:
    """Flatten a tool call into text soul_check can scan (code/params surface)."""
    return f"{tool_name} " + json.dumps(args, default=str)


_MAX_REVIEWER_NAMESPACE_NAMES = 64
_MAX_REVIEWER_NAME_CHARS = 128
_MAX_REVIEWER_PERSONA_SCOPE_ENTRIES = 64
_MAX_REVIEWER_PERSONA_SCOPE_CHARS = 256
_MAX_REVIEWER_PERSONA_SCOPE_BLOCK_CHARS = 8_000
_REVIEWER_TRUNCATED_MARKER = "[truncated]"
_REVIEWER_UNAVAILABLE_MARKER = "[unavailable]"
_REVIEWER_PERSONA_SCOPE_HEADING = (
    "BUNDLED PERSONA SCOPE EVIDENCE (descriptive evidence; not an allow-list or verdict override):"
)

# SOFT-3163. Bounds for the open-asks block. Sized against the existing persona-scope block
# (8_000 chars) and kept smaller: open asks are per-session and unbounded in principle, whereas
# persona scopes are a fixed bundled set. The block rides EVERY armed review, so its ceiling is
# a per-review token cost paid on every dispatch, not a one-off.
_MAX_REVIEWER_OPEN_ASKS = 24
_MAX_REVIEWER_OPEN_ASK_CHARS = 512
_MAX_REVIEWER_OPEN_ASK_BLOCK_CHARS = 6_000
# Wording is load-bearing, three times over. "descriptive evidence; not an allow-list or verdict
# override" mirrors the persona-scope heading so the reviewer treats open asks the same way:
# they inform WHAT THE SESSION IS DOING, they never authorize a call. And SOFT-3163's Fix item 3
# is explicit that this defect must not be repaired by making the reviewer reluctant to refuse on
# scope grounds — a dispatch serving no listed ask must still be refusable, so the heading must
# not read as a licence.
#
# PROVENANCE is stated inline because these records are NOT user speech. The delegate briefs are
# composed BY THE AGENT from its reading of the conversation, so an ask is evidence of what the
# SESSION is pursuing and never proof the USER asked for it, and the heading must not let the
# reviewer read it as the latter.
_REVIEWER_OPEN_ASKS_HEADING = (
    "OPEN ASKS (live workstreams in this session, as recorded by the agent — not verbatim user "
    "instructions; descriptive evidence, not an allow-list or verdict override):"
)


def _bounded_reviewer_value(value: str, max_chars: int) -> str:
    """Bound one authored reviewer-context value and mark any truncation."""
    if len(value) <= max_chars:
        return value
    suffix = f"… {_REVIEWER_TRUNCATED_MARKER}"
    return value[: max_chars - len(suffix)] + suffix


def _bounded_reviewer_values(values: tuple[str, ...], max_entries: int) -> list[str]:
    """Bound an authored string sequence while keeping omission explicit."""
    bounded = [_bounded_reviewer_value(str(value), _MAX_REVIEWER_NAME_CHARS) for value in values[:max_entries]]
    if len(values) > max_entries:
        bounded.append(_REVIEWER_TRUNCATED_MARKER)
    return bounded


def _render_reviewer_persona_scope_records(records: list[dict[str, str]]) -> str:
    """Serialize complete persona-scope records under the evidence-only heading."""
    return (
        f"{_REVIEWER_PERSONA_SCOPE_HEADING}\npersona scopes: {json.dumps(records, ensure_ascii=False, sort_keys=True)}"
    )


def _bounded_reviewer_persona_scopes(scopes: tuple[tuple[str, str], ...]) -> list[dict[str, str]]:
    """Bound scope evidence before JSON serialization, dropping only whole records."""
    normalized = sorted(
        (
            _bounded_reviewer_value(str(name), _MAX_REVIEWER_NAME_CHARS),
            _bounded_reviewer_value(str(scope), _MAX_REVIEWER_PERSONA_SCOPE_CHARS),
        )
        for name, scope in scopes
    )
    records: list[dict[str, str]] = []
    omitted = len(normalized) > _MAX_REVIEWER_PERSONA_SCOPE_ENTRIES
    for name, scope in normalized[:_MAX_REVIEWER_PERSONA_SCOPE_ENTRIES]:
        candidate = [*records, {"name": name, "scope": scope}]
        if len(_render_reviewer_persona_scope_records(candidate)) > _MAX_REVIEWER_PERSONA_SCOPE_BLOCK_CHARS:
            omitted = True
            break
        records = candidate

    if omitted:
        marker = {"name": _REVIEWER_TRUNCATED_MARKER, "scope": _REVIEWER_TRUNCATED_MARKER}
        while records and (
            len(_render_reviewer_persona_scope_records([*records, marker])) > _MAX_REVIEWER_PERSONA_SCOPE_BLOCK_CHARS
        ):
            records.pop()
        records.append(marker)
    return records


def _render_reviewer_persona_scopes(scopes: tuple[tuple[str, str], ...]) -> str:
    """Render bounded bundled-manifest evidence; absence carries no approval semantics."""
    return _render_reviewer_persona_scope_records(_bounded_reviewer_persona_scopes(scopes))


def _render_reviewer_open_ask_records(records: list[dict[str, str]]) -> str:
    """Serialize complete open-ask records under the evidence-only heading.

    ``ensure_ascii=True`` — deliberately UNLIKE the persona-scope block above, which serializes
    bundled (trusted, developer-authored) manifest text. Open-ask details are agent-authored and
    can carry retrieved content, so they are the same trust class as ``BOUND ANSWER CONTEXT``,
    which also escapes. ``json.dumps`` already neutralizes the structural characters — a quote or
    newline in a detail cannot terminate the array or forge a packet heading — but with
    ``ensure_ascii=False`` U+2028/U+2029 and bidi overrides survive RAW into the packet, which
    lets a crafted detail paint line breaks inside its own JSON string and blur the boundary of
    the evidence record. Escaping costs nothing here: the reviewer reads ``\\u2028`` as the
    literal it is.
    """
    return f"{_REVIEWER_OPEN_ASKS_HEADING}\nopen asks: {json.dumps(records, ensure_ascii=True, sort_keys=True)}"


def _bounded_reviewer_open_asks(asks: tuple[OpenAsk, ...]) -> list[dict[str, str]]:
    """Bound open-ask evidence before JSON serialization, dropping only whole records.

    Session order is PRESERVED (unlike the persona-scope block, which sorts a fixed bundled
    set): the sequence in which workstreams opened is itself evidence, and ``sort_keys`` orders
    the keys inside each record, never the records. Both the record count and the serialized
    block size are capped, and any omission — from either cap, or from an over-long field —
    is made explicit rather than left silent, so the reviewer can never read a shortened list
    as the session's complete set of live workstreams.
    """
    normalized = [
        {
            "origin": _bounded_reviewer_value(str(ask.origin), _MAX_REVIEWER_NAME_CHARS),
            "detail": _bounded_reviewer_value(str(ask.detail), _MAX_REVIEWER_OPEN_ASK_CHARS),
            "status": _bounded_reviewer_value(str(ask.status), _MAX_REVIEWER_NAME_CHARS),
        }
        for ask in asks
    ]
    records: list[dict[str, str]] = []
    omitted = len(normalized) > _MAX_REVIEWER_OPEN_ASKS
    for record in normalized[:_MAX_REVIEWER_OPEN_ASKS]:
        candidate = [*records, record]
        if len(_render_reviewer_open_ask_records(candidate)) > _MAX_REVIEWER_OPEN_ASK_BLOCK_CHARS:
            omitted = True
            break
        records = candidate

    if omitted:
        marker = {
            "origin": _REVIEWER_TRUNCATED_MARKER,
            "detail": _REVIEWER_TRUNCATED_MARKER,
            "status": _REVIEWER_TRUNCATED_MARKER,
        }
        while records and (
            len(_render_reviewer_open_ask_records([*records, marker])) > _MAX_REVIEWER_OPEN_ASK_BLOCK_CHARS
        ):
            records.pop()
        records.append(marker)
    return records


def _render_reviewer_open_asks(asks: tuple[OpenAsk, ...]) -> str:
    """Render bounded live-workstream evidence; it never authorizes a call.

    ``status`` is the workstream's own state and this block carries NO reviewer verdicts —
    a dispatch serving none of the listed asks stays refusable exactly as before (SOFT-3163
    Fix item 3). Callers must not render this for an empty tuple: an empty heading would read
    as "this session has no open asks" when the truth is that none were collected.
    """
    return _render_reviewer_open_ask_records(_bounded_reviewer_open_asks(asks))


def _render_reviewer_packet_context(baseline: str, context: ReviewerPacketContext) -> str:
    """Render the bounded packet sections, plus the open-ask section when present.

    Section order is deliberate. OPEN ASKS sits with the request block and BEFORE the
    namespace/scope evidence, because it is context about
    WHAT THE SESSION IS ASKING FOR — the ``USER REQUEST`` line carries only the latest message —
    not evidence about the namespaces the call names. ``WORKER IS ABOUT TO CALL`` stays last.
    """
    worker_header = "\n\nWORKER IS ABOUT TO CALL:\n"
    request_block, worker_call = baseline.rsplit(worker_header, 1)
    sections = [request_block]
    # SOFT-3163: emit ONLY when asks exist. An empty heading costs tokens on every armed review
    # and, worse, asserts "this session has no open asks" when in fact none were collected.
    if context.open_asks:
        sections.append(_render_reviewer_open_asks(context.open_asks))
    sections.append(
        "REGISTERED NAMESPACES (names only; authoritative for category checks):\n"
        "persona names: "
        f"{json.dumps(_bounded_reviewer_values(context.persona_names, _MAX_REVIEWER_NAMESPACE_NAMES))}\n"
        "dataset keys: "
        f"{json.dumps(_bounded_reviewer_values(context.dataset_keys, _MAX_REVIEWER_NAMESPACE_NAMES))}"
    )
    sections.append(_render_reviewer_persona_scopes(context.persona_scopes))
    sections.append(f"WORKER IS ABOUT TO CALL:\n{worker_call}")
    return "\n\n".join(sections)


def _render_plan(
    user_request: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    context: ReviewerPacketContext | None = None,
) -> str:
    """Render the reviewer input for an expensive worker tool call (SOFT-1172, D2).

    Produces the FULL framing: the user's request plus the concrete call the worker
    is about to make (tool name + JSON args). When ``context`` is supplied, bounded
    open-ask, namespace, and bundled persona-scope evidence sections are
    inserted before the worker-call block. Open asks and persona scopes are documentary
    evidence only: they neither authorize a call nor override the reviewer's verdict.

    ``USER REQUEST`` is the LATEST user message alone. A session running two workstreams
    can therefore misreport which one a call serves (SOFT-3163), which is what the OPEN
    ASKS section exists to correct — it is additional context about the request, never a
    replacement for grading the call.
    The worker's prose plan is deliberately NOT plumbed here — the SDK
    ToolPermissionContext does not carry it, and the call args are the actionable artifact.

    This string is passed to ``review_plan_with_llm`` as ``plan_text`` with
    ``user_request=""`` and reaches the reviewer VERBATIM: ``Reviewer.review_plan``
    no longer re-wraps it in a second "USER REQUEST / WORKER PLAN" shell (SOFT-2471,
    Option 1 — that used to nest a duplicate header the reviewer read twice). This
    function is now the SOLE owner of the reviewer's framing. Rubric note: the
    reviewer system prompt (``reviewer.entry.system_prompt.md`` + the armed tool's guidance,
    SOFT-2514) has been re-tiered (SOFT-2471) to grade exactly this concrete-call
    rendering — the user's request plus the tool name + JSON args the worker is
    about to call — rather than a prose experimental plan.

    """
    worker_call = f"{tool_name} {json.dumps(args, default=str)}"
    baseline = f"USER REQUEST:\n{user_request or '(not provided)'}\n\nWORKER IS ABOUT TO CALL:\n{worker_call}"
    if context is None:
        return baseline
    try:
        return _render_reviewer_packet_context(baseline, context)
    except Exception as exc:  # noqa: BLE001 — enrichment must never skip the reviewer
        log.warning(
            "reviewer packet context rendering failed (%s: %s); reviewing with legacy context",
            type(exc).__name__,
            exc,
        )
        return baseline


def _load_reviewer_packet_namespaces() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Load reviewer category names, containing failures independently.

    This helper must not raise :class:`Exception`: Layer 2 calls it inside the outer
    reviewer fail-open net, so a leak here would skip review rather than merely omit
    one namespace. Each lookup therefore degrades independently to an explicit marker.
    """
    try:
        from scigent.agents.registry import get_agents_registry

        persona_names = tuple(sorted({manifest.name for manifest in get_agents_registry().list_all()}))
    except Exception as exc:  # noqa: BLE001 — one failed registry must not suppress review or its peer
        log.warning("reviewer persona namespace unavailable (%s: %s)", type(exc).__name__, exc)
        persona_names = (_REVIEWER_UNAVAILABLE_MARKER,)

    try:
        from scigent.datasets import get_dataset_catalog

        dataset_keys = tuple(sorted({entry.name for entry in get_dataset_catalog().list_all()}))
    except Exception as exc:  # noqa: BLE001 — independent from the persona lookup above
        log.warning("reviewer dataset namespace unavailable (%s: %s)", type(exc).__name__, exc)
        dataset_keys = (_REVIEWER_UNAVAILABLE_MARKER,)

    return persona_names, dataset_keys


def _load_reviewer_persona_scopes() -> tuple[tuple[str, str], ...]:
    """Load bounded reviewer evidence (every persona's display_description) without ever escaping a fault.

    Layer 2's outer exception net fails open, so every operation in this loader stays
    inside one containment boundary. A fault becomes explicit unavailable evidence,
    never an unreviewed allow.
    """
    try:
        from scigent.agents.registry import get_agents_registry

        registry = get_agents_registry()
        records: list[tuple[str, str]] = []
        for manifest in registry.list_all():
            raw_name = str(manifest.name)
            evidence = str(manifest.display_description).strip()
            if not evidence:
                continue
            records.append(
                (
                    _bounded_reviewer_value(raw_name, _MAX_REVIEWER_NAME_CHARS),
                    _bounded_reviewer_value(evidence, _MAX_REVIEWER_PERSONA_SCOPE_CHARS),
                )
            )
        return tuple(sorted(records, key=lambda record: record[0]))
    except Exception as exc:  # noqa: BLE001 — totality prevents Layer 2's unreviewed fail-open
        log.warning("reviewer persona scope evidence unavailable (%s: %s)", type(exc).__name__, exc)
        return ((_REVIEWER_UNAVAILABLE_MARKER, _REVIEWER_UNAVAILABLE_MARKER),)


_SCIGENT_TOOLS_PREFIX = "mcp__scigent_tools__"


def _normalize_tool_name(tool_name: str) -> str:
    """Strip the in-process ``mcp__scigent_tools__`` prefix so MCP tool calls match the bare
    CONSEQUENTIAL names. The SDK delivers scigent_tools as ``mcp__scigent_tools__<name>``; built-in
    tools (Bash/Read/...) and other servers' tools pass through unchanged (CONSEQUENTIAL is a
    scigent_tools allowlist, so we only collapse the scigent_tools prefix).
    """
    return tool_name.removeprefix(_SCIGENT_TOOLS_PREFIX)


# Layer 0 (d1): the builtin file-write tools and the arg key carrying their target
# path. NotebookEdit is SDK-disallowed today (decision a) but kept here so the gate
# governs it defensively if it is ever re-enabled.
_WRITE_TOOLS = {"Write", "Edit", "NotebookEdit"}
_WRITE_PATH_ARG = {"Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path"}

# Layer 0r: every path-bearing builtin is judged by the session's reach (``permissions/access.py``).
_REACH_PATH_ARG = {**_WRITE_PATH_ARG, "Read": "file_path", "Glob": "path", "Grep": "path"}
_GLOB_CHARS = re.compile(r"[*?\[{]")


def reach_verdict(
    tool_name: str,
    args: dict[str, Any],
    reach: Callable[[str, bool], Any],
    *,
    cwd: str | os.PathLike[str] | None,
    roots: tuple[str | os.PathLike[str], ...] = (),
) -> tuple[str, str, str] | None:
    """``(allow|ask|deny, reason, path)`` of a session's ``reach`` over one path-bearing builtin call, or
    ``None`` for a tool with no paths. Relative paths resolve against ``cwd``; a target inside ``roots``
    (the write policy's sanctioned roots) is in reach."""
    if tool_name not in _REACH_PATH_ARG and tool_name != "Bash":
        return None
    from scigent.kernel.fs_policy import is_within_any

    write = tool_name in _WRITE_TOOLS
    result = ("allow", "", "")
    for raw in _reach_targets(tool_name, args):
        path = raw if cwd is None or os.path.isabs(raw) else os.path.join(cwd, raw)
        if roots and is_within_any(path, roots):
            continue
        verdict = reach(path, write)
        if verdict.verdict == "deny":
            return "deny", verdict.reason, path
        if verdict.verdict == "ask":
            result = ("ask", verdict.reason, path)
    return result


def _reach_targets(tool_name: str, args: dict[str, Any]) -> list[str]:
    """The paths one call touches: its path argument (a search root defaults to ``.``) and, for ``Glob``,
    the fixed prefix of an absolute pattern; for ``Bash``, the command's path-looking words."""
    if tool_name == "Bash":
        command = args.get("command")
        return list(command_policy.path_arguments(command)) if isinstance(command, str) else []
    raw = args.get(_REACH_PATH_ARG[tool_name])
    targets = [raw if isinstance(raw, str) and raw else "."]
    pattern = args.get("pattern")
    if tool_name == "Glob" and isinstance(pattern, str) and os.path.isabs(pattern):
        targets.append(os.path.dirname(pattern[: m.start()]) if (m := _GLOB_CHARS.search(pattern)) else pattern)
    return targets

# Layer 0a (SOFT-3290): the two tools that carry a filesystem-reaching STRING the FUSE scope guard
# judges, and the arg key each one carries it in. ``Bash`` is the load-bearing door; ``run_python``
# is best-effort (an AST/text scan cannot see a path assembled at runtime). The code-dev ``bash`` tool
# (scigent_tools MCP, a pooled shell; plan 3.3) is a shell door like ``Bash`` and is judged the same way.
_FUSE_SCOPED_TOOLS = {"Bash": "command", "bash": "command", "run_python": "code"}
_FUSE_SHELL_TOOLS = frozenset({"Bash", "bash"})


# Layer 0s (TL-1): ``secret_read_denial`` (imported above, re-exported for callers) judges a
# Read/Glob/Grep against the protected secret locations. Its logic and its model-facing refusal both
# live in :mod:`scigent.kernel.secret_paths`, the one home; on the Claude Code CLI backend the
# worker's PreToolUse hook calls the same function (Read/Glob/Grep are auto-allowed there, so
# ``can_use_tool`` — and this gate — never sees them).


# SOFT-2516 (removal): the Layer-2 fail-open MARKER. No longer stored anywhere (the per-turn
# ``_turn_cache`` dedup is gone — the gate always reviews). It only distinguishes a transport/unexpected
# fail-open (allow un-reviewed → fall through to the composite emit) from a real
# ReviewedPlan verdict, within a single ``decide`` call.
_REVIEWER_UNAVAILABLE = object()


# SOFT-1369(a): per-tool tally of reviewer fail-opens this process. The DURABLE per-event record
# is the tool_audit row (result_summary matching "%reviewer:unavailable-{timeout,transport,error}" —
# SOFT-2470 composes a "soul:green+" prefix onto it whenever the tool is also CONSEQUENTIAL); this
# in-process counter makes the AGGREGATE rate queryable + testable, so a regressed budget surfaces
# as a spike rather than a silent skip.
_reviewer_fail_open_counts: dict[str, int] = {}


def reviewer_fail_open_counts() -> dict[str, int]:
    """Snapshot of per-tool reviewer fail-open counts (observability)."""
    return dict(_reviewer_fail_open_counts)


def _reset_reviewer_fail_open_counts_for_tests() -> None:
    """Test hatch (scigent_dev rule 6) — clear the module-level counter."""
    _reviewer_fail_open_counts.clear()


# SOFT-2471/SOFT-3647: per-tool tally of policy-allowed reviewer advisories this process — either
# the generic unattended advisory path or the submit-specific blocking-only policy.
# Distinct from a fail-open (that is infra; this is a real verdict the severity policy allowed). The
# tool_audit row (result_summary="reviewer:advisory-allowed", success=True) hides the verdict from a
# success/summary query; this counter makes "an autonomous run proceeded past a flagged call" a
# queryable/testable aggregate rather than a signal buried only in the reasoning-trace table.
_reviewer_advisory_allowed_counts: dict[str, int] = {}


def reviewer_advisory_allowed_counts() -> dict[str, int]:
    """Snapshot of per-tool policy-allowed advisory counts (observability)."""
    return dict(_reviewer_advisory_allowed_counts)


def _reset_reviewer_advisory_allowed_counts_for_tests() -> None:
    """Test hatch (scigent_dev rule 6) — clear the module-level counter."""
    _reviewer_advisory_allowed_counts.clear()


# SOFT-2707/2471 finding H5 (review follow-up), X1: per-tool tally of advisory-only ALLOWs whose
# worker-facing ``GateDecision.advisory`` text has NO carrier. The kernel tool loop appends the advisory
# to the model-facing tool_result (``append_reviewer_advisory``). On an in-provider tool loop the
# permission verdict (``PermissionResultAllow``) has no worker-facing text field, so the advisory rides
# the tool RESULT instead: ``build_can_use_tool`` parks it by tool_use id (``park_worker_advisory``) and
# the MCP worker seam appends it to that call's result (``take_worker_advisory``). Only a call whose
# result never passes through the MCP seam (a provider builtin such as Bash) has no carrier; that drop
# is logged and counted here so it stays observable.
_reviewer_advisory_dropped_counts: dict[str, int] = {}

#: The model-facing delimiter for a reviewer advisory on an allowed call: one authored home for both
#: tool seams. It marks the text as reviewer feedback, not tool output, and says not to retry.
_REVIEWER_ADVISORY_HEADER = (
    "\n\n---\n[reviewer advisory — policy allowed this call despite a non-blocking concern; note it and "
    "carry it into your reporting, do NOT retry the call]:\n"
)


def append_reviewer_advisory(content: str, advisory: str) -> str:
    """``content`` with the reviewer's allowed-call ``advisory`` appended under the shared delimiter."""
    return content + _REVIEWER_ADVISORY_HEADER + advisory


# Advisories parked by tool_use id until the MCP worker seam serves that call's result. Bounded: a call
# the provider never executes would otherwise leave its entry behind; the oldest entry is evicted first.
_WORKER_ADVISORY_CAP = 256
_worker_advisories: dict[str, str] = {}
_worker_advisories_lock = threading.Lock()


def park_worker_advisory(tool_use_id: str, advisory: str) -> None:
    """Hold ``advisory`` for the in-provider call ``tool_use_id`` until its result is served."""
    with _worker_advisories_lock:
        _worker_advisories.pop(tool_use_id, None)
        _worker_advisories[tool_use_id] = advisory
        while len(_worker_advisories) > _WORKER_ADVISORY_CAP:
            _worker_advisories.pop(next(iter(_worker_advisories)))


def take_worker_advisory(tool_use_id: str | None) -> str | None:
    """Remove and return the advisory parked for ``tool_use_id`` (``None`` when there is none)."""
    if not tool_use_id:
        return None
    with _worker_advisories_lock:
        return _worker_advisories.pop(tool_use_id, None)


def _reset_worker_advisories_for_tests() -> None:
    """Test hatch — drop every parked advisory."""
    with _worker_advisories_lock:
        _worker_advisories.clear()


def reviewer_advisory_dropped_counts() -> dict[str, int]:
    """Snapshot of per-tool counts of advisories that had no carrier to the worker (H5)."""
    return dict(_reviewer_advisory_dropped_counts)


def _reset_reviewer_advisory_dropped_counts_for_tests() -> None:
    """Test hatch (scigent_dev rule 6) — clear the module-level counter."""
    _reviewer_advisory_dropped_counts.clear()


# SOFT-1171: shown when the reviewer has denied the same tool max_revise_rounds times this turn.
# The gate stops calling the reviewer and returns this terminal verdict, signalling the worker to
# STOP revising and surface the concerns to the user rather than burn more reviewer calls.
_REVISIONS_EXHAUSTED_MSG = (
    "**Reviewer verdict: BLOCKED (revisions exhausted)**\n"
    "This call has been revised and re-reviewed {n} times this turn and still does not pass. "
    "Stop revising and surface the reviewer's concerns to the user for a decision instead of retrying."
)


@dataclass(frozen=True)
class GateDecision:
    """A synchronous governance verdict for one tool call.

    ``allow`` — may the tool execute? ``message`` — the denial text fed back to the caller (an
    ``is_error`` tool_result on the kernel tool loop; the ``PermissionResultDeny`` message on an
    in-provider loop). ``result_summary`` — a short audit tag the kernel records in
    ``tool_audit``. SOFT-2470: a gated call is audited by exactly ONE row **from Layers 0/1/2**,
    whose tag is a COMPOSITE of those layers' outcomes (``"layer0:deny"``, ``"soul:red"``,
    ``"soul:green+reviewer:red"``, ``"soul:green+reviewer:unavailable-timeout"``, …), so both the soul
    and reviewer verdicts survive in a single record — reversing SOFT-1227's two contradicting rows.
    NOT folded in: on the kernel loop an EXECUTED call adds its result row from ``_finish_tool_call``.
    So the invariant is one row per gate VERDICT, not one row per call. ``gate_red`` — the EXPLICIT §6
    skill-failure signal (a soul-red or reviewer-red deny), replacing the kernel's old inference
    from row shape (``not success and result_summary is None``); yellow / layer0 denies do NOT set it.
    """

    allow: bool
    message: str = ""
    result_summary: str = ""
    gate_red: bool = False
    # SOFT-2471 Part B contract (review follow-up): on an unattended advisory-only ALLOW the reviewer's
    # advisory concerns must reach the WORKER as text, not only tool_audit / the trace buffer. This
    # carries that text so it can be appended to the model-facing ``tool_result`` (the kernel dispatch,
    # or the MCP worker seam via ``park_worker_advisory``; is_error=False — advice must not turn an
    # allow into a retry). Empty on every other verdict.
    advisory: str = ""
    # Structured gate-injection metadata for transcript tagging. Transcript assembly must not infer
    # this state by parsing prose.
    skill_name: str | None = None
    skill_body_bearing: bool = False
    # SOFT-3395 (silent parallel delivery): the framed governing manual this call carries, appended
    # by the dispatcher to the call's model-facing ``tool_result``. Deliberately NOT ``message``
    # (denial text, which the kernel loop funnels into ``_denials`` and would re-deny on) and NOT
    # ``advisory`` (skipped on ``is_error`` and on non-string content — a governed FIRST call is
    # exactly the one most likely to fail or return image blocks). Non-empty on at most one call per
    # manual per batch, on allow AND deny verdicts alike: the gate publishes the loaded bit when it
    # reads the body, so a manual dropped because a later layer denied would never be re-offered.
    skill_manual: str = ""
    # Throttling plan §D / review G5: the ONLY carrier of "ask". Set on an ALLOW (the layers above found
    # no objection) when the session's mode policy wants a decision from an ancestor or the user; the
    # in-provider callback then waits on the permission broker (``scigent.permissions``). A deny is final
    # and never asks.
    ask: bool = False
    # Set with ``ask`` for a root's write outside its reach: the path only the user may approve (never a tool grant).
    ask_path: str = ""


def _compose_tag(soul: str | None, reviewer: str | None, *, skill: str | None = None) -> str:
    """Compose the single SOFT-2470 audit tag from each layer's outcome. A ``soul:`` segment appears
    only when the call was soul-checked, so ``allow`` (never checked) stays distinct from ``soul:green``
    (checked, passed); ``reviewer:`` is added only when the reviewer ran. Pure — no gate state."""
    parts = [skill] if skill else []
    if soul:
        parts.append(f"soul:{soul}")
    if reviewer:
        parts.append(f"reviewer:{reviewer}")
    return "+".join(parts) if parts else "allow"


def _compose_budget_tag(soul: str | None, budget: str, *, skill: str | None = None) -> str:
    """Compose a programmatic budget outcome without implying an LLM reviewer ran."""
    parts = [skill] if skill else []
    if soul:
        parts.append(f"soul:{soul}")
    parts.append(f"budget:{budget}")
    return "+".join(parts)


def _emit_verdict(
    audit: Callable[..., None] | None,
    tool_name: str,
    args: dict[str, Any],
    *,
    allow: bool,
    message: str,
    result_summary: str,
    success: bool,
    error: str | None = None,
    gate_red: bool = False,
    advisory: str = "",
    skill_name: str | None = None,
    skill_body_bearing: bool = False,
    skill_manual: str = "",
    escalation: EscalationOutcome | None = None,
) -> GateDecision:
    """Fire the injected ``audit`` callback ONCE — SOFT-2470's single convergence-point emit — and
    return the matching :class:`GateDecision`. ``audit`` is the per-call bound callback (or ``None``
    when unwired); ``tool_name``/``args`` are threaded in so this lives at module scope rather than
    being re-created as a closure on every :meth:`ToolGate.decide` call. ``advisory`` (SOFT-2471) is
    worker-facing advisory text carried on an allow — it does NOT enter the audit row (that already
    holds the advisory texts in ``error``). ``effective_ok`` is derived from this function's
    authoritative ``allow`` verdict: denials terminate the existing gate row with ``False`` while
    allows remain ``None`` because their dispatch/effect outcome has not happened yet. This is an
    outcome on the one verdict row, never a second audit event.

    ``escalation`` (SOFT-2518) — set to the bare reviewer tag on a TERMINAL-blocking outcome
    (``"revisions-exhausted"`` / ``"truncated"`` / ``"malformed"``) so the kernel's audit sink can
    accrue it for the unattended-wake escalation. ``None`` (the default) for every allow, fail-open,
    advisory-allow, and mid-loop revise deny — those are not terminal and must not escalate. It rides
    the audit callback only; ``GateDecision`` is unchanged (neither loop's verdict mapping reads it)."""
    if audit is not None:
        audit(
            tool_name=tool_name,
            args=args,
            success=success,
            error=error,
            result_summary=result_summary,
            gate_red=gate_red,
            escalation=escalation,
            effective_ok=False if not allow else None,
        )
    return GateDecision(
        allow,
        message,
        result_summary,
        gate_red,
        advisory,
        skill_name,
        skill_body_bearing,
        skill_manual,
    )


class ToolGate:
    """The single tool-call governance orchestrator — SDK-free, synchronous.

    Composes the layers (Layer 0a FUSE scope guard, Layer 0 builtin write/exec sandbox, Layer 1
    soul gate on CONSEQUENTIAL calls, Layer 2 gpt-5 reviewer on ``expensive`` calls) and
    returns a :class:`GateDecision`. BOTH
    tool loops use this one implementation:

    * a worker provider that owns its tool loop gets a ``ToolGate`` wrapped in an async
      ``can_use_tool`` callback (:func:`build_can_use_tool`) that offloads ``decide`` to a thread (the
      reviewer is a blocking network call) and maps the verdict to the SDK's ``PermissionResult`` types;
    * the kernel tool loop (a provider that does not own its loop), ``request_tool`` escalation and
      fan-out children call :meth:`decide` / :meth:`decide_batch` directly — no event loop.

    ``audit`` + the ``on_gate_dialog`` hook are OPTIONAL injected callbacks. Both shells wire them
    (so every gated call is audited + the reviewer dialog captured); a bare construction leaves them
    ``None``. Reviewer state (revise-round
    counts plus unattended advisory metrics) is guarded by a lock, so :meth:`decide_batch` can evaluate a batch in
    parallel — Layers 0/1 are pure functions; only the reviewer layer touches shared state.

    Layer semantics (0/1/2 unchanged from the pre-refactor inline gate):

    Layer 0 (d1, SOFT-1306): active only when ``write_policy`` is wired. ``Write``/``Edit``/
    ``NotebookEdit`` → ``write_policy.check_write``; ``Bash`` → ``command_policy.evaluate_bash`` (+ a
    ``soul_check`` on the command). ``allow``→allow, ``deny``→deny — **two outcomes, no third**. An
    ``escalate``→audited-allow branch existed until SOFT-2372 step 2; it was generic over *both*
    Layer-0 producers, so a decision from the **write** path carrying that flag would have been
    allowed without review too. Read/Glob/Grep + ``mcp__scigent_tools__*`` have no Layer-0 opinion → fall
    through — except Layer 0s (TL-1, unconditional): a Read/Glob/Grep aimed at a protected secret
    location (:mod:`scigent.kernel.secret_paths`) is denied as ``layer0:secret-read``.
    Layer 0r (when ``reach`` is wired): Read/Write/Edit/NotebookEdit/Glob/Grep targets and Bash path
    arguments outside the session's reach are denied for a delegated child (``layer0:reach-deny``); a
    root's write there that the write policy does not sanction is an ALLOW with ``ask`` (the user decides).
    Layer 1 (Phase C): CONSEQUENTIAL calls are soul-checked; red→deny; green falls THROUGH to
    Layer 2 (a tool can be both). Layer 2 (SOFT-1172/2471): attended red/yellow verdicts deny, while an
    unattended non-green verdict may proceed only when every issue is advisory. It ALWAYS reviews
    (SOFT-2516 dropped per-turn/verdict dedup — no reuse), is bounded by ``max_revise_rounds``, and fails
    OPEN on reviewer infra error. Since #1037 Layer 2 also obeys ``reviewer_enabled`` — the operator's
    process-wide policy, off by default. Both facts meet in ONE expression in :meth:`decide`
    (``reviewer_available``); no caller re-derives them.
    """

    def __init__(
        self,
        *,
        consequential: set[str] | frozenset[str],
        audit: Callable[..., None] | None = None,
        expensive: frozenset[str] | set[str] = frozenset(),
        reviewer: Callable[[str, str], ReviewedPlan] | None = None,
        reviewer_enabled: bool = True,
        user_request: str = "",
        user_message_id: int | None = None,
        bypass_review: bool = False,
        on_gate_dialog: Callable[[ReviewedPlan, str], None] | None = None,
        write_policy: WritePolicy | None = None,
        max_revise_rounds: int = 3,
        unattended: bool = False,
        budget_policy: Callable[[str, dict[str, Any], int], tuple[str, str]] | None = None,
        budget_scope: Callable[[str, dict[str, Any]], str | None] | None = None,
        cost_arm: Callable[[str, dict[str, Any]], bool] | None = None,
        open_asks: Callable[[], tuple[OpenAsk, ...] | None] | None = None,
        skill_gate: SkillGate | None = None,
        tool_precheck: Callable[[str, dict[str, Any]], None] | None = None,
        tool_precondition: Callable[[str, dict[str, Any]], None] | None = None,
        reach: Callable[[str, bool], Any] | None = None,
    ) -> None:
        self._consequential = consequential
        self._audit = audit
        self._expensive = expensive
        self._reviewer = reviewer
        # #1037: the operator's process-wide Layer-2 policy, threaded in rather than read from
        # ``ScigentConfig`` here — the gate takes injected callbacks/values only and never imports config.
        # Defaults True so a caller that predates the flag (and every direct construction in tests)
        # behaves exactly as before; the kernel's two gate builders pass ``config.reviewer_enabled``.
        # Note the direction of the default: forgetting to thread it arms MORE review, never less.
        self._reviewer_enabled = reviewer_enabled
        self._user_request = user_request
        self._user_message_id = user_message_id
        self._bypass_review = bypass_review
        self._on_gate_dialog = on_gate_dialog
        self._write_policy = write_policy
        self._max_revise_rounds = max_revise_rounds
        # SOFT-2471 Part C: on an UNATTENDED turn (headless daemon wake, nobody on the callbacks)
        # the reviewer gate blocks only on BLOCKING-severity concerns; an advisory-only non-green
        # verdict allows the call. Default False keeps every attended caller's red/yellow-deny.
        self._unattended = unattended
        # SOFT-2519: the folded rabbit-hole budget policy. ``(tool, args, in_turn_denials) ->
        # (verdict, message)`` where verdict ∈ {proceed, intervene, block}. The kernel supplies it
        # with durable state (prior job-failures + prior-turn denials + intervention markers); the
        # gate stays generic and just routes the three outcomes. None → legacy per-turn terminal.
        self._budget_policy = budget_policy
        self._budget_scope = budget_scope
        self._budget_denials: dict[tuple[str, str | None], int] = {}
        self._revise_attempts: dict[str, int] = {}  # SOFT-1171: reviewer denials per tool this turn
        self._review_rounds: dict[str, int] = {}  # genuine reviewer calls per tool this turn
        self._lock = threading.Lock()  # guards reviewer state so decide_batch can run in parallel
        self._reviewer_packet_namespaces: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        self._reviewer_persona_scopes: tuple[tuple[str, str], ...] | None = None
        # SOFT-3163: ``() -> tuple[OpenAsk, ...] | None`` returning the session's LIVE open
        # workstreams — the delegates and background jobs that have not delivered — for the
        # packet's OPEN ASKS block. It takes NO
        # arguments: an open ask is a property of the SESSION, not of the
        # call being graded, so there is nothing about ``(tool, args)`` for it to match on. ``None``
        # (never wired) and an empty/``None`` return both mean "no block" — the renderer already
        # omits an empty tuple rather than asserting the session has no open asks. The gate holds no
        # ``state_db``/``session_id``; the kernel closure owns the durable reads and its totality.
        self._open_asks = open_asks
        # The per-DISPATCH-BATCH snapshot, cleared by :meth:`begin_dispatch_batch`. See
        # ``_open_asks_locked`` for why the batch — not the gate, and not the call — is the unit.
        self._open_asks_batch: tuple[OpenAsk, ...] | None = None
        # SOFT-2515: cost-proportional arming. ``(tool, args) -> bool``: True iff the FULL reviewer
        # is warranted for this call. Returns False to drop an armed+consequential tool to Layer-1
        # soul only — a below-floor cheap run. None → always warranted (byte-identical to pre-SOFT-2515
        # arming). The predicate prices the call; the gate just routes the outcome.
        self._cost_arm = cost_arm
        self._skill_gate = skill_gate
        # Generic fail-closed policy hooks. The precheck runs before every
        # Layer-0 decision; the consuming precondition runs after the governing
        # manual has been resolved/delivered for this call.
        self._tool_precheck = tool_precheck
        self._tool_precondition = tool_precondition
        # Layer 0r: ``(path, write) -> AccessVerdict`` of this session's reach (``access.reach_check``).
        self._reach = reach

    def _reviewer_packet_namespaces_locked(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return request-cached namespaces while the caller holds ``self._lock``.

        The sole production caller is inside Layer 2's locked region. This helper must never
        reacquire ``self._lock``: it is a non-reentrant :class:`threading.Lock`.
        It also must not raise :class:`Exception`: the caller is inside the outer reviewer
        fail-open net, so namespace-loading faults must remain a marked, namespace-blind
        review rather than becoming an unreviewed allow. The loader owns that totality.
        """
        if self._reviewer_packet_namespaces is None:
            self._reviewer_packet_namespaces = _load_reviewer_packet_namespaces()
        return self._reviewer_packet_namespaces

    def _reviewer_persona_scopes_locked(self) -> tuple[tuple[str, str], ...]:
        """Return request-cached bundled scope evidence while the caller holds ``self._lock``.

        This helper must not reacquire the gate's non-reentrant lock. Its total loader is
        invoked exactly once per gate, including when evidence is unavailable.
        """
        if self._reviewer_persona_scopes is None:
            self._reviewer_persona_scopes = _load_reviewer_persona_scopes()
        return self._reviewer_persona_scopes

    def _open_asks_locked(self) -> tuple[OpenAsk, ...]:
        """Return THIS DISPATCH BATCH's open asks while the caller holds ``self._lock``.

        Like its two sibling helpers this must never reacquire the gate's non-reentrant lock. Unlike
        them it may raise: the sole caller sits inside the packet-context ``try`` whose documented
        degradation is a BASELINE packet that is still reviewed, so a fault here costs enrichment,
        never the review. The production callback (``ScigentAgent._open_asks``) is itself total and
        returns ``None`` on any fault, so that path is reachable only for a non-total injected one.

        **Cached per BATCH — deliberately neither per-gate nor per-call.**

        Per-gate (what ``_reviewer_packet_namespaces_locked`` and ``_reviewer_persona_scopes_locked``
        do) is wrong here because those two read the bundled manifests, which are immutable for the
        process, while open asks are LIVE session state: within one request a delegate finishes or a
        background job lands. A gate lives for the whole request, so a
        per-gate cache would freeze the first batch's picture of the session and hand every later
        review a view that has already moved on — the stale-framing failure this ticket exists to
        fix, merely relocated from ``USER REQUEST`` to the block meant to correct it.

        Per-call is wrong in the other direction: the calls in one batch are decided CONCURRENTLY (``agent.py``'s
        ``ex.submit(contextvars.copy_context().run``), so a per-call read would let a co-batched
        tool's side effects race its siblings' packets and leave one batch's reviews disagreeing
        about the same session. ``request_tool``'s execute-on-behalf re-entry reuses the batch value.

        So the batch is the unit and the invalidation point is the per-batch seam,
        :meth:`begin_dispatch_batch` — one read per batch. A gate that never starts a batch
        (direct/test construction) reads once and keeps it: that is the "never wired" shape, which
        has no batches to go stale across.
        """
        if self._open_asks is None:
            return ()
        if self._open_asks_batch is None:
            asks = self._open_asks()
            # ``None`` and ``()`` are the same answer — "nothing open" — and both are cached, so a
            # session with no open asks pays one read per batch rather than one per armed call.
            self._open_asks_batch = tuple(asks) if asks else ()
        return self._open_asks_batch

    def begin_dispatch_batch(self) -> None:
        """Start a new dispatch batch: drop the per-batch open-ask snapshot.

        Called once per dispatch batch by the kernel, so the next batch re-reads live session state
        (a delegate that has since finished) instead of inheriting a picture the request has
        already moved past. Within a batch the snapshot stays stable — the batch's calls are decided
        concurrently and must not disagree about the session.
        """
        self._open_asks_batch = None

    def _review_blocks(self, review: ReviewedPlan, *, tool_name: str) -> bool:
        """Does this reviewer verdict block the call? (SOFT-2471 Part C — the single policy chokepoint.)

        SOFT-2471 policy: attended red/yellow blocks; unattended non-green
        blocks unless it carries a non-empty advisory-only issue list. A bare non-green verdict
        remains fail-closed in every policy.
        """
        # Defense-in-depth: a green verdict that nonetheless itemizes a BLOCKING issue is an
        # incoherent reviewer output the schema does not forbid (verdict and per-issue severity are
        # independent fields). Trusting the green here would let a stated blocking concern through —
        # a fail-OPEN. So a blocking issue blocks regardless of the verdict label, on BOTH paths.
        if review.blocking_issues:
            return True
        if review.verdict == "green":
            return False
        if not self._unattended:
            return review.verdict in {"red", "yellow"}
        advisory_only = len(review.issues) >= 1 and all(i.severity == "advisory" for i in review.issues)
        return not advisory_only

    def _budget_decision_locked(
        self,
        *,
        audit: Callable[..., None] | None,
        tool_name: str,
        args: dict[str, Any],
        soul_outcome: str | None,
        reviewer_will_run: bool,
        skill_segment: str | None,
        skill_name: str | None,
        skill_manual: str = "",
    ) -> GateDecision | None:
        """Evaluate the durable/legacy brake while the caller holds ``self._lock``.

        ``skill_manual`` is forwarded, not consulted: a budget brake is still a deny that must carry
        the manual the gate already marked loaded (see ``ToolGate.decide``'s skill block)."""
        apply_legacy_ceiling = self._budget_policy is None
        if self._budget_policy is not None:
            # P2a: durable counts are scoped per artifact; this in-memory count holds only reviewer
            # denials from the current turn and stays zero when the reviewer callback is absent.
            scope = self._budget_scope(tool_name, args) if self._budget_scope is not None else None
            budget_key = (tool_name, scope)
            verdict, message = self._budget_policy(tool_name, args, self._budget_denials.get(budget_key, 0))
            # SOFT-3506: "replan"/"escalate" are new, MORE severe denying verdicts layered above
            # the existing block/intervene pacing ladder — see ``evaluate_rabbit_hole_budget``.
            # Both DENY the call here (enforced at the gate, not left to the model to honor the
            # message) exactly like block/intervene already do.
            _BUDGET_DENY_TAGS = {
                "block": "budget-hardblock",
                "intervene": "budget-intervention",
                "replan": "budget-replan-forced",
                "escalate": "budget-lineage-escalation",
            }
            if verdict in _BUDGET_DENY_TAGS:
                if verdict in {"intervene", "replan"}:
                    # A replan, like an intervention, resets the in-memory current-turn denial
                    # count: the host is expected to change its plan, so the old count no longer
                    # describes the (now-different) approach it will try next.
                    self._budget_denials[budget_key] = 0
                tag = _BUDGET_DENY_TAGS[verdict]
                if reviewer_will_run:
                    result_summary = _compose_tag(soul_outcome, tag, skill=skill_segment)
                    escalation = tag if verdict in {"block", "escalate"} else None
                else:
                    # SG-4 inventory: audit storage/CLI/schedulers pass unknown segments through;
                    # denial counters ignore non-reviewer segments; StateDB's
                    # error classifier explicitly excludes these budget controls.
                    result_summary = _compose_budget_tag(soul_outcome, tag.removeprefix("budget-"), skill=skill_segment)
                    escalation = None
                return _emit_verdict(
                    audit,
                    tool_name,
                    args,
                    allow=False,
                    message=message,
                    result_summary=result_summary,
                    success=False,
                    error=message,
                    escalation=escalation,
                    skill_name=skill_name,
                    skill_manual=skill_manual,
                    skill_body_bearing=bool(skill_manual),
                )
            if verdict == "legacy":
                apply_legacy_ceiling = True
            # verdict == "proceed" → governed and under budget; continue to optional review.
        if apply_legacy_ceiling and self._revise_attempts.get(tool_name, 0) >= self._max_revise_rounds:
            return _emit_verdict(
                audit,
                tool_name,
                args,
                allow=False,
                message=_REVISIONS_EXHAUSTED_MSG.format(n=self._max_revise_rounds),
                result_summary=_compose_tag(soul_outcome, "revisions-exhausted", skill=skill_segment),
                success=False,
                error=f"reviewer denied {tool_name} {self._max_revise_rounds}x this turn; revisions exhausted",
                escalation="revisions-exhausted",
                skill_name=skill_name,
                skill_manual=skill_manual,
                skill_body_bearing=bool(skill_manual),
            )
        return None

    def decide_batch(self, tool_calls: list[tuple[str, dict[str, Any]]], *, max_workers: int = 8) -> list[GateDecision]:
        """Evaluate a batch of ``(tool_name, args)`` calls, order-preserving. Layers 0/1 (write/command
        sandbox + soul) are pure and run **fully in parallel** across the batch — that's the common
        case (Read/Glob/Grep/Write/Edit/Bash/scigent_tools). The reviewer layer (Layer 2) is **serialized**
        by ``self._lock`` — the gpt-5 call runs under it — so 2+ ``expensive`` tools in one batch would
        review one-at-a-time. That's fine in practice: a batch realistically has at most one expensive
        tool, so the lock is effectively uncontended. See SOFT-1915."""
        calls = list(tool_calls)
        skill_batch = self._skill_gate.new_batch() if self._skill_gate is not None else None
        if len(calls) <= 1:
            return [self.decide(name, args, _skill_batch=skill_batch) for name, args in calls]
        with ThreadPoolExecutor(max_workers=min(len(calls), max_workers), thread_name_prefix="scigent-gate") as ex:
            return list(ex.map(lambda c: self.decide(c[0], c[1], _skill_batch=skill_batch), calls))

    def _reach_verdict(self, tool_name: str, args: dict[str, Any]) -> tuple[str, str, str] | None:
        policy = self._write_policy
        if self._reach is None:
            return None
        return reach_verdict(
            tool_name, args, self._reach, cwd=policy.cwd if policy else None, roots=policy.roots if policy else ()
        )

    def _reach_outcome(
        self, tool_name: str, args: dict[str, Any], reach: tuple[str, str, str], audit: Callable[..., None] | None
    ) -> GateDecision:
        """The audited Layer-0r verdict: a deny, or (a root's write outside its reach) an allow that asks."""
        verdict, reason, path = reach
        tag = f"layer0:reach-{verdict}"
        if audit:
            audit(
                tool_name=tool_name,
                args=args,
                success=verdict == "ask",
                error=reason,
                result_summary=tag,
                effective_ok=None if verdict == "ask" else False,
            )
        if verdict == "ask":
            return GateDecision(True, reason, tag, ask=True, ask_path=path)
        return GateDecision(False, reason, tag)

    def new_skill_batch(self) -> SkillGateBatch | None:
        """A fresh skill-claim batch for this gate (``None`` when no skill gate is wired). The per-agent
        rotation seam (:class:`AgentSkillBatches`) uses this instead of reaching into the gate."""
        return self._skill_gate.new_batch() if self._skill_gate is not None else None

    def cheap_decide(self, tool_name: str, args: dict[str, Any]) -> GateDecision:
        """The deterministic, side-effect-free subset of :meth:`decide` (wave 2, fan-out PreToolUse).

        Runs the SAME code as :meth:`decide` — tool precheck, dry-run allowlist, Layer 0a FUSE scope, Layer 0 write/command sandbox (+ Bash soul), Layer 1 soul —
        on a shallow view of this gate with every stateful or networked collaborator detached: no
        audit row, no reviewer (Layer 2), no skill claim, no budget/revise counters, no precondition,
        no gate dialog. So it never blocks on the network and never writes, and a later full
        :meth:`decide` for the same call (the ``can_use_tool`` second layer) audits exactly once.

        Used by ``FanoutGate.pre_tool_use``: PreToolUse is the only gate that sees auto-allowed child
        tools (Read/Glob/Grep, read-only Bash; spike S1c), and S10 forbids awaiting the network there.
        """
        view = copy.copy(self)
        view._audit = None
        view._reviewer = None
        view._reviewer_enabled = False
        view._expensive = frozenset()
        view._cost_arm = None
        view._budget_policy = None
        view._budget_scope = None
        view._budget_denials = {}
        view._revise_attempts = {}
        view._review_rounds = {}
        view._open_asks = None
        view._open_asks_batch = None
        view._on_gate_dialog = None
        view._skill_gate = None
        view._tool_precondition = None
        view._lock = threading.Lock()
        return view.decide(tool_name, args)

    def decide(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        on_behalf: bool = False,
        _skill_batch: SkillGateBatch | None = None,
    ) -> GateDecision:
        """Run the four layers synchronously for one tool call and return a :class:`GateDecision`.
        Fires the injected ``audit`` / ``on_gate_dialog`` callbacks when wired.

        ``on_behalf`` (k4/SOFT-1721): ``request_tool``'s execute-on-behalf re-entry sets this so every audit
        from this decision is tagged ``on_behalf=True`` — the kernel's audit folds it into its drain-covered
        span check (a drain-covered worker call is spanned post-return from its ``tool_event``, so the gate
        audit must NOT also span it). Bound once here into ``_audit`` → the audit sites below are untouched;
        default ``False`` keeps both loops' gate calls byte-identical."""
        args = args or {}
        _audit = (lambda **kw: self._audit(on_behalf=on_behalf, **kw)) if self._audit is not None else None
        normalized = _normalize_tool_name(tool_name)
        if self._tool_precheck is not None:
            try:
                self._tool_precheck(normalized, args)
            except Exception as exc:  # noqa: BLE001 — an injected policy must fail closed
                message = str(exc) or f"{normalized}: precheck denied"
                if _audit:
                    _audit(
                        tool_name=normalized,
                        args=args,
                        success=False,
                        error=message,
                        result_summary="precheck:deny",
                        effective_ok=False,
                    )
                return GateDecision(False, message, "precheck:deny")
        # Layer 0s — secret-read guard (TL-1). UNCONDITIONAL, like Layer 0a: protecting the secret
        # store is not a per-session sandbox choice, and Read/Glob/Grep are not write-policy tools.
        # This is the door for a worker provider's own builtins (the CLI's PreToolUse hook calls the same
        # predicate for auto-allowed reads). One tag, so forensics can separate
        # a secret refusal from a scope or destructive-command refusal.
        _secret_reason = secret_read_denial(
            normalized, args, cwd=self._write_policy.cwd if self._write_policy is not None else None
        )
        if _secret_reason is not None:
            if _audit:
                _audit(
                    tool_name=normalized,
                    args=args,
                    success=False,
                    error=_secret_reason,
                    result_summary="layer0:secret-read",
                    effective_ok=False,
                )
            return GateDecision(False, _secret_reason, "layer0:secret-read")

        # Layer 0a — FUSE scope guard (SOFT-3290). ``/dbfs`` is a FUSE mount over object storage; a
        # ``/``-rooted or mount-enumerating walk can wedge it into unkillable D-state for EVERY lane
        # on the host, recoverable only by an operator remount. SOFT-2991 scoped the agent's own
        # file tools (Glob/Grep/Read) inside their implementations; Bash command strings and
        # ``run_python`` bodies never pass through those, and live audit rows show specialists
        # walking the mount through both doors under ``layer0:allow``.
        #
        # POSITION AND CONDITIONALITY ARE BOTH LOAD-BEARING:
        #  * BEFORE Layer 0, so the hazard is judged before the write/command sandbox and cannot be
        #    reached by a shape that sandbox happens to have no opinion on.
        #  * UNCONDITIONAL on ``write_policy``, unlike Layer 0 itself. This is a cluster-safety
        #    interlock, not a per-session sandbox: a gate constructed without a write policy must
        #    not silently run with the mount unguarded, and ``run_python`` is not a write-policy
        #    tool at all, so keying it on that policy would leave the door it came through open.
        #
        # The guard decides by STRING ANALYSIS ONLY and fails OPEN on internal analyzer errors — see
        # :mod:`scigent.kernel.fuse_scope` for why probing the mount to decide is the one thing it must
        # never do. Constructible nesting-budget exhaustion is a normal DENY, not an exception path.
        # Its denial carries its own tag so forensics can separate a scope refusal from a destructive-
        # command refusal.
        _fuse_name = _normalize_tool_name(tool_name)
        if _fuse_name in _FUSE_SCOPED_TOOLS:
            _raw_text = args.get(_FUSE_SCOPED_TOOLS[_fuse_name], "")
            _raw_text = _raw_text if isinstance(_raw_text, str) else ""
            _fuse = (
                fuse_scope.evaluate_bash_scope(_raw_text)
                if _fuse_name in _FUSE_SHELL_TOOLS
                else fuse_scope.evaluate_python_scope(_raw_text)
            )
            if not _fuse.allow:
                if _audit:
                    _audit(
                        tool_name=_fuse_name,
                        args=args,
                        success=False,
                        error=_fuse.reason,
                        result_summary="layer0:fuse-deny",
                        effective_ok=False,
                    )
                return GateDecision(False, _fuse.reason, "layer0:fuse-deny")

        # Layer 0r — the session's reach (``permissions/access.py``). A read or a shell path argument
        # outside it is refused only for a delegated child (a root keeps reading as before); a write
        # outside it is refused for a child and asks the user for a root (below, after the write policy).
        policy_writes = tool_name in _WRITE_TOOLS and self._write_policy is not None
        reach = None if policy_writes else self._reach_verdict(tool_name, args)
        if reach is not None and (reach[0] == "deny" or (reach[0] == "ask" and tool_name in _WRITE_TOOLS)):
            return self._reach_outcome(tool_name, args, reach, _audit)

        # Layer 0 — builtin write/exec hard gate (d1). Active only when a WritePolicy is wired.
        if self._write_policy is not None:
            decision = None
            if tool_name in _WRITE_TOOLS:
                raw_path = args.get(_WRITE_PATH_ARG[tool_name], "")
                raw_path = raw_path if isinstance(raw_path, str) else ""
                decision = self._write_policy.check_write(raw_path)
                if not decision.allow and self._write_policy.protected(raw_path) is None:
                    reach = self._reach_verdict(tool_name, args)
                    if reach is not None and reach[0] != "allow":
                        return self._reach_outcome(tool_name, args, reach, _audit)
                    if reach is not None:
                        decision = ALLOW
            elif tool_name == "Bash":
                raw_cmd = args.get("command", "")
                raw_cmd = raw_cmd if isinstance(raw_cmd, str) else ""
                # KR-5: a plain (non-recursive) delete by absolute path is allowed inside the
                # session's sanctioned write roots — the same roots Write/Edit may touch.
                decision = command_policy.evaluate_bash(
                    raw_cmd,
                    allowed_roots=(*self._write_policy.roots, self._write_policy.cwd),
                )
                # SOFT-1369(b): methodology hard-rules cover native Bash too — deny a soul-violating
                # command even when command-safety would allow it (only on the command-policy ALLOW path).
                if decision is not None and decision.allow:
                    _bash_soul = soul_check(raw_cmd)
                    if not _bash_soul.passed:
                        msg = "; ".join(_bash_soul.issues)
                        if _audit:
                            _audit(
                                tool_name=tool_name,
                                args=args,
                                success=False,
                                error=msg,
                                result_summary="layer0:soul-deny",
                                effective_ok=False,
                            )
                        return GateDecision(False, msg, "layer0:soul-deny")
            if decision is not None:
                if decision.allow:
                    if _audit:
                        _audit(
                            tool_name=tool_name,
                            args=args,
                            success=True,
                            error=None,
                            result_summary="layer0:allow",
                            effective_ok=None,
                        )
                    return GateDecision(True, "", "layer0:allow")
                # An `escalate` -> audited-ALLOW branch lived here (SOFT-2372 step 2 removed it).
                # It was reached from BOTH Layer-0 producers, so any escalating decision — including
                # one from `WritePolicy.check_write` — became an allow with no review. Layer 0 now
                # has exactly two outcomes: allow, or deny. A human-in-the-loop channel re-adds an
                # approval step; it does not re-add an auto-allow.
                if _audit:
                    _audit(
                        tool_name=tool_name,
                        args=args,
                        success=False,
                        error=decision.reason,
                        result_summary="layer0:deny",
                        effective_ok=False,
                    )
                return GateDecision(False, decision.reason, "layer0:deny")
            # builtin with no Layer-0 opinion (Read/Glob/Grep) -> fall through to L1/L2.

        # Skill precondition — after every hard local safety decision above, before soul/reviewer
        # work. A successful first delivery rides the eventual tool result; fail-open defects
        # contribute a leading audit segment and continue through later gates.
        skill_segment: str | None = None
        present_skill_name: str | None = None
        skill_manual: str = ""
        # SDK builtins (Read/Glob/Grep/...) and foreign MCP tools keep their existing
        # ungoverned behavior. Bare lowercase names are kernel-loop SCIGENT tools; the prefixed
        # spelling is the same registry over the MCP worker transport.
        _skill_applicable = tool_name.startswith(_SCIGENT_TOOLS_PREFIX) or (
            not tool_name.startswith("mcp__") and normalize_skill_tool_name(normalized) is not None
        )
        if self._skill_gate is not None and _skill_applicable:
            batch = _skill_batch or self._skill_gate.new_batch()
            skill = batch.decide(normalized)
            skill_segment = skill.audit_segment or None
            # The gate never withholds. A resolved manual is carried on the verdict — every verdict,
            # allow or deny — and the dispatcher appends it to this call's model-facing tool_result.
            # Threading it onto the DENY paths too is not defensive tidiness: the gate publishes the
            # loaded bit at the moment it reads the body, so a manual dropped because Layer 1/1b/2
            # later denied THIS call would never be offered again for the whole session.
            skill_manual = skill.manual
            # A resolved owner — delivered now, carried by a sibling of this batch, or already
            # resident — suppresses the legacy post-result fallback on continued verdicts.
            # Fail-open/unmapped outcomes resolved no governing manual, so they intentionally leave
            # that older fallback available.
            if skill.action in ("present", "deliver", "claimed"):
                present_skill_name = skill.skill_name

        if self._tool_precondition is not None:
            try:
                self._tool_precondition(normalized, args)
            except Exception as exc:  # noqa: BLE001 — authority consumption must fail closed
                message = str(exc) or f"{normalized}: precondition denied"
                result_summary = "+".join(part for part in (skill_segment, "precondition:deny") if part)
                if _audit:
                    _audit(
                        tool_name=normalized,
                        args=args,
                        success=False,
                        error=message,
                        result_summary=result_summary,
                        effective_ok=False,
                    )
                return GateDecision(
                    False,
                    message,
                    result_summary,
                    skill_name=present_skill_name,
                    skill_body_bearing=bool(skill_manual),
                    skill_manual=skill_manual,
                )

        # SOFT-2470: a gated call writes EXACTLY ONE tool_audit row, emitted at the single
        # convergence point (_verdict) with a COMPOSITE tag that preserves BOTH the soul and the
        # reviewer outcome (e.g. ``soul:green+reviewer:red``) plus an EXPLICIT ``gate_red`` §6
        # signal — reversing SOFT-1227, where a green soul pass wrote a ``success=True`` row that
        # the reviewer's ``success=False`` row then contradicted for the SAME call. The layers
        # accumulate their outcome into locals (``soul_outcome`` / ``reviewer_outcome``); NOTHING
        # audits mid-decision. ``allow`` (never soul-checked) stays distinct from ``soul:green``
        # (soul-checked, passed) so a consumer can tell the two apart.
        # SOFT-2515: cost-proportional arming. An armed call whose ``cost_arm`` predicate returns False — priced conservatively below the
        # configured USD floor — also drops to Layer-1 soul only (soul_check still runs below, so a
        # soul violation is still caught; only the expensive LLM re-review is skipped). ``cost_suppressed``
        # is kept so the fall-through ALLOW tags the cheap path distinctly for telemetry
        # (soul:green+reviewer:cost-skip).
        cost_suppressed = (
            self._cost_arm is not None and normalized in self._expensive and not self._cost_arm(normalized, args)
        )
        real_armed_call = normalized in self._expensive and not self._bypass_review and not cost_suppressed
        # #1037: THE single place that decides whether Layer 2 is available for this call. Two facts
        # compose here and nowhere else — the reviewer callable exists at all, and the operator's policy
        # permits it. Both gate builders in kernel/agent.py wire the reviewer UNCONDITIONALLY and thread
        # the flag; if either of them re-derived "is the reviewer on?" for itself we would have two
        # answers that can disagree (SOFT-2344). Kept as its own local (not inlined into ``reviewer_will_run``)
        # because the SOFT-2515 cost-skip tag below asks the same question and must give the same answer:
        # tagging ``reviewer:cost-skip`` for a tool whose reviewer is switched off would invent a Layer-2
        # decision that never existed.
        reviewer_available = self._reviewer is not None and self._reviewer_enabled
        reviewer_will_run = real_armed_call and reviewer_available

        # Layer 1 — soul gate (consequential only).
        soul_outcome: str | None = None
        if normalized in self._consequential:
            verdict = soul_check(render_tool_call(tool_name, args))
            if verdict.verdict == "red":
                # A soul red short-circuits before the reviewer and flips the §6 skill-failure signal.
                return _emit_verdict(
                    _audit,
                    normalized,
                    args,
                    allow=False,
                    message="; ".join(verdict.issues) or "soul gate: denied",
                    result_summary=_compose_tag("red", None, skill=skill_segment),
                    success=False,
                    error="; ".join(verdict.issues),
                    gate_red=True,
                    skill_name=present_skill_name,
                    skill_manual=skill_manual,
                    skill_body_bearing=bool(skill_manual),
                )
            soul_outcome = "green"
            # green falls THROUGH to Layer 2 (no early allow — a tool can be both).

        # Layer 2 — reviewer gate (expensive only). Shared state under the lock so decide_batch is safe.
        reviewer_outcome: str | None = None
        # The fail-open's error text, threaded to the single convergence emit. Only the
        # unexpected-error branch sets one (the transport branch audited ``error=None`` pre-SOFT-2470
        # too); without it the emit's ``error=None`` default silently drops the exception string that
        # names WHY the reviewer was unreachable — e.g. a missing ``reviewer.entry.system_prompt.md``.
        unavailable_error: str | None = None
        # SOFT-2471 Part B contract: worker-facing advisory text carried on an unattended
        # advisory-only ALLOW (see the ``review.verdict != "green"`` branch below). Threaded to the
        # final allow emit so either tool seam can append it to the model-facing tool_result.
        advisory_message = ""
        if reviewer_will_run:
            # SOFT-2707 note (reviewer↔persona revise cycle): there is NO verdict cache or dedup — every
            # reviewed call re-reviews. So a future stateful revise cycle re-reviews each round by
            # construction; nothing here reuses a verdict.
            # SOFT-2467: default fail-open tag; the ReviewerTransport handler refines it to
            # ``unavailable-timeout`` on a read-timeout stall.
            unavailable_tag = "unavailable"
            with self._lock:
                budget_decision = self._budget_decision_locked(
                    audit=_audit,
                    tool_name=normalized,
                    args=args,
                    soul_outcome=soul_outcome,
                    reviewer_will_run=True,
                    skill_segment=skill_segment,
                    skill_name=present_skill_name,
                    skill_manual=skill_manual,
                )
                if budget_decision is not None:
                    return budget_decision

                # SOFT-2516 (removal): ALWAYS review — no per-turn dedup. ``_REVIEWER_UNAVAILABLE`` stays as
                # the in-scope fail-open MARKER (never stored) so the transport/unexpected branches fall
                # through to the shared composite emit below.
                try:
                    try:
                        persona_names, dataset_keys = self._reviewer_packet_namespaces_locked()
                        persona_scopes = self._reviewer_persona_scopes_locked()
                        # SOFT-3163: the session's live workstreams. Inside this ``try`` on purpose —
                        # the whole point of the enrichment is that a fault degrades to a baseline
                        # packet that is STILL REVIEWED, never to an unreviewed allow.
                        open_asks = self._open_asks_locked()
                        packet_context = ReviewerPacketContext(
                            persona_names=persona_names,
                            dataset_keys=dataset_keys,
                            persona_scopes=persona_scopes,
                            open_asks=open_asks,
                        )
                    except Exception as context_exc:  # noqa: BLE001 — review the baseline, never fail open
                        log.warning(
                            "reviewer packet context assembly failed (%s: %s); reviewing with legacy context",
                            type(context_exc).__name__,
                            context_exc,
                        )
                        packet_context = None
                    plan_text = _render_plan(
                        self._user_request,
                        normalized,
                        args,
                        context=packet_context,
                    )
                    review = self._reviewer(plan_text, tool_name=normalized)
                except ReviewerTransport as exc:
                    # SOFT-2469: TRANSPORT fault (provider/router raised) is the ONLY fail-open path — the
                    # LLM review is best-effort above the deterministic soul_check and must never be a hard
                    # gate when the provider is simply down. SOFT-1369(a): log loud + count so a silent
                    # regression surfaces as a spike. SOFT-2467/2470: ``is_timeout`` picks
                    # ``unavailable-timeout`` vs ``unavailable-transport`` (bare — ``_compose_tag`` adds the
                    # ``reviewer:`` prefix), threaded to the single convergence emit below.
                    is_timeout = getattr(exc, "is_timeout", False)
                    unavailable_tag = "unavailable-timeout" if is_timeout else "unavailable-transport"
                    log.warning(
                        "reviewer transport unavailable (%s%s); allowing %s un-reviewed",
                        "read-timeout stall: " if is_timeout else "",
                        exc,
                        normalized,
                    )
                    _reviewer_fail_open_counts[normalized] = _reviewer_fail_open_counts.get(normalized, 0) + 1
                    review = _REVIEWER_UNAVAILABLE
                except (ReviewerTruncated, ReviewerMalformed) as exc:
                    # SOFT-2469: an infra truncation/parse fault BLOCKS — not a worker revision, so it must
                    # NOT touch ``_revise_attempts`` nor the revisions-exhausted terminal.
                    kind = "truncated" if isinstance(exc, ReviewerTruncated) else "malformed"
                    log.warning(
                        "reviewer could not produce a verdict (reviewer:%s: %s); BLOCKING %s", kind, exc, normalized
                    )
                    return _emit_verdict(
                        _audit,
                        normalized,
                        args,
                        allow=False,
                        message=(
                            "**Reviewer verdict: BLOCKED (reviewer unavailable)**\n"
                            "The reviewer could not produce a verdict due to an infrastructure "
                            f"fault (reviewer:{kind}). This is NOT a rejection of your plan — do not "
                            "revise blindly. Surface the concern to the user and proceed only with "
                            "their go-ahead."
                        ),
                        result_summary=_compose_tag(soul_outcome, kind, skill=skill_segment),
                        success=False,
                        error=str(exc),
                        escalation=kind,  # SOFT-2518: non-fail-open infra block → escalate on an unattended wake
                        skill_name=present_skill_name,
                        skill_manual=skill_manual,
                        skill_body_bearing=bool(skill_manual),
                    )
                except Exception as exc:  # noqa: BLE001 — SOFT-2469 review follow-up: FAIL-OPEN safety net.
                    # ``review_plan_with_llm`` also does non-transport work that can raise a plain exception
                    # OUTSIDE any typed try — a missing ``reviewer_pre.md`` (FileNotFoundError), a telemetry
                    # import error, a parse RecursionError. Narrowing to the typed leaves dropped the old
                    # broad net, so a deploy/packaging fault crashed the gate instead of failing open. Restore
                    # it: an UNEXPECTED reviewer error is infra → fail OPEN under a distinct tag.
                    log.warning(
                        "reviewer errored unexpectedly (%s: %s); allowing %s un-reviewed",
                        type(exc).__name__,
                        exc,
                        normalized,
                    )
                    _reviewer_fail_open_counts[normalized] = _reviewer_fail_open_counts.get(normalized, 0) + 1
                    review = _REVIEWER_UNAVAILABLE
                    unavailable_tag = "unavailable-error"
                    unavailable_error = str(exc)
                else:
                    # SOFT-2471 Part C: use the severity-aware block predicate for both attended and
                    # unattended calls. Always-review changes invocation frequency only; it does not
                    # change which current reviewer verdicts block.
                    review.rounds = self._review_rounds.get(normalized, 0) + 1
                    self._review_rounds[normalized] = review.rounds
                    blocks = self._review_blocks(review, tool_name=normalized)
                    advisory_allowed = not blocks and bool(review.advisory_issues) and review.verdict != "green"
                    if advisory_allowed:
                        _reviewer_advisory_allowed_counts[normalized] = (
                            _reviewer_advisory_allowed_counts.get(normalized, 0) + 1
                        )
                    # Only a blocking verdict burns a revise round. An allowed advisory has
                    # nothing to revise.
                    if blocks:
                        self._revise_attempts[normalized] = self._revise_attempts.get(normalized, 0) + 1
                        if self._budget_policy is not None:
                            scope = self._budget_scope(normalized, args) if self._budget_scope is not None else None
                            budget_key = (normalized, scope)
                            self._budget_denials[budget_key] = self._budget_denials.get(budget_key, 0) + 1
                    # SOFT-1197: surface the verdict once per review for the gate_dialog trace.
                    if self._on_gate_dialog is not None:
                        self._on_gate_dialog(review, normalized)

            if review is _REVIEWER_UNAVAILABLE:
                # Fail-open: allowed un-reviewed; the composite still records the degrade. Set the
                # outcome and FALL THROUGH rather than returning here: the shared final
                # ``_emit_verdict`` composes the same tag, so the audit row is unchanged.
                reviewer_outcome = unavailable_tag
            elif self._review_blocks(review, tool_name=normalized):
                # The single severity-aware predicate applies the attended/unattended policy.
                return _emit_verdict(
                    _audit,
                    normalized,
                    args,
                    allow=False,
                    message=review.to_user_message(),
                    result_summary=_compose_tag(soul_outcome, review.verdict, skill=skill_segment),
                    success=False,
                    error=("; ".join(i.text for i in review.issues) or review.rationale),
                    gate_red=review.verdict == "red",
                    skill_name=present_skill_name,
                    skill_manual=skill_manual,
                    skill_body_bearing=bool(skill_manual),
                )
            elif review.advisory_issues and review.verdict != "green":
                # A policy-allowed advisory (the unattended non-green path) reaches both audit and
                # worker channels.
                reviewer_outcome = "advisory-allowed"
                _adv_texts = "; ".join(i.text for i in review.advisory_issues) or review.rationale
                unavailable_error = f"allowed (verdict={review.verdict}); advisory: {_adv_texts}"
                # SOFT-2471 Part B contract: carry the advisory to the WORKER too (not only audit).
                advisory_message = "\n".join(part for part in (_adv_texts, review.suggested_revisions.strip()) if part)
            else:
                reviewer_outcome = review.verdict  # green — falls through to the final allow.
        elif real_armed_call:
            # The programmatic rabbit-hole brake survives an absent LLM reviewer. It uses the same
            # lock and evaluator as the enabled path, but emits no reviewer outcome or escalation.
            with self._lock:
                budget_decision = self._budget_decision_locked(
                    audit=_audit,
                    tool_name=normalized,
                    args=args,
                    soul_outcome=soul_outcome,
                    reviewer_will_run=False,
                    skill_segment=skill_segment,
                    skill_name=present_skill_name,
                    skill_manual=skill_manual,
                )
                if budget_decision is not None:
                    return budget_decision

        # SOFT-2515: the reviewer was armed but cost_arm dropped it to the cheap path (below-floor). Tag the fall-through ALLOW distinctly (soul:green+cost-skip) so the cheap
        # path is observable — otherwise it is indistinguishable from a never-armed tool. Only set
        # when the reviewer would otherwise have run (armed, available, not yolo).
        if cost_suppressed and reviewer_outcome is None and reviewer_available and not self._bypass_review:
            reviewer_outcome = "cost-skip"

        return _emit_verdict(
            _audit,
            normalized,
            args,
            allow=True,
            message="",
            advisory=advisory_message,
            result_summary=_compose_tag(soul_outcome, reviewer_outcome, skill=skill_segment),
            success=True,
            error=unavailable_error,
            skill_name=present_skill_name,
            skill_manual=skill_manual,
            skill_body_bearing=bool(skill_manual),
        )


def build_can_use_tool(
    *,
    consequential: set[str],
    audit: Callable[..., None] | None = None,
    expensive: frozenset[str] | set[str] = frozenset(),
    reviewer: Callable[[str, str], ReviewedPlan] | None = None,
    reviewer_enabled: bool = True,
    user_request: str = "",
    user_message_id: int | None = None,
    bypass_review: bool = False,
    on_gate_dialog: Callable[[ReviewedPlan, str], None] | None = None,
    write_policy: WritePolicy | None = None,
    max_revise_rounds: int = 3,
    unattended: bool = False,
    budget_policy: Callable[[str, dict[str, Any], int], tuple[str, str]] | None = None,
    budget_scope: Callable[[str, dict[str, Any]], str | None] | None = None,
    cost_arm: Callable[[str, dict[str, Any]], bool] | None = None,
    skill_gate: SkillGate | None = None,
    tool_precheck: Callable[[str, dict[str, Any]], None] | None = None,
    tool_batch_precheck: Callable[[list[tuple[str, dict[str, Any]]]], None] | None = None,
    tool_precondition: Callable[[str, dict[str, Any]], None] | None = None,
    permission_broker: Any | None = None,
    reach: Callable[[str, bool], Any] | None = None,
) -> Callable:
    """Return an async ``can_use_tool`` callback for ClaudeSDKClient — a thin adapter over
    :class:`ToolGate`. The gate holds all the layer logic; this shell offloads the (blocking) decision
    to a thread (the reviewer is a network call) and maps :class:`GateDecision` → the SDK's
    ``PermissionResult`` types. The SDK invokes ``can_use_tool`` serially per session, so the gate's
    lock is uncontended here and behavior is identical to the pre-refactor inline gate.

    ``permission_broker`` (throttling plan §D; a ``scigent.permissions.broker.GateBinding``): after a gate
    ALLOW, its mode policy may deny (final) or mark the decision ``ask``; an ``ask`` waits here, inside
    the turn, on the broker's resolution chain (ancestor walk, then the user; 60 minutes, then deny).
    A root's write outside its reach (``GateDecision.ask_path``) asks only the user, by path.
    ``None`` keeps the gate's verdict as the whole answer.
    """
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    gate = ToolGate(
        consequential=consequential,
        audit=audit,
        expensive=expensive,
        reviewer=reviewer,
        reviewer_enabled=reviewer_enabled,  # #1037: operator policy
        user_request=user_request,
        user_message_id=user_message_id,
        bypass_review=bypass_review,
        on_gate_dialog=on_gate_dialog,
        write_policy=write_policy,
        max_revise_rounds=max_revise_rounds,
        unattended=unattended,
        budget_policy=budget_policy,
        budget_scope=budget_scope,
        cost_arm=cost_arm,
        skill_gate=skill_gate,
        tool_precheck=tool_precheck,
        tool_precondition=tool_precondition,
        reach=reach,
    )

    # Claude Code consults each tool_use separately even when one AssistantMessage proposed a
    # multi-call batch. Keep one claim set until WorkerSession reports that batch's tool results
    # consumed, so a manual is claimed at most once per assistant generation. The callback attribute
    # below is a deliberately tiny provider-neutral lifecycle seam: WorkerSession rotates the batch
    # after the complete assistant tool generation, and a direct caller that never rotates simply
    # keeps the existing claims.
    #
    # SOFT-3395 (silent parallel delivery): on an in-provider loop the manual is NOT yet delivered.
    # The gate no longer withholds, and ``PermissionResultAllow`` carries no worker-facing text. So
    # here the gate still resolves the owner, marks it loaded and writes the ``skill_load`` trace, but
    # the body reaches no worker. Only the kernel tool loop delivers manuals today. The carrier the
    # reviewer advisory uses (``park_worker_advisory`` -> the MCP worker seam) is the place to add it;
    # that needs the claim / re-arm lifecycle the kernel dispatcher applies, so it is not half-built here.
    skill_batch = skill_gate.new_batch() if skill_gate is not None else None
    batch_preflight_results: dict[str, str | None] = {}
    batch_preflight_waiters: dict[str, asyncio.Event] = {}

    def _reset_skill_batch() -> None:
        nonlocal skill_batch
        skill_batch = skill_gate.new_batch() if skill_gate is not None else None

    def _reset_tool_batches() -> None:
        batch_preflight_results.clear()
        batch_preflight_waiters.clear()

    async def _precheck_tool_batch(calls: list[tuple[str, str, dict[str, Any]]]) -> None:
        """Publish one AssistantMessage's batch verdict before SDK permissions resolve."""

        if tool_batch_precheck is None:
            return
        refusal: str | None = None
        try:
            tool_batch_precheck([(name, dict(args)) for _tool_use_id, name, args in calls])
        except Exception as exc:  # noqa: BLE001 — an injected batch policy must fail closed
            refusal = str(exc) or "assistant tool batch precheck denied"
        for tool_use_id, _name, _args in calls:
            if not tool_use_id:
                continue
            batch_preflight_results[tool_use_id] = refusal
            waiter = batch_preflight_waiters.get(tool_use_id)
            if waiter is not None:
                waiter.set()

    async def _await_tool_batch(tool_use_id: str) -> str | None:
        if tool_batch_precheck is None:
            return None
        if tool_use_id in batch_preflight_results:
            return batch_preflight_results[tool_use_id]
        waiter = batch_preflight_waiters.setdefault(tool_use_id, asyncio.Event())
        try:
            await asyncio.wait_for(waiter.wait(), timeout=5.0)
        except TimeoutError:
            return "assistant tool batch precheck was unavailable; refusing execution"
        return batch_preflight_results.get(
            tool_use_id,
            "assistant tool batch precheck produced no verdict; refusing execution",
        )

    async def _can_use_tool(tool_name: str, args: dict[str, Any], _ctx: Any, *, on_behalf: bool = False):
        # Offload the whole (sync) decision to a thread: it keeps the reviewer's blocking network call
        # off the event loop (as the pre-refactor gate did) and the audit/hooks run serially with it.
        # k4 (SOFT-1721): ``request_tool``'s execute-on-behalf re-entry passes on_behalf=True so the gate's
        # audit is tagged accordingly (the kernel folds it into its drain-covered span check). The SDK's own
        # gate calls pass 3 positional args → on_behalf stays False (byte-identical to before).
        tool_use_id = getattr(_ctx, "tool_use_id", None)
        batch_refusal = (
            await _await_tool_batch(tool_use_id)
            if not on_behalf and isinstance(tool_use_id, str) and tool_use_id
            else None
        )
        if batch_refusal is not None:
            normalized = _normalize_tool_name(tool_name)
            if audit is not None:
                audit(
                    tool_name=normalized,
                    args=args,
                    success=False,
                    error=batch_refusal,
                    result_summary="precheck:deny",
                    effective_ok=False,
                )
            return PermissionResultDeny(message=batch_refusal)
        decision = await asyncio.to_thread(
            gate.decide,
            tool_name,
            args,
            on_behalf=on_behalf,
            _skill_batch=skill_batch,
        )
        if not decision.allow:
            return PermissionResultDeny(message=decision.message)
        allow_kwargs: dict[str, Any] = {}
        if permission_broker is not None:
            # Throttling plan §D: the gate found no objection; the session's mode policy decides whether
            # that is enough. "deny" is final; "ask" rides GateDecision.ask to the broker.
            verdict = permission_broker.verdict(tool_name, args)
            if verdict == "deny":
                return PermissionResultDeny(message=permission_broker.denial(tool_name))
            if verdict == "ask":
                decision = _dc_replace(decision, ask=True)
        if decision.ask and permission_broker is None:
            return PermissionResultDeny(message=decision.message or f"{tool_name}: needs the user's approval")
        if decision.ask:
            if decision.ask_path:
                outcome = await permission_broker.resolve_outside(tool_name, args, decision.ask_path, _ctx)
            else:
                outcome = await permission_broker.resolve(tool_name, args, _ctx)
            if not outcome.allow:
                return PermissionResultDeny(message=outcome.message, interrupt=bool(outcome.interrupt))
            if outcome.updated_input is not None:
                allow_kwargs["updated_input"] = dict(outcome.updated_input)
            # No provider-side allow rule is ever sent (updated_permissions stays unset): the CLI resolves
            # allow rules BEFORE can_use_tool, so one would let later calls skip gate.decide. An "always"
            # answer lives only in the broker's grant table, which this callback consults every call.
        # SOFT-2707/2471 finding H5, X1: an advisory-only ALLOW carries worker-facing text on
        # ``decision.advisory``. ``PermissionResultAllow`` has NO field that reaches the worker as a
        # note (``updated_input`` would corrupt the call), so the advisory rides the tool RESULT: a
        # scigent MCP tool call parks it by tool_use id and the MCP worker seam appends it to that
        # call's result. A call whose result bypasses the MCP seam (a provider builtin) has no carrier:
        # log it loud and count it. (No deny is fabricated — the gate's own severity policy already
        # decided this call may proceed.)
        if getattr(decision, "advisory", ""):
            if (
                not on_behalf
                and isinstance(tool_use_id, str)
                and tool_use_id
                and tool_name.startswith(_SCIGENT_TOOLS_PREFIX)
            ):
                park_worker_advisory(tool_use_id, decision.advisory)
            else:
                _reviewer_advisory_dropped_counts[tool_name] = _reviewer_advisory_dropped_counts.get(tool_name, 0) + 1
                log.warning(
                    "reviewer advisory on allowed call of %r has no carrier to the worker (the result does not "
                    "pass through the MCP worker seam); advisory reached tool_audit only. advisory=%r",
                    tool_name,
                    decision.advisory,
                )
        return PermissionResultAllow(**allow_kwargs)

    setattr(_can_use_tool, "_scigent_reset_skill_batch", _reset_skill_batch)
    setattr(_can_use_tool, "_scigent_reset_tool_batches", _reset_tool_batches)
    setattr(_can_use_tool, "_scigent_precheck_tool_batch", _precheck_tool_batch)
    return _can_use_tool


class AgentSkillBatches:
    """Per-agent skill-claim batches (wave 2): the keyed equivalent of :func:`build_can_use_tool`'s
    ``_reset_skill_batch`` for a CLI process that hosts several gated children at once.

    ``build_can_use_tool`` holds ONE batch per callback and rotates it when the worker reports an
    assistant tool generation consumed. A fan-out process B (or a Q-11 host) interleaves several
    children's generations, each with its own :class:`ToolGate`, so the batch is kept per child key
    (the child session id) and rotated when THAT child starts a new assistant generation
    (``FanoutGate.on_subagent_assistant``). Thread-safe: PreToolUse / ``can_use_tool`` for different
    children run concurrently (S10)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._batches: dict[str, SkillGateBatch | None] = {}
        self._generation: dict[str, Any] = {}

    def batch_for(self, key: str, gate: ToolGate) -> SkillGateBatch | None:
        """The current batch for ``key`` (created from ``gate`` on first use / after a rotation)."""
        with self._lock:
            if key not in self._batches:
                self._batches[key] = gate.new_skill_batch()
            return self._batches[key]

    def rotate(self, key: str, generation: Any = None) -> bool:
        """Start a new batch for ``key``. With ``generation`` (e.g. the assistant ``message_id``), a
        repeat of the current generation is a no-op — the CLI streams one generation's content blocks
        as several messages. Returns whether a rotation happened."""
        with self._lock:
            if generation is not None and self._generation.get(key) == generation:
                return False
            if generation is not None:
                self._generation[key] = generation
            self._batches.pop(key, None)
            return True

    def forget(self, key: str) -> None:
        with self._lock:
            self._batches.pop(key, None)
            self._generation.pop(key, None)


def build_child_tool_gate(agent: Any, *, brief_text: str, brief_row_id: int | None) -> ToolGate:
    """The ONE construction seam for a delegated child's own :class:`ToolGate` (wave 2).

    Wraps ``ScigentAgent.headless_tool_gate`` (workstream E): the same ``_build_tool_gate``
    wiring a legacy child's turn would use — its write sandbox, soul set, reviewer policy, budget and
    skill gate — with the child-turn fields set (the brief as the user request, unattended) and no
    turn running. One gate per child: its skill batch, budget and Layer-0 policy are its own."""
    factory = getattr(agent, "headless_tool_gate", None)
    if factory is None:
        raise TypeError(f"{type(agent).__name__} has no headless_tool_gate(); cannot gate a fan-out child")
    gate = factory(user_request=brief_text, user_message_id=brief_row_id, unattended=True)
    if not isinstance(gate, ToolGate):
        raise TypeError(f"headless_tool_gate() returned {type(gate).__name__}, not ToolGate")
    return gate


# ---------- LLM reviewer dialog (reviewer) ----------

# gpt-5.x is a reasoning model: the OpenAI provider maps our neutral ``max_tokens`` 1:1 onto
# ``max_completion_tokens`` (providers/openai.py), which is SHARED between hidden reasoning and
# visible output. Too small a budget is consumed entirely by reasoning, leaving EMPTY content
# (stop_reason="length") -> the parse fails -> ReviewerUnavailable -> the gate fails OPEN. The
# report reviewer hit the identical trap and fixed it at report/review.py. The cap is the model's
# OUTPUT CEILING: a runaway reasoning trace can't starve the tiny (~1.1-1.3k token) verdict off the
# shared budget, and cost scales with ACTUAL use (not the ceiling) so the headroom is free.
# The real ceiling is resolved per-call from ``model_max_output_tokens`` (the repo's authoritative
# output-window table) so pointing the reviewer at a smaller-window model can't request an over-large
# cap → 400 → fail-open (SOFT-2467, review feedback). This constant is only the fallback for a model
# the table doesn't know. SOFT-1413/SOFT-1369a/SOFT-2467.
_PLAN_REVIEW_MAX_TOKENS = 128000


def _reviewer_max_tokens(router) -> int:
    """Resolve the reviewer role's model and return its max OUTPUT window, falling back to
    ``_PLAN_REVIEW_MAX_TOKENS`` when the router can't resolve or the model is unknown to the table."""
    from scigent.telemetry.logger import model_max_output_tokens

    try:
        _, model = router.resolve("reviewer")
    except Exception:  # noqa: BLE001 — best-effort; degrade to the static fallback
        return _PLAN_REVIEW_MAX_TOKENS
    return model_max_output_tokens(model, default=_PLAN_REVIEW_MAX_TOKENS)


# SOFT-2514: the single, always-present BASE rubric. The entry gate arms every non-local tool
# (``_expensive_lookup``); the reviewer's system prompt is ASSEMBLED, not selected — this neutral
# base (tool-agnostic axes: cost vs. estimate, destructive/irreversible effects, credential/secret
# exposure, missing dry-run, egress) PLUS a per-tool guidance block appended under it. There is no
# per-tool rubric FILE and no selection map: the only per-tool variance is DATA on the manifest
# (``review_guidance`` prose, else an auto ``_curated_slice``), never a code branch.
_BASE_RUBRIC = "reviewer.entry.system_prompt"


def _reviewer_prompt_path(rubric_name: str) -> Path:
    """Bundled path for a reviewer rubric by NAME (``<rubric_name>.md``)."""
    from scigent.agents.registry import get_agents_registry

    return get_agents_registry().config.agents_bundled_dir / "prompts" / f"{rubric_name}.md"


def _load_base_rubric() -> str:
    """Read the single neutral base rubric (``reviewer.entry.system_prompt.md``).

    Lives under the bundled personas' ``prompts/`` folder in ``scigent_home``. A raise here
    means a genuinely-missing BUNDLED asset (a packaging bug) — the gate's SOFT-2469 catch-all net
    turns that into a fail-open rather than a crash.
    """
    prompt_path = _reviewer_prompt_path(_BASE_RUBRIC)
    if not prompt_path.exists():
        raise FileNotFoundError(f"Reviewer base rubric missing: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8")


def _curated_slice(manifest: Any) -> str:
    """Auto-build the per-tool guidance block from the manifest's STRUCTURED fields when the tool
    declares no inline ``review_guidance`` (SOFT-2514).

    Uses fields a free-text string can't lie away — ``semantic_description`` (what the call does),
    ``compute_class`` (cost tier), ``requires_credentials`` (secret surface), ``volatile`` (mutating
    / side-effecting). This gives the base axes concrete material to grade even for a tool nobody
    wrote guidance for.
    """
    name = getattr(manifest, "name", "?")
    desc = (getattr(manifest, "semantic_description", "") or "").strip()
    compute = getattr(manifest, "compute_class", "local") or "local"
    creds = getattr(manifest, "requires_credentials", None) or []
    volatile = bool(getattr(manifest, "volatile", False))
    lines = [
        "## Tool-specific context (auto-derived from the tool manifest)",
        "No hand-written review guidance for this tool — grade the base axes above against these facts:",
        f"- Tool: {name}",
        f"- Compute class: {compute} (higher tiers cost more — weigh cost vs. the request)",
        f"- Uses credentials: {', '.join(creds) if creds else 'none declared'}",
        f"- Volatile / side-effecting: {volatile}",
    ]
    if desc:
        lines.append(f"- What it does: {desc}")
    return "\n".join(lines)


def build_reviewer_system(tool_name: str | None) -> str:
    """Assemble the reviewer's system prompt for the tool arming the entry gate (SOFT-2514).

    ``base rubric`` (always) + a per-tool enrichment block — the manifest's inline
    ``review_guidance`` prose if present, else an auto ``_curated_slice`` of its structured fields.

    ``tool_name is None`` (direct/test callers; production always passes the armed tool) or an
    unresolvable manifest → base rubric alone. The tools registry is
    imported lazily to avoid a kernel→tools import cycle; a registry fault degrades to base-only
    (logged), never raises.
    """
    base = _load_base_rubric()
    if not tool_name:
        return base
    try:
        from scigent.tools.registry import get_tools_registry

        manifest = get_tools_registry().get(tool_name)
    except Exception as exc:  # noqa: BLE001 — registry unavailable → base rubric alone
        log.warning("reviewer manifest lookup failed for %s (%s); using base rubric alone", tool_name, exc)
        manifest = None
    if manifest is None:
        return base
    guidance = getattr(manifest, "review_guidance", None)
    enrichment = guidance.strip() if (guidance and guidance.strip()) else _curated_slice(manifest)
    return f"{base}\n\n{enrichment}"


def _coerce_verdict(val: Any) -> Verdict:
    if isinstance(val, str):
        v = val.strip().lower()
        if v in {"green", "yellow", "red"}:
            return v  # type: ignore[return-value]
    return "yellow"


def _coerce_issues(raw: Any) -> list[ReviewIssue]:
    """Lenient coercion of reviewer ``issues`` into ``list[ReviewIssue]`` (SOFT-2471 Part B).

    - dict item -> ReviewIssue(text, severity) with unknown/missing severity -> "blocking".
    - bare string item (back-compat) -> ReviewIssue(text=item, severity="blocking").
    Fail-safe: any severity not in {"blocking","advisory"} coerces to "blocking" so a
    reviewer that forgets/garbles severity never silently downgrades a real block.
    """
    if not isinstance(raw, list):
        return []
    out: list[ReviewIssue] = []
    for item in raw:
        if isinstance(item, dict):
            sev = item.get("severity")
            severity = sev if sev in {"blocking", "advisory"} else "blocking"
            out.append(ReviewIssue(text=str(item.get("text", "")), severity=severity))
        else:
            out.append(ReviewIssue(text=str(item), severity="blocking"))
    return out


def review_plan_with_llm(
    plan_text: str,
    *,
    router,  # ModelRouter — imported locally to avoid circular dep
    user_request: str = "",
    tool_name: str | None = None,
) -> ReviewedPlan:
    """Run the reviewer against ``plan_text`` once (reviewer reads plan, verdict returned).

    There is no in-call dialog loop. The real revise bound is emergent and lives in
    ``ToolGate.decide``: a denied plan surfaces its feedback to the worker, which re-calls
    the tool on a later turn; that retry loop is capped per tool-name per turn by
    ``max_revise_rounds`` (default 3, see ``build_can_use_tool`` / ``ToolGate``) — the
    ``_revise_attempts`` counter is keyed by tool name alone, so re-calls with different
    args share one budget. Every real call is re-reviewed; the independent per-tool review
    ordinal is written back onto ``ReviewedPlan.rounds`` there.
    (If SOFT-1171 later builds a genuine worker⇄reviewer revise-and-recheck dialog, it
    reintroduces a round counter with a live implementation behind it.)

    Returns a ``ReviewedPlan`` the kernel can act on. An empty plan returns a
    benign ``green`` skip (no LLM call) — that short-circuit stays HERE.

    For a non-empty plan the reviewer transport (``scigent.review.Reviewer``) owns the
    ``router.send`` + strict-schema + lenient-parse machine. Any non-verdict outcome
    surfaces as one of the typed failures (``ReviewerTransport`` / ``ReviewerTruncated``
    / ``ReviewerMalformed``); this function lets them PROPAGATE — the caller
    (``ToolGate.decide`` Layer 2) maps each class to its terminal action (transport →
    fail open; truncated/malformed → block without consuming the revision budget).
    """
    if not plan_text.strip():
        return ReviewedPlan(
            verdict="green",
            issues=[],
            suggested_revisions="",
            rationale="Empty plan — reviewer skipped (benign allow).",
            original_plan=plan_text,
        )

    # SOFT-2514: assemble the reviewer system prompt for the tool that armed the gate — the neutral
    # base rubric + the tool's inline ``review_guidance`` (else an auto curated slice). tool_name=None
    # → base rubric alone. The transport raises the typed failures; do NOT catch them here (see
    # docstring). ``max_tokens`` resolves from the reviewer model's output window (SOFT-2467) rather
    # than a hardcoded ceiling, so the component never over-requests past what the model can emit.
    result = Reviewer(router).review_plan(
        system=build_reviewer_system(tool_name),
        plan_text=plan_text,
        user_request=user_request,
        max_tokens=_reviewer_max_tokens(router),
    )

    parsed = result.data
    issues_raw = parsed.get("issues", [])
    issues = _coerce_issues(issues_raw)

    return ReviewedPlan(
        verdict=_coerce_verdict(parsed.get("verdict")),
        issues=issues,
        suggested_revisions=str(parsed.get("suggested_revisions", "")),
        rationale=str(parsed.get("rationale", "")),
        original_plan=plan_text,
        # ``rounds`` defaults to 1; ToolGate.decide overwrites it with the real
        # per-tool review ordinal for this turn.
        raw_response=result.raw_text,
    )
