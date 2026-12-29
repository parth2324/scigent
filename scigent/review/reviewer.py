"""The one reviewer transport backing both gates (SOFT-2469).

``Reviewer`` owns the shared invoke → parse → classify machine. It is deliberately
free of any ``scigent.kernel`` import so it can sit below the kernel.
The two *rubrics* stay where they are: the entry gate assembles ``reviewer.entry.system_prompt.md`` +
the armed tool's guidance and passes it with the plan; the exit gate passes
a completion rubric + the deliverable/evidence. The
per-rubric verdict coercion (green/yellow/red vs passed/flagged) also stays with
each caller — it is inherently different per rubric. What is shared, and lives
here, is: the ``router.send`` call, the strict ``json_schema`` response_format, the
empty-input short-circuit, the lenient parse, and the typed-failure classification.

Recovery: NONE. SOFT-2467 already raised the budget to the 128000 output ceiling, so
there is no higher budget to retry into; a truncation there is terminal. See
``failures.py`` for the per-class terminal mapping the callers apply.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from scigent.model.providers.base import ProviderPermanentError
from scigent.review.failures import ReviewerMalformed, ReviewerTransport, ReviewerTruncated
from scigent.review.parse import parse_review_json

log = logging.getLogger(__name__)

# SOFT-2467 raised both gates to the model's 128000 output ceiling; there is no
# higher budget to retry into, so a truncation at this cap is terminal.
_REVIEW_MAX_TOKENS = 128000

# Class NAMES (not types) of read-timeout / connection-stall exceptions, matched without a hard
# openai/httpx import: the provider may EXPLICITLY wrap the SDK error, so we walk the __cause__
# chain. Kept name-based so scigent.review stays dependency-light and a fake in tests can trip it by
# name. The bare "Timeout" was dropped (SOFT-2469 review follow-up): it is a very common class name
# (requests/redis/… define one) and collided as a false positive; the real openai/httpx classes are
# named below in full.
_TIMEOUT_EXC_NAMES = frozenset(
    {
        "APITimeoutError",
        "APIConnectionError",
        "TimeoutException",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
    }
)


def _is_timeout_exc(exc: BaseException) -> bool:
    """True if ``exc`` — or an exception it EXPLICITLY chained from (``raise … from timeout``) — is a
    read-timeout / stall.

    Walks ``__cause__`` ONLY, not ``__context__`` (SOFT-2469 review follow-up). Python sets
    ``__context__`` implicitly on any exception raised inside an ``except`` block, so a hard fault
    (auth/5xx) raised while a timeout was merely being handled would inherit that timeout in its
    context chain and be mis-tagged ``is_timeout`` — polluting the very ``reviewer:unavailable-timeout``
    metric this flag feeds. Explicit ``from`` (``__cause__``) is the deliberate "this WAS a timeout"
    signal; a direct SDK ``APITimeoutError`` matches at the top of the chain with no walk needed."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if type(cur).__name__ in _TIMEOUT_EXC_NAMES:
            return True
        cur = cur.__cause__
    return False


