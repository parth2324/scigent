"""child_finished_events.terminal_key exactly-once guard (plan §3.3.1 / task 4.7).

Revision ID: 7c1e4b9a0d52
Revises: 2243ce6f1597
Create Date: 2026-12-21 13:00:00+00:00

Adds nullable ``child_finished_events.terminal_key`` with a unique index. Only
``StateDB.finalize_deferred_delegate_outcome(outbox=...)`` writes it (= the child session id),
in the same transaction as the terminal CAS, so a finished fan-out child is published to its
parent at most once. Every existing writer leaves it NULL; NULLs never collide. Purely additive.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7c1e4b9a0d52"
down_revision: str | Sequence[str] | None = "2243ce6f1597"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("child_finished_events", sa.Column("terminal_key", sa.String(), nullable=True))
    op.create_index("uq_child_finished_terminal_key", "child_finished_events", ["terminal_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_child_finished_terminal_key", table_name="child_finished_events")
    op.drop_column("child_finished_events", "terminal_key")
