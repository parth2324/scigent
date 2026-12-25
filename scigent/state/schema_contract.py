"""Runtime contract between Alembic's revision set and modeled PostgreSQL structure."""

from __future__ import annotations

from collections.abc import Iterable

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory

from scigent.state.models import Base

_ANCHOR_TABLES = frozenset({"session_ledger_nodes"})
_ANCHOR_COLUMNS = frozenset(
    {
        ("session_ledger_nodes", "folded_into"),
        ("sessions", "ledger_revision"),
    }
)


class SchemaContractError(RuntimeError):
    """The configured schema cannot safely serve the model registered by this checkout."""


def _render_columns(columns: Iterable[tuple[str, str]]) -> list[str]:
    return [f"{table}.{column}" for table, column in sorted(columns)]


def assert_schema_contract(
    connection: sa.Connection,
    *,
    alembic_config: Config,
    schema: str,
) -> None:
    """Refuse a stale stamp, under-imported registry, or modeled table/column omission.

    Parameters
    ----------
    connection
        Connection pinned to the configured schema.
    alembic_config
        This checkout's Alembic graph.
    schema
        Validated PostgreSQL schema identifier from :class:`scigent.config.ScigentConfig`.

    Notes
    -----
    A process may die before, during, or after this read-only check while holding no contract-owned
    lock. ``StateDB`` invokes it under the process-wide migration mutex: process death releases every
    database resource, while a surviving constructor re-runs the full check from authoritative
    catalog state before seeding or serving.
    """
    expected_heads = frozenset(ScriptDirectory.from_config(alembic_config).get_heads())
    context = MigrationContext.configure(connection, opts={"version_table_schema": schema})
    actual_heads = frozenset(context.get_current_heads())
    if not expected_heads or not actual_heads or actual_heads != expected_heads:
        raise SchemaContractError(
            "StateDB refuses to start: DB is not at Alembic head "
            f"for schema {schema!r} (expected heads={sorted(expected_heads)!r}, "
            f"actual heads={sorted(actual_heads)!r}). Run `alembic upgrade head` against this "
            "schema before starting the app; do not restamp it forward."
        )

    expected_tables = frozenset(table.name for table in Base.metadata.tables.values())
    expected_columns = frozenset(
        (table.name, column.name) for table in Base.metadata.tables.values() for column in table.columns
    )
    missing_anchor_tables = _ANCHOR_TABLES - expected_tables
    missing_anchor_columns = _ANCHOR_COLUMNS - expected_columns
    if missing_anchor_tables or missing_anchor_columns:
        raise SchemaContractError(
            "StateDB schema-contract registry is incomplete; refusing a vacuous structural pass "
            f"for schema {schema!r}: missing anchor tables={sorted(missing_anchor_tables)!r}, "
            f"missing anchor columns={_render_columns(missing_anchor_columns)!r}. "
            "Ensure every scigent.state.models declaration is imported before startup."
        )

    actual_tables = frozenset(
        str(row[0])
        for row in connection.execute(
            sa.text("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = :schema"),
            {"schema": schema},
        )
    )
    actual_columns = frozenset(
        (str(row[0]), str(row[1]))
        for row in connection.execute(
            sa.text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :schema"),
            {"schema": schema},
        )
    )
    missing_tables = expected_tables - actual_tables
    missing_columns = expected_columns - actual_columns
    if missing_tables or missing_columns:
        raise SchemaContractError(
            "StateDB refuses to start: the current Alembic stamp does not match modeled structure "
            f"for schema {schema!r} (expected heads={sorted(expected_heads)!r}, "
            f"actual heads={sorted(actual_heads)!r}); missing tables={sorted(missing_tables)!r}, "
            f"missing columns={_render_columns(missing_columns)!r}. A current stamp with missing "
            "objects requires the SOFT-3179 forward repair or manual investigation; do not restamp "
            "the schema backward."
        )
