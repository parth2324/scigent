"""session_ledger_nodes: the always-present session ledger (scigent/state/SESSION_LEDGER.md s1).

Revision ID: 5b8e1d3c7a24
Revises: 9d4e2f6a7b13
Create Date: 2026-12-22 09:00:00+00:00

Replaces the memo-attached ledger. Drops ``research_memo_ledger_artifacts`` then
``research_memo_ledger_entries`` (no production data exists), creates ``session_ledger_nodes``
(one downward graph per session: composite same-session parent FK set only at insert, a partial
unique ``(session_id, source_kind, source_ref)`` idempotency key), and adds
``sessions.ledger_revision`` (server default 0), which makes every sessions row carry a ledger by
construction. ``research_memos.mode`` ('ledger'|'workflow') is memo naming only and is unchanged.

Downgrade removes the new objects and recreates the two memo-ledger tables EMPTY, with the exact
DDL of the initial schema (``3f9d2c7a1e60``), so the schema after a downgrade matches what the code
at ``9d4e2f6a7b13`` expects. Their rows are not restored (no production data existed; the upgrade
dropped them), so a downgrade is schema-reversible but not data-reversible.

Verification: the round trip upgrade -> downgrade -> upgrade has NOT yet been executed against a
real Postgres in this dev environment (no server available); the sqlite harness
(tests/state/ledger_support.py) proves the ORM mirror only. Owed before release.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "5b8e1d3c7a24"
down_revision: str | Sequence[str] | None = "9d4e2f6a7b13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("research_memo_ledger_artifacts")
    op.drop_table("research_memo_ledger_entries")

    op.add_column(
        "sessions",
        sa.Column("ledger_revision", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
    )

    op.create_table(
        "session_ledger_nodes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("node_id", sa.String(), nullable=False),
        sa.Column("parent_id", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("status", sa.String(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("superseded_by", sa.String(), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("detail", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("source_kind", sa.String(), nullable=False),
        sa.Column("source_ref", sa.String(), nullable=True),
        sa.Column("anchor_turn_id", sa.Integer(), nullable=True),
        sa.Column("anchor_message_id", sa.BigInteger(), nullable=True),
        sa.Column("anchor_message_uuid", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "kind IN ('goal', 'question', 'decision', 'fact', 'result', 'artifact', 'note')",
            name="ck_session_ledger_nodes_kind",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'resolved', 'superseded')",
            name="ck_session_ledger_nodes_status",
        ),
        sa.CheckConstraint(
            "source_kind IN ('turn', 'tool', 'delegation', 'user', 'memo')",
            name="ck_session_ledger_nodes_source_kind",
        ),
        sa.CheckConstraint("length(node_id) = 10", name="ck_session_ledger_nodes_node_id"),
        sa.CheckConstraint("length(title) BETWEEN 1 AND 200", name="ck_session_ledger_nodes_title"),
        sa.CheckConstraint("length(detail) <= 8000", name="ck_session_ledger_nodes_detail"),
        sa.CheckConstraint(
            "source_ref IS NULL OR length(source_ref) BETWEEN 1 AND 256",
            name="ck_session_ledger_nodes_source_ref",
        ),
        sa.CheckConstraint(
            "superseded_by IS NULL OR (status = 'superseded' AND superseded_by <> node_id)",
            name="ck_session_ledger_nodes_superseded_by",
        ),
        sa.CheckConstraint(
            "parent_id IS NULL OR parent_id <> node_id",
            name="ck_session_ledger_nodes_no_self_parent",
        ),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", "node_id", name="uq_session_ledger_nodes_session_node"),
        sa.ForeignKeyConstraint(
            ["session_id", "parent_id"],
            ["session_ledger_nodes.session_id", "session_ledger_nodes.node_id"],
            name="fk_session_ledger_nodes_parent_same_session",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_session_ledger_nodes_session_id_id", "session_ledger_nodes", ["session_id", "id"])
    op.create_index("ix_session_ledger_nodes_session_parent", "session_ledger_nodes", ["session_id", "parent_id"])
    op.create_index(
        "uq_session_ledger_nodes_source",
        "session_ledger_nodes",
        ["session_id", "source_kind", "source_ref"],
        unique=True,
        postgresql_where=sa.text("source_ref IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_session_ledger_nodes_source", table_name="session_ledger_nodes")
    op.drop_index("ix_session_ledger_nodes_session_parent", table_name="session_ledger_nodes")
    op.drop_index("ix_session_ledger_nodes_session_id_id", table_name="session_ledger_nodes")
    op.drop_table("session_ledger_nodes")
    op.drop_column("sessions", "ledger_revision")

    # The memo-attached ledger tables, recreated EMPTY with the initial schema's exact DDL.
    op.create_table(
        'research_memo_ledger_entries',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('entry_id', sa.String(), nullable=False),
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('source_kind', sa.String(), nullable=False),
        sa.Column('source_id', sa.String(), nullable=True),
        sa.Column('summary', sa.String(), nullable=False),
        sa.Column('recorded_at', sa.String(), nullable=False),
        sa.Column('note_kind', sa.String(), nullable=True),
        sa.Column('evidence_class', sa.String(), nullable=True),
        sa.Column('supersedes_entry_id', sa.String(), nullable=True),
        sa.CheckConstraint("kind IN ('ask', 'done', 'capture', 'note')", name='ck_research_memo_ledger_kind'),
        sa.CheckConstraint("source_kind IN ('message', 'tool_audit', 'delegation', 'artifact', 'stored_read', 'host')", name='ck_research_memo_ledger_source_kind'),
        sa.CheckConstraint('octet_length(summary) BETWEEN 1 AND 2000', name='ck_research_memo_ledger_summary_bytes'),
        sa.CheckConstraint('source_id IS NULL OR octet_length(source_id) BETWEEN 1 AND 512', name='ck_research_memo_ledger_source_id_bytes'),
        sa.CheckConstraint("(source_kind = 'host' AND kind = 'note' AND source_id IS NULL AND note_kind IN ('noted', 'established') AND ((note_kind = 'established' AND evidence_class IN ('descriptive_atlas_signal', 'cross_context_corroboration', 'mechanistic_support', 'independent_experimental_validation', 'unresolved')) OR (note_kind = 'noted' AND evidence_class IS NULL))) OR (source_kind <> 'host' AND kind <> 'note' AND source_id IS NOT NULL AND note_kind IS NULL AND evidence_class IS NULL AND supersedes_entry_id IS NULL)", name='ck_research_memo_ledger_authorship_shape'),
        sa.CheckConstraint('supersedes_entry_id IS NULL OR supersedes_entry_id <> entry_id', name='ck_research_memo_ledger_no_self_supersede'),
        sa.UniqueConstraint('memo_id', 'entry_id', name='uq_research_memo_ledger_memo_entry'),
        sa.ForeignKeyConstraint(['memo_id', 'supersedes_entry_id'], ['research_memo_ledger_entries.memo_id', 'research_memo_ledger_entries.entry_id'], name='fk_research_memo_ledger_supersedes_same_memo', ondelete='CASCADE'),
    )
    op.create_index('ix_research_memo_ledger_memo_id_id', 'research_memo_ledger_entries', ['memo_id', 'id'])
    op.create_index('uq_research_memo_ledger_machine_source', 'research_memo_ledger_entries', ['memo_id', 'source_kind', 'source_id'], unique=True, postgresql_where=sa.text("source_kind <> 'host'"))
    op.create_index('uq_research_memo_ledger_superseded_once', 'research_memo_ledger_entries', ['memo_id', 'supersedes_entry_id'], unique=True, postgresql_where=sa.text('supersedes_entry_id IS NOT NULL'))
    op.create_table(
        'research_memo_ledger_artifacts',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('memo_id', sa.String(), nullable=False),
        sa.Column('entry_id', sa.String(), nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        sa.Column('label', sa.String(), nullable=False),
        sa.Column('path', sa.String(), nullable=False),
        sa.Column('recorded_at', sa.String(), nullable=False),
        sa.CheckConstraint('ordinal BETWEEN 1 AND 4', name='ck_research_memo_ledger_artifact_ordinal'),
        sa.CheckConstraint('octet_length(label) BETWEEN 1 AND 200', name='ck_research_memo_ledger_artifact_label_bytes'),
        sa.CheckConstraint('octet_length(path) BETWEEN 1 AND 4096', name='ck_research_memo_ledger_artifact_path_bytes'),
        sa.UniqueConstraint('memo_id', 'entry_id', 'ordinal', name='uq_research_memo_ledger_artifact_entry_ordinal'),
        sa.ForeignKeyConstraint(['memo_id', 'entry_id'], ['research_memo_ledger_entries.memo_id', 'research_memo_ledger_entries.entry_id'], name='fk_research_memo_ledger_artifact_entry', ondelete='CASCADE'),
    )
    op.create_index('ix_research_memo_ledger_artifact_memo_entry', 'research_memo_ledger_artifacts', ['memo_id', 'entry_id'])
