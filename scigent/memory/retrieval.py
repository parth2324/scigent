"""Numpy-free reranked retrieval over the scoped facts store (spec §5).

``search_memory`` generates Postgres tsvector OR-token candidates via ``StateDB.project_memory_candidates``
then reranks them by a blend of normalized FTS rank, Jaccard token overlap, trust,
and exponential recency decay — the holographic path from Hermes
``plugins/memory/holographic/retrieval.py`` minus HRR/numpy. This is the seam e1's
``prefetch()`` imports (see prefetch.py).
"""

from __future__ import annotations

import heapq
import logging
import math
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

# Rerank weights (Hermes numpy-free split): relevance = lexical·0.6 + Jaccard·0.4.
_LEXICAL_WEIGHT = 0.6
_JACCARD_WEIGHT = 0.4
# Recency: a fact's score halves every 30 days of age.
RECENCY_HALF_LIFE_DAYS = 30.0
# Candidate pool multiplier over k, for rerank headroom.
_POOL_FACTOR = 3

_TOKEN_RE = re.compile(r"[0-9a-zA-Z]+")


def _tokenize(text: str) -> set[str]:
    """Lowercased alphanumeric tokens; punctuation dropped. No stemming."""
    if not text:
        return set()
    return set(_TOKEN_RE.findall(text.lower()))


