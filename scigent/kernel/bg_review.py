"""Background review & extraction — the post-turn / lifecycle helpers that mine a session
for durable memory, compact its context, and spawn scoped helper agents.

Despite the historical "bg_review" name (L1 spec [level1_taraagent.md BG_REVIEW]), this is
no longer a single findings-extractor. It now holds several INDEPENDENT best-effort pipelines
— each a classifier/curator-role LLM call (or a short-lived scoped fork), every one wrapped so
a failure never affects the live turn:

SESSION MEMORY / CONTEXT
  - ``extract_checkpoint_payload`` — the shared one-call extractor: ONE router call → findings +
    facts + tags + (optionally) a continuation ``compact_context``. It only extracts; the caller
    persists. Both lifecycle boundaries drive it: the COMPRESSION boundary
    (``compression.maybe_compress``, ``summarize=True`` → splices the summary + persists async) and
    session CLOSE (``ScigentAgent._do_close``, ``summarize=False`` → writes findings/facts only, captures
    context verbatim via ``append_raw_checkpoint`` instead of an LLM summary).
    (The load-time chain collapse lives in ``compression.compress_context_chain``.)
  - ``reconcile_user_prefs`` — the fail-open kernel wrapper over the user_prefs reconcile core
    (``StateDB.apply_pref_ops``): it VALIDATES the model-emitted ops via ``pref_ops.parse_pref_ops``
    (dropping malformed ones), then delegates. Reconcile is LLM-judged-at-write / applied by row-id
    handle — no embeddings, no router. Called by the memory tool (u6, SOFT-2090); never raises into
    the caller (SOFT-2088 [u2]).

SKILLS
  - ``synthesize_skill`` — propose a reusable skill draft from a transcript (f6 curator).
  - ``resolve_skill_mgmt_tools`` + ``spawn_consolidation_fork`` — the read-only curator
    consolidation fork (f7).

A finding is a structured discovery — a drug/gene/cell-line claim with confidence — kept because
it would inform a future session.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from scigent.agents.capability_policy import CapabilityDeclarationError
from scigent.kernel.agent import ScigentAgent
from scigent.kernel.callbacks import Callbacks
from scigent.kernel.compression import real_tokens_to_chars
from scigent.model.router import ModelRouter
from scigent.state.db import StateDB
from scigent.state.pref_ops import parse_pref_ops
from scigent.telemetry.logger import model_max_output_tokens

if TYPE_CHECKING:
    from scigent.config import ScigentConfig

logger = logging.getLogger(__name__)

# Output-token caps for the checkpoint extractor (see ``extract_checkpoint_payload``). The cap must hold the
# findings+facts JSON plus, when summarising, a compact_context of up to ``budget`` chars. FLOOR: the old
# flat 2048 truncated verbose lists mid-JSON (a truncated object fails to parse ENTIRELY → the WHOLE payload
# is dropped), so a small budget is still floored here. 4096 was still too low — a finding-dense session
# (30+ turns) emits a findings+facts JSON of ~14k chars ≈ 4k+ tokens, truncating AT the floor and dropping
# the whole payload. Raised to 12288 so a rich extraction fits with headroom below the ceiling. CEILING: a
# "compact" extraction never needs more, and it is further clamped to the model's real output window
# (``model_max_output_tokens``) so an over-large request can never 400 into the same silent empty payload.
_EXTRACTOR_OUTPUT_FLOOR_TOKENS = 12288
_EXTRACTOR_OUTPUT_CEILING_TOKENS = 16384

# Per-sentence max length (chars) for the /recall embedding rows. Sentences are short descriptive
# phrases; this caps a misbehaving model that emits a giant "sentence" so it isn't embedded/returned
# whole. Mirrors the findings/facts truncation style (title[:200], body[:4000]) — a sentence sits
# between the two in length.
_SENTENCE_MAX_CHARS = 500

# Charset a DB-sourced prior-tags string is stripped to before it is spliced into the reconciliation
# prompt (prompt-injection guard). Tags are already lowercased short keywords, so restricting to
# [a-z0-9\-\s] is loss-free in practice while stripping newlines / braces / instruction-shaped text.
_TAG_SANITIZE_RE = re.compile(r"[^a-z0-9\-\s]")

# Per-tool_result render budget (chars) inside the extractor transcript. A tool_result is often a
# delegate_task child synthesis; at 400 chars the extractor barely saw the child's lede, so we raise
# it to 2000 — enough to capture a child synthesis lede while keeping the overall transcript bounded.
# The whole transcript is still capped downstream by the ~200K-token window truncation in
# ``extract_checkpoint_payload``, so a generous per-result budget does not blow the model window.
_TOOL_RESULT_MAX_CHARS = 2000

# Matches an ``<untrusted_tool_output …>`` / ``<tool_result …>`` open tag OR either close tag.
# Tool output already arrives wrapped in the treat-as-data frame. In ``_build_transcript`` we strip
# these tags off the FULL content BEFORE clipping (so the clip can't sever a tag) and then re-wrap the
# clipped inner in a fresh, balanced frame — the extractor keeps the untrusted-data boundary without
# ever seeing unbalanced XML. The ``[^>]*`` on an open tag matches its attributes (``source=…`` etc.).
# ``tool_result`` is in the alternation because BOTH frames we emit are forgeable from inside the
# content: stripping only the inner one still let a result containing a literal ``</tool_result>``
# close the OUTER frame early, leaving the very unbalanced scaffolding this regex exists to prevent
# (SOFT-2513 review). Neither frame's tags survive into the inner text, so neither can be forged.
_UNTRUSTED_FRAME_TAG_RE = re.compile(r"</?(?:untrusted_tool_output|tool_result)[^>]*>?")

_SESSION_EXTRACT_PROMPT = """\
You are SCIGENT's session-memory extractor. You are given a window of a research conversation
— either a whole session or a slice about to be compressed away. Capture everything worth
keeping from it and return a SINGLE JSON OBJECT (no markdown fence, just valid JSON) with
EXACTLY these five keys:

