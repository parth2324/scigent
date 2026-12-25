"""End-to-end novelty pipeline coordinator (SOFT-1243, Task 7).

Sequence (per axis, ``mech`` then ``trans``)::

    hypothesis
      -> query_expansion   (one LLM call per axis -> bare query strings)
      -> retrieval         (registry tools, synchronous, per axis)
      -> extraction        (per-paper, concurrent via ThreadPoolExecutor)
      -> triangulation     (per-axis, single LLM call)
      -> scoring           (N_mech, N_trans, N = max)

Public surface
--------------
- :func:`assess_novelty` — the synchronous entry point.

Restructured vs ``autods/novelty/orchestrator.py``: V2 is synchronous and
per-axis (no asyncio / nest_asyncio), the stages are injected via a
``ModelRouter`` and a Context tools ``registry`` rather than per-stage LLM
overrides, there is NO rerank stage (the cap is simply ``papers[:extract_top_k]``
by retrieval rank), and there is NO cache. Concurrency for the extraction stage
is provided by :class:`concurrent.futures.ThreadPoolExecutor`.

The two conservative guards (``_sparse_evidence_fallback`` and
``_demote_relevance_starved``) and the disabled-path assessment are ported
verbatim in behavior from autods — the rationale TEXT is preserved exactly so the
audit trail reads identically.

Failure semantics
------------------
- Query expansion fails  -> warn + fall back to the bare hypothesis as the only
  query for that axis.
- Retrieval fails        -> warn + zero papers / programs for that axis.
- A single extraction call fails -> that paper is dropped (``(None, 0.0)``).
- Sparse evidence (<= ``sparse_threshold``) -> skip triangulation, conservative
  ``gap`` verdict.
- ``novel`` verdict with no cited papers -> demoted to ``gap`` (junk guard).

The pipeline never raises a fatal error in normal operation — it always returns
a :class:`NoveltyAssessment`, even if degraded.
"""

from __future__ import annotations

import concurrent.futures
import logging

from scigent.novelty.extraction import extract
from scigent.novelty.query_expansion import expand
from scigent.novelty.retrieval import retrieve
from scigent.novelty.schemas import (
    AxisLiteral,
    ClinicalProgram,
    NoveltyAssessment,
    NoveltyConfig,
    PaperEvidence,
    RetrievedPaper,
    TriangulationResult,
)
from scigent.novelty.scoring import compose_novelty
from scigent.novelty.triangulation import triangulate

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public synchronous entry point
# ---------------------------------------------------------------------------


def assess_novelty(
    hypothesis: str,
    *,
    context: str = "",
    config: NoveltyConfig | None = None,
    registry=None,
    router=None,
) -> NoveltyAssessment:
    """Run the novelty pipeline end-to-end (synchronous).

    Parameters
    ----------
    hypothesis : str
        Free-text hypothesis statement.
    context : str
        RESERVED / currently unused. Reserved for future query-conditioning
        (mirrors autods's ``experiment_plan``: it will eventually let query
        expansion condition on the planned readout). Not wired anywhere yet.
    config : NoveltyConfig | None
        Pipeline behavior knobs. Defaults to :class:`NoveltyConfig` defaults.
        If ``config.enabled`` is ``False`` the pipeline short-circuits and
        returns a zero-novelty assessment WITHOUT calling any stage.
    registry : tools registry | None
        Context tools registry passed to the retrieval stage. Lazily built
        from :func:`scigent.tools.registry.get_tools_registry` when ``None`` so
        the orchestrator is runnable standalone.
    router : ModelRouter | None
        Model transport passed to expansion / extraction / triangulation.
        Lazily built from :class:`scigent.model.router.ModelRouter` when ``None``.

    Returns
    -------
    NoveltyAssessment
    """
    cfg = config or NoveltyConfig()
    if not cfg.enabled:
        return _disabled_assessment(hypothesis)

    # Lazy defaults so the orchestrator runs standalone. Local imports keep the
    # heavy router/registry deps out of the module-import path (and out of the
    # disabled short-circuit above). Tests always pass non-None dummies, so
    # these branches do not fire under test.
    if router is None:
        from scigent.model.router import ModelRouter

        router = ModelRouter()
    if registry is None:
        from scigent.tools.registry import get_tools_registry

        registry = get_tools_registry()

    (
        mech_result,
        mech_evidence,
        mech_top,
        mech_programs,
        mech_queries,
        mech_n_retrieved,
        mech_cost,
    ) = _assess_axis(hypothesis, "mech", config=cfg, registry=registry, router=router)
    (
        trans_result,
        trans_evidence,
        trans_top,
        trans_programs,
        trans_queries,
        trans_n_retrieved,
        trans_cost,
    ) = _assess_axis(hypothesis, "trans", config=cfg, registry=registry, router=router)

    cost_total = mech_cost + trans_cost

    assessment = compose_novelty(
        hypothesis=hypothesis,
        mech_result=mech_result,
        trans_result=trans_result,
        evidence=list(mech_evidence) + list(trans_evidence),
        papers=list(mech_top) + list(trans_top),
        clinical_programs=list(mech_programs) + list(trans_programs),
        queries_used=list(mech_queries) + list(trans_queries),
        n_papers_retrieved=mech_n_retrieved + trans_n_retrieved,
        cost_usd=cost_total,
    )
    return assessment


