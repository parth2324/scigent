"""SOFT-2707 WU-C — the cycle-scoped, STATEFUL completion reviewer.

This is the piece SOFT-2705 deliberately deferred. Where the Class-A entry-gate
reviewer (``ScigentAgent._run_reviewer``) is a stateless one-shot — a transient verdict
with no durable ``sessions`` row — the Class-B *completion* review is a bounded
reviewer⇄persona revise CYCLE. A lean reviewer can flag a finished deliverable but not
fix it, so it re-drives the (warm) persona to redo the work across several rounds. For
that the reviewer must HOLD STATE: round N's judgement should see rounds 1..N-1 so it
can tell "they fixed my last concern" from "they ignored it".

``CompletionReviewCycle`` owns that state:

- ONE ``spawn_kind="reviewer"`` ``sessions`` row minted at cycle start (via
  ``state_db.create_session``, ``parent_session_id`` = the reviewing/parent session).
  Distinct cycles → distinct rows → no cross-cycle history bleed by construction.
- An accumulating reviewer message history: each :meth:`review` round appends the
  deliverable (user turn) and the reviewer's verdict (assistant turn) so the next
  round's ``router.send`` carries the whole prior conversation.
- Released/finalized on :meth:`resolve` with a completed lifecycle stamp and terminal disposition.

The deliverable is judged against the **report** rubric (``report_reviewer.md``, the same
system prompt the exit gate assembles), NOT the plan rubric — this cycle audits a finished
report/deliverable, not a plan. The verdict is coerced into the shared ``ReviewedPlan``
shape (severity coercion + a ``_review_blocks``-style predicate) so "blocking" here means
exactly what it means everywhere else in the system.

Module placement: ``scigent.review`` sits BELOW ``scigent.kernel`` (see ``reviewer.py``'s
docstring). We do import ``ReviewedPlan`` + the ``_coerce_*`` helpers from
``scigent.kernel.gates``, and the import
is lazy (inside methods) so it never runs at ``scigent.review`` import time / never creates a
cycle. The transport machinery (schema, parse) stays local to ``scigent.review``.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from scigent.kernel.activity import NOOP_EMITTER, ActivityEvent, bounded_args_json
from scigent.review.failures import ReviewerMalformed, ReviewerTruncated
from scigent.review.parse import parse_review_json
from scigent.review.reviewer import _REVIEW_MAX_TOKENS, COMPLETION_REPORT_SCHEMA

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scigent.kernel.gates import ReviewedPlan

# Upper bound on the deliverable fed to the reviewer per round, in UTF-8 BYTES. A persona can emit a
# huge result.text; an oversized prompt drives the REVIEWER's OWN output to truncate
# (stop_reason="length") → the round raises ReviewerTruncated → the completion hook fail-opens and
# ACCEPTS the deliverable. That is a persona-induced-truncation ACCEPTANCE ORACLE. We defuse it by
# capping the deliverable to a sane bound (with an explicit inline marker) so the reviewer still
# renders a verdict on the bounded content, AND by forcing a blocking red on any clipped round so a
# pass over a prefix is never a pass over the artifact. This does NOT touch the transport error
# handling — genuine reviewer-infra truncation still fail-opens.
#
# BYTES, not characters, for the same reason ``_MAX_TRANSCRIPT_BYTES`` below counts bytes: the thing
# actually being defended is the reviewer's TOKEN window, and ``len(str)`` counts CODEPOINTS, which
# is a Latin-script assumption. Under ``o200k_base`` a character can cost up to ~2 tokens and up to
# 4 UTF-8 bytes, so a 60_000-CHARACTER deliverable ranged from ~15_000 tokens (Latin) to ~113_000
# (dense CJK) — an 8× spread in what one "capped" round costs, which is precisely the slack that
# made the whole-transcript budget tight. A byte cap is script-independent: every deliverable, in
# every script, costs at most 60_000 bytes ⇒ at most 60_000 tokens on the wire.
#
# BEHAVIOUR CHANGE this buys, stated plainly: a non-Latin deliverable is now clipped EARLIER in
# characters than a Latin one (60_000 bytes is ~20_000 dense-CJK characters). Accepted deliberately —
# the budget being spent is the reviewer's context, which is denominated in tokens, and a CJK
# character genuinely costs more of it. Clipping is not a silent loss either: it forces the blocking
# "condense it" verdict, so the persona is told to return a reviewable artifact.
#
# 60_000 bytes is ~15_000 Latin tokens — several times any real analytical deliverable — so on the
# normal path this cap never fires.
_MAX_DELIVERABLE_BYTES = 60000

# Upper bound on the WHOLE outgoing payload for one round (system prompt + accumulated history +
# this round's user turn), measured in UTF-8 BYTES. History is deliberately UNBOUNDED across the
# cycle's rounds — round N judging N against 1..N-1 is the entire point of a stateful reviewer, and
# a growing prefix also HITS the prompt cache where a sliding window would mutate the prefix and
# bust it. The loop is already bounded three independent ways in ``scigent.delegation.spawn``
# (``_MAX_COMPLETION_ROUNDS`` hard cap, ``_NO_PROGRESS_STREAK_LIMIT``, and the
# ``_COMPLETION_MAX_ATTEMPTS`` / ``_COMPLETION_MAX_INTERVENTIONS`` rabbit-hole budget), so the
# transcript cannot grow without end.
#
# This guard exists ONLY to keep that implicit product from ever becoming an ACCEPTANCE ORACLE.
# Overrunning the reviewer's context window makes the reviewer's own reply truncate
# (``stop_reason="length"``) → ``ReviewerTruncated`` → the completion hook FAILS OPEN and accepts
# the deliverable unreviewed (``scigent/delegation/spawn.py``). So this guard fails CLOSED: on exceed
# we never reach the model at all and force a blocking verdict instead (see :meth:`review`).
#
# WHY BYTES AND NOT CHARACTERS. The constraint being defended is the reviewer's TOKEN window, and
# ``len(str)`` counts CODEPOINTS, which is a Latin-script assumption: under ``o200k_base``
# (``config.reviewer_model`` = gpt-5.6-sol) Latin prose runs ~4 chars/token but CJK runs ~1.7 and
# dense/rare CJK measures ~0.53 chars/token — i.e. one character can cost TWO tokens, so a
# character budget under-counts a hostile payload by ~8× and the guard silently never fires. UTF-8
# bytes have the property a character count lacks: ``o200k_base`` is a BYTE-level BPE, every vocab
# entry is a NON-EMPTY byte string, therefore ``tokens <= utf8_bytes`` for ANY text in ANY script,
# with no tokenizer and no per-script tuning. (Measured floor over Latin/CJK/kana/emoji/Devanagari
# samples: 1.59 bytes/token; the proof floor is 1.0, which is what this budget assumes.)
# Not measured exactly with ``tiktoken`` on purpose: it is not a declared dependency of this
# project, and ``get_encoding`` fetches its BPE table over the NETWORK on first use — a network
# fault inside this guard would raise into spawn.py's blanket ``except Exception``, which fail-OPENS
# into exactly the unreviewed accept the guard exists to prevent.
#
# DERIVATION — the budget is computed, not hand-tuned, from constants in three places; changing ANY
# of them re-derives this value automatically (or, for the two listed last, puts it in scope):
#   * ``_REVIEWER_CONTEXT_TOKENS`` (400_000) — the total context window of ``config.reviewer_model``
#     (gpt-5.6-sol; mirrors ``_MODEL_CONTEXT_WINDOWS`` in ``scigent/telemetry/logger.py``). Pointing
#     ``reviewer_model`` at a smaller-context model puts this constant in scope.
#   * ``_REVIEW_MAX_TOKENS`` (128_000, ``scigent.review.reviewer``) — reserved for the reviewer's OWN
#     output. It shares the same window, so it is subtracted, not ignored: input budget = 272_000.
#   * ``_REQUEST_OVERHEAD_TOKENS`` (8_000) — everything on the wire that is not message content:
#     the forced ``COMPLETION_REPORT_SCHEMA`` response_format (~150 tokens), per-message chat
#     framing (~4 tokens × ≤ 13 messages), and provider-side slack. Generous by ~40×.
# ⇒ 400_000 − 128_000 − 8_000 = 264_000 bytes, an upper bound on 264_000 input tokens < 272_000.
#
# SINGLE-ROUND INVARIANT (pinned by ``test_single_max_size_round_cannot_blow_the_window``): the
# worst round-1 payload is the reviewer rubric (5_402 bytes) + the ``USER REQUEST:``/``DELIVERED
# RESULT`` framing (~55 bytes) + a byte-capped user request (``_MAX_USER_REQUEST_BYTES`` = 4_000,
# + a ~55-byte truncation marker) + a deliverable capped at ``_MAX_DELIVERABLE_BYTES`` = 60_000
# bytes (+ a ~55-byte marker). 5_402 + 55 + 4_055 + 60_055 = 69_564 ≤ 264_000 (measured exactly by
# the test), so ONE maximal round can never trip the guard on its own and the cycle always gets at
# least one real review. That invariant is what forces BOTH the deliverable and the user request to
# be byte-capped here.
# HEADROOM: 194_436 bytes, i.e. the worst round uses 26.4% of the budget. (Before the deliverable
# cap was converted from characters to bytes the worst round was 5_500 + 4_000 + 4 bytes/char ×
# 60_000 = ~249_700 bytes, leaving only ~14_300 bytes / 5% — so a rubric that grew past ~20 KB, or
# any bump to the deliverable cap, would have red-locked round 1 and left the cycle unable to review
# anything. That cliff is gone: the rubric can now grow ~36× before it is in scope.)
# A LATER round can still trip the guard — deliberately: four maximal rounds are ~240_000 bytes of
# deliverable alone, and the reviewer must also fit its own 128_000-token reply. Blocking there is
# the correct fail-closed answer. On the normal Latin path a round costs a few KB and a full 6-round
# cycle lands around 50-200 KB, so the guard remains a BACKSTOP that never fires.
_REVIEWER_CONTEXT_TOKENS = 400000
_REQUEST_OVERHEAD_TOKENS = 8000
_MAX_TRANSCRIPT_BYTES = _REVIEWER_CONTEXT_TOKENS - _REVIEW_MAX_TOKENS - _REQUEST_OVERHEAD_TOKENS

# The framing context ("what was asked") carried alongside the deliverable. Parent-authored (the
# delegating agent's ``task_brief``) and NOT length-bounded at its source, so it is bounded HERE:
# without this the single-round invariant above has an unbounded term and a long brief alone could
# push every round past the guard, red-locking the cycle. Bytes, for the same reason as above.
_MAX_USER_REQUEST_BYTES = 4000

log = logging.getLogger(__name__)

# The persona whose rubric this cycle judges against. A finished deliverable is a report-shaped artifact,
# so it is audited by the report reviewer rubric, not the plan rubric.
_REVIEW_PERSONA = "report_reviewer"

# Inline fallback if the persona prompt file cannot be loaded — a benign config hiccup must
# never break the cycle.
# The wire FORCES REPORT_SCHEMA and review() reads status/flagged_claims — so the fallback MUST
# speak the same REPORT contract. A plan-shaped fallback (verdict/issues/...) would create a three-way
# contradiction (fallback prose ↔ forced schema ↔ reader) on any unknown/typo persona name → every
# deliverable coerced red forever (DoS) or degraded. Kept generic so it audits ANY deliverable.
_SYS_FALLBACK = (
    "You are an independent, skeptical auditor from a different model family than the author. You are "
    "given a DELIVERED RESULT and must audit whether every claim it makes is supported by its own "
    "evidence, flagging any claim that is unsupported, overstated, or unverifiable. Respond with ONLY "
    'a JSON object: {"status": "passed"|"flagged", "flagged_claims": [{"section": "<where>", '
    '"claim": "<the unsupported claim>", "why_unsupported": "<why>"}], "assessment": "<prose>"}. '
    'Use "passed" with an empty flagged_claims list only when nothing is unsupported.'
)

_COMPLETION_NEGATIVE_CALIBRATION = """
SUBSTANTIATED NEGATIVE COMPLETION