{
  "findings": [ ... ],
  "facts": [ ... ],
  "sentences": ["short descriptive sentence", "another aspect", ...],
  "tags": ["keyword", "keyword", ...],
  "compact_context": "continuation summary (prose)"
}
__MINE_SCOPE__
"findings" — NEW scientific findings supported by data in this window (a claim about a
drug, gene, target, pathway, or cell line; specific and actionable). Each entry:
  {
    "title": "PRIMARY_ENTITY — specific claim in <=60 chars",
    "body": "1-3 sentence statement",
    "confidence": 0.0-1.0,
    "entity_drug": "<drug name or null>",
    "entity_gene": "<gene symbol or null>",
    "entity_cell_line": "<CVCL or name or null>"
  }
PRIMARY_ENTITY is the drug/gene/cell-line name (most specific). Empty array if none.
Be conservative; do not fabricate evidence.

"facts" — durable project facts: a project decision or constraint, or an environment
discovery whose truth does not depend on mutable task or lifecycle state (NOT a scientific
finding; NOT a user preference — those are handled separately).
Never emit mutable task or lifecycle state as a fact, including whether a task, step, attempt, job, or session is planned, queued, dispatched, running, blocked, failed, completed, or done; current state belongs to its authoritative subsystem.
Each entry:
  {
    "content": "one crisp sentence — the atomic fact",
    "category": "project | env"
  }
Empty array if none.

"sentences" — the semantic-search text for this delta. Emit a short sentence ONLY for genuinely
NEW, salient information worth finding again later (a distinct goal, a result or decision, a key
entity like a drug/gene/cell-line/run). Do NOT pad: these accumulate across the whole session, so
emit the FEWEST that capture what's new — ZERO is valid when the delta adds nothing new — up to a
MAXIMUM of __SENTENCE_CAP__.__COVERED_HINT__ Each is embedded on its own, so write it to stand alone
(avoid "it"/"this" that refer to another sentence). JSON array of strings.

__TAGS_SECTION__

__SUMMARY_SECTION__

