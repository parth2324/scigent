"""Hypothesis -> search-query expansion for the novelty pipeline (SOFT-1243).

One LLM call per axis (mech or trans) generates five distinct retrieval
queries covering five intents:

- ``specific_entity`` — exact gene/drug/disease names mentioned.
- ``mechanistic``     — pathway / molecular-mechanism phrasing.
- ``phenotypic``      — observable phenotype / readout / biomarker.
- ``methodological_or_translational`` — assay/model terms (mech) or
  trial/IND/repurposing terms (trans).
- ``counterevidence`` — terms biased toward REFUTING the hypothesis.

The ``counterevidence`` intent is load-bearing for the engine's
conservatism, so the 5-key bundle shape is preserved even though we
return bare query strings (intent provenance is intentionally dropped;
downstream scoring does not use it).

Faithful port of ``autods/novelty/query_expansion.py``; the ONLY changes are
the per-axis signature (returns bare strings + cost) and the LLM transport:
v1 used LangChain's ``with_structured_output``; v2 routes through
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

from scigent.novelty.schemas import AxisLiteral, NoveltyConfig

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Structured-output target (local to this module)
# ---------------------------------------------------------------------------


class _AxisQueryBundle(BaseModel):
    """Pydantic model used as the structured output target for one LLM call."""

    specific_entity: str = Field(
        description=(
            "Search query mentioning the explicit genes, proteins, drugs, "
            "or diseases named in the hypothesis. Use exact symbols."
        ),
    )
    mechanistic: str = Field(
        description=("Pathway / molecular-mechanism phrasing of the hypothesis. Avoid the literal words used above."),
    )
    phenotypic: str = Field(
        description=(
            "Observable phenotype / readout / biomarker terms most "
            "associated with confirming this hypothesis in an experiment."
        ),
    )
    methodological_or_translational: str = Field(
        description=(
            "For mech axis: assay / model system / platform terms. "
            "For trans axis: clinical-program / trial / IND filing / "
            "repurposing terms."
        ),
    )
    counterevidence: str = Field(
        description=("A search query biased toward retrieving papers that would REFUTE or contradict the hypothesis."),
    )


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


_MECH_SYSTEM = """You are a biomedical literature retrieval assistant. Given a research hypothesis, produce five distinct search queries that together would surface PRIOR MECHANISTIC LITERATURE addressing the hypothesis.

Each query must be a single line of text (no leading verbs like "search for"), suitable for use against PubMed and OpenAlex. Use canonical gene symbols, drug INNs, and MeSH-style terminology when appropriate.

Aim for diversity: the five queries should be lexically and conceptually different, not paraphrases of each other."""

_TRANS_SYSTEM = """You are a biomedical literature retrieval assistant. Given a research hypothesis, produce five distinct search queries that together would surface PRIOR CLINICAL OR TRANSLATIONAL ACTIVITY addressing the hypothesis — including drug-development programs, clinical trials, IND filings, repurposing efforts, real-world evidence, and approved indications.

Each query must be a single line of text suitable for use against PubMed, OpenAlex, and ClinicalTrials.gov. Use drug INNs, NCT IDs if known, indication names, and trial-design vocabulary.

Aim for diversity: the five queries should be lexically and conceptually different, not paraphrases of each other."""


# Appended AFTER the verbatim rubric so the rubric stays an exact substring. The
# router-backed Anthropic transport has no structured-output mode, so we instruct
# the model to emit raw JSON matching :class:`_AxisQueryBundle`.
_JSON_OUTPUT_INSTRUCTION = """Return ONLY a JSON object (no markdown fence, no prose) with exactly these keys:
  "specific_entity": Search query mentioning the explicit genes, proteins, drugs, or diseases named in the hypothesis. Use exact symbols.
  "mechanistic": Pathway / molecular-mechanism phrasing of the hypothesis. Avoid the literal words used above.
  "phenotypic": Observable phenotype / readout / biomarker terms most associated with confirming this hypothesis in an experiment.
  "methodological_or_translational": For mech axis: assay / model system / platform terms. For trans axis: clinical-program / trial / IND filing / repurposing terms.
  "counterevidence": A search query biased toward retrieving papers that would REFUTE or contradict the hypothesis.

Each value must be a single-line search-query string."""


# Field order used when extracting the 5 query strings from the bundle.
_FIELD_ORDER: tuple[str, ...] = (
    "specific_entity",
    "mechanistic",
    "phenotypic",
    "methodological_or_translational",
    "counterevidence",
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def expand(
    hypothesis: str,
    axis: AxisLiteral,
    *,
    config: NoveltyConfig,
    router,
) -> tuple[list[str], float]:
    """Expand a hypothesis into up to five diverse retrieval queries for ONE axis.

    Parameters
    ----------
    hypothesis : str
        Free-text hypothesis statement.
    axis : 'mech' | 'trans'
        Selects the verbatim system prompt. The orchestrator calls this once
        per axis.
    config : NoveltyConfig
        Supplies ``query_role`` (``classifier`` -> Anthropic / Sonnet).
    router : ModelRouter
        Keyword-only ``send(*, role, system, messages, ...)`` transport.

    Returns
    -------
    tuple[list[str], float]
        ``(queries, cost_usd)``. Queries are deduped (case/whitespace-
        insensitive) bare strings in field order; on failure returns ``([], cost)``.
    """
    if not hypothesis.strip():
        raise ValueError("Hypothesis must be non-empty.")

    rubric = _MECH_SYSTEM if axis == "mech" else _TRANS_SYSTEM
    system = rubric + "\n\n" + _JSON_OUTPUT_INSTRUCTION

    cost = 0.0
    try:
        response = router.send(
            role=config.query_role,
            system=system,
            messages=[{"role": "user", "content": f"Hypothesis: {hypothesis}"}],
            tools=None,
            max_tokens=1024,
        )
        cost = response.usd
        parsed = _parse_json_object(response.text)
        if parsed is None:
            logger.warning("Query expansion (%s) returned non-parseable output", axis)
            return [], cost
        bundle = _coerce_bundle(parsed)
        if bundle is None:
            logger.warning("Query expansion (%s) returned non-conforming output", axis)
            return [], cost
    except Exception as exc:
        logger.warning("Query expansion LLM call failed (%s): %s", axis, exc)
        return [], cost

    raw_queries: list[str] = []
    for field_name in _FIELD_ORDER:
        text = (getattr(bundle, field_name, "") or "").strip()
        if not text:
            continue
        raw_queries.append(text)

    return _dedupe_queries(raw_queries), cost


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


def _coerce_bundle(result: Any) -> _AxisQueryBundle | None:
    """Coerce the parsed JSON into the structured bundle schema."""
    if isinstance(result, _AxisQueryBundle):
        return result
    if isinstance(result, dict):
        try:
            return _AxisQueryBundle(**result)
        except Exception:
            return None
    return None


def _dedupe_queries(queries: list[str]) -> list[str]:
    """Drop near-duplicate queries (case/whitespace-insensitive)."""
    seen: set[str] = set()
    result: list[str] = []
    for q in queries:
        key = " ".join(q.lower().split())
        if key in seen:
            continue
        seen.add(key)
        result.append(q)
    return result


__all__ = ["expand"]