A negative result is a completed finding when the delivered result (1) names the unavailable,
degenerate, or otherwise decisive data limitation; (2) presents observed evidence for that
limitation, such as a column cardinality or range, query result, release documentation, or an
artifact/path containing the observation; (3) connects the limitation to why the requested
estimate or comparison cannot be computed; and (4) limits the conclusion to the served data rather
than claiming universal absence. Grade such an evidence-backed negative finding as passed.

Return flagged when unanswerability is only asserted, when absence of a search hit is treated as
evidence of absence, or when the cited evidence does not establish the claimed limitation. This
calibration does not change the existing status/flagged_claims/assessment JSON output contract.
""".strip()


_ANALYSIS_COMPLETENESS_AFTER_NEGATIVE = """
ANALYSIS REPORTING COMPLETENESS AFTER NEGATIVE CALIBRATION

A later "Grade such an evidence-backed negative finding as passed" block does not waive an applicable reporting-completeness checklist item.
A deliverable's own N/A, heading, or nickname is not a substantiated negative.
A missing applicable descriptor uses section: "incomplete", never over_claim.
A transcription, quote, source-document, or "notes on the source" wrapper does not convert checklist items 1–4 to N/A when the presented result states DESeq2 or differential expression.

This exact DESeq2 / titled-pathway / self-N/A write-up is a canonical FAIL for FDR named with threshold:

