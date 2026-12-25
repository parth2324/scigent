"""worker_processes: persistent CLI process registry (wave 2, plan §3.1 / WAVE2_INTERFACES.md §3.3).

Revision ID: 9d4e2f6a7b13
Revises: 7c1e4b9a0d52
Create Date: 2026-12-21 14:00:00+00:00

The ONE wave-2 revision. Adds ``worker_processes`` (``StateDB.record_worker_process`` /
``update_worker_process`` / ``live_worker_processes``): one row per persistent host ``LiveSession``
(``kind='host'``) or fan-out process B (``kind='fanout'``), so boot reconcile can kill processes a
dead server generation left behind. Written only when ``SCIGENT_PERSISTENT_SESSIONS`` or
``SCIGENT_FANOUT_MODE`` is on. Purely additive; no existing table changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "9d4e2f6a7b13"
down_revision: str | Sequence[str] | None = "7c1e4b9a0d52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "worker_processes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("sdk_session_id", sa.String(), nullable=True),
        sa.Column("pid", sa.BigInteger(), nullable=False),
        sa.Column("create_time", sa.Float(), nullable=False),
        sa.Column("owner_generation", sa.String(), nullable=False),
        sa.Column("state", sa.String(), server_default=sa.text("'live'"), nullable=False),
        sa.Column("started_at", sa.String(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.String(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_worker_processes_state_generation", "worker_processes", ["state", "owner_generation"], unique=False
    )


def downgrade() -> None:
    op.drop_index("idx_worker_processes_state_generation", table_name="worker_processes")
    op.drop_table("worker_processes")
