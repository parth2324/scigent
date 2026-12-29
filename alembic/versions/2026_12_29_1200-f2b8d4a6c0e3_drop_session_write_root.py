"""drop_session_write_root: a session's reach no longer has a user-set write root.

Revision ID: f2b8d4a6c0e3
Revises: e5c1a9d3f7b2
Create Date: 2026-12-29 12:00:00+00:00

Writable is now the session's scratchpad, its active directory and the user's read-write access
contracts (``scigent.permissions.access``), so ``sessions.write_root`` has no reader. The downgrade
restores the nullable column empty; the stored roots are lost, nothing else is.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f2b8d4a6c0e3"
down_revision: str | Sequence[str] | None = "e5c1a9d3f7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("sessions", "write_root")


def downgrade() -> None:
    op.add_column("sessions", sa.Column("write_root", sa.Text(), nullable=True))