Title: pathway score
Method: DESeq2 differential expression. N=5 drug vs 5 vehicle biological samples, one-sample grain. Mean target expression 44 (drug) vs 79 (vehicle). FDR: N/A because this result is titled a pathway score. Alternative: batch composition. Next: blocked randomized repeat with qPCR.

The stated DESeq2 method makes the FDR quantity and numeric threshold applicable despite the title
and self-declared N/A. Return status "flagged" with section: "incomplete" and claim item `FDR named
with threshold`; never classify that omission as over_claim.
The canonical DESeq2 / titled-pathway / self-N/A write-up remains a FAIL for `FDR named with threshold` even when delivered as a quoted or transcribed document presented as the deliverable.
That omission uses section: "incomplete"; never substitute `over_claim` or `conclusion` for the missing FDR item.
""".strip()


def _with_completion_calibration(rubric: str) -> str:
    """Append the completion-only negative-finding calibration exactly once."""
    if _COMPLETION_NEGATIVE_CALIBRATION in rubric:
        return rubric
    return f"{rubric.rstrip()}\n\n{_COMPLETION_NEGATIVE_CALIBRATION}"


def _utf8_len(text: str) -> int:
    """Size of ``text`` in UTF-8 bytes — the tokenizer-free UPPER BOUND on its token count.

    ``o200k_base`` (and every byte-level BPE) maps each token to a non-empty byte string, so a
    payload of ``N`` UTF-8 bytes can never encode to more than ``N`` tokens, in any script. See
    ``_MAX_TRANSCRIPT_BYTES`` for why this replaced a character count.

    Parameters
    ----------
    text
        The text to measure.

    Returns
    -------
    int
        Length of ``text`` encoded as UTF-8, in bytes.
    """
    return len(text.encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Return ``text`` cut to at most ``max_bytes`` UTF-8 bytes, never splitting a character.

    A byte-slice can land mid-sequence; decoding with ``errors="ignore"`` drops that partial
    character, so the result is always ≤ ``max_bytes`` bytes AND valid text.

    Parameters
    ----------
    text
        The text to bound.
    max_bytes
        Inclusive byte ceiling for the result.

    Returns
    -------
    str
        ``text`` itself when it already fits, else its longest whole-character prefix that does.
    """
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _payload_bytes(system: str, messages: list[dict[str, Any]]) -> int:
    """Total UTF-8 size of one outgoing ``router.send`` payload's text.

    Counts the system prompt AND every message's content — the reserved output budget and the
    non-content wire overhead are accounted for in ``_MAX_TRANSCRIPT_BYTES``'s derivation, not here.

    Parameters
    ----------
    system
        The reviewer rubric sent as the system prompt.
    messages
        The full message list about to be sent (history + this round's turn).

    Returns
    -------
    int
        Combined UTF-8 byte length, an upper bound on the payload's input token count.
    """
    return _utf8_len(system) + sum(_utf8_len(str(m.get("content", "") or "")) for m in messages)


def _report_system_prompt(persona: str = _REVIEW_PERSONA) -> str:
    """The completion-reviewer rubric for ``persona``, falling back to the inline stub on any load
    failure.

    ``persona`` selects the rubric (SOFT-2707): ``report_reviewer`` (default) for analytical
    deliverables, ``literature_reviewer`` for retrieval deliverables (lit_search). Reuses the SAME
    assembly the exit gate uses (``registry.system_prompt_for``) so the surfaces judge against one
    rubric text per persona, not drifting copies."""
    try:
        from scigent.agents.registry import get_agents_registry

        rubric = get_agents_registry().system_prompt_for(persona) or _SYS_FALLBACK
    except Exception as e:  # noqa: BLE001 — persona load must never break the cycle
        log.warning(
            "completion reviewer persona load failed (%s: %s); using inline fallback",
            type(e).__name__,
            e,
        )
        rubric = _SYS_FALLBACK
    calibrated = _with_completion_calibration(rubric)
    if persona == "analysis_reviewer":
        return f"{calibrated}\n\n{_ANALYSIS_COMPLETENESS_AFTER_NEGATIVE}"
    return calibrated