def _find_provider_permanent_error(exc: BaseException) -> ProviderPermanentError | None:
    """Find a provider-neutral permanent error through explicit cause links only."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ProviderPermanentError):
            return current
        current = current.__cause__
    return None


@dataclass(frozen=True)
class ReviewResult:
    """A parsed reviewer verdict payload + the transport metadata the callers need
    to build their own verdict model. ``data`` is the validated JSON object; the
    caller maps it to ``ReviewedPlan`` (entry) or ``ReportReview`` (exit)."""

    data: dict[str, Any]
    raw_text: str
    stop_reason: object = None


# ---- response schemas (the wire contract; per-rubric, but transport-owned) ----------

# Entry rubric: green/yellow/red plan verdict. Ported verbatim from gates.py so the
# strict-schema behaviour SOFT-1413 established is preserved byte-for-byte.
PLAN_SCHEMA: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "review_result",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["green", "yellow", "red"]},
                "issues": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "severity": {"type": "string", "enum": ["blocking", "advisory"]},
                        },
                        "required": ["text", "severity"],
                        "additionalProperties": False,
                    },
                },
                "suggested_revisions": {"type": "string"},
                "rationale": {"type": "string"},
            },
            "required": ["verdict", "issues", "suggested_revisions", "rationale"],
            "additionalProperties": False,
        },
    },
}

# Exit rubric: passed/flagged report audit. NEW for the exit path (SOFT-2469) — the exit
# call had no response_format; adding it deletes most of review.py's coercion. Shape matches
# the completion rubrics' OUTPUT CONTRACT (status / flagged_claims[{section,claim,why_unsupported}]
# / assessment).
REPORT_SCHEMA: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "report_review_result",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["passed", "flagged"]},
                "flagged_claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            # Exit-review flags drive targeted report correction, so keep this strict
                            # and routeable. Completion rubrics use COMPLETION_REPORT_SCHEMA below,
                            # whose section vocabulary is intentionally open.
                            "section": {
                                "type": "string",
                                "enum": [
                                    "executive_summary",
                                    "introduction",
                                    "methods",
                                    "results_narrative",
                                    "interpretation",
                                    "critical_analysis",
                                    "computational_validation",
                                    "experimental_validation",
                                    "verdict",
                                    "evidence_grade",
                                ],
                            },
                            "claim": {"type": "string"},
                            "why_unsupported": {"type": "string"},
                        },
                        "required": ["section", "claim", "why_unsupported"],
                        "additionalProperties": False,
                    },
                },
                "assessment": {"type": "string"},
            },
            "required": ["status", "flagged_claims", "assessment"],
            "additionalProperties": False,
        },
    },
}

# Completion reviewers share the report-shaped status/flagged_claims/assessment envelope but use
# rubric-specific section vocabularies (literature, analysis, and future deliverable types). Keep a
# separate wire schema so broadening completion review cannot weaken the exit reviewer's deterministic
# section-to-correction routing contract.
COMPLETION_REPORT_SCHEMA: dict[str, Any] = deepcopy(REPORT_SCHEMA)
COMPLETION_REPORT_SCHEMA["json_schema"]["name"] = "completion_review_result"
COMPLETION_REPORT_SCHEMA["json_schema"]["schema"]["properties"]["flagged_claims"]["items"]["properties"]["section"] = {
    "type": "string"
}


class Reviewer:
    """Transport for the ``reviewer`` model role (gpt-5.6-sol), shared by both gates."""

    def __init__(self, router: Any) -> None:
        self._router = router

    def invoke(
        self,
        *,
        system: str,
        content: Any,
        max_tokens: int,
        response_schema: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
    ) -> ReviewResult:
        """Single reviewer round: send, classify, parse. Raises one of the typed
        failures on any non-verdict outcome; never returns a degraded result.

        The three classes and their log lines mirror the SOFT-2467 exit-side
        messages (transport / truncation / parse) so the observability the prereq
        added is preserved, just centralized here for both gates.

        Parameters
        ----------
        history:
            Prior message turns to prepend to this round's user turn, so a caller
            running a bounded revise loop over ONE artifact can let the reviewer see
            what it itself said last round. ``None`` (the default) sends exactly the
            single user turn this method has always sent — the transport stays
            stateless, and WHAT (if anything) accumulates is entirely the caller's
            business. This object holds no history of its own: an instance is not a
            conversation.
        """
        try:
            resp = self._router.send(
                role="reviewer",
                system=system,
                messages=[*(history or []), {"role": "user", "content": content}],
                tools=None,
                max_tokens=max_tokens,
                extra={"response_format": response_schema} if response_schema else None,
            )
        except Exception as exc:  # noqa: BLE001 — infra failure -> typed transport error
            # TRANSPORT / provider failure: the router.send call itself raised. A read-timeout
            # (the endpoint stalled emitting zero bytes across every SOFT-2467 retry rung) is
            # tagged is_timeout so telemetry can separate an endpoint-capacity stall from a hard
            # infra fault — both still fail open, this changes no decision.
            permanent = _find_provider_permanent_error(exc)
            is_timeout = False if permanent is not None else _is_timeout_exc(exc)
            classification = (
                f" [permanent {permanent.kind}; provider={permanent.provider}]" if permanent is not None else ""
            )
            log.warning(
                "reviewer transport failure: the router/provider call raised (%s: %s)%s%s",
                type(exc).__name__,
                exc,
                " [read-timeout stall]" if is_timeout else "",
                classification,
            )
            raise ReviewerTransport(
                f"reviewer provider error: {type(exc).__name__}: {exc}",
                is_timeout=is_timeout,
                permanent_kind=permanent.kind if permanent is not None else None,
                provider=permanent.provider if permanent is not None else None,
            ) from exc

        text = getattr(resp, "text", "") or ""
        stop_reason = getattr(resp, "stop_reason", None)
        if not text.strip() or stop_reason == "length":
            # TRUNCATION / budget exhaustion: the reasoning trace ate the whole budget,
            # leaving empty/truncated content. SOFT-2467 raised the cap for this runaway.
            log.warning(
                "reviewer truncation/budget-exhaustion: stop_reason=%s visible_chars=%d "
                "(reasoning likely starved the verdict; max_tokens=%d)",
                stop_reason,
                len(text),
                max_tokens,
            )
            raise ReviewerTruncated(
                f"reviewer returned empty/truncated content (stop_reason={stop_reason!r})",
                stop_reason=stop_reason,
                visible_chars=len(text),
            )

        parsed = parse_review_json(text)
        if parsed is None:
            # PARSE failure: got visible content but it wasn't a parseable JSON object.
            log.warning(
                "reviewer parse failure: got %d visible chars but no parseable JSON verdict object",
                len(text),
            )
            raise ReviewerMalformed(f"reviewer returned unparseable or non-dict JSON ({len(text)} visible chars)")

        return ReviewResult(data=parsed, raw_text=text, stop_reason=stop_reason)

    # ---- rubric-facing convenience wrappers (thin; callers still own coercion) ------

    def review_plan(
        self, *, system: str, plan_text: str, user_request: str = "", max_tokens: int = _REVIEW_MAX_TOKENS
    ) -> ReviewResult:
        """Entry gate. Empty plan is the caller's short-circuit (a benign green skip
        with no LLM call) — that stays in gates.py so it remains a ``ReviewedPlan``.
        Framing single-owner (SOFT-2471, Option 1): ``plan_text`` arrives ALREADY
        framed by ``gates._render_plan`` (``USER REQUEST: ... / WORKER IS ABOUT TO
        CALL: <tool> <json>``). We send it VERBATIM as the message content — no
        second ``USER REQUEST / WORKER PLAN`` shell, which used to nest a duplicate
        header the reviewer LLM literally read twice. ``user_request`` is vestigial
        under Option 1 (the entry caller always passes ""); it is kept only for the
        stable public signature and is not re-wrapped into any framing here.

        ``max_tokens`` is resolved by the caller from the reviewer model's output window
        (SOFT-2467 ``_reviewer_max_tokens``); the ``_REVIEW_MAX_TOKENS`` default is only a
        floor for callers that don't resolve one."""
        return self.invoke(
            system=system,
            content=plan_text,
            max_tokens=max_tokens,
            response_schema=PLAN_SCHEMA,
        )