# ---------------------------------------------------------------------------
# Per-axis pipeline
# ---------------------------------------------------------------------------


def _assess_axis(
    hypothesis: str,
    axis: AxisLiteral,
    *,
    config: NoveltyConfig,
    registry,
    router,
) -> tuple[
    TriangulationResult,
    list[PaperEvidence],
    list[RetrievedPaper],
    list[ClinicalProgram],
    list[str],
    int,
    float,
]:
    """Run expand -> retrieve -> extract -> (guard) -> triangulate for ONE axis.

    Every stage is guarded so a failing stage degrades rather than killing the
    pipeline. Returns the (possibly guard-demoted) per-axis triangulation result
    plus everything the composer needs to assemble the final assessment.
    """
    axis_cost = 0.0

    # a. Query expansion (guarded -> bare-hypothesis fallback).
    try:
        queries, qcost = expand(hypothesis, axis, config=config, router=router)
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning(
            "novelty: query expansion failed on %s axis: %s — falling back to bare hypothesis",
            axis,
            exc,
        )
        queries = [hypothesis]
        qcost = 0.0
    axis_cost += qcost

    # b. Retrieval (guarded -> empty pools).
    try:
        papers, programs = retrieve(queries, axis, config=config, registry=registry)
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        logger.warning("novelty: retrieval failed on %s axis: %s", axis, exc)
        papers, programs = [], []
    n_retrieved = len(papers)  # full count, pre-cap

    # c. Cap by retrieval rank (no rerank stage in V2).
    top = papers[: config.extract_top_k]

    # d. Extraction (concurrent; each call guarded -> dropped on failure).
    results: list[tuple[PaperEvidence | None, float]] = []
    if top:
        max_workers = max(1, config.extraction_concurrency)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(extract, hypothesis, p, config=config, router=router) for p in top]
            for fut in futures:
                try:
                    results.append(fut.result())
                except Exception as exc:  # noqa: BLE001 — a paper that raises is dropped
                    logger.warning("novelty: extraction failed on %s axis: %s", axis, exc)
                    results.append((None, 0.0))
    evidence = [ev for ev, _ in results if ev is not None]
    axis_cost += sum(c for _, c in results)

    # e. SPARSE-EVIDENCE GUARD: too few papers to triangulate meaningfully ->
    #    skip the LLM call entirely and fall back to a conservative 'gap'.
    if len(evidence) <= config.sparse_threshold:
        logger.info(
            "novelty: %s evidence is sparse (%d papers) — skipping triangulation, defaulting to 'gap'.",
            axis,
            len(evidence),
        )
        result = _sparse_evidence_fallback(axis, len(evidence))
    else:
        result, tcost = triangulate(hypothesis, evidence, axis, config=config, router=router)
        axis_cost += tcost

    # f. RELEVANCE-BLIND (junk) GUARD: demote 'novel'+no-citations to 'gap'.
    result = _demote_relevance_starved(result, axis)

    return result, evidence, top, programs, queries, n_retrieved, axis_cost