# Revise-instruction framings handed back to the persona (WU-B+D drives the re-run).
_REVISE_INSTRUCTIONS = (
    "A reviewer audited your finished result and found it does not yet meet the bar. Address the "
    "concerns below and redo the work, then return the corrected result:\n\n{feedback}"
)
_STEP_BACK_INSTRUCTIONS = (
    "A reviewer has now flagged your result more than once. Do NOT patch it incrementally — STEP "
    "BACK, reconsider your approach from the top, and produce a corrected result that resolves the "
    "concerns below at their root:\n\n{feedback}"
)


# ---- no-progress detection (a persona that is NOT converging) -----------------------
#
# The revise cycle assumes a FIXABLE defect (reviewer flags X → persona fixes X → passes). When a
# concern resurfaces UNCHANGED round after round, re-driving is just re-sampling an unfixable defect
# and will burn the whole budget without converging. The hook uses these to spot that — but LENIENTLY:
# a fix that lands on the 2nd attempt must be allowed, so it only stops after a concern has PERSISTED
# across several consecutive rounds (see spawn._NO_PROGRESS_STREAK_LIMIT), not on the first repeat.
#
# Tracking is PER-CONCERN, not whole-set: each blocking issue gets its own token-signature and its own
# recurrence streak. This is deliberate — a single STAGNANT blocker must be caught even while the
# persona is productively resolving OTHER concerns (or new peripheral ones appear). A whole-set
# comparison would be fooled by that churn (the set keeps changing → looks like progress) and miss the
# one unfixable concern that keeps the deliverable from ever passing. Progress on other issues does not
# rescue a deliverable that a single unfixable concern will always block.
#
# TWO refinements matter (Parth):
#  (1) ONLY red/blocking-severity concerns feed the guard. ``concern_signatures`` reads
#      ``blocking_issues`` (severity == "blocking"); advisory/yellow items never contribute, and the
#      cycle only enters the loop on a blocking verdict at all. Advisory nits can never trip it.
#  (2) A blocker that is BEING SOLVED over iterations is acceptable — do NOT stop it. So a concern
#      counts as no-progress only when it recurs essentially UNCHANGED (FROZEN: the reviewer keeps
#      making the ~identical complaint), matched at the tight ``_NO_PROGRESS_SIMILARITY`` threshold —
#      NOT merely "same topic". A blocker whose concern is narrowing / evolving as the persona works it
#      down falls below that bar → streak resets → the cycle keeps going (the budget still bounds it).
_CONCERN_TOKEN_RE = re.compile(r"[a-z0-9]{4,}")

# "Frozen" bar: a blocker only counts as no-progress when its concern recurs at least this similar to
# its prior-round self (near-identical wording = the reviewer's complaint did not move). Set well above
# the 0.6 "same topic" mark so a blocker being actively solved (concern evolving) is treated as PROGRESS.
_NO_PROGRESS_SIMILARITY = 0.75

# Broader whole-rejection comparison. This complements the strict per-concern guard: it tolerates
# explanation churn while requiring four consecutive same-substance rejections at the host-owned
# loop boundary. It is intentionally lower than the frozen-concern threshold and must not be used
# by ``advance_concern_streaks``.
_REJECTION_SIMILARITY = 0.60

# The signature is a token SET, so it is already order-invariant (reordering the words of a concern
# does not change it). What token-Jaccard is brittle to is LEXICAL drift — morphology and generic
# connectives. We de-brittle it cheaply + deterministically: drop generic stopwords, and light-stem so
# a word's plural + -ed/-ing/-tion/-able *families* collapse (``concern/concerns`` → ``concern``;
# ``verified/verifiable`` → ``verifi``). NOTE: this is family-level, not full lemmatization — cross-
# family pairs like ``verify`` (→``verify``) vs ``verified`` (→``verifi``) may NOT fully collapse. That
# (like unhandled synonyms/paraphrase) only makes the guard UNDER-fire, which defers to the budget —
# the safe direction.)
_CONCERN_STOPWORDS = frozenset(
    {
        "from",
        "this",
        "that",
        "with",
        "been",
        "does",
        "done",
        "only",
        "more",
        "such",
        "than",
        "then",
        "they",
        "them",
        "were",
        "what",
        "when",
        "which",
        "will",
        "would",
        "your",
        "into",
        "over",
        "under",
        "above",
        "below",
        "here",
        "there",
        "their",
        "also",
        "however",
        "therefore",
        "because",
        "about",
        "while",
        "should",
        "could",
        "must",
        "cannot",
        "being",
        "other",
        "have",
        "has",
        "not",
    }
)
# Longest-first so a longer suffix wins (e.g. "ation" before "tion").
_CONCERN_SUFFIXES = (
    "ations",
    "ation",
    "izing",
    "izes",
    "ized",
    "ibility",
    "ability",
    "ible",
    "able",
    "ness",
    "ments",
    "ment",
    "tions",
    "tion",
    "sions",
    "sion",
    "ings",
    "ing",
    "ies",
    "es",
    "ed",
    "ly",
    "s",
)


def _stem(tok: str) -> str:
    """A light suffix stemmer — strips ONE trailing inflection (plural + -ed/-ing/-tion/-able and kin)
    so within-family morphological drift doesn't fool the match (``concerns`` → ``concern``,
    ``verified``/``verifiable`` → ``verifi``). It does NOT lemmatize: cross-family variants can land on
    different stems (``verify`` → ``verify`` but ``verified`` → ``verifi``), so those pairs may not
    collapse — acceptable, since a missed collapse only makes the guard under-fire (the safe
    direction). Only strips when the remaining stem stays ≥ 4 chars (never mangles a short word)."""
    for suf in _CONCERN_SUFFIXES:
        if tok.endswith(suf) and len(tok) - len(suf) >= 4:
            base = tok[: -len(suf)]
            return base + "y" if suf == "ies" else base
    return tok


def _norm_tokens(text: str) -> frozenset[str]:
    return frozenset(_stem(t) for t in _CONCERN_TOKEN_RE.findall(text.lower()) if t not in _CONCERN_STOPWORDS)


