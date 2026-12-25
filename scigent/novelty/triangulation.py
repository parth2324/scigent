"""Per-axis triangulation (SOFT-1243).

A single default ``synth``-role gpt-5.6-sol call ingests all the per-paper evidence for one
axis (mech or trans) and returns a structured judgment with:

- ``judgment``: one of ``established | implied | gap | novel``;
- ``score``: integer 0..3 mapped downstream to ``N ∈ [0, 1]``;
- ``rationale``: free-text justification citing specific paper IDs;
- ``direct_overlap``, ``contradicting``, ``supporting``: paper IDs.

Score semantics (mapping in :mod:`scoring`)::

    3 — novel       (no relevant prior work)         -> N = 1.0
    2 — gap         (related work but clear gap)     -> N = 0.667
    1 — implied     (close work; one inferential hop)-> N = 0.333
    0 — established (direct prior art exists)        -> N = 0.0

The mech and trans axes are scored independently. The orchestrator
runs them concurrently.

Faithful port of ``autods/novelty/triangulation.py``; the ONLY change is the
LLM transport: v1 used LangChain's ``with_structured_output``; v2 routes through
:class:`scigent.model.router.ModelRouter` (``synth`` role -> OpenAI gpt-5.6-sol by
default) and parses raw JSON from ``response.text``.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from scigent.novelty.schemas import (
    AxisLiteral,
    JudgmentLiteral,
    NoveltyConfig,
    PaperEvidence,
    TriangulationResult,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Structured-output target (local to this module)
# ---------------------------------------------------------------------------


class _TriangulationOutput(BaseModel):
    """Pydantic structured-output target for the triangulation call."""

    judgment: JudgmentLiteral = Field(
        description=(
            "One of: 'established' (direct prior art exists), 'implied' (close work; "
            "one inferential hop), 'gap' (related work but a clear gap), "
            "'novel' (no relevant prior work)."
        )
    )
    score: int = Field(
        ge=0,
        le=3,
        description=("Integer 0..3 matching the judgment: 0=established, 1=implied, 2=gap, 3=novel."),
    )
    rationale: str = Field(description="2-5 sentence justification, citing paper_id values from the input.")
    direct_overlap: list[str] = Field(
        default_factory=list,
        description="Paper IDs that directly state or test the hypothesis.",
    )
    contradicting: list[str] = Field(
        default_factory=list,
        description="Paper IDs that contradict the hypothesis.",
    )
    supporting: list[str] = Field(
        default_factory=list,
        description="Paper IDs that support but do not directly test the hypothesis.",
    )


_TRIANGULATION_SYSTEM_MECH = """You are a senior biomedical research scientist judging the MECHANISTIC novelty of a hypothesis.

Given the hypothesis and a corpus of per-paper extracted evidence, decide whether the hypothesis represents:

  - established: prior art directly states or has tested it (score 0)
  - implied: prior art is one inferential hop away — same mechanism in a related context (score 1)
  - gap: related work exists but there is a clear gap on this exact claim (score 2)
  - novel: no relevant mechanistic prior work could be located (score 3)

Be conservative — if the evidence is thin, prefer 'gap' over 'novel'. Cite specific paper_id values in your rationale."""


_TRIANGULATION_SYSTEM_TRANS = """You are a senior biomedical research scientist judging the TRANSLATIONAL novelty of a hypothesis.

Given the hypothesis and a corpus of per-paper / per-program extracted evidence, decide whether the hypothesis represents:

  - established: there is an active or completed clinical program / approval for this hypothesis (score 0)
  - implied: a clinical program exists for a closely-related target/indication (score 1)
  - gap: related clinical activity exists but a clear translational gap remains (score 2)
  - novel: no clinical program could be located (score 3)

