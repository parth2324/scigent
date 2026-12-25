"""Per-paper claim extraction for the novelty pipeline (SOFT-1243).

For one top-ranked paper, a Sonnet-tier LLM is given the hypothesis +
the paper's title + abstract and asked to extract:

- claims that **support** the hypothesis;
- claims that **contradict** the hypothesis;
- **related** observations (same target, same indication, same drug,
  but not directly testing the hypothesis);
- **methodology notes** (assay, model, n, statistical caveats).

This module implements the SINGLE-paper :func:`extract` call. The
orchestrator (Task 7) runs many of these concurrently with a bounded
in-flight cap; the async batch wrapper does NOT live here.

Failure mode: an extraction error logs a warning and the paper is
omitted from the evidence pool (``(None, cost)``). The pipeline does not
raise. An *unrelated* paper (the model returns all-empty lists) is NOT a
failure — it returns a valid :class:`PaperEvidence` with empty lists and
stays in the pool.

Faithful port of ``autods/novelty/extraction.py`` (the ``_extract_one_sync``
path); the ONLY change is the LLM transport: v1 used LangChain's
``with_structured_output``; v2 routes through
:class:`scigent.model.router.ModelRouter` (``classifier`` role -> Anthropic /
Sonnet) and parses raw JSON from ``response.text`` (Anthropic has no usable
structured-output mode — ``response_format``/``json_schema`` is OpenAI-only).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from scigent.novelty.schemas import NoveltyConfig, PaperEvidence, RetrievedPaper

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Structured-output target (local to this module)
# ---------------------------------------------------------------------------


class _ExtractionOutput(BaseModel):
    """Raw structured output target for the extraction LLM call."""

    supporting: list[str] = Field(
        default_factory=list,
        description="Concise claims from this paper that SUPPORT the hypothesis.",
    )
    contradicting: list[str] = Field(
        default_factory=list,
        description="Concise claims from this paper that CONTRADICT the hypothesis.",
    )
    related: list[str] = Field(
        default_factory=list,
        description=(
            "Same-domain observations that are neither support nor contradiction "
            "(e.g. same target in a different context)."
        ),
    )
    methodology_notes: list[str] = Field(
        default_factory=list,
        description="Notable methodology / sample size / statistical caveats.",
    )


_EXTRACTION_SYSTEM = """You are a biomedical claim-extraction assistant. You will be given a hypothesis and a single paper (title + abstract). Extract:

1. SUPPORTING — explicit claims in the paper that support the hypothesis. Quote concisely.
2. CONTRADICTING — explicit claims that contradict the hypothesis.
3. RELATED — same-domain observations that are neither support nor contradiction.
4. METHODOLOGY — sample size, model system, statistical caveats worth noting.

Be conservative: if a claim is not explicit in the abstract, do NOT add it to SUPPORTING or CONTRADICTING — put it in RELATED instead. If the paper is unrelated to the hypothesis, return empty lists for all four fields."""


# Appended AFTER the verbatim rubric so the rubric stays an exact substring. The
# router-backed Anthropic transport has no structured-output mode, so we instruct
# the model to emit raw JSON matching :class:`_ExtractionOutput`.
_JSON_OUTPUT_INSTRUCTION = """Return ONLY a JSON object (no markdown fence, no prose) with exactly these keys:
  "supporting": Concise claims from this paper that SUPPORT the hypothesis.
  "contradicting": Concise claims from this paper that CONTRADICT the hypothesis.
  "related": Same-domain observations that are neither support nor contradiction (e.g. same target in a different context).
  "methodology_notes": Notable methodology / sample size / statistical caveats.

Each value must be a list of concise strings (use [] when none apply)."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract(
    hypothesis: str,
    paper: RetrievedPaper,
    *,
    config: NoveltyConfig,
    router,
) -> tuple[PaperEvidence | None, float]:
    """Extract structured evidence from ONE paper.

    Parameters
    ----------
    hypothesis : str
        Free-text hypothesis statement.
    paper : RetrievedPaper
        The single paper to extract claims from (title + abstract).
    config : NoveltyConfig
        Supplies ``extraction_role`` (``classifier`` -> Anthropic / Sonnet).
    router : ModelRouter
        Keyword-only ``send(*, role, system, messages, ...)`` transport.

    Returns
    -------
    tuple[PaperEvidence | None, float]
        ``(evidence, cost_usd)``. An *unrelated* paper yields a valid
        :class:`PaperEvidence` with empty lists (kept in the pool). On
        failure (router raises, output unparseable, or non-conforming) the
        evidence is ``None`` (the paper is dropped) and the pipeline does
        not raise. ``cost`` is ``response.usd`` when a response was obtained,
        else ``0.0`` (router raised before a response).
    """
    system = _EXTRACTION_SYSTEM + "\n\n" + _JSON_OUTPUT_INSTRUCTION
    paper_text = (
        f"Paper title: {paper.title}\n"
        f"Source: {paper.source}\n"
        f"Year: {paper.year or 'unknown'}\n"
        f"Abstract: {(paper.abstract or '(no abstract available)')[:3000]}"
    )

    cost = 0.0
    try:
        response = router.send(
            role=config.extraction_role,
            system=system,
            messages=[{"role": "user", "content": f"Hypothesis: {hypothesis}\n\n{paper_text}"}],
            tools=None,
            max_tokens=2048,
        )
        cost = response.usd
        parsed = _parse_json_object(response.text)
        if parsed is None:
            logger.warning("Extraction (%s) returned non-parseable output", paper.paper_id)
            return None, cost
        bundle = _coerce_extraction(parsed)
        if bundle is None:
            logger.warning("Extraction (%s) returned non-conforming output", paper.paper_id)
            return None, cost
    except Exception as exc:
        logger.warning("Extraction LLM call failed for %s: %s", paper.paper_id, exc)
        return None, cost

    return (
        PaperEvidence(
            paper_id=paper.paper_id,
            title=paper.title,
            source=paper.source,
            supporting=list(bundle.supporting),
            contradicting=list(bundle.contradicting),
            related=list(bundle.related),
            methodology_notes=list(bundle.methodology_notes),
            relevance_score=paper.relevance_score,
        ),
        cost,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Best-effort JSON parse from the model's response.

    Modeled on ``scigent.kernel.gates._parse_review_json``: strip ```` ```json ````
    fences, try a direct parse, then fall back to the first balanced ``{...}``.
    """
    s = raw.strip()
    # Strip code fences if present (the prompt says don't add them, but models
    # do sometimes).
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    # Try direct parse first
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        pass
    # Fallback: find the first {...} balanced chunk
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        v = json.loads(s[start : end + 1])
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        return None


def _coerce_extraction(result: Any) -> _ExtractionOutput | None:
    if isinstance(result, _ExtractionOutput):
        return result
    if isinstance(result, dict):
        try:
            return _ExtractionOutput(**result)
        except Exception:
            return None
    return None


__all__ = ["extract"]
