"""Helpers imported by both ``alembic/env.py`` and the drift/parity tests.

Factored out so tests can import them WITHOUT triggering ``env.py``'s module-scope
side effect — env.py auto-invokes ``run_migrations_offline`` / ``run_migrations_online``
at import time, which requires the Alembic ``context`` to be already configured.
"""

from __future__ import annotations

from typing import Any


def include_object_filter(object_: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
    """Filter Postgres-only hand-managed schema objects OUT of autogen compare.

    Runs during compare_metadata, after reflection, and skips objects that exist in
    the DB but not in ``Base.metadata`` (and vice versa) so autogen doesn't emit
    drops for them:

    - ``search_tsv`` columns on ``user_findings``, ``project_memory``,
      ``session_context_embeddings`` — ``tsvector`` GENERATED columns created via
      hand-written ``op.execute()`` in the initial revision (not declared on the SA model,
      so autogen would otherwise want to drop them). pg2 (SOFT-1846) moved the per-sentence
      lexical source onto ``session_context_embeddings`` and dropped the old tags tsvector
      on ``session_contexts``.
    - ``idx_*_search_tsv`` GIN indexes over those columns — same reason.
    - ``embedding_vec`` ``vector(1536)`` column on ``session_context_embeddings``
      (SOFT-1843), the denormalized ``project_id`` scope column on
      ``session_context_embeddings``, the HNSW vector index, and the
      ``project_id`` B-tree index — pgvector objects created via hand-written
      ``op.execute()`` (not declared on the SA models, because ``pgvector`` is an
      optional dependency). Both the ``embedding_vec`` and ``project_id`` column
      filters are TABLE-SCOPED to ``session_context_embeddings`` — the only table that
      legitimately carries these hand-managed columns. Scoping (rather than a bare name
      match) keeps the filter from silently hiding real drift if the column were ever added
      to a table where it doesn't belong.
    """
    _ = reflected, compare_to  # unused; signature required by Alembic
    if type_ == "column" and name == "search_tsv":
        return False
    if type_ == "index" and name is not None and name.endswith("_search_tsv"):
        return False
    # Table-scoped: only the hand-managed pgvector column on session_context_embeddings.
    if (
        type_ == "column"
        and name == "embedding_vec"
        and getattr(object_, "table", None) is not None
        and object_.table.name == "session_context_embeddings"
    ):
        return False
    # Table-scoped: only the denormalized copy on session_context_embeddings.
    if (
        type_ == "column"
        and name == "project_id"
        and getattr(object_, "table", None) is not None
        and object_.table.name == "session_context_embeddings"
    ):
        return False
    if type_ == "index" and name in (
        "idx_session_context_embeddings_embedding_vec",
        "idx_session_context_embeddings_project_id",
    ):
        return False
    return True
