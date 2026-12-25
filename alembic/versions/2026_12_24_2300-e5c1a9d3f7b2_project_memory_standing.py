"""project_memory_standing: a pin flag and a reinforcement count on project facts.

Revision ID: e5c1a9d3f7b2
Revises: b7d2e4f6a8c1
Create Date: 2026-12-24 23:00:00+00:00

The system prompt's memory layer (L5) is filled from ``project_memory`` and selects by standing
(docs/plans/DECISIONS_2026-12-24.md, "No wrap-up; project memory in the prompt"). Two columns:

* ``pinned``: set and cleared through the memory API (``StateDB.set_project_memory_pinned``).
  Every pinned fact is selected first.
* ``reinforcement_count``: how often the memory API superseded the fact or re-confirmed it (an add
  whose content matches an existing fact). Ranks the unpinned facts ahead of plain recency.

Purely additive and reversible: both columns are NOT NULL with a server default, so existing rows
read as unpinned and never reinforced. No index: L5 reads a user's partition through
``idx_project_memory_partition`` and sorts at most a few hundred rows. The downgrade drops both
columns; the pin and the counts are lost, nothing else is.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e5c1a9d3f7b2"
down_revision: str | Sequence[str] | None = "b7d2e4f6a8c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project_memory",
        sa.Column("pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "project_memory",
        sa.Column("reinforcement_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("project_memory", "reinforcement_count")
    op.drop_column("project_memory", "pinned")