def _jaccard(a: set[str], b: set[str]) -> float:
    """|A ∩ B| / |A ∪ B|; 0.0 if either side is empty."""
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _recency_decay(timestamp: str | None, *, half_life_days: float = RECENCY_HALF_LIFE_DAYS) -> float:
    """0.5 ** (age_days / half_life). 1.0 if missing/unparseable/future.

    Timestamps are UTC ``"YYYY-MM-DD HH:MM:SS"`` strings (PG ``CURRENT_TIMESTAMP`` cast to VARCHAR).
    ``half_life_days`` is caller-tunable so findings (longer-lived) can decay slower than
    facts without forking this helper.
    """
    if not timestamp:
        return 1.0
    try:
        ts = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return 1.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age_days = (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0
    if age_days <= 0:
        return 1.0
    return math.pow(0.5, age_days / half_life_days)


def _score_candidate(
    cand: dict[str, Any], raw_rank: float, *, query_tokens: set[str], max_rank: float
) -> dict[str, Any]:
    """Return a copy of ``cand`` (sans ``lex_rank``) with its ``score`` set.

    ``score = (LEXICAL_WEIGHT·lex_norm + JACCARD_WEIGHT·jaccard) · recency_decay``,
    where ``lex_norm`` is the lexical ``ts_rank`` normalized to the pool's max.
    """
    fact = dict(cand)
    fact.pop("lex_rank", None)
    lex_norm = raw_rank / max_rank
    content_tokens = _tokenize(fact.get("content", ""))
    relevance = _LEXICAL_WEIGHT * lex_norm + _JACCARD_WEIGHT * _jaccard(query_tokens, content_tokens)
    decay = _recency_decay(fact.get("updated_at") or fact.get("created_at"))
    fact["score"] = relevance * decay
    return fact


def search_memory(
    query: str,
    *,
    user_id_int: int = 1,
    project_id_int: int = 1,
    category: str | None = None,
    exclude_category: str | None = None,
    k: int = 5,
    _state_db: StateDB | None = None,
) -> list[dict[str, Any]]:
    """Reranked fact retrieval. Returns up to ``k`` dicts with a ``score`` field.

    Pipeline: Postgres tsvector OR-token candidates (pool k*3) → normalize |rank| to
    [0,1] within the pool → score = (0.6·fts + 0.4·jaccard(query, content)) · recency_decay
    → top-k.
    """
    if not query or not query.strip():
        return []
    from scigent.state.db import get_state_db

    db = _state_db if _state_db is not None else get_state_db()
    candidates = db.project_memory_candidates(
        query,
        user_id_int=user_id_int,
        project_id_int=project_id_int,
        category=category,
        exclude_category=exclude_category,
        limit=max(k * _POOL_FACTOR, k),
    )
    if not candidates:
        return []

    query_tokens = _tokenize(query)
    # Normalize lexical rank: Postgres ts_rank(...) is positive, higher = better. abs() is a
    # harmless no-op on positive ranks; map into [0,1] within this pool (best match → 1.0).
    raw = [abs(c.get("lex_rank") or 0.0) for c in candidates]
    max_rank = max(raw) or 1.0

    # Score every candidate (ranking needs all scores) but keep only the top k via
    # nlargest's bounded heap of size k — the full scored set is never materialized,
    # we stream the pool through a generator. nlargest is O(n log k) and its internal
    # ordering counter gives the same stable tie-break as a reverse sort.
    return heapq.nlargest(
        k,
        (_score_candidate(c, r, query_tokens=query_tokens, max_rank=max_rank) for c, r in zip(candidates, raw)),
        key=lambda f: f["score"],
    )


# ---------- findings (user_findings) ----------
#
# The finding-side analog of the facts retriever above. Differences from facts: a finding's
# ``confidence`` stands in for a fact's ``trust`` (and is NULL on many transcript-mined
# findings — treated as middling rather than dropped, so recall isn't gutted), discoveries
# are longer-lived so they decay on a slower half-life, and the findings store is append-only
# with no retrieval_count, so nothing is bumped.
FINDINGS_RECENCY_HALF_LIFE_DAYS = 90.0
_DEFAULT_FINDING_CONFIDENCE = 0.5
_FINDING_TEXT_FIELDS = ("title", "body", "entity_drug", "entity_gene", "entity_cell_line")


def _score_finding(cand: dict[str, Any], raw_rank: float, *, query_tokens: set[str], max_rank: float) -> dict[str, Any]:
    """Return a copy of ``cand`` (sans ``lex_rank``) with its ``score`` set.

    ``score = (LEXICAL_WEIGHT·lex_norm + JACCARD_WEIGHT·jaccard) · confidence · recency_decay``,
    where ``jaccard`` is over the finding's title + body + entity tags, ``confidence`` falls
    back to a neutral default when NULL, and recency decays on the findings half-life.
    """
    finding = dict(cand)
    finding.pop("lex_rank", None)
    lex_norm = raw_rank / max_rank
    text = " ".join(str(finding.get(f) or "") for f in _FINDING_TEXT_FIELDS)
    relevance = _LEXICAL_WEIGHT * lex_norm + _JACCARD_WEIGHT * _jaccard(query_tokens, _tokenize(text))
    raw_conf = finding.get("confidence")
    confidence = _DEFAULT_FINDING_CONFIDENCE if raw_conf is None else float(raw_conf)
    decay = _recency_decay(finding.get("created_at"), half_life_days=FINDINGS_RECENCY_HALF_LIFE_DAYS)
    finding["score"] = relevance * confidence * decay
    return finding


def search_findings_ranked(
    query: str,
    *,
    user_id_int: int = 1,
    k: int = 10,
    _state_db: StateDB | None = None,
) -> list[dict[str, Any]]:
    """Reranked findings retrieval. Returns up to ``k`` finding dicts with a ``score`` field.

    The finding-side analog of :func:`search_memory`: Postgres tsvector OR-token candidates (pool k*3)
    → normalize |rank| to [0,1] within the pool → relevance = 0.6·fts + 0.4·jaccard(query,
    title∪body∪entities) → score = relevance · confidence · recency_decay → top-k. Findings
    are append-only with no retrieval_count, so (unlike facts) nothing is bumped.
    """
    if not query or not query.strip():
        return []
    from scigent.state.db import get_state_db

    db = _state_db if _state_db is not None else get_state_db()
    candidates = db.user_findings_candidates(query, user_id_int=user_id_int, limit=max(k * _POOL_FACTOR, k))
    if not candidates:
        return []

    query_tokens = _tokenize(query)
    # Postgres ts_rank(...) is positive, higher = better. abs() is a harmless no-op on
    # positive ranks; map into [0,1] within this pool (best match → 1.0), mirroring search_memory.
    raw = [abs(c.get("lex_rank") or 0.0) for c in candidates]
    max_rank = max(raw) or 1.0
    return heapq.nlargest(
        k,
        (_score_finding(c, r, query_tokens=query_tokens, max_rank=max_rank) for c, r in zip(candidates, raw)),
        key=lambda f: f["score"],
    )
