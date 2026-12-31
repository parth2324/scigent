"""Canonical novelty engine (SOFT-1243) — faithful port of ``autods/novelty``.

A V2 Capability: the deterministic pipeline ``expand -> retrieve -> extract ->
triangulate -> score`` yields a :class:`NoveltyAssessment` with the 2-axis
``N = max(N_mech, N_trans)`` model. Surfaced to the agent as the ``assess_novelty``
tool via the Context registry. Reused by brainstorm, the hypothesis pipeline, and
campaigns — one source of truth for novelty.

The model-facing ``assess_novelty`` tool lives in ``scigent.tools.novelty``; the typed
engine entry point is ``scigent.novelty.orchestrator.assess_novelty``.
"""

from __future__ import annotations

from scigent.novelty.schemas import (
    Citation,
    ClinicalProgram,
    NoveltyAssessment,
    NoveltyConfig,
    PaperEvidence,
    RetrievedPaper,
    TriangulationResult,
)

__all__ = [
    "Citation",
    "ClinicalProgram",
    "NoveltyAssessment",
    "NoveltyConfig",
    "PaperEvidence",
    "RetrievedPaper",
    "TriangulationResult",
]