Return ONLY the JSON object.
"""

# The "compact_context" spec, swapped into __SUMMARY_SECTION__ when a summary is wanted. On the close
# path (findings/facts only) it is replaced by _NO_SUMMARY_SECTION so the model never GENERATES a
# continuation summary just to have it discarded — that wastes output tokens. (__BUDGET_CHARS__ lives
# here, so it is only present, and only replaced, when summarising.)
_SUMMARY_SECTION = """\
"compact_context" — a CONTINUATION summary so a future turn can resume seamlessly:
  - Lead with what the user is trying to accomplish (the active goal/ask).
  - Then the work done, decisions made, and results so far.
  - Then the current state and the immediate next direction.
  - Preserve the transcript's own direction and framing as closely as possible; you MAY
    reorganize or depart from the literal play-by-play when that yields a clearer, more
    coherent summary.
  - Do NOT include or restate user preferences, personal directives, or how the user likes to
    work — those are owned entirely by the preference pipeline (the DB-canonical L4 prefs); restating
    them here is a back-door preference surface and causes drift. Summarize the WORK (goal, decisions, results,
    next step), not the user's standing preferences.
  - Write continuous prose a successor can act on directly.
  - Aim for atmost __BUDGET_CHARS__ characters."""

_NO_SUMMARY_SECTION = (
    '"compact_context" — set to null. Do NOT write a continuation summary; this extraction captures '
    "findings and facts only."
)

# The "tags" spec, swapped into __TAGS_SECTION__. On the compression path (summarize=True) the block
# is immutable once written, so tags are extracted FRESH over the whole window (no reconciliation).
# On the RAW-tip path (summarize=False) the tip accumulates across leave-flushes, so tags are
# RECONCILED with the prior set, weighted by how much of the context window each side was built on.
_TAGS_SECTION_FRESH = (
    '"tags" — up to 7 unique lowercase keywords (single words or short hyphenated terms) naming the '
    "key entities/topics of this block: drugs, genes, cell lines, methods, decisions. JSON array of "
    "at most 7 strings."
)
_TAGS_SECTION_RECONCILE = """\
"tags" — reconcile the PRIOR keyword set with keywords drawn from the new content above, into ONE
set of at most 7 unique lowercase keywords. The PRIOR tags were built on ~__OLD_PCT__ of the context
window; the newly-added content is ~__NEW_PCT__ of the context window. Weight each side by its
coverage (bigger coverage → keep more of its keywords, weakly proportional to size), but always keep
a keyword that is clearly central to the current work. Derive the new keywords from the "sentences"
you produced. JSON array of at most 7 strings.
PRIOR tags: __OLD_TAGS__"""

_FACT_CATEGORIES = {"project", "env"}

# Boundary-scoped mining (maybe_compress's reach-back fold). When ``mine_from`` > 0 the transcript is
# split by this marker so findings/facts AND sentences are extracted ONLY from the live region below it
# (sentences are append-only embedding rows for what was newly added — never re-embed the already-captured
# prefix), while compact_context still folds the whole prefix (the reconstituted RAW) forward. The
# ``__MINE_SCOPE__`` placeholder in the prompt is filled with _MINE_SCOPE when split, else "".
_MINE_MARKER = "=== NEW REGION — extract findings, facts & sentences only from below this line ==="
_MINE_SCOPE = (
    f'A line reading "{_MINE_MARKER}" splits the transcript: everything ABOVE it is already-captured '
    "background — extract NO findings, facts, or sentences from it, use it ONLY to inform compact_context. "
    "Extract findings, facts, and sentences ONLY from below that line. (Only compact_context and tags "
    "summarise the WHOLE transcript.)"
)
_MINE_SCOPE_NO_MEMORY = (
    f'A line reading "{_MINE_MARKER}" splits the transcript: everything ABOVE it is already-captured '
    "background. Extract semantic-search sentences only from below that line; compact_context and tags "
    "still summarize the whole transcript."
)

_MEMORY_SECTION_START = '"findings" — NEW scientific findings'
_MEMORY_SECTION_END = '"sentences" — the semantic-search text'
_MEMORY_DISABLED_SECTION = (
    '"findings" and "facts" — return empty arrays. Durable-memory mining is disabled for this extraction.\n\n'
)


# SOFT-2513: checkpoint extraction runs on OpenAI structured output end to end. This JSON Schema is
# handed to the extractor role (gpt-5) — and its one-shot retry (gpt-5.5) — via
# ``response_format={"type":"json_schema", ...}`` so the model is CONSTRAINED to emit exactly the
# payload shape the normalization below reads (``findings``/``facts``/``sentences``/``tags``/
# ``compact_context``). This replaces the prior "ask for JSON in the prompt and hope" contract, which
# was the source of the off-format / mid-truncation completions that dropped the whole payload.
#
# OpenAI strict mode (``strict: true``) rules baked in here:
#   - EVERY object must set ``additionalProperties: false``.
#   - EVERY property must be listed in ``required`` (no truly-optional keys). Nullability is expressed
#     as a union type, NOT by omission — hence ``"type": ["string", "null"]`` for the entity_* fields
#     and compact_context (a nullable field is still "required", it just may be null).
# The downstream normalization is defensive (reads via ``.get`` + type-checks), so this schema staying
# aligned with it is what keeps the parse loss-free.
_CHECKPOINT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "facts", "sentences", "tags", "compact_context"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "title",
                    "body",
                    "confidence",
                    "entity_drug",
                    "entity_gene",
                    "entity_cell_line",
                ],
                "properties": {
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "confidence": {"type": "number"},
                    "entity_drug": {"type": ["string", "null"]},
                    "entity_gene": {"type": ["string", "null"]},
                    "entity_cell_line": {"type": ["string", "null"]},
                },
            },
        },
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["content", "category"],
                "properties": {
                    "content": {"type": "string"},
                    "category": {"type": "string", "enum": ["project", "env"]},
                },
            },
        },
        "sentences": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
        "compact_context": {"type": ["string", "null"]},
    },
}

# The full ``response_format`` payload passed via ``extra`` to ``router.send`` for both the primary and
# the retry. OpenAI reads this off the chat-completions request and returns the JSON as the assistant
# message CONTENT string (``resp.text``), which ``_parse_checkpoint`` then decodes.
_CHECKPOINT_RESPONSE_FORMAT: dict[str, Any] = {
    "response_format": {
        "type": "json_schema",
        "json_schema": {
            "name": "checkpoint_payload",
            "strict": True,
            "schema": _CHECKPOINT_JSON_SCHEMA,
        },
    }
}


def _parse_checkpoint(raw: str) -> tuple[bool, dict[str, Any]]:
    """Best-effort JSON-object parse for extract_checkpoint_payload — strip fences, accept a naked object.

    Returns ``(is_valid, obj)`` — doubling as the ``send_with_fallback`` validator so the parse happens
    ONCE (the router hands ``obj`` back to the caller). ``is_valid`` is True whenever a JSON OBJECT was
    successfully decoded, INCLUDING a bare ``{}`` ("nothing to extract" — a legitimate empty result, not a
    failure, so it must NOT trigger the fallback). It is False only when no object could be parsed (an
    off-format / mid-truncated / prose reply) — that's what escalates to the fallback model. ``obj`` is
    always a dict ({} on failure) so callers can read keys defensively regardless of ``is_valid``."""
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end < start:
        return False, {}
    try:
        parsed = json.loads(s[start : end + 1])
    except json.JSONDecodeError:
        return False, {}
    return (True, parsed) if isinstance(parsed, dict) else (False, {})


def _sanitize_old_tags(old_tags: str) -> str:
    """Strip a DB-sourced prior-tags string to a safe charset before it is spliced into the
    reconciliation prompt (prompt-injection guard). Keeps only ``[a-z0-9\\-\\s]`` (lowercase
    alphanumerics, hyphen, whitespace), then collapses runs of whitespace to single spaces and
    trims. Tags are already lowercased short keywords, so this is loss-free in practice while
    dropping newlines, braces, and any instruction-shaped text a malformed prior tag might carry."""
    stripped = _TAG_SANITIZE_RE.sub("", old_tags)
    return " ".join(stripped.split())


def _normalize_tags(val: Any) -> str | None:
    """Coerce the model's ``tags`` field into a space-joined keyword string (the tsvector text).

    tags is now up to 7 unique lowercase KEYWORDS (was: newline-joined sentences — those moved to
    ``sentences``). Accepts a list (new normal) or a str (legacy/robustness; split on whitespace).
    Each keyword is lowercased + stripped, blanks dropped, de-duplicated preserving first-seen order,
    capped at the first 7. Returns None when nothing remains."""
    if isinstance(val, list):
        parts = [str(t).strip().lower() for t in val]
    elif isinstance(val, str):
        parts = [p.strip().lower() for p in val.split()]
    else:
        return None
    seen: list[str] = []
    for p in parts:
        if p and p not in seen:
            seen.append(p)
        if len(seen) == 7:
            break
    return " ".join(seen) if seen else None


def _normalize_sentences(val: Any, cap: int = 7) -> list[str]:
    """Coerce the model's ``sentences`` field into a list of up to ``cap`` stripped strings (the embedder
    input). ``cap`` is the per-delta upper bound — a linear function of the new-coverage % (~1 for a tiny
    delta up to 7 for a full-window one). Accepts a list (new normal) or a str (legacy; split on
    newlines). Case preserved (sentence casing matters for embedding quality). Returns [] when nothing
    remains — a delta that adds no new info emits zero.

    Guards against a misbehaving model: each sentence is truncated to ``_SENTENCE_MAX_CHARS`` (so a
    giant "sentence" isn't embedded/returned whole) and exact duplicates are dropped (order preserved,
    first occurrence kept) before the per-delta ``cap`` is applied."""
    if isinstance(val, list):
        parts = [str(s).strip() for s in val]
    elif isinstance(val, str):
        parts = [p.strip() for p in val.split("\n")]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if not p:
            continue
        p = p[:_SENTENCE_MAX_CHARS]
        if p in seen:
            continue
        seen.add(p)
        out.append(p)
        if len(out) == cap:
            break
    return out


def _build_transcript(messages: list[dict[str, Any]]) -> str:
    """Flatten messages into a compact transcript for the extractor.

    Skips injected/loaded blocks so the extractor never re-mines context already captured at its
    source (which would duplicate findings/facts): ``<compressed-history>`` (a prior compression
    summary) and ``<loaded-context>`` (prior-session context injected by ``load_session_context``).
    Both markers START the message content, so a prefix check is exact — it won't false-trip on a
    live message that merely mentions the tag.
    """
    out: list[str] = []
    for m in messages:
        role = m.get("role", "?")
        content = m.get("content", "")
        if isinstance(content, str) and (
            content.startswith("<compressed-history>") or content.startswith("<loaded-context>")
        ):
            continue
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(block.get("text", ""))
                    elif block.get("type") == "tool_use":
                        parts.append(f"<tool_use {block.get('name')}>")
                    elif block.get("type") == "tool_result":
                        # ``rc`` can be a str, a list of Anthropic content blocks, or other — coerce
                        # to str (preserving the historical ``str(rc)`` behavior).
                        rc = str(block.get("content", ""))
                        # Tool output is untrusted and already arrives wrapped in an
                        # ``<untrusted_tool_output …>`` treat-as-data envelope (content_guard). Strip that
                        # envelope's tags FIRST (off the FULL content, so both open + close go cleanly),
                        # THEN clip the inner content — so the clip can never land mid-tag (the dangling-
                        # tag that corrupted the extractor input) and the char budget is spent on real
                        # content, not the frame. Finally re-wrap in a FRESH, guaranteed-balanced frame so
                        # the injection boundary is preserved. The truncation marker sits OUTSIDE that
                        # frame — it is SCIGENT's own trusted annotation, not untrusted content.
                        stripped = _UNTRUSTED_FRAME_TAG_RE.sub("", rc)
                        inner = stripped[:_TOOL_RESULT_MAX_CHARS]
                        dropped = len(stripped) - len(inner)
                        marker = f"…[+{dropped} chars truncated]" if dropped else ""
                        parts.append(
                            f"<tool_result><untrusted_tool_output>{inner}</untrusted_tool_output>{marker}</tool_result>"
                        )
            text = " ".join(parts)
        else:
            text = str(content)
        out.append(f"[{role}] {text}")
    return "\n".join(out)


def extract_checkpoint_payload(
    *,
    router: ModelRouter,
    messages: list[dict[str, Any]],
    role: str = "extractor",
    summary_char_budget: int | None = None,
    mine_from: int = 0,
    summarize: bool = True,
    old_tags: str | None = None,
    old_coverage_pct: float | None = None,
    new_coverage_pct: float | None = None,
    mine_memory: bool = True,
) -> dict[str, Any]:
    """The shared checkpoint extractor: ONE router call + parse → the structured payload
    ``{findings, facts, sentences, tags, compact_context}``. NO DB write — the caller persists. Both lifecycle
    boundaries call it: ``ScigentAgent._do_close`` (``summarize=False`` → writes findings/facts only,
    synchronously on its daemon thread) and ``compression.maybe_compress`` (``summarize=True`` → splices
    the compact_context, then persists ASYNC off the critical path). Best-effort: a router error /
    unparseable response → empty payload, never raises.

    ``mine_from`` (>0) scopes findings/facts AND sentences extraction WITHOUT a second call:
    ``messages[:mine_from]`` becomes already-captured background (summarised into compact_context but NOT
    mined and NOT re-embedded), delimited from ``messages[mine_from:]`` by ``_MINE_MARKER`` + a prompt
    instruction. Sentences are always append-only over what was newly added (even on the summarize=True
    path), so a reach-back never re-embeds the folded prefix; only compact_context and tags cover the whole
    window. The reach-back fold in ``compression.maybe_compress`` passes ``boundary - start`` so the
    reconstituted RAW (below the boundary, already mined at its source) is folded forward without being
    re-mined or re-embedded. mine_from == 0 (default) mines/embeds the whole window.
    When ``mine_memory`` is false, findings/facts instructions are omitted and both
    collections are forced empty; summary, tags, and semantic-search sentences remain.
    """
    empty: dict[str, Any] = {"findings": [], "facts": [], "sentences": [], "tags": None, "compact_context": None}
    if not messages:
        return empty
    budget = summary_char_budget if summary_char_budget is not None else 4000
    _cap = real_tokens_to_chars(200_000)  # the extractor model's ~200K-token window in chars
    # Split the transcript so findings/facts mining is scoped to [mine_from:] while compact_context still
    # summarises the whole window. ``head`` empty (prefix was all skipped) → no marker, mine the whole tail.
    if mine_from > 0:
        head, tail = _build_transcript(messages[:mine_from]), _build_transcript(messages[mine_from:])
    else:
        head, tail = "", _build_transcript(messages)
    # Head+tail truncate each side to keep the input within the window without overflowing the classifier.
    # When split (head present) each side gets HALF the window so the marker between them is never the
    # truncated middle; the lone tail gets the whole window. Fast path: untouched when already within cap.
    side = _cap // 2 if head else _cap
    if len(head) > side:
        head = head[: side // 2] + "\n\n[... truncated ...]\n\n" + head[-side // 2 :]
    if len(tail) > side:
        tail = tail[: side // 2] + "\n\n[... truncated ...]\n\n" + tail[-side // 2 :]
    if head:
        transcript = f"{head}\n\n{_MINE_MARKER}\n\n{tail}"
        mine_scope = _MINE_SCOPE if mine_memory else _MINE_SCOPE_NO_MEMORY
    else:
        transcript, mine_scope = tail, ""
    # summarize=False (close path): drop the compact_context spec so the model never GENERATES a summary
    # it would only discard — findings/facts only. __BUDGET_CHARS__ lives inside _SUMMARY_SECTION, so it is
    # only present (and only replaced) when summarising. Order: fill the section first, then the budget.
    # Reconciliation is summarize=False-only: the compression (summarize=True) block is immutable, so
    # tags are extracted fresh; the RAW tip accumulates across leave-flushes, so tags reconcile with
    # the prior set. old_* kwargs are consulted ONLY on the reconcile branch.
    # old_tags is DB-sourced and spliced into the prompt below (reconcile section + covered_hint);
    # sanitize to a safe charset FIRST so a malformed prior tag can't inject prompt-shaped text.
    safe_old_tags = _sanitize_old_tags(old_tags) if old_tags else ""
    if not summarize and safe_old_tags:
        tags_section = (
            _TAGS_SECTION_RECONCILE.replace("__OLD_TAGS__", safe_old_tags)
            .replace("__OLD_PCT__", f"{round((old_coverage_pct or 0.0) * 100)}%")
            .replace("__NEW_PCT__", f"{round((new_coverage_pct or 0.0) * 100)}%")
        )
    else:
        tags_section = _TAGS_SECTION_FRESH
    # Per-delta sentence upper bound scales linearly with how much NEW content this delta is: ~1 sentence
    # for a tiny delta up to 7 for a full-window one. Sentences accumulate across the session (re-pointed
    # on supersede, never deleted), so bounding by new-content size keeps a long session's total ∝ real
    # content, not a flat cap × delta count. summarize=True (compression) has no coverage kwarg → treat as
    # a large region (cap 7). Lower bound is always 0 (necessity-driven; nothing new → no sentence).
    pct = new_coverage_pct if new_coverage_pct is not None else 1.0
    max_sentences = max(1, min(7, round(1 + 6 * pct)))
    # Feed old_tags in as a ROUGH (possibly-stale) approximation of what's already captured, so the model
    # skips re-describing covered ground. Only on the reconcile path (where old_tags is supplied).
    covered_hint = (
        f" You have likely already captured these topics (a rough, possibly-stale approximation): "
        f"{safe_old_tags}. Emit sentences only for aspects NOT already covered there."
        if (not summarize and safe_old_tags)
        else ""
    )
    system = (
        _SESSION_EXTRACT_PROMPT.replace("__SUMMARY_SECTION__", _SUMMARY_SECTION if summarize else _NO_SUMMARY_SECTION)
        .replace("__TAGS_SECTION__", tags_section)
        .replace("__SENTENCE_CAP__", str(max_sentences))
        .replace("__COVERED_HINT__", covered_hint)
        .replace("__BUDGET_CHARS__", str(budget))
        .replace("__MINE_SCOPE__", mine_scope)
    )
    if not mine_memory:
        memory_start = system.index(_MEMORY_SECTION_START)
        memory_end = system.index(_MEMORY_SECTION_END)
        system = system[:memory_start] + _MEMORY_DISABLED_SECTION + system[memory_end:]
    # Output budget (see _EXTRACTOR_OUTPUT_* above): ``budget`` is a CHAR count used directly as a TOKEN
    # cap, which allocates ~4x the summary's own token need (budget chars ≈ budget/4 tokens) — the surplus
    # holds the findings/facts JSON the summary rides on top of. Floor so a small budget still fits a verbose
    # list; ceiling clamped to the extractor model's real output window so an over-large cap can never 400.
    # One resolution serves two consumers: the output-window clamp here, and the OpenAI-only
    # structured-output/hedge gate below (SOFT-2513 review). Kept as a single best-effort lookup so a
    # fake router without ``resolve`` behaves identically for both, and so the two can never disagree
    # about which provider is about to be called.
    provider_model = ""
    provider_name = ""
    _resolve = getattr(router, "resolve", None)
    if callable(_resolve):
        try:
            _provider, provider_model = _resolve(role)
            provider_name = getattr(_provider, "name", "") or ""
        except Exception:  # noqa: BLE001 — best-effort; fall back to the static ceiling below
            provider_model = ""
            provider_name = ""
    output_ceiling = min(
        _EXTRACTOR_OUTPUT_CEILING_TOKENS,
        model_max_output_tokens(provider_model, default=_EXTRACTOR_OUTPUT_CEILING_TOKENS),
    )
    max_out_tokens = min(output_ceiling, max(_EXTRACTOR_OUTPUT_FLOOR_TOKENS, budget))

    # SOFT-2513: checkpoint extraction is a structured-output call with the router's one-shot fallback.
    #   PRIMARY: the ``extractor`` role → OpenAI gpt-5 (high reasoning), ``response_format`` = the strict
    #            json_schema, so the model is CONSTRAINED to emit the payload shape.
    #   FALLBACK: the router escalates ONCE to ``fallback_model`` (gpt-5.5) when the primary raises (a
    #            transient 529 the SDK's own retries didn't clear) OR the reply is rejected by
    #            ``_usable`` below (a structurally-unusable completion — a SUCCESS at the HTTP layer, so
    #            no exception). The hedge + its diagnostic logging live in ``router.send_with_fallback``
    #            (a generic routing concern), not here. OpenAI returns the JSON as the message CONTENT
    #            string (``resp.text``), decoded by the defensive ``_parse_checkpoint``.
    # Fail-open discipline: send_with_fallback raises only if BOTH attempts raise; we catch and return
    # the empty payload — extraction must NEVER fail the caller.
    # ``_parse_checkpoint`` IS the validator (it returns ``(is_valid, obj)``): the parse happens once and
    # ``send_with_fallback`` hands ``obj`` back, so the served response is never re-parsed. A valid object
    # (incl. a legitimate bare ``{}``) is accepted; an unparseable reply escalates to the fallback.
    #
    # BOTH of those are OpenAI-shaped, so both are gated on the RESOLVED provider (SOFT-2513 review):
    # ``response_format`` is a chat-completions param the Anthropic SDK rejects with a hard TypeError,
    # and ``fallback_model`` is an OpenAI model id that rides ``model_override`` on this role's OWN
    # provider. Handing an Anthropic-routed ``role`` (e.g. the pre-SOFT-2513 default, ``classifier``)
    # the structured-output path made BOTH attempts raise, and the fail-open below then silently
    # returned an empty payload — dropping findings + facts + summary, which is the exact defect this
    # function's hardening exists to prevent. A non-OpenAI role therefore degrades to a plain,
    # prose-parsed send (the pre-SOFT-2513 contract) instead of a guaranteed double failure.
    # An UNKNOWN provider (a fake router with no ``resolve``) takes the plain path deliberately: it is
    # valid against every provider, whereas the structured extras are valid against exactly one.
    structured = provider_name == "openai"
    try:
        if structured:
            _resp, obj = router.send_with_fallback(
                role=role,
                system=system,
                messages=[{"role": "user", "content": transcript}],
                tools=None,
                max_tokens=max_out_tokens,
                extra=_CHECKPOINT_RESPONSE_FORMAT,
                validate=lambda resp: _parse_checkpoint(resp.text or ""),
            )
        else:
            resp = router.send(
                role=role,
                system=system,
                messages=[{"role": "user", "content": transcript}],
                tools=None,
                max_tokens=max_out_tokens,
            )
            valid, obj = _parse_checkpoint(resp.text or "")
            if resp.text and not valid:
                # No schema guarantee on this path, so keep the pre-SOFT-2513 diagnostic: a non-empty
                # reply that yields no object means the whole payload is about to be dropped.
                logger.warning(
                    "extract_checkpoint_payload: %d-char response did not parse to a usable object "
                    "(role=%s, provider=%s, max_tokens=%d) — likely truncated or off-format; "
                    "findings/facts/summary dropped",
                    len(resp.text),
                    role,
                    provider_name or "unknown",
                    max_out_tokens,
                )
    except Exception:  # noqa: BLE001 — extraction must never raise into the caller
        # Phrasing is per-path on purpose: the structured path genuinely attempted BOTH the primary and
        # the fallback, and that wording is the diagnostic contract the hedge tests assert on. The plain
        # path issued a single un-hedged call, so claiming a fallback ran would be false.
        logger.warning(
            "extract_checkpoint_payload: %s (role=%s, provider=%s, max_tokens=%d); returning empty payload",
            "primary and fallback both failed" if structured else "single un-hedged call failed",
            role,
            provider_name or "unknown",
            max_out_tokens,
            exc_info=True,
        )
        return empty

    # ``obj`` is what ``_usable`` already parsed (no re-parse): {} for a legitimate bare-{} empty
    # extraction OR a final unusable reply (the router already logged the rejected echo) — either way the
    # normalization below yields empty lists.
    obj = obj or {}

    findings: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []
    raw_findings = obj.get("findings")
    if mine_memory and isinstance(raw_findings, list):
        for f in raw_findings:
            if isinstance(f, dict) and f.get("title"):
                findings.append(
                    {
                        "title": str(f.get("title", "")),
                        "body": str(f.get("body", "")),
                        "confidence": _coerce_confidence(f.get("confidence")),
                        "entity_drug": _strnone(f.get("entity_drug")),
                        "entity_gene": _strnone(f.get("entity_gene")),
                        "entity_cell_line": _strnone(f.get("entity_cell_line")),
                    }
                )
    raw_facts = obj.get("facts")
    if mine_memory and isinstance(raw_facts, list):
        for ft in raw_facts:
            if isinstance(ft, dict) and ft.get("content"):
                category = str(ft.get("category", "project"))
                if category not in _FACT_CATEGORIES:
                    category = "project"
                # ProjectMemory dropped its ``tags`` / ``trust`` columns (621ee197, the u2 simplification
                # wave). Emitting them here would splat into _get_or_create_project_memory_in_conn as
                # unexpected kwargs → TypeError, silently swallowed by _flush_memory → the RAW tip lands
                # with NULL tags. Keep the fact dict to exactly the columns the writer accepts.
                facts.append(
                    {
                        "content": str(ft["content"]),
                        "scope": "project",
                        "category": category,
                    }
                )

    cc = obj.get("compact_context")
    compact_context = cc.strip()[:budget] if summarize and isinstance(cc, str) and cc.strip() else None
    return {
        "findings": findings,
        "facts": facts,
        "sentences": _normalize_sentences(obj.get("sentences"), cap=max_sentences),
        "tags": _normalize_tags(obj.get("tags")),
        "compact_context": compact_context,
    }


# The zero-count shape ``StateDB.apply_pref_ops`` returns. The fail-open backstop returns a copy so a
# reconcile failure degrades to "nothing happened" with the exact keys the caller expects.
_ZERO_PREF_COUNTS: dict[str, int | list[str]] = {
    "added": 0,
    "retracted": 0,
    "superseded": 0,
    "confirmed": 0,
    "skipped": 0,
    "dropped": 0,
    "added_ids": [],
    "retracted_ids": [],
    "confirmed_ids": [],
}


def reconcile_user_prefs(
    *,
    state_db: StateDB,
    user_id: int,
    ops: list[dict],
    source_session_id: str | None = None,
    source_project_id: int | None = None,
) -> dict[str, int | list[str]]:
    """Fail-open reconcile of model-emitted user_pref ops (SOFT-2088 [u2] §6).

    Reconcile is LLM-judged-at-write, deterministically applied by row-id HANDLE — no cosine, no
    embeddings, no router. This wrapper just VALIDATES the raw ops (``parse_pref_ops`` → typed
    ``list[PrefOp]``, dropping malformed ones) and delegates to :meth:`StateDB.apply_pref_ops` (one
    all-or-nothing txn). Like the other pipelines here it never raises into the caller — bad ops / a DB
    error all degrade to a (possibly zero) count dict + a log. Caller: the memory tool (u6), which
    hands us whatever a model emitted (``ops`` may be any shape).
    """
    try:
        # Validate + drop malformed ops (fail-open; never raises). A non-list / empty / all-bad ``ops``
        # collapses to no validated ops → nothing to apply.
        validated = parse_pref_ops(ops)
        if not validated:
            return dict(_ZERO_PREF_COUNTS)

        # Delegate to the pure-DB transactional core. Any exception it raises (a genuine DB error it
        # deliberately lets propagate) is caught by the backstop below → zero counts + warning.
        result = state_db.apply_pref_ops(
            user_id=user_id,
            ops=validated,
            source_session_id=source_session_id,
            source_project_id=source_project_id,
        )

        # Prefs are DB-canonical; apply_pref_ops is the sole write path (no in-mem cache to update).
        return result
    except Exception:  # noqa: BLE001 — fail-open backstop: reconcile must never break the caller
        logger.warning(
            "reconcile_user_prefs failed (user_id=%s, %d ops); returning zero counts",
            user_id,
            len(ops) if isinstance(ops, list) else 0,
            exc_info=True,
        )
        return dict(_ZERO_PREF_COUNTS)


def _parse_skill(raw: str) -> dict[str, Any] | None:
    """Best-effort parse of ``{"skill": null | {...}}`` — fence-tolerant. Returns the
    skill dict only when it carries the required name + description + body."""
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None
    try:
        parsed = json.loads(s[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    skill = parsed.get("skill")
    if not isinstance(skill, dict):
        return None
    name = str(skill.get("name", "")).strip()
    description = str(skill.get("description", "")).strip()
    body = str(skill.get("body", "")).strip()
    if not (name and description and body):
        return None
    return {"name": name, "description": description, "body": body, "slash": str(skill.get("slash", "")).strip()}


_SYNTH_PROMPT = """\
You are SCIGENT's skill author. Given a research conversation, decide whether it revealed a
genuinely NEW, reusable, non-trivial PROCEDURE worth saving as a skill — a recipe a future
session would follow. MOST conversations reveal nothing reusable; when in doubt, return none.

