"""scigent.review — the single reviewer transport backing both review gates (SOFT-2469).

SCIGENT reviews twice per experiment lifecycle: an **entry gate** before an expensive
tool runs (``ToolGate`` Layer 2 → ``kernel/gates.py``) and an **exit gate** on a
finished deliverable (``review/completion_cycle.py``). Both call the same ``reviewer`` model role
(gpt-5.6-sol, cross-family from the Opus worker on purpose). Before this package they
shared the role and *nothing else* — separate call sites, parsers, verdict types, and
failure semantics. This package is the shared machine: invoke → parse → classify, with
a typed failure hierarchy and honest terminal semantics. The two rubrics
(``reviewer.entry.system_prompt.md`` + per-tool guidance at entry, a completion rubric audit-only at
exit) stay separate and stay where they are; only the transport is unified.

Kept free of ``scigent.kernel`` imports at module import time so it can sit below the kernel.
"""

from __future__ import annotations

from scigent.review.failures import (
    ReviewerError,
    ReviewerMalformed,
    ReviewerPermanentFailureKind,
    ReviewerTransport,
    ReviewerTruncated,
)
from scigent.review.parse import parse_review_json
from scigent.review.reviewer import PLAN_SCHEMA, REPORT_SCHEMA, Reviewer, ReviewResult

__all__ = [
    "PLAN_SCHEMA",
    "REPORT_SCHEMA",
    "ReviewResult",
    "Reviewer",
    "ReviewerError",
    "ReviewerMalformed",
    "ReviewerPermanentFailureKind",
    "ReviewerTransport",
    "ReviewerTruncated",
    "parse_review_json",
]
