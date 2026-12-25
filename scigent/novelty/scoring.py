"""Compose triangulation results into a :class:`NoveltyAssessment`.

Faithful port of ``autods/novelty/scoring.py``. The mapping from integer
triangulation score to ``N`` is ``N_axis = score / 3.0`` (so the four discrete
judgments map to ``{0.0, 0.333, 0.667, 1.0}``), and the final score is the
**maximum** across axes::

    N = max(N_mech, N_trans)

This is the deliberate design choice: a hypothesis can be mechanistically known
yet translationally novel, and that still counts as novelty.
"""

from __future__ import annotations

from collections.abc import Iterable

from scigent.novelty.schemas import (
    Citation,
    ClinicalProgram,
    NoveltyAssessment,
    PaperEvidence,
    RetrievedPaper,
    TriangulationResult,
)

# Citation.source Literal range; unknown sources clamp to "unknown".
# ``s2`` stays in the ALLOWED set (but is no longer the clamp target) so a stored pre-SOFT-3143
# assessment keeps its own recorded provenance instead of being relabelled — see
# ``schemas.SourceLiteral``, which documents why the label survives with no active producer.
_ALLOWED_SOURCES = {
    "s2",
    "unknown",
    "pubmed",
    "openalex",
    "chembl",
    "disease_association",
    "open_targets",
    "gwas",
    "clinical_trials",
}


def score_to_n(score: int) -> float:
    """Map an integer triangulation score in ``[0, 3]`` to ``N`` in ``[0, 1]``."""
    return max(0, min(3, int(score))) / 3.0


def compose_novelty(
    *,
    hypothesis: str,
    mech_result: TriangulationResult,
    trans_result: TriangulationResult,
    evidence: Iterable[PaperEvidence] = (),
    papers: Iterable[RetrievedPaper] = (),
    clinical_programs: Iterable[ClinicalProgram] = (),
    queries_used: Iterable[str] = (),
    n_papers_retrieved: int = 0,
    cost_usd: float = 0.0,
) -> NoveltyAssessment:
    """Compose per-axis triangulation results into a final assessment.

    ``score = max(score_to_n(mech), score_to_n(trans))``. Cited paper IDs from
    both axes are projected back into :class:`Citation` objects using the
    retrieval/evidence pool (deduped, mech then trans order preserved).
    """
    n_mech = score_to_n(mech_result.score)
    n_trans = score_to_n(trans_result.score)
    score = max(n_mech, n_trans)

    paper_lookup = _build_paper_lookup(papers, evidence)

    direct_overlap_ids = list(dict.fromkeys(mech_result.direct_overlap + trans_result.direct_overlap))
    contradicting_ids = list(dict.fromkeys(mech_result.contradicting + trans_result.contradicting))
    supporting_ids = list(dict.fromkeys(mech_result.supporting + trans_result.supporting))

    return NoveltyAssessment(
        hypothesis=hypothesis,
        score=score,
        n_mech=n_mech,
        n_trans=n_trans,
        judgment_mech=mech_result.judgment,
        judgment_trans=trans_result.judgment,
        rationale_mech=mech_result.rationale,
        rationale_trans=trans_result.rationale,
        direct_overlap=[c for pid in direct_overlap_ids if (c := paper_lookup.get(pid))],
        contradicting=[c for pid in contradicting_ids if (c := paper_lookup.get(pid))],
        supporting=[c for pid in supporting_ids if (c := paper_lookup.get(pid))],
        clinical_programs=list(clinical_programs),
        queries_used=list(queries_used),
        n_papers_retrieved=n_papers_retrieved,
        cost_usd=cost_usd,
    )


def _build_paper_lookup(papers: Iterable[RetrievedPaper], evidence: Iterable[PaperEvidence]) -> dict[str, Citation]:
    """Map ``paper_id -> Citation``, preferring full retrieval-record metadata."""
    lookup: dict[str, Citation] = {}

    for p in papers:
        if p.paper_id in lookup:
            continue
        lookup[p.paper_id] = Citation(
            title=p.title or "(untitled)",
            authors=list(p.authors),
            year=p.year,
            doi=p.doi,
            s2_paper_id=p.s2_paper_id,
            pmid=p.pmid,
            source=_clamp_source(p.source),
            relevance_score=p.relevance_score,
        )

    for ev in evidence:
        if ev.paper_id in lookup:
            continue
        lookup[ev.paper_id] = Citation(
            title=ev.title or "(untitled)",
            source=_clamp_source(ev.source or "unknown"),
            relevance_score=ev.relevance_score,
        )

    return lookup


def _clamp_source(source: str) -> str:
    """Clamp a source string to the :class:`Citation` ``source`` Literal range.

    The fallback is ``unknown``, not a real provider name: clamping an unrecognised label onto a
    named source would attribute a citation to a database that never returned it.
    """
    return source if source in _ALLOWED_SOURCES else "unknown"


__all__ = ["compose_novelty", "score_to_n"]
