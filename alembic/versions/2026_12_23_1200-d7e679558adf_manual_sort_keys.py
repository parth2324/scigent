"""manual_sort_keys: persistent manual rail order for sessions and projects.

Revision ID: d7e679558adf
Revises: d1e5a7c9b2f4
Create Date: 2026-12-23 12:00:00+00:00

Adds a nullable sort_key (double precision) to sessions and to projects: the user's
drag-and-drop position in the desktop rail, so a manual order survives restarts. A session's key is
only comparable inside its own project bucket; NULL means "never placed" and lists after every
placed row in the natural order (sessions newest first, projects oldest first). Display-only: no
reader keys behaviour on either column, so no index and no backfill (every existing row is
unplaced, which is exactly the pre-revision order).

Purely additive and reversible: the downgrade drops both columns (the manual order is lost, nothing
else is).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7e679558adf"
down_revision: str | Sequence[str] | None = "d1e5a7c9b2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("sort_key", sa.Float(), nullable=True))
    op.add_column("projects", sa.Column("sort_key", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "sort_key")
    op.drop_column("sessions", "sort_key")
