"""Parse ``hypothesis_pipeline`` stage markers from worker output.

Pure and dependency-light: regex over ``## Feasibility: <verdict>`` and ``## Plan``
headers emitted by the hypothesis skill. Never raises; absent markers yield
``None`` fields. The kernel uses this to capture feasibility/plan provenance on
hypothesis-lane turns (encouragement, not enforcement — a missing marker simply
means nothing is captured).
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel

Verdict = Literal["green", "yellow", "red"]

# A ``## Feasibility:`` header captures an optional verdict word plus the body up
# to the next top-level ``## `` header (or end of text).
_FEASIBILITY_RE = re.compile(
    r"^##\s*Feasibility:\s*(?P<verdict>\w+)?[^\n]*\n(?P<body>.*?)(?=^##\s|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
# A ``## Plan`` header captures its body up to the next top-level ``## `` (or EOF).
_PLAN_RE = re.compile(
    r"^##\s*Plan\b[^\n]*\n(?P<body>.*?)(?=^##\s|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_VALID_VERDICTS = {"green", "yellow", "red"}


class HypothesisMarkers(BaseModel):
    """Parsed feasibility + plan markers from one turn of worker output."""

    feasibility_verdict: Verdict | None = None
    feasibility_text: str | None = None
    plan_text: str | None = None


def parse_hypothesis_markers(text: str) -> HypothesisMarkers:
    """Extract the feasibility verdict/body and the plan body from worker text.

    Parameters
    ----------
    text:
        The worker's emitted text for the turn (e.g. ``ResultDict.text``).

    Returns
    -------
    HypothesisMarkers
        Fields are ``None`` when the corresponding marker is absent. A malformed
        verdict (not green/yellow/red) yields ``feasibility_verdict=None`` but the
        feasibility body text is still captured.
    """
    if not text:
        return HypothesisMarkers()

    verdict: Verdict | None = None
    feasibility_text: str | None = None
    plan_text: str | None = None

    fm = _FEASIBILITY_RE.search(text)
    if fm:
        raw = (fm.group("verdict") or "").strip().lower()
        verdict = raw if raw in _VALID_VERDICTS else None  # type: ignore[assignment]
        body = fm.group("body").strip()
        feasibility_text = body or None

    pm = _PLAN_RE.search(text)
    if pm:
        body = pm.group("body").strip()
        plan_text = body or None

    return HypothesisMarkers(
        feasibility_verdict=verdict,
        feasibility_text=feasibility_text,
        plan_text=plan_text,
    )
