"""Canonical novelty engine (SOFT-1243) — faithful port of ``autods/novelty``.

A V2 Capability: the deterministic pipeline ``expand -> retrieve -> extract ->
triangulate -> score`` yields a :class:`NoveltyAssessment` with the 2-axis
``N = max(N_mech, N_trans)`` model. Surfaced to the agent as the ``assess_novelty``
tool via the Context registry. Reused by brainstorm, the hypothesis pipeline, and
campaigns — one source of truth for novelty.

``assess_novelty`` (the public Context-tool callable) lives here; the typed
engine entry point is ``scigent.novelty.orchestrator.assess_novelty``.
"""

from __future__ import annotations

# Typed engine (-> NoveltyAssessment); the package-level ``assess_novelty`` below
# is intentionally the dict-returning Context-tool wrapper. Programmatic callers
# import the orchestrator one directly.
from scigent.bio_tools.wrap import bio_tool
from scigent.novelty.orchestrator import assess_novelty as _assess_novelty
from scigent.novelty.schemas import (
    Citation,
    ClinicalProgram,
    NoveltyAssessment,
    NoveltyConfig,
    PaperEvidence,
    RetrievedPaper,
    TriangulationResult,
)


@bio_tool()
def assess_novelty(hypothesis: str, context: str = "", **kwargs) -> dict:
    """Context tool entry point for the novelty engine.

    Delegates to the orchestrator (which lazily builds config/registry/router
    defaults) and returns a JSON-serializable dict. Programmatic callers that
    want the typed model import ``scigent.novelty.orchestrator.assess_novelty``
    directly.

    Keeps ``**kwargs`` so the kernel uses its keyword-dispatch path. ``@bio_tool``
    derives ``input_schema`` from this signature (``hypothesis`` is required,
    ``context`` optional) and enforces the ``{ok}``/never-raise contract
    (SOFT-2100): the empty-hypothesis ``ValueError`` below surfaces to the model
    as ``{ok: false}`` rather than raising out of the tool.
    """
    hyp = str(hypothesis or "").strip()
    if not hyp:
        raise ValueError("assess_novelty requires a non-empty 'hypothesis'.")
    return _assess_novelty(hyp, context=str(context or "")).model_dump()


__all__ = [
    "Citation",
    "ClinicalProgram",
    "NoveltyAssessment",
    "NoveltyConfig",
    "PaperEvidence",
    "RetrievedPaper",
    "TriangulationResult",
    "assess_novelty",
]