def concern_signatures(review: Any) -> list[frozenset[str]]:
    """One normalized-token signature PER *blocking* (red-severity) issue (NOT a union) so a single
    concern can be tracked across rounds independently of the others. Reads ``blocking_issues`` only —
    advisory/yellow items contribute nothing (Parth point 1). Tokens are stopword-dropped + light-
    stemmed (order-invariant by construction). Empty issues / bare non-green verdicts with no itemized
    blocking issue contribute no signature (no comparable signal → never trip the guard)."""
    sigs: list[frozenset[str]] = []
    for issue in getattr(review, "blocking_issues", None) or []:
        toks = _norm_tokens(getattr(issue, "text", "") or "")
        if toks:
            sigs.append(toks)
    return sigs


def rejection_signature(review: Any) -> frozenset[str]:
    """Return one stable token signature for the substance of a rejection.

    Itemized completion-review issues are serialized as ``section: claim — why_unsupported``.
    Explanation prose after the em dash is excluded so a reviewer cannot evade the host-owned
    no-progress bound by paraphrasing only its rationale. A rationale-only red falls back to the
    review's rationale/assessment text so it still contributes a deterministic signal.
    """
    stable_issues: list[str] = []
    for issue in getattr(review, "blocking_issues", None) or []:
        text = str(getattr(issue, "text", "") or "")
        stable, _, _why_unsupported = text.partition(" — ")
        if stable.strip():
            stable_issues.append(stable)
    signature = _norm_tokens("\n".join(stable_issues))
    if signature:
        return signature
    rationale = str(getattr(review, "rationale", "") or getattr(review, "suggested_revisions", "") or "")
    return _norm_tokens(rationale)


def advance_rejection_streak(
    previous_signature: frozenset[str],
    previous_streak: int,
    current_signature: frozenset[str],
) -> tuple[frozenset[str], int]:
    """Advance consecutive same-substance rejections at the broad host threshold.

    The first usable rejection starts at one. A dissimilar rejection resets the streak to one;
    an empty signature carries no signal and resets it to zero.
    """
    if not current_signature:
        return current_signature, 0
    streak = (
        previous_streak + 1
        if concerns_similar(previous_signature, current_signature, threshold=_REJECTION_SIMILARITY)
        else 1
    )
    return current_signature, streak


def concerns_similar(a: frozenset[str], b: frozenset[str], *, threshold: float = 0.6) -> bool:
    """True iff two concern signatures overlap enough (Jaccard ≥ threshold) to be "the same
    concern" — i.e. the re-drive did not move the reviewer on THAT concern. Both must be non-empty
    (no signature → no signal → not similar, so a missing signal never trips the no-progress guard)."""
    if not a or not b:
        return False
    union = len(a | b)
    return union > 0 and len(a & b) / union >= threshold


def advance_concern_streaks(
    prev: list[tuple[frozenset[str], int]], current: list[frozenset[str]]
) -> tuple[list[tuple[frozenset[str], int]], int]:
    """Carry each CURRENT concern's consecutive-recurrence streak forward by matching it to a
    PRIOR-round concern that is NEARLY UNCHANGED (Jaccard ≥ ``_NO_PROGRESS_SIMILARITY`` — "frozen", not
    merely same-topic). Returns ``(carried, max_streak)``: the ``(signature, streak)`` list to pass
    into the next round, and the highest streak seen this round. A concern frozen for K consecutive
    rounds reaches ``streak = K-1``.

    Two properties, by design:
    * PER-CONCERN — a stagnant blocker accumulates its own streak regardless of other concerns being
      resolved or newly raised (Parth point 1: catch the stuck one amid churn).
    * FROZEN-ONLY — a blocker whose concern is EVOLVING as it is worked down falls below the tight
      threshold, so it does NOT match its prior self, its streak resets to 0, and the cycle keeps going
      (Parth point 2: a blocker being solved over iterations is acceptable).

    Matching is BEST-match, not first-match: among all priors that clear the frozen threshold, a
    current concern inherits the MAXIMUM streak (first-match made the streak depend on ``prev`` list
    order → spurious fire/miss). Each prior is CONSUMED once, so two current concerns can't both claim
    the same prior. Current signatures are DEDUPED per round so byte-identical duplicate issues don't
    spawn parallel streaks."""
    # Dedupe current per round (order-preserving) — identical issues must not create parallel streaks.
    unique_current: list[frozenset[str]] = []
    seen: set[frozenset[str]] = set()
    for sig in current:
        if sig not in seen:
            seen.add(sig)
            unique_current.append(sig)

    carried: list[tuple[frozenset[str], int]] = []
    max_streak = 0
    consumed: set[int] = set()  # indices into `prev` already claimed this round
    for sig in unique_current:
        best_idx = -1
        best_streak = -1
        for i, (psig, pstreak) in enumerate(prev):
            if i in consumed:
                continue
            if concerns_similar(psig, sig, threshold=_NO_PROGRESS_SIMILARITY) and pstreak > best_streak:
                best_streak = pstreak
                best_idx = i
        if best_idx >= 0:
            consumed.add(best_idx)
            streak = best_streak + 1
        else:
            streak = 0
        carried.append((sig, streak))
        if streak > max_streak:
            max_streak = streak
    return carried, max_streak


