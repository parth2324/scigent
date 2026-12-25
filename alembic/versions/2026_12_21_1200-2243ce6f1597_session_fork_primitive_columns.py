"""Session fork primitive columns (plan §3.0).

Revision ID: 2243ce6f1597
Revises: 3f9d2c7a1e60
Create Date: 2026-12-21 12:00:00+00:00

Adds three nullable columns to ``sessions`` for ``scigent.sessions.fork`` (written only by
``StateDB.create_fork_session``):

- ``fork_mode`` — the policy a fork row was minted under (``branch`` | ``delegation`` |
  ``context`` | ``recovery``); valid only on ``spawn_kind = 'fork'`` rows;
- ``forked_at_message_uuid`` — the CLI transcript uuid the fork was cut at;
- ``fork_state`` — JSON policy record (child/background stubs, read-only memo/brief refs,
  dropped pending ask_user).

The fork's source is NOT a new column: it is ``parent_session_id`` on the ``spawn_kind = 'fork'``
row. Purely additive; existing rows read NULL (a legacy ``/fork`` or a non-fork row).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "2243ce6f1597"
down_revision: str | Sequence[str] | None = "3f9d2c7a1e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("fork_mode", sa.String(), nullable=True))
    op.add_column("sessions", sa.Column("forked_at_message_uuid", sa.String(), nullable=True))
    op.add_column("sessions", sa.Column("fork_state", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_sessions_fork_mode",
        "sessions",
        "fork_mode IS NULL OR (fork_mode IN ('branch', 'delegation', 'context', 'recovery') "
        "AND spawn_kind = 'fork')",
    )
    op.create_check_constraint(
        "ck_sessions_fork_fields_need_mode",
        "sessions",
        "(forked_at_message_uuid IS NULL AND fork_state IS NULL) OR fork_mode IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint("ck_sessions_fork_fields_need_mode", "sessions", type_="check")
    op.drop_constraint("ck_sessions_fork_mode", "sessions", type_="check")
    op.drop_column("sessions", "fork_state")
    op.drop_column("sessions", "forked_at_message_uuid")
    op.drop_column("sessions", "fork_mode")