Do NOT duplicate or restate an existing skill. Existing skills (name — description):
{existing}

Respond with a single JSON object and nothing else:
- If nothing reusable: {{"skill": null}}
- If warranted: {{"skill": {{"name": "<kebab/underscore, [a-z0-9][a-z0-9._-]*, <=64 chars>",
  "description": "<one single-line sentence>", "body": "<the step-by-step recipe in Markdown>"}}}}
"""


def synthesize_skill(
    *,
    router: ModelRouter,
    config: ScigentConfig,
    user_id: str = "local",
    project_id: str = "default",
    messages: list[dict[str, Any]],
    role: str = "curator",
) -> dict[str, Any] | None:
    """f6 (SOFT-1324): propose a reusable skill from a completed conversation and write it
    as a DRAFT (``created_by=agent``). Best-effort — any failure returns ``None`` and never
    affects the user turn. The draft is excluded from the index until a human ``skill_promote``s
    it (propose-then-approve). Runs on the >= Sonnet ``curator`` role (``claude-opus-5`` by default)."""
    if not messages:
        return None
    transcript = _build_transcript(messages)
    if len(transcript) > 50_000:
        transcript = transcript[:25_000] + "\n\n[... truncated ...]\n\n" + transcript[-25_000:]

    # Lazy imports keep bg_review free of a kernel <-> skills import cycle.
    from scigent.skills.index import get_skills_index
    from scigent.skills.manage import create_skill
    from scigent.skills.provenance import (
        AGENT_AUTHORED,
        reset_current_write_origin,
        set_current_write_origin,
    )

    try:
        # Partition-scoped, like the `create_skill` call below (SOFT-3175). An unpartitioned index
        # here lists the DEFAULT project's skills, so the synthesizer would be shown the wrong
        # "already exists" set and could propose a name this project already has. That is a
        # duplicate proposal rather than a misfile — the write itself is correctly partitioned — but
        # it is the same root cause, and the fix is the same argument the accessor now takes.
        existing = (
            "\n".join(
                f"- {e.name} — {e.description}"
                for e in get_skills_index(config, user_id=user_id, project_id=project_id).list_all()
            )
            or "(none)"
        )
        resp = router.send(
            role=role,
            system=_SYNTH_PROMPT.format(existing=existing),
            messages=[{"role": "user", "content": transcript}],
            tools=None,
            max_tokens=4096,
        )
    except Exception:  # noqa: BLE001 — synthesis must never fail the main turn
        return None

    skill = _parse_skill(resp.text or "")
    if skill is None:
        return None

    # f3 (SOFT-1321): stamp the write agent-authored so create_skill records
    # created_by=agent. status=draft -> hidden from the index until skill_promote.
    token = set_current_write_origin(AGENT_AUTHORED)
    try:
        return create_skill(
            skill["name"],
            skill["body"],
            description=skill["description"],
            slash=skill["slash"],
            scope="project",
            status="draft",
            source=None,
            config=config,
            user_id=user_id,
            project_id=project_id,
        )
    except Exception:  # noqa: BLE001
        return None
    finally:
        reset_current_write_origin(token)


# f7 (SOFT-1325): the restricted tool scope for the consolidation fork. Just the gated
# skill_manage (denied in dry-run) + the read-only load_skill. NOT skill_promote
# (decision #4 — the fork never promotes). Read/Glob/Grep are SDK builtins, auto-allowed by the
# claude_code worker when this persona's capability grants them (see
# ``scigent.agents.capability_policy.READ_BUILTINS`` and ``claude_code._build_worker_options``), NOT
# ToolSpecs — so they are NOT listed here; they flow to the worker independently.
_FORK_TOOL_NAMES = ("skill_manage", "load_skill")


def resolve_skill_mgmt_tools(config: ScigentConfig) -> list[Any]:
    """Resolve the consolidation fork's restricted ToolSpec list.

    Exact-name resolution through the tools registry (the donor ``resolve`` path). A name
    that fails to resolve is skipped + logged rather than aborting fork construction — the
    fork degrades to a smaller toolbelt instead of crashing the post-turn ticker. Returns a
    list of executable ``ToolSpec`` (each carries ``.func``).
    """
    from scigent.tools.registry import get_tools_registry

    registry = get_tools_registry(config)
    specs: list[Any] = []
    for name in _FORK_TOOL_NAMES:
        spec = registry.resolve(name)
        if spec is None:
            logger.debug("curator fork: tool %r did not resolve; skipping", name)
            continue
        specs.append(spec)
    return specs


# f7 (SOFT-1325): the consolidation fork's iteration ceiling. Bounded so a runaway
# curator sweep can't loop forever; read via getattr in run_conversation (agent.py:1152).
_FORK_ITERATION_CAP = 48


def spawn_consolidation_fork(
    *,
    config: ScigentConfig,
    host_session_id: str,
    user_id: str = "local",
    project_id: str = "default",
    prompt: str,
) -> dict[str, Any]:
    """Spawn the tool-using, ALWAYS-read-only curator consolidation fork.

    Constructs a child ``ScigentAgent`` directly (the ``spawn.py:delegate_worker`` donor
    pattern — ``delegate_task`` is unusable post-turn). The child runs persona
    ``skill_curator`` on worker-role Opus, with the restricted ``resolve_skill_mgmt_tools``
    scope. Post-construction it is made a read-only fork: ``bg_review_enabled=False``
    (recursion guard), ``_turn_dry_run=True`` (the dry-run gate ALLOWLISTS only read-only
    tools and denies+audits everything else — incl. builtin Write/Edit/Bash and the MCP
    mutators — so the LLM never mutates the tree), and a bounded ``_child_iteration_cap``.

    Returns ``{"final", "session_id", "tool_calls", "error"}`` and NEVER raises — a failure is
    reported as ``{"error": <str>, "final": None, ...}`` so it cannot break the post-turn bg_review
    ticker.
    The classifier reads the model's intent back from ``tool_audit`` via
    ``StateDB.list_tool_calls(session_id, "skill_manage")`` — NOT from ``tool_calls`` (the
    mutating calls are denied, so they never land in the dispatched-call log).

    The fork is ALWAYS ``dry_run`` (read-only via the allowlist gate), so it needs no
    restricted ``write_policy`` of its own — and the deterministic replay writes only through
    the audited ``create_skill``/``patch_skill``/``archive_skill`` (which enforce
    ``is_within_any`` containment). A hypothetical NON-dry-run curator fork would need a
    fork-scoped ``write_policy`` before it could be trusted; do not add one to the dry-run path
    (it would risk normal worker turns).
    """
    from scigent.profile.user import LocalProfile

    # Lazy, like the other skills imports here — keeps bg_review free of a
    # kernel <-> skills import cycle.
    from scigent.skills.scope import UnscopedPolicy

    try:
        child = ScigentAgent(
            config=config,
            # Honor the caller's user_id / project_id — previously accepted as params but
            # silently dropped, so the fork always ran under the singleton "local" default
            # (SOFT-2152 Phase B: identity inheritance for autonomous forks).
            profile=LocalProfile(user_id=user_id, project_id=project_id),
            active_agent_id="skill_curator",  # L2 persona axis, NOT a privilege role
            tools=resolve_skill_mgmt_tools(config),  # restricted: {skill_manage, load_skill}
            # SOFT-2286: skill_curator is NOT a registered persona, so this child runs
            # manifest-less and the default DENY would leave it unable to read any skill body
            # — which IS its job (_FORK_TOOL_NAMES carries load_skill). It would also fail
            # SILENTLY: the fork swallows every failure into {"error": ...} on a post-turn
            # background ticker. Opt in explicitly; it is already read-only via _turn_dry_run.
            # Registering a real skill_curator.yaml is SOFT-2349.
            skill_scope_policy=UnscopedPolicy.ALLOW,
            # SOFT-2400: same manifest-less problem, one axis over — the fork's KERNEL capability
            # (file builtins + find_tools/request_tool) has no manifest to read a capability_profile
            # off either, so state it explicitly rather than leave it implicit. "inert" is right
            # here: the fork's tools are exactly the two resolve_skill_mgmt_tools registry tools
            # above, it is already read-only via _turn_dry_run, and CURATOR_REVIEW_PROMPT
            # (scigent/skills/curator.py) instructs only load_skill/skill_manage — no file builtin.
            capability_policy="inert",
            system_prompt_extras=prompt,
            callbacks=Callbacks.noop(),  # quiet — children don't stream to the user
            parent_session_id=host_session_id,  # lineage; child State rows link here
            spawn_kind="delegate",  # host-spawned focused worker — a delegation edge, not fork/detach
        )
        child.bg_review_enabled = False  # the fork's turns never piggyback their own fork
        child._turn_dry_run = True  # ALWAYS read-only (decision #2)
        child._child_iteration_cap = _FORK_ITERATION_CAP
        # SOFT-2479: machine-composed review prompt, not a user turn — see spawn.py.
        result = child.run_conversation(
            prompt,
            origin="composed",
            human_present_to_answer=True,
            user_message_authorized=False,
        )
    except CapabilityDeclarationError as exc:
        # SOFT-2400 (PCAP-2): an authoring defect (skill_curator's own manifest-less
        # capability_policy="inert" is fixed above, so this fires only if a future edit here
        # ever threads a real manifest through) must not vanish at the bare handler's
        # ``logger.debug`` below — ``scigent/`` never configures logging, so DEBUG reaches
        # nowhere while ERROR reaches ``logging.lastResort`` (one raw stderr line). Logged,
        # not re-raised: this fork's whole contract (docstring above, pinned by
        # ``test_spawn_consolidation_fork_never_raises``) is that it NEVER raises into the
        # post-turn bg_review ticker — and the caller two frames up
        # (``ScigentAgent._spawn_bg_review``) wraps its own call with an equally-silent
        # ``except Exception: logger.debug(...)``, so re-raising here would only relocate the
        # silence, not fix it. Logging here, at the source, is the only place that reliably
        # converts this into a loud signal.
        logger.error("curator consolidation fork failed: capability declaration error: %s", exc, exc_info=True)
        return {"final": None, "session_id": None, "tool_calls": [], "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — the fork must never raise into bg_review
        logger.debug("curator consolidation fork failed", exc_info=True)
        return {"final": None, "session_id": None, "tool_calls": [], "error": str(exc)}

    response = {
        "final": result.text,
        "session_id": result.session_id,
        "tool_calls": result.tool_calls,
        "error": None,
    }
    return response


def _coerce_confidence(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, f))


def _strnone(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in {"null", "none", "n/a"}:
        return None
    return s