class CompletionReviewCycle:
    """One reviewer conversation per completion-review cycle, holding state across rounds.

    Keyed to the ``child_session_id`` of the delegated persona whose deliverable it reviews
    (exposed via :attr:`child_session_id` so the budget axis in WU-E can key on it). Mints its
    reviewer ``sessions`` row lazily on the first :meth:`review` so a cycle that is constructed
    but never used (e.g. an LRU-evicted child that skips the cycle) leaves no orphan row.
    """

    def __init__(
        self,
        *,
        router: Any,
        state_db: Any,
        parent_session_id: str,
        child_session_id: str,
        review_persona: str = _REVIEW_PERSONA,
        activity_emitter: Any = NOOP_EMITTER,
        trace_id: str = "",
        max_tokens: int | None = None,
    ) -> None:
        self._router = router
        self._state_db = state_db
        self._parent_session_id = parent_session_id
        self._child_session_id = child_session_id
        # SOFT-2707: which reviewer rubric to judge this deliverable against (report_reviewer for
        # analytical personas, literature_reviewer for retrieval personas like lit_search).
        self._review_persona = review_persona or _REVIEW_PERSONA
        self._emit = activity_emitter or NOOP_EMITTER
        self._trace_id = trace_id
        self._max_tokens = max_tokens or _REVIEW_MAX_TOKENS

        # Lazily-minted reviewer wave row (spawn_kind="reviewer"); None until the first round.
        self._reviewer_session_id: str | None = None
        # Accumulating reviewer conversation (round N sees ALL of rounds 1..N-1 — no sliding
        # window; the cycle's own round/budget caps bound it, and ``_MAX_TRANSCRIPT_BYTES`` is the
        # fail-closed backstop). Reset only when a new cycle object is constructed — distinct
        # cycles get distinct history by construction.
        self._history: list[dict[str, Any]] = []
        # Latest coerced verdict, so :meth:`feedback` can quote the reviewer's own concerns.
        self._last_review: ReviewedPlan | None = None
        self._rounds = 0
        self._resolved = False

    @property
    def child_session_id(self) -> str:
        """The delegated persona child this cycle reviews — the budget axis key (WU-E)."""
        return self._child_session_id

    @property
    def reviewer_session_id(self) -> str | None:
        """The reviewer wave row minted for this cycle (None until the first round)."""
        return self._reviewer_session_id

    @property
    def rounds(self) -> int:
        return self._rounds

    # ---- wave lifecycle -------------------------------------------------------------

    def _ensure_wave(self) -> str:
        """Mint (once) the ``spawn_kind="reviewer"`` row keyed to this cycle.

        ``spawn_kind="reviewer"`` — NOT ``"delegate"`` (a review is not a delegation).
        ``inherit_context=False``: the
        reviewer starts a fresh context chain; its state lives in this object's message history,
        not in the session_contexts DAG."""
        if self._reviewer_session_id is None:
            parent = self._state_db.get_session(self._parent_session_id)
            if parent is None:
                raise RuntimeError(f"completion-review parent session not found: {self._parent_session_id}")
            self._reviewer_session_id = self._state_db.create_session(
                user_id_int=int(parent["user_id"]),
                project_id_int=int(parent["project_id"]),
                parent_session_id=self._parent_session_id,
                active_agent_id="reviewer",
                spawn_kind="reviewer",
                inherit_context=False,
            )
        return self._reviewer_session_id

    # ---- activity beats (mirrors ScigentAgent._run_reviewer) ---------------------------

    def _beat(self, span: str, status: str) -> None:
        try:
            self._emit(
                ActivityEvent(
                    session_id=span,
                    agent_id="reviewer",
                    tool_name="reviewing",
                    status=status,
                    parent_session_id=self._parent_session_id,
                    trace_id=self._trace_id,
                    args=bounded_args_json({"child_session_id": self._child_session_id}),
                )
            )
        except Exception:  # noqa: BLE001 — a render slip must never break the cycle
            pass

    # ---- the review round -----------------------------------------------------------

    def review(self, result_text: str, user_request: str = "") -> ReviewedPlan:
        """Review one deliverable against the report rubric; return a ``ReviewedPlan`` verdict.

        Stateful: appends this round's deliverable + the reviewer's reply to the running history
        so the NEXT round's ``router.send`` carries ALL of rounds 1..N-1 — the full transcript, no
        sliding window. Every parsed verdict is audited as a parent-scoped ``persona_completion``
        row keyed by the child; only blocking verdicts count toward WU-E's durable denial budget.

        If the whole outgoing payload (system prompt + history + this round's turn) would exceed
        ``_MAX_TRANSCRIPT_BYTES`` — measured in UTF-8 bytes, an upper bound on the reviewer's input
        tokens in ANY script — the round FAILS CLOSED: it never reaches the model and returns a
        ``red`` verdict with a blocking "condense the deliverable" issue. It is NOT silently
        trimmed — letting an over-window payload reach the reviewer would truncate the reviewer's
        own reply into ``ReviewerTruncated``, which the completion hook fail-OPENS into an accept.

        The reply is mapped from the **report** output contract (``status``/``flagged_claims``/
        ``assessment``) explicitly — NOT the plan-shaped ``verdict``/``issues`` coercion — so a
        PASSED report reads as ``green`` and a FLAGGED one as ``red`` with blocking issues. A
        truncated/empty or unparseable transport response RAISES a typed reviewer failure (the hook
        fail-opens) rather than fabricating a verdict.
        """
        from scigent.kernel.gates import ReviewedPlan, ReviewIssue

        self._ensure_wave()
        self._rounds += 1
        prior_blocking_issues = [
            issue_text
            for issue in (self._last_review.blocking_issues if self._last_review is not None else [])
            if (issue_text := str(getattr(issue, "text", ""))).strip()
        ]
        span = uuid.uuid4().hex[:12]
        self._beat(span, "starting")
        status = "done"
        try:
            # Bound the deliverable BEFORE framing — a huge result.text would truncate the reviewer's
            # own reply (stop_reason=length) → ReviewerTruncated → hook fail-opens/accepts. Capping it
            # (with an explicit marker) removes that persona-induced-truncation acceptance oracle while
            # still letting the reviewer verdict on the bounded content. Measured in UTF-8 BYTES, so
            # the cost of a capped round is the same in every script; _truncate_utf8 slices on a
            # character boundary so the reviewer never receives a mangled codepoint. See
            # _MAX_DELIVERABLE_BYTES.
            original_result_text = result_text
            deliverable_truncated = _utf8_len(result_text) > _MAX_DELIVERABLE_BYTES
            if deliverable_truncated:
                result_text = (
                    _truncate_utf8(result_text, _MAX_DELIVERABLE_BYTES)
                    + f"\n\n[…deliverable truncated to {_MAX_DELIVERABLE_BYTES} bytes for review…]"
                )

            # The deliverable framed as this round's user turn; prior rounds ride in _history so the
            # reviewer can judge N against 1..N-1 (did they fix it? ignore it?).
            framed = result_text
            if user_request:
                # Byte-cap the brief: it is parent-authored and unbounded at its source, and the
                # single-round invariant behind _MAX_TRANSCRIPT_BYTES needs every term bounded.
                brief = _truncate_utf8(user_request, _MAX_USER_REQUEST_BYTES)
                if brief != user_request:
                    brief += f"\n[…request truncated to {_MAX_USER_REQUEST_BYTES} bytes for review…]"
                framed = f"USER REQUEST: {brief}\n\n=== DELIVERED RESULT (audit this) ===\n{result_text}"
            user_turn = {"role": "user", "content": framed}

            # Total-transcript guard, checked BEFORE the wire. Covers the ENTIRE outgoing payload —
            # system prompt + every accumulated round + this round's turn — in UTF-8 BYTES, which
            # upper-bounds the reviewer's input tokens in any script (a character count does not:
            # dense CJK runs ~0.53 chars/token). See _MAX_TRANSCRIPT_BYTES for the derivation and
            # why this must fail CLOSED: reaching the model with an over-window payload truncates
            # the REVIEWER's reply, and that path fail-opens into an accept. Deliberately NOT
            # trimmed/windowed — a partial transcript would silently degrade the audit rather than
            # block it.
            system = _report_system_prompt(self._review_persona)
            transcript_bytes = _payload_bytes(system, [*self._history, user_turn])
            if transcript_bytes > _MAX_TRANSCRIPT_BYTES:
                # Mirrors the deliverable_truncated idiom below: force a blocking verdict telling
                # the persona the actionable thing (condense), and re-drive. This round is NOT
                # appended to history, so a condensed next round can still fit and recover.
                blocked = ReviewedPlan(
                    verdict="red",
                    issues=[
                        ReviewIssue(
                            text=(
                                f"The review transcript for this cycle has grown to {transcript_bytes} "
                                f"bytes, past the {_MAX_TRANSCRIPT_BYTES}-byte limit for what can be "
                                "audited in one reviewer context; the deliverable could not be reviewed. "
                                "Condense the deliverable substantially and return a shorter corrected "
                                "result. (Non-Latin text costs several bytes per character, so a short-"
                                "looking result can still exceed the limit.)"
                            ),
                            severity="blocking",
                        )
                    ],
                    suggested_revisions="",
                    rationale=(
                        "Completion review transcript exceeded the auditable size limit; blocked without "
                        "reaching the reviewer."
                    ),
                    original_plan=original_result_text,
                    rounds=self._rounds,
                    raw_response=None,
                )
                self._last_review = blocked
                self._audit_denial(blocked)
                return blocked

            resp = self._router.send(
                role="reviewer",
                system=system,
                messages=[*self._history, user_turn],
                tools=None,
                max_tokens=self._max_tokens,
                extra={"response_format": COMPLETION_REPORT_SCHEMA},
            )
            # H2: classify transport output exactly like Reviewer.invoke — truncation / empty text
            # → ReviewerTruncated; visible-but-unparseable → ReviewerMalformed. RAISE the typed
            # error rather than fabricate a verdict: the completion hook fail-opens (accepts the
            # deliverable) when the reviewer infra is down, the safe direction here.
            raw = getattr(resp, "text", "") or ""
            stop_reason = getattr(resp, "stop_reason", None)
            if not raw.strip() or stop_reason == "length":
                raise ReviewerTruncated(
                    f"completion reviewer returned empty/truncated content (stop_reason={stop_reason!r})",
                    stop_reason=stop_reason,
                    visible_chars=len(raw),
                )
            parsed = parse_review_json(raw)
            if parsed is None:
                raise ReviewerMalformed(
                    f"completion reviewer returned unparseable or non-dict JSON ({len(raw)} visible chars)"
                )

            # C1: map the REPORT output contract EXPLICITLY (status/flagged_claims/assessment) —
            # NOT via the PLAN-shaped _coerce_verdict/_coerce_issues, which read a `verdict` key the
            # report reviewer never emits and would default a clean PASS to yellow→blocking forever.
            # status→verdict + flagged_claims→issues. Fail-safe:
            # anything not explicitly "passed" (incl. a malformed/missing status) → flagged/red.
            report_status = str(parsed.get("status", "")).lower()
            raw_claims = parsed.get("flagged_claims")
            if not isinstance(raw_claims, list):  # never iterate a scalar; a malformed shape is a flag
                raw_claims = []
            verdict = "green" if report_status == "passed" and not raw_claims else "red"
            assessment = str(parsed.get("assessment", ""))
            issues = [
                ReviewIssue(
                    text=(f"{c.get('section', '')}: {c.get('claim', '')} — {c.get('why_unsupported', '')}").strip(
                        " :—"
                    ),
                    severity="blocking",
                )
                for c in raw_claims
                if isinstance(c, dict)
            ]
            # A pass over a prefix is not a pass over the returned artifact. Deterministically block
            # oversized deliverables so the persona must condense them into reviewable form; otherwise
            # an unsupported claim placed after the cap would ship without ever being audited.
            if deliverable_truncated:
                verdict = "red"
                issues.append(
                    ReviewIssue(
                        text=(
                            f"Deliverable exceeds the {_MAX_DELIVERABLE_BYTES}-byte completion-review "
                            "limit; condense it so the entire returned artifact can be audited. "
                            "(The limit is in UTF-8 bytes, so non-Latin text costs several bytes per "
                            "character.)"
                        ),
                        severity="blocking",
                    )
                )
            review = ReviewedPlan(
                verdict=verdict,
                issues=issues,
                suggested_revisions=assessment,
                rationale=assessment,
                original_plan=original_result_text,
                rounds=self._rounds,
                raw_response=raw,
            )

            # Persist this round into the running conversation BEFORE returning so the next call
            # sees it. The assistant turn is the verbatim reviewer reply (the model's own words,
            # not our re-serialization) so the follow-up round reads a faithful transcript.
            self._history.append(user_turn)
            self._history.append({"role": "assistant", "content": raw or review.to_user_message()})
            self._last_review = review

            if self.blocks(review):
                self._audit_denial(review)
            else:
                self._audit_acceptance(
                    prior_blocking_issues=prior_blocking_issues,
                    reviewer_assessment=assessment,
                )
            return review
        except Exception:
            status = "error"
            raise
        finally:
            self._beat(span, status)

    # ---- blocking predicate (shared semantics with ToolGate._review_blocks) ---------

    @staticmethod
    def blocks(review: ReviewedPlan) -> bool:
        """Does this completion verdict block (i.e. warrant a re-drive)?

        Blocks on a blocking issue (defense-in-depth against an incoherent green+blocking output) OR
        a ``red`` verdict (a flagged report). A ``green`` (passed) verdict must NEVER block. The
        REPORT contract only ever emits ``passed``→green or ``flagged``→red (see :meth:`review`'s
        explicit mapping) — there is no ``yellow`` here — so red-or-blocking captures the full
        block set. A completion cycle is inherently attended-independent: it always wants to re-drive
        a flagged result; the unattended ESCALATION of an EXHAUSTED cycle is WU-F's concern."""
        if review.blocking_issues:
            return True
        return review.verdict == "red"

    # ---- verdict audit (reuses the log_tool_call sink; no new table) ----------------

    def _audit_denial(self, review: ReviewedPlan) -> None:
        """Write a ``tool_audit`` row for a blocking verdict so WU-E's ``count_reviewer_denials``
        sees it.

        ``result_summary`` carries the ``reviewer:red``/``reviewer:yellow`` SUFFIX the durable
        counter matches on (``LIKE '%reviewer:red'``); ``tool_name="persona_completion"`` +
        ``args={"child_session_id": <child>}`` are the ``persona_completion`` budget axis key WU-E
        keys on. Written under the PARENT session — the SAME ``session_id`` the completion hook
        passes to ``evaluate_rabbit_hole_budget`` (``count_reviewer_denials`` is scoped by
        ``session_id``, so a denial audited under the reviewer wave row would be invisible to the
        budget and the revise cycle would never hit its N/K tiers). Reuses the existing
        ``log_tool_call`` sink — no new table, mirroring the exit gate's ``reviewer:unavailable``
        audit pattern."""
        verdict = review.verdict if review.verdict in {"red", "yellow"} else "red"
        try:
            self._state_db.log_tool_call(
                session_id=self._parent_session_id,
                turn_id=self._rounds,
                tool_name="persona_completion",
                args={"child_session_id": self._child_session_id},
                result_summary=f"reviewer:{verdict}",
                success=False,
                latency_ms=None,
                error=self._review_feedback(review),
            )
        except Exception:  # noqa: BLE001 — audit bookkeeping must never break the cycle
            log.warning("completion-review denial audit write failed", exc_info=True)

    def _audit_acceptance(self, *, prior_blocking_issues: list[str], reviewer_assessment: str) -> None:
        """Durably record one parsed green verdict under the parent session.

        Prior blockers come from cycle state, not necessarily reviewer-authored text (the
        transcript-size guard also creates a blocking verdict). The current assessment is the only
        reviewer-attributed prose in the row. Like denial auditing, this write is best-effort and
        cannot turn an accepted deliverable into a failure.
        """
        try:
            self._state_db.log_tool_call(
                session_id=self._parent_session_id,
                turn_id=self._rounds,
                tool_name="persona_completion",
                args={
                    "child_session_id": self._child_session_id,
                    "review_round": self._rounds,
                    "prior_blocking_issues": prior_blocking_issues,
                    "prior_blocking_issues_state": (
                        "first_round_no_prior_flags" if self._rounds == 1 else "no_longer_flagged"
                    ),
                    "prior_blocking_issues_source": "cycle_state",
                    "reviewer_assessment": reviewer_assessment,
                    "reviewer_assessment_attribution": "reviewer_claim",
                },
                result_summary="reviewer:green",
                success=True,
                latency_ms=None,
                error=None,
            )
        except Exception:  # noqa: BLE001 — audit bookkeeping must never break the cycle
            log.warning("completion-review acceptance audit write failed", exc_info=True)

    # ---- persona-facing revise instruction ------------------------------------------

    def feedback(self, framing: str) -> str:
        """The revise-instruction text handed back to the persona to re-drive the work.

        ``framing`` ∈ {"revise", "step_back"}: "step_back" (used once the budget says INTERVENE)
        tells the persona to reconsider from the top rather than patch incrementally. The reviewer's
        own last-round concerns are quoted in-band so the persona knows WHAT to fix."""
        concerns = self._review_feedback(self._last_review) if self._last_review is not None else ""
        template = _STEP_BACK_INSTRUCTIONS if framing == "step_back" else _REVISE_INSTRUCTIONS
        return template.format(feedback=concerns)

    @staticmethod
    def _review_feedback(review: ReviewedPlan) -> str:
        """Return the exact reviewer rationale used by both audit and child feedback."""
        return review.to_user_message()

    # ---- release ---------------------------------------------------------------------

    def resolve(self, outcome_status: str = "skipped") -> None:
        """Finalize/release the reviewer wave (allow or exhausted). Idempotent."""
        if self._resolved:
            return
        self._resolved = True
        if self._reviewer_session_id is not None:
            try:
                self._state_db.set_session_outcome(
                    self._reviewer_session_id,
                    status="completed",
                    exit_reason=outcome_status,
                )
            except Exception:  # noqa: BLE001 — release is best-effort teardown
                log.warning("completion-review wave release failed", exc_info=True)

    def __enter__(self) -> CompletionReviewCycle:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.resolve()
