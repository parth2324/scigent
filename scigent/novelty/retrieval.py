"""Literature retrieval for the novelty pipeline (SOFT-1243), V2 rewrite.

Per axis, the pipeline runs ``expand -> retrieve -> extract -> triangulate ->
score``. This module is the **retrieve** stage: given the expanded query strings
for ONE axis, it calls the literature tools *by name through the Context tool
registry* (rather than the direct-HTTP fan-out used in autods), normalizes each
tool's result rows into :class:`RetrievedPaper` records, derives any clinical
programs, and dedupes both pools.

The pure dedup / ID helpers (``_make_paper_id``, ``_dedupe_papers``,
``_dedupe_programs``) are ported verbatim from
``autods/novelty/retrieval.py`` — they are schema-independent and stable. Only
the I/O layer is rewritten: V2 invokes tools **synchronously** via the registry
(no ``httpx`` / ``asyncio`` / ``Semaphore``).

REAL TOOL CONTRACTS (confirmed against PR #37, post-rebase)
-----------------------------------------------------------
Each literature tool returns a ``dict`` with a tool-specific list key and a
tool-specific row schema. The contracts below were confirmed against the
implementations bundled by #37 — see the module-level comment on each adapter.
No implementation of these three tools currently ships in this package; when none is
registered, every adapter degrades to zero rows per the failure semantics below.

Source set:
  * ``mech``  = pubmed_search + openalex_search
  * ``trans`` = those two + trial_search

SOFT-3143 removed a third metadata provider from ``mech``/``trans``: its wheel raised on a
valid key and one call hung past a 120-second cap, and it was the canonical first call of every
literature question. Its ``s2`` source label is retained in the serialized schema so stored
assessments still deserialize, but no adapter creates or retrieves one — see
:mod:`scigent.novelty.schemas`.

``chembl_query`` and ``disease_association`` are DROPPED: they are entity-keyed
(molecule / gene) and do not accept the engine's free-text queries. Wiring them
in would require entity extraction from the hypothesis first (out of scope —
Aiden's call). Unknown sources in ``config.sources`` (e.g. a stale ``"chembl"``)
map to no adapter and are silently skipped — intentional.

Failure semantics (matching autods): a tool that is *absent* from the registry
is skipped (degrade — never raise); a tool that is *present but raises* (or
returns an ``_unavailable`` ``{"ok": False, ...}`` envelope with no list key)
yields zero rows and a logged warning. ``retrieve`` never raises on tool I/O,
and a single malformed-but-returned row never kills the axis (per-row backstop).
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from scigent.novelty.schemas import AxisLiteral, ClinicalProgram, NoveltyConfig, RetrievedPaper

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Field helpers
# ---------------------------------------------------------------------------

_DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)
_YEAR_RE = re.compile(r"\b(\d{4})\b")


def _norm_doi(doi: Any) -> str | None:
    """Normalize a DOI to a bare, lowercased form for cross-source dedup.

    PubMed emits bare DOIs (``10.1/x``); OpenAlex emits the URL form
    (``https://doi.org/10.1/X``). Strips the known URL / ``doi:`` prefixes and
    lowercases so the same DOI from different sources collapses in
    :func:`_dedupe_papers`. Returns ``None`` for empty / non-string input.
    """
    if not isinstance(doi, str):
        return None
    d = doi.strip().lower()
    if not d:
        return None
    for prefix in _DOI_PREFIXES:
        if d.startswith(prefix):
            d = d[len(prefix) :]
            break
    d = d.strip()
    return d or None


def _parse_year(value: Any) -> int | None:
    """Extract a 4-digit year from a string (e.g. PubMed ``pub_date`` "2020 May").

    Returns the first 4-digit run found, or ``None`` if absent / not a string.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    m = _YEAR_RE.search(value)
    return int(m.group(1)) if m else None


def _coerce_year(value: Any) -> int | None:
    """Accept an int year, a digit-only string, else ``None`` (drop garbage)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


# ---------------------------------------------------------------------------
# Per-tool adapters
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Adapter:
    """A per-tool adapter: registry name, source label, arg-builder, envelope key.

    ``to_paper`` maps one result row -> :class:`RetrievedPaper` (or ``None`` to
    skip junk). ``to_program`` defaults to ``None`` (literature tools have no
    clinical programs); the trial adapter overrides it.
    """

    name: str  # registry lookup name (bare)
    source_label: str  # RetrievedPaper.source value
    list_key: str  # envelope key holding the result rows
    build_args: Callable[[str, NoveltyConfig], dict]
    to_paper: Callable[[dict, str, AxisLiteral], RetrievedPaper | None]
    to_program: Callable[[dict], ClinicalProgram | None] = field(default=lambda row: None)


# --- pubmed_search (contract @ #37) ---------------------------------------------
# Signature: pubmed_search(query, max_results=20, **kwargs). Returns
# {"articles": [...]} where each row has: pmid, title, first_author(str),
# journal, pub_date(str e.g. "2020 May"), doi. NO abstract, NO year, NO authors.
def _lit_args(query: str, config: NoveltyConfig) -> dict:
    return {"query": query, "max_results": config.max_results_per_query}


def _pubmed_to_paper(row: dict, query: str, axis: AxisLiteral) -> RetrievedPaper | None:
    pmid_raw = row.get("pmid")
    pmid = str(pmid_raw) if pmid_raw else None
    doi = _norm_doi(row.get("doi"))
    title = str(_t) if (_t := row.get("title")) else ""
    if not title and not (pmid or doi):
        return None
    paper_id = _make_paper_id("pubmed", pmid or doi or title)
    authors = [fa] if (fa := row.get("first_author")) and isinstance(fa, str) else []
    return RetrievedPaper(
        paper_id=paper_id,
        title=title or "(untitled)",
        abstract="",
        authors=authors,
        year=_parse_year(row.get("pub_date")),
        doi=doi,
        pmid=pmid,
        s2_paper_id=None,
        source="pubmed",
        query=query,
        axis=axis,
    )


_PUBMED = _Adapter(
    name="pubmed_search",
    source_label="pubmed",
    list_key="articles",
    build_args=_lit_args,
    to_paper=_pubmed_to_paper,
)


# --- openalex_search (contract @ #37) -------------------------------------------
# Signature: openalex_search(query, max_results=20, **kwargs). Returns
# {"articles": [...]} where each row has: title, first_author(str),
# publication_year(int|None), cited_by_count, doi(URL form), source, type.
# NO pmid, NO abstract, NO id.
def _openalex_to_paper(row: dict, query: str, axis: AxisLiteral) -> RetrievedPaper | None:
    doi = _norm_doi(row.get("doi"))
    title = str(_t) if (_t := row.get("title")) else ""
    if not title and not doi:
        return None
    paper_id = _make_paper_id("openalex", doi or title)
    authors = [fa] if (fa := row.get("first_author")) and isinstance(fa, str) else []
    return RetrievedPaper(
        paper_id=paper_id,
        title=title or "(untitled)",
        abstract="",
        authors=authors,
        year=_coerce_year(row.get("publication_year")),
        doi=doi,
        pmid=None,
        s2_paper_id=None,
        source="openalex",
        query=query,
        axis=axis,
    )


_OPENALEX = _Adapter(
    name="openalex_search",
    source_label="openalex",
    list_key="articles",
    build_args=_lit_args,
    to_paper=_openalex_to_paper,
)


# --- trial_search (contract @ #37, trans only) ---------------------------------
# Signature: trial_search(query, status="", **kwargs). Pass ONLY {query}
# (status is optional; omit). Returns {"trials": [...]} where each row has:
# nct_id, title, status, phase(str), conditions(list[str]), sponsor,
# interventions, enrollment, start_date. No abstract/doi/pmid in the schema, so
# we synthesize a pseudo-abstract from the trial metadata for the extractor.
def _trial_args(query: str, config: NoveltyConfig) -> dict:
    return {"query": query}


def _trial_pseudo_abstract(row: dict) -> str:
    phase = row.get("phase") or "unknown"
    sponsor = row.get("sponsor") or "unknown"
    status = row.get("status") or "unknown"
    conditions = row.get("conditions") or []
    cond_str = ", ".join(str(c) for c in conditions) if isinstance(conditions, (list, tuple)) else str(conditions)
    return f"Phase: {phase}. Sponsor: {sponsor}. Conditions: {cond_str}. Status: {status}."


def _trial_to_paper(row: dict, query: str, axis: AxisLiteral) -> RetrievedPaper | None:
    nct = row.get("nct_id")
    title = str(_t) if (_t := row.get("title")) else ""
    if not title and not nct:
        return None
    paper_id = _make_paper_id("clinical_trials", str(nct) if nct else title)
    return RetrievedPaper(
        paper_id=paper_id,
        title=title or "(untitled)",
        abstract=_trial_pseudo_abstract(row)[:2000],
        authors=[],
        year=None,
        doi=None,
        pmid=None,
        s2_paper_id=None,
        source="clinical_trials",
        query=query,
        axis=axis,
    )


def _trial_to_program(row: dict) -> ClinicalProgram | None:
    nct = row.get("nct_id")
    title = row.get("title")
    if not (nct or title):
        return None
    conditions = row.get("conditions") or []
    indication = ", ".join(str(c) for c in conditions) if isinstance(conditions, (list, tuple)) else str(conditions)
    # str()-wrap defensively so a non-string field can't raise a ValidationError.
    return ClinicalProgram(
        nct_id=str(nct) if nct else None,
        title=str(title) if title else "(untitled)",
        phase=str(p) if (p := row.get("phase")) else None,
        sponsor=str(s) if (s := row.get("sponsor")) else None,
        indication=indication,
        status=str(st) if (st := row.get("status")) else None,
    )


_TRIAL_ADAPTER = _Adapter(
    name="trial_search",
    source_label="clinical_trials",
    list_key="trials",
    build_args=_trial_args,
    to_paper=_trial_to_paper,
    to_program=_trial_to_program,
)


# ---------------------------------------------------------------------------
# Source -> adapter routing
# ---------------------------------------------------------------------------

# Keyed by the config.sources label (NOT the registry tool name).
_LITERATURE_ADAPTERS: dict[str, _Adapter] = {
    "pubmed": _PUBMED,
    "openalex": _OPENALEX,
}


def _adapters_for_axis(axis: AxisLiteral, config: NoveltyConfig) -> list[_Adapter]:
    """Adapters to run for ``axis``, derived from ``config.sources``.

    Sources with no mapping in ``_LITERATURE_ADAPTERS`` (e.g. a stale "chembl")
    are silently skipped — intentional. On the ``trans`` axis the trial adapter
    is appended.
    """
    mech = [a for src in config.sources if (a := _LITERATURE_ADAPTERS.get(src))]
    if axis == "trans":
        return mech + [_TRIAL_ADAPTER]
    return mech


# ---------------------------------------------------------------------------
# Tool invocation (mirrors the kernel calling convention)
# ---------------------------------------------------------------------------


def _accepts_kwargs(func: Callable[..., Any]) -> bool:
    """Does ``func`` accept ``**kwargs``? (cheap heuristic, mirrors the kernel).

    See ``scigent.kernel.agent.callable_takes_kwargs`` — the kernel invokes tools as
    ``func(**args)`` when this is True, else ``func(args)``. The ``@wrap_tool``
    wrapper declares ``**kw``, so this is True for all registry tools; the inner
    tool function's own signature is what enforces the per-tool arg contract.
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _call_tool(registry: Any, adapter: _Adapter, query: str, config: NoveltyConfig) -> list[dict] | None:
    """Resolve ``adapter.name`` via the registry and invoke it for ``query``.

    Returns
    -------
    list[dict] | None
        ``None`` if the tool is *absent* from the registry (caller skips it —
        degrade, never raise). A ``list[dict]`` of result rows otherwise; a
        *present-but-failing* tool degrades to ``[]`` (with a logged warning).
        An ``_unavailable`` ``{"ok": False, ...}`` envelope has no ``list_key``
        and so yields ``[]``.
    """
    manifest = registry.get(adapter.name)
    if manifest is None:
        # Tool not registered for this source — skip (degrade, never raise).
        return None

    spec = registry.to_tool_spec(manifest)
    func = spec.func
    args = adapter.build_args(query, config)
    try:
        # Mirror scigent.kernel.agent._invoke_tool's calling convention.
        result = func(**args) if _accepts_kwargs(func) else func(args)
    except Exception as exc:  # noqa: BLE001 — a failing tool degrades, never raises.
        logger.warning("Retrieval tool %r failed: %s", adapter.name, exc)
        return []

    # Extract rows from the tool-specific envelope key. The _unavailable shape
    # ({"ok": False, "error": ...}) carries no list_key -> [].
    if isinstance(result, dict):
        rows = result.get(adapter.list_key) or []
    elif isinstance(result, list):
        rows = result
    else:
        rows = []
    return [r for r in rows if isinstance(r, dict)]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def retrieve(
    queries: list[str],
    axis: AxisLiteral,
    *,
    config: NoveltyConfig,
    registry,
) -> tuple[list[RetrievedPaper], list[ClinicalProgram]]:
    """Retrieve papers + clinical programs for ONE axis via registry tools.

    For each ``query`` × each axis adapter, the matching tool is resolved by
    name and invoked synchronously with the adapter's per-tool args. Result rows
    are capped at ``config.max_results_per_query`` and normalized by the adapter;
    missing tools are skipped and failing tools contribute zero rows. Both output
    pools are deduped.

    Parameters
    ----------
    queries : list[str]
        Expanded query strings for this axis (bare strings — V2 dropped the
        autods ``SearchQuery`` wrapper).
    axis : AxisLiteral
        ``"mech"`` or ``"trans"``; controls the adapter set (trans adds
        ``trial_search``).
    config : NoveltyConfig
        Supplies ``sources`` and ``max_results_per_query``.
    registry
        A tools registry exposing ``get(name) -> manifest | None`` and
        ``to_tool_spec(manifest) -> spec`` with ``spec.func`` callable.

    Returns
    -------
    tuple[list[RetrievedPaper], list[ClinicalProgram]]
        Deduped papers and deduped clinical programs.
    """
    adapters = _adapters_for_axis(axis, config)

    papers: list[RetrievedPaper] = []
    programs: list[ClinicalProgram] = []

    for query in queries:
        for adapter in adapters:
            rows = _call_tool(registry, adapter, query, config)
            if rows is None:
                # Tool absent — skip this source.
                continue
            for row in rows[: config.max_results_per_query]:
                # Backstop: a single malformed-but-returned row must never kill
                # the axis. _call_tool guards the tool INVOCATION; this guards
                # the NORMALIZATION of the rows it returns. Adapters fully coerce
                # inputs, so this guards against an adapter *bug*, not malformed
                # tool output — defense-in-depth so one bad row never kills the
                # axis. Log + skip the bad row.
                try:
                    paper = adapter.to_paper(row, query, axis)
                    if paper is not None:
                        papers.append(paper)
                    program = adapter.to_program(row)
                    if program is not None:
                        programs.append(program)
                except Exception as exc:  # noqa: BLE001 — one bad row must not kill the axis.
                    logger.warning("retrieval: skipping malformed row from %s: %s", adapter.source_label, exc)
                    continue

    return _dedupe_papers(papers), _dedupe_programs(programs)


# ---------------------------------------------------------------------------
# Helpers — ported verbatim from autods/novelty/retrieval.py
# ---------------------------------------------------------------------------


def _make_paper_id(source: str, raw: str) -> str:
    """Stable, opaque paper id for dedupe."""
    if not raw:
        raw = "_"
    digest = hashlib.sha1(f"{source}::{raw}".encode()).hexdigest()[:16]
    return f"{source}:{digest}"


def _dedupe_papers(papers: list[RetrievedPaper]) -> list[RetrievedPaper]:
    """Dedupe within (axis, identity) groups.

    Identity is, in priority order: DOI > PMID > S2 paper id > paper_id,
    falling back to a normalized-title hash. The axis is part of the
    dedupe key so that the same paper retrieved on both the mech and
    trans axes is preserved as two records — each axis's downstream
    rerank/extraction/triangulation pool is independent.
    """
    seen_strong: set[tuple[str, str]] = set()
    seen_title: set[tuple[str, str]] = set()
    out: list[RetrievedPaper] = []

    for p in papers:
        strong_id = p.doi or p.pmid or p.s2_paper_id or p.paper_id
        strong_key = (p.axis, strong_id)
        if strong_key in seen_strong:
            continue
        title_key_norm = " ".join((p.title or "").lower().split())
        title_key = (p.axis, title_key_norm)
        if title_key_norm and title_key in seen_title:
            continue
        seen_strong.add(strong_key)
        if title_key_norm:
            seen_title.add(title_key)
        out.append(p)
    return out


def _dedupe_programs(programs: list[ClinicalProgram]) -> list[ClinicalProgram]:
    """Dedupe clinical programs by NCT ID then by title."""
    seen: set[str] = set()
    out: list[ClinicalProgram] = []
    for prog in programs:
        key = prog.nct_id or prog.title
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(prog)
    return out


__all__ = ["retrieve"]
