"""Typed reviewer failure hierarchy (SOFT-2469).

Replaces the two divergent failure conventions the entry and exit gates grew
independently — ``ReviewerUnavailable``-for-everything on the entry side
(``kernel/gates.py``) and ``None``-for-everything on the exit side
(``report/review.py``). One vocabulary, three classes, each with **distinct
terminal semantics** at the call site.

None of these retry. The recovery-by-retry that the parent issue's D1 originally
scoped assumed budget headroom to add on the second attempt; SOFT-2467 already
raised both gates to the model's 128000 output ceiling, so there is no higher
budget to retry into — a truncation there is a genuine reasoning runaway, and the
OpenAI SDK has already retried transport faults twice internally
(``DEFAULT_MAX_RETRIES=2``). The hierarchy earns its keep by letting each gate map
the *class* of failure to the right terminal action + honest telemetry, not by
re-drawing.

Terminal mapping (owned by the callers, documented here for one-place reference):

* ``ReviewerTransport``  — provider/router raised. Entry: FAIL OPEN (best-effort
  layer above the deterministic soul_check). Exit: ``unavailable`` render.
* ``ReviewerTruncated``  — ``stop_reason == "length"`` or empty content. Entry:
  BLOCKING verdict that must NOT consume the worker's revision budget
  (``_revise_attempts``). Exit: ``unavailable`` render.
* ``ReviewerMalformed``  — non-empty content that will not parse. Near-impossible
  under the strict ``json_schema`` response_format both gates now send, but kept
  distinct so a schema regression is visible rather than silently fail-open.
  Entry: BLOCKING. Exit: ``unavailable``.
"""

from __future__ import annotations

from typing import Literal

ReviewerPermanentFailureKind = Literal["quota", "auth"]


class ReviewerError(Exception):
    """Base for every reviewer transport/parse failure. Callers catch the leaf
    types for their terminal mapping; this base exists for ``except ReviewerError``
    catch-alls and isinstance checks."""


class ReviewerTransport(ReviewerError):
    """The ``router.send`` call itself raised (provider exception, network, auth).
    Do NOT retry here — the OpenAI provider already ran its own escalating retry
    (SOFT-2467: 45/90/128s), so reaching this means every attempt failed. Entry path
    is the ONLY place fail-open is allowed.

    ``is_timeout`` distinguishes an *exhausted read-timeout stall* (the gpt-5.6-sol
    endpoint accepted the request and emitted zero bytes across all retry rungs — a
    genuine endpoint-availability failure, so fail-open is correct) from a hard
    provider/network/auth error. It changes NO gate decision — both still fail open —
    but lets telemetry tell an endpoint-capacity stall apart from an infra fault, which
    are different operational problems (SOFT-2469 review follow-up).

    ``permanent_kind`` and ``provider`` preserve a provider-boundary quota/auth
    classification for policy and audit callers. Both default to ``None`` so existing
    plain transport constructors remain transient and backward-compatible."""

    def __init__(
        self,
        message: str,
        *,
        is_timeout: bool = False,
        permanent_kind: ReviewerPermanentFailureKind | None = None,
        provider: str | None = None,
    ) -> None:
        super().__init__(message)
        self.is_timeout = is_timeout
        self.permanent_kind = permanent_kind
        self.provider = provider


class ReviewerTruncated(ReviewerError):
    """Empty content or ``stop_reason == "length"`` — the reasoning trace consumed
    the whole (128000-ceiling) budget, leaving no verdict. Terminal, not fail-open.

    Carries ``stop_reason`` and ``visible_chars`` for telemetry/logging parity with
    the SOFT-2467 exit-side log lines."""

    def __init__(self, message: str, *, stop_reason: object = None, visible_chars: int = 0) -> None:
        super().__init__(message)
        self.stop_reason = stop_reason
        self.visible_chars = visible_chars


class ReviewerMalformed(ReviewerError):
    """Non-empty content that did not yield a parseable JSON verdict object."""


# The entry gate historically raised ``ReviewerUnavailable`` for every infra fault and failed
# OPEN. Post-rewire, fail-open is reserved strictly for ``ReviewerTransport`` while
# ``ReviewerTruncated``/``ReviewerMalformed`` block. ``kernel/gates.py`` keeps the name
# importable as ``ReviewerUnavailable = ReviewerError`` so external ``except ReviewerUnavailable``
# sites (agent.py, tests) still catch every leaf.