# ---------------------------------------------------------------------------
# Guards + disabled path (behavior ported verbatim from autods)
# ---------------------------------------------------------------------------


def _demote_relevance_starved(
    result: TriangulationResult,
    axis: str,
) -> TriangulationResult:
    """Demote 'novel' verdicts that have zero relevant evidence to 'gap'.

    Catches the relevance-blind retrieval pathology: triangulator returns
    judgment='novel' / score=3, but all three relevance lists
    (direct_overlap, contradicting, supporting) are empty. That's not real
    novelty — it's the LLM correctly observing "no contradicting evidence"
    against an irrelevant corpus, then incorrectly attributing absence of
    relevant papers to absence of prior art.

    Returns the result unchanged if it doesn't match the pathology.
    Otherwise returns a 'gap'-equivalent result (score 2 / N_axis 0.667),
    preserving the original rationale as an audit trail.
    """
    is_novel_score = result.score == 3 or result.judgment == "novel"
    has_any_relevant_evidence = bool(result.direct_overlap or result.contradicting or result.supporting)
    if not is_novel_score or has_any_relevant_evidence:
        return result

    logger.info(
        "novelty: %s axis scored 'novel' but no relevant papers were "
        "cited (direct_overlap, contradicting, supporting all empty) — "
        "demoting to 'gap' (relevance-blind guard).",
        axis,
    )
    return TriangulationResult(
        axis=result.axis,
        judgment="gap",
        score=2,
        rationale=(
            f"Relevance-blind guard demoted 'novel' → 'gap' on {axis} axis: "
            "the triangulator scored 'novel' but did not cite any papers as "
            "directly overlapping, contradicting, or supporting the hypothesis. "
            "This pattern indicates retrieval surfaced papers the LLM judged "
            "off-topic, NOT that no prior art exists. Original rationale: " + (result.rationale or "(empty)")
        ),
        # Carry over the original (empty) lists so downstream consumers see
        # the same paper attribution; they were empty anyway, so no info loss.
        direct_overlap=list(result.direct_overlap),
        contradicting=list(result.contradicting),
        supporting=list(result.supporting),
    )


def _sparse_evidence_fallback(
    axis: str,
    n_papers: int,
) -> TriangulationResult:
    """Conservative ``gap`` verdict for axes where retrieval was too sparse
    to triangulate meaningfully.

    Triggered upstream when an axis has <= 3 retrieved papers. Returning
    a low-confidence ``gap`` (score 2/3 → axis novelty 0.667) instead of
    letting the LLM emit ``novel`` from empty/near-empty evidence —
    sparse retrieval typically means we missed the prior art, not that
    none exists.
    """
    return TriangulationResult(
        axis=axis,  # type: ignore[arg-type]
        judgment="gap",
        score=2,
        rationale=(
            f"Sparse retrieval ({n_papers} paper(s)) on {axis} axis: skipping "
            "LLM triangulation and defaulting to 'gap' to avoid the empty-evidence "
            "→ 'novel' bias. A real assessment requires ≥4 retrieved papers."
        ),
    )


def _disabled_assessment(hypothesis: str) -> NoveltyAssessment:
    """Return a no-op zero-novelty assessment when the engine is disabled."""
    return NoveltyAssessment(
        hypothesis=hypothesis,
        score=0.0,
        n_mech=0.0,
        n_trans=0.0,
        judgment_mech="established",
        judgment_trans="established",
        rationale_mech="Novelty engine disabled in config.",
        rationale_trans="Novelty engine disabled in config.",
    )


__all__ = ["assess_novelty"]
