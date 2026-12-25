"""Agent-callable findings-search tool over the durable findings store (user_findings).

A single ``search_findings(query, k)`` bio_tool — the proactive recall lens over
cross-session DISCOVERIES (the ``user_findings`` table), the finding-side analog of the
fact-side ``memory`` tool. Thin layer: pull the active user from the LocalProfile, dispatch
to ``search_findings_ranked`` (tsvector OR candidates reranked by a Jaccard/confidence/recency
blend — mirrors the facts retriever), and return a trimmed JSON result string (the bio_tool
convention).

Scope: findings are a per-USER, cross-project discovery lens, so this always searches the
current user's findings across ALL of their projects (``user_id_int=profile.user_id_int``).
The current project's curated findings are already injected ambiently via the L3 digest;
this tool's job is the on-demand long tail and prior art from the user's other projects.
Search is token-FTS with OR semantics, so any of the query's words can match; reuse the
finding's actual terms rather than synonyms.
"""

from __future__ import annotations

import json

from scigent.bio_tools.wrap import bio_tool
from scigent.memory.retrieval import search_findings_ranked
from scigent.profile import get_profile

# The finding columns surfaced to the agent — a trimmed projection of a user_findings
# row (drops content_hash / session_id / user_id internals the model never acts on).
_RESULT_FIELDS = (
    "id",
    "title",
    "body",
    "confidence",
    "entity_drug",
    "entity_gene",
    "entity_cell_line",
    "source",
    "source_ref",
    "project_id",
    "created_at",
)


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg})


@bio_tool()
def search_findings(query: str, k: int = 10) -> str:
    """Search durable cross-session FINDINGS (discoveries). Returns a JSON result string.

    Searches all of YOUR findings across every project (findings are a per-user, cross-
    project discovery lens). Matching is OR over the query's whitespace tokens, so include
    the key terms. Returns ``{"ok", "count", "results"}`` where each result is a trimmed
    finding dict.
    """
    if not query.strip():
        return _err("query is required for search_findings")
    profile = get_profile()
    rows = search_findings_ranked(query, user_id_int=profile.user_id_int, k=k)
    results = [{field: row.get(field) for field in _RESULT_FIELDS} for row in rows]
    return json.dumps({"ok": True, "count": len(results), "results": results})
