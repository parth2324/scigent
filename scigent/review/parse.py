"""The single lenient JSON parser both review gates share (SOFT-2469).

Reconciles the two that drifted apart:

* entry — ``kernel/gates.py:_parse_review_json``: tries ``json.loads`` on the whole
  string FIRST, then falls back to the first-``{`` … last-``}`` brace slice; guard
  ``end <= start``.
* exit — ``report/review.py:_parse_json_object``: brace-slice ONLY (no whole-string
  attempt); guard ``end < start``.

Behaviour differences that actually mattered: the entry parser parses a bare
top-level object without the slice heuristic, and the two guards differ. This
reconciled version keeps the entry parser's richer path (``json.loads`` first, then
brace-slice) since it is a strict superset — the slice guard ``end <= start`` can
never differ from ``end < start`` in practice (that needs one character to be both
``{`` and ``}``), so the safer ``<=`` is kept.

Returns ``None`` when nothing parses to a dict; callers raise ``ReviewerMalformed``.
"""

from __future__ import annotations

import json
import re
from typing import Any

_FENCE_OPEN = re.compile(r"^```(?:json)?\s*")
_FENCE_CLOSE = re.compile(r"\s*```$")


def parse_review_json(raw: str) -> dict[str, Any] | None:
    """Best-effort extract of a single JSON object from a reviewer response.

    Strips ``` fences (the rubric says don't emit them, models sometimes do),
    tries a whole-string parse, then falls back to the outermost ``{ … }`` slice.
    """
    s = (raw or "").strip()
    if s.startswith("```"):
        s = _FENCE_OPEN.sub("", s)
        s = _FENCE_CLOSE.sub("", s)
    # Whole-string parse first — the strict json_schema path returns a bare object.
    try:
        v = json.loads(s)
        if isinstance(v, dict):
            return v
    except json.JSONDecodeError:
        pass
    # Fallback: outermost balanced-ish slice.
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        v = json.loads(s[start : end + 1])
    except json.JSONDecodeError:
        return None
    return v if isinstance(v, dict) else None
