"""Result + config schemas for the novelty engine (SOFT-1243).

Faithful port of the ``autods/novelty`` schema definitions, adapted to SCIGENT v2:
the model-floor policy (Sonnet classifier / OpenAI synth roles, no Haiku, no bi-encoder) lives in
``NoveltyConfig``; ``sources`` map to V2's available literature tools.

Authoritative source: ``/Users/aiden/Desktop/projects/T4/SCIGENT/autods/novelty/``
(``__init__.py`` Citation/ClinicalProgram/NoveltyAssessment, ``retrieval.py``
RetrievedPaper, ``extraction.py`` PaperEvidence, ``triangulation.py``
TriangulationResult). Do not drift from the 2-axis ``N = max`` model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

JudgmentLiteral = Literal["established", "implied", "gap", "novel"]
AxisLiteral = Literal["mech", "trans"]
# V2 literature sources (Parth's tools) + autods sources kept for forward-compat;
# unknown sources are clamped to "unknown" in scoring._clamp_source.
#
# ``s2`` is RETAINED here deliberately, and only here: SOFT-3143 deleted the provider and its
# adapter, so nothing creates or retrieves one any more, but assessments persisted before that
# removal still carry the label and must keep deserializing. Dropping it from this Literal would
# turn every stored pre-removal assessment into a ValidationError. There is no active route to it
# — see ``scigent/novelty/retrieval.py``'s ``_LITERATURE_ADAPTERS``.
SourceLiteral = Literal[
    "s2",
    "unknown",
    "pubmed",
    "openalex",
    "chembl",
    "disease_association",
    "open_targets",
    "gwas",
    "clinical_trials",
]


class Citation(BaseModel):
    """A retrieved paper, normalized across sources."""

    model_config = ConfigDict(extra="ignore")

    title: str
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    doi: str | None = None
    s2_paper_id: str | None = None
    pmid: str | None = None
    source: SourceLiteral
    relevance_score: float = 0.0


class ClinicalProgram(BaseModel):
    """A clinical trial / drug program record."""

    model_config = ConfigDict(extra="ignore")

    nct_id: str | None = None
    title: str
    phase: str | None = None
    sponsor: str | None = None
    indication: str = ""
    status: str | None = None


class RetrievedPaper(BaseModel):
    """A retrieval hit, normalized across sources (paper_id is the dedupe key)."""

    model_config = ConfigDict(extra="ignore")

    paper_id: str
    title: str
    abstract: str = ""
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    doi: str | None = None
    pmid: str | None = None
    # Legacy serialized field: no live adapter populates it since SOFT-3143 removed the provider
    # that minted these ids. Kept so stored assessments round-trip; ``_dedupe_papers`` still reads
    # it as a strong identity for those records.
    s2_paper_id: str | None = None
    source: str = "unknown"
    query: str = ""
    intent: str = ""
    axis: str = ""
    relevance_score: float = 0.0


class PaperEvidence(BaseModel):
    """Per-paper structured claim extraction."""

    paper_id: str
    title: str = ""
    source: str = ""
    supporting: list[str] = Field(default_factory=list)
    contradicting: list[str] = Field(default_factory=list)
    related: list[str] = Field(default_factory=list)
    methodology_notes: list[str] = Field(default_factory=list)
    relevance_score: float = 0.0


class TriangulationResult(BaseModel):
    """Single-axis triangulated novelty judgment (0..3 -> N via scoring.score_to_n)."""

    axis: AxisLiteral = "mech"
    judgment: JudgmentLiteral
    score: int = Field(ge=0, le=3)
    rationale: str
    direct_overlap: list[str] = Field(default_factory=list)
    contradicting: list[str] = Field(default_factory=list)
    supporting: list[str] = Field(default_factory=list)


class NoveltyAssessment(BaseModel):
    """Top-level novelty result for one hypothesis. ``N = max(N_mech, N_trans)``."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    hypothesis: str
    score: float
    n_mech: float
    n_trans: float
    judgment_mech: JudgmentLiteral
    judgment_trans: JudgmentLiteral
    rationale_mech: str
    rationale_trans: str
    direct_overlap: list[Citation] = Field(default_factory=list)
    contradicting: list[Citation] = Field(default_factory=list)
    supporting: list[Citation] = Field(default_factory=list)
    clinical_programs: list[ClinicalProgram] = Field(default_factory=list)
    queries_used: list[str] = Field(default_factory=list)
    n_papers_retrieved: int = 0
    cost_usd: float = 0.0


_DEFAULT_SOURCES: tuple[str, ...] = ("pubmed", "openalex")


@dataclass(frozen=True)
class NoveltyConfig:
    """Behavioral knobs for the V2 novelty pipeline.

    Model-floor policy (SOFT-1243): the cheapest tier is the ``classifier`` role
    (Sonnet 4.6); ``synth`` (OpenAI gpt-5.6-sol by default) is used *only* for
    the triangulation verdict.
    No Haiku tier, no bi-encoder reranker (dropped vs autods). Cost is controlled
    by caps (``extract_top_k``, ``max_results_per_query``) + feasibility-before-
    novelty ordering in the brainstorm skill.
    """

    enabled: bool = True
    sources: tuple[str, ...] = _DEFAULT_SOURCES
    queries_per_axis: int = 5
    extract_top_k: int = 30
    max_results_per_query: int = 25
    sparse_threshold: int = 3  # <= this many papers on an axis -> default 'gap'
    query_role: str = "classifier"  # Sonnet — query expansion
    extraction_role: str = "classifier"  # Sonnet — per-paper claim extraction
    triangulation_role: str = "synth"  # OpenAI gpt-5.6-sol by default — the verdict
    extraction_concurrency: int = 5
    retrieval_concurrency: int = 6
    timeout_seconds: int = 300
