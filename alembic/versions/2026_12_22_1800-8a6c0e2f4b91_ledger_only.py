"""ledger_only: drop memo / brief / report / story / artifact / awaken storage; ledger folding.

Revision ID: 8a6c0e2f4b91
Revises: 5b8e1d3c7a24
Create Date: 2026-12-22 18:00:00+00:00

The session ledger is the one durable research record (scigent/state/LEDGER_ONLY.md s1.1):

1. memo shares are deleted (their content no longer exists after step 2);
2. the memo, brief, report-receipt, story, session-artifact, awaken and memo-attachment tables are
   dropped, dependents first;
3. ``sessions`` loses the delegate brief pin, the workflow overlay phase and ``auto_mode``;
4. ``child_finished_events`` loses its brief-pin stamp;
5. ``session_shares`` becomes session-only (no kind / memo / brief / bundle columns) and gains a
   frozen ``ledger_snapshot`` JSONB;
6. ``session_ledger_nodes`` relabels ``source_kind='memo'`` rows to ``'turn'`` (nothing deleted),
   and gains folding: a ``group`` kind, ``file`` and ``fold`` source kinds, ``folded_into`` (a
   same-session composite FK) and ``title_pinned``.

Downgrade is irreversible (pre-release, no deployed databases; recreating the dropped tables by
hand is not worth it).

Cross-table foreign keys into the dropped set are dropped before any table (HARNESS_AUDIT ST-1):
``session_artifacts.fk_session_artifacts_latest_revision`` points at ``session_artifact_revisions``,
which is dropped first, and Postgres refuses ``DROP TABLE`` while another table's FK depends on it.
The original revision dropped tables in that order and ``alembic upgrade head`` failed on Postgres.
It was edited in place, not superseded: the failed upgrade ran in one transaction and rolled back,
so no database is stamped at or past this revision with the old body, and every statement here is
``IF EXISTS``-guarded so fresh databases are equally safe. Every other FK into the dropped set comes
from a table dropped earlier in ``_DROPPED_TABLES`` or is a self-reference (``research_memos``), and
the dropped ``sessions`` / ``child_finished_events`` / ``session_shares`` columns take their own
FKs with them; ``tests/state/test_ledger_only_migration.py`` pins that audit against
``3f9d2c7a1e60``. ``tests/state/test_migration_upgrade_pg.py`` executes this revision when
``SCIGENT_TEST_PG`` names a server.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "8a6c0e2f4b91"
down_revision: str | Sequence[str] | None = "5b8e1d3c7a24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_DROPPED_TABLES = (
    # dependents first
    "session_memo_attachments",
    "share_awakenings",
    "delegation_memo_returns",
    "memo_nudge_state",
    "memo_story_documents",
    "report_execution_receipts",
    "research_memo_steps",
    "research_memo_edit_events",
    "research_memos",
    "session_artifact_revisions",
    "session_artifacts",
    "research_brief_repair_audit",
    "research_briefs",
    "ungoverned_turns",
)

# Foreign keys that point INTO a dropped table from a table dropped later in _DROPPED_TABLES (or
# from a surviving table). Dropped by name before any DROP TABLE; never CASCADE, so a dependency
# missed here fails loudly instead of silently reaching a surviving table.
_CROSS_TABLE_FKS_INTO_DROPPED = (
    # session_artifacts -> session_artifact_revisions (3f9d2c7a1e60); the target is dropped first.
    ("session_artifacts", "fk_session_artifacts_latest_revision"),
)

_SESSION_SHARES_DROPPED_CHECKS = (
    "ck_session_shares_kind",
    "ck_session_shares_kind_shape",
    "ck_session_shares_memo_revision",
    "ck_session_shares_artifact_revision",
    "ck_session_shares_brief_pin_pair",
    "ck_session_shares_brief_schema_version",
    "ck_session_shares_memo_has_no_brief",
)

_SESSION_SHARES_DROPPED_COLUMNS = (
    "kind",
    "memo_id",
    "memo_revision",
    "artifact_revision",
    "brief_schema_version",
    "brief_content",
    "bundle_blob",
    "bundle_manifest",
)


def upgrade() -> None:
    # 1. memo shares have no content left once the memo tables go.
    op.execute("DELETE FROM session_shares WHERE kind = 'memo'")

    # 2. drop the removed storage: cross-table FKs into it first, then the tables, dependents first.
    for table, constraint in _CROSS_TABLE_FKS_INTO_DROPPED:
        op.execute(f"ALTER TABLE IF EXISTS {table} DROP CONSTRAINT IF EXISTS {constraint}")
    for table in _DROPPED_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")

    # 3. sessions: brief pin, workflow overlay, auto mode.
    op.execute("ALTER TABLE sessions DROP CONSTRAINT IF EXISTS ck_sessions_pinned_brief_content_sha256")
    op.execute("ALTER TABLE sessions DROP CONSTRAINT IF EXISTS ck_sessions_workflow_overlay_phase")
    for column in (
        "governing_brief_session_id",
        "pinned_revision",
        "pinned_brief_content_sha256",
        "workflow_overlay_phase",
        "auto_mode",
    ):
        op.drop_column("sessions", column)

    # 4. child_finished_events: the brief-pin stamp (no CHECK or index names these columns).
    op.drop_column("child_finished_events", "governing_brief_session_id")
    op.drop_column("child_finished_events", "pinned_revision")

    # 5. session_shares: session-only, plus the frozen ledger snapshot.
    for name in _SESSION_SHARES_DROPPED_CHECKS:
        op.execute(f"ALTER TABLE session_shares DROP CONSTRAINT IF EXISTS {name}")
    for column in _SESSION_SHARES_DROPPED_COLUMNS:
        op.drop_column("session_shares", column)
    op.add_column(
        "session_shares",
        sa.Column("ledger_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )

    # 6. session_ledger_nodes: relabel memo rows, then folding.
    op.execute("UPDATE session_ledger_nodes SET source_kind = 'turn' WHERE source_kind = 'memo'")
    op.drop_constraint("ck_session_ledger_nodes_source_kind", "session_ledger_nodes", type_="check")
    op.create_check_constraint(
        "ck_session_ledger_nodes_source_kind",
        "session_ledger_nodes",
        "source_kind IN ('turn', 'tool', 'delegation', 'user', 'file', 'fold')",
    )
    op.drop_constraint("ck_session_ledger_nodes_kind", "session_ledger_nodes", type_="check")
    op.create_check_constraint(
        "ck_session_ledger_nodes_kind",
        "session_ledger_nodes",
        "kind IN ('goal', 'question', 'decision', 'fact', 'result', 'artifact', 'note', 'group')",
    )
    op.add_column("session_ledger_nodes", sa.Column("folded_into", sa.String(), nullable=True))
    op.add_column(
        "session_ledger_nodes",
        sa.Column("title_pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_foreign_key(
        "fk_session_ledger_nodes_folded_into_same_session",
        "session_ledger_nodes",
        "session_ledger_nodes",
        ["session_id", "folded_into"],
        ["session_id", "node_id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_session_ledger_nodes_no_self_fold",
        "session_ledger_nodes",
        "folded_into IS NULL OR folded_into <> node_id",
    )
    op.create_index(
        "ix_session_ledger_nodes_session_folded",
        "session_ledger_nodes",
        ["session_id", "folded_into"],
    )


def downgrade() -> None:
    raise NotImplementedError("ledger_only is irreversible (pre-release)")