A finding can be mechanistically established (well-known biology) yet translationally novel (no one has taken it to clinic) — score TRANS independently of MECH. Cite specific paper_id values."""


# Appended AFTER the verbatim rubric so the rubric stays an exact substring. The
# router-backed transport returns raw text here, so we instruct
# the model to emit raw JSON matching :class:`_TriangulationOutput`.
_JSON_OUTPUT_INSTRUCTION = """Return ONLY a JSON object (no markdown fence, no prose) with exactly these keys:
  "judgment": one of "established" | "implied" | "gap" | "novel"
  "score": integer 0-3 (0=established, 1=implied, 2=gap, 3=novel)
  "rationale": 2-5 sentence justification, citing paper_id values from the input
  "direct_overlap": list of paper_id strings that directly state or test the hypothesis
  "contradicting": list of paper_id strings that contradict the hypothesis
  "supporting": list of paper_id strings that support but do not directly test the hypothesis"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def triangulate(
    hypothesis: str,
    evidence: list[PaperEvidence],
    axis: AxisLiteral,
    *,
    config: NoveltyConfig,
    router,
) -> tuple[TriangulationResult, float]:
    """Synthesize all evidence on one axis into a single judgment.

    Parameters
    ----------
    hypothesis : str
    evidence : list[PaperEvidence]
        All papers' extracted evidence for THIS axis. The caller is
        responsible for filtering by axis (the orchestrator does this).
    axis : 'mech' | 'trans'
    config : NoveltyConfig
        Supplies ``triangulation_role`` (``synth`` -> OpenAI gpt-5.6-sol by default).
    router : ModelRouter
        Keyword-only ``send(*, role, system, messages, ...)`` transport.

    Returns
    -------
    tuple[TriangulationResult, float]
        ``(result, cost_usd)``.
    """
    rubric = _TRIANGULATION_SYSTEM_MECH if axis == "mech" else _TRIANGULATION_SYSTEM_TRANS
    system = rubric + "\n\n" + _JSON_OUTPUT_INSTRUCTION
    rendered_evidence = _render_evidence(evidence)
    user = f"Hypothesis: {hypothesis}\n\nEvidence corpus ({len(evidence)} papers):\n{rendered_evidence}"

    cost = 0.0
    try:
        response = router.send(
            role=config.triangulation_role,
            system=system,
            messages=[{"role": "user", "content": user}],
            tools=None,
            max_tokens=2048,
        )
        cost = response.usd
        parsed = _parse_json_object(response.text)
        if parsed is None:
            return _fallback_result(axis), cost
        out = _coerce_triangulation(parsed)
        if out is None:
            return _fallback_result(axis), cost
    except Exception as exc:
        logger.warning("Triangulation LLM call failed (%s): %s", axis, exc)
        return _fallback_result(axis), cost

    # Reconcile judgment <-> score in case the model returned an inconsistent pair.
    judgment, score = _reconcile(out.judgment, out.score)

    return (
        TriangulationResult(
            axis=axis,
            judgment=judgment,
            score=score,
            rationale=out.rationale.strip() or f"No rationale produced for {axis} axis.",
            direct_overlap=list(out.direct_overlap),
            contradicting=list(out.contradicting),
            supporting=list(out.supporting),
        ),
        cost,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_JUDGMENT_TO_SCORE: dict[str, int] = {
    "established": 0,
    "implied": 1,
    "gap": 2,
    "novel": 3,
}
_SCORE_TO_JUDGMENT: dict[int, JudgmentLiteral] = {
    0: "established",
    1: "implied",
    2: "gap",
    3: "novel",
}


def _reconcile(judgment: str, score: int) -> tuple[JudgmentLiteral, int]:
    """If the LLM contradicts itself, prefer the (clamped) score."""
    score = max(0, min(3, int(score)))
    expected = _SCORE_TO_JUDGMENT[score]
    if judgment != expected:
        # When score and judgment disagree, the score wins (it's continuous).
        return expected, score
    return expected, score  # type: ignore[return-value]


def _render_evidence(evidence: list[PaperEvidence]) -> str:
    """Compact textual rendering of evidence for the triangulator's context."""
    if not evidence:
        return "(no evidence — hypothesis may be novel, but verify retrieval ran)"

    parts: list[str] = []
    for ev in evidence:
        block = [f"## {ev.paper_id} — {ev.title} [{ev.source}]"]
        if ev.supporting:
            block.append("  Supporting: " + "; ".join(ev.supporting))
        if ev.contradicting:
            block.append("  Contradicting: " + "; ".join(ev.contradicting))
        if ev.related:
            block.append("  Related: " + "; ".join(ev.related))
        if ev.methodology_notes:
            block.append("  Methodology: " + "; ".join(ev.methodology_notes))
        parts.append("\n".join(block))
    return "\n\n".join(parts)


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Best-effort JSON parse from the triangulator's response.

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


def _coerce_triangulation(result: Any) -> _TriangulationOutput | None:
    if isinstance(result, _TriangulationOutput):
        return result
    if isinstance(result, dict):
        try:
            return _TriangulationOutput(**result)
        except Exception:
            return None
    return None


def _fallback_result(axis: AxisLiteral) -> TriangulationResult:
    """When triangulation fails, default to a conservative 'gap' verdict.

    Rationale: returning 'novel' on failure would inflate N and bias the
    discovery score upward; returning 'established' would suppress
    legitimate novel hypotheses. 'gap' (score=2) is the neutral default.
    """
    return TriangulationResult(
        axis=axis,
        judgment="gap",
        score=2,
        rationale=f"Triangulation call failed; defaulting {axis} axis to 'gap'.",
    )


__all__ = ["triangulate"]
