"""The reviewer transport behind the entry gate that reviews an expensive tool call before it runs.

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
from scigent.review.reviewer import PLAN_SCHEMA, Reviewer, ReviewResult

__all__ = [
    "PLAN_SCHEMA",
    "ReviewResult",
    "Reviewer",
    "ReviewerError",
    "ReviewerMalformed",
    "ReviewerPermanentFailureKind",
    "ReviewerTransport",
    "ReviewerTruncated",
    "parse_review_json",
]
