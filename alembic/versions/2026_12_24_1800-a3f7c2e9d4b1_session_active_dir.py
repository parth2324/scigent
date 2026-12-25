"""session_active_dir: a session's active directory and its user-set write root (code-dev I3).

Revision ID: a3f7c2e9d4b1
Revises: c4a9e1f7b2d3
Create Date: 2026-12-24 18:00:00+00:00

Adds two nullable text columns to ``sessions`` (code-dev runtime plan, item I3; owner decisions Q1/Q2):

* ``active_dir``: the session's logical working directory (absolute, normalized, symlinks
  unresolved). ``cd`` moves it (``StateDB.set_session_active_dir``). NULL = not a code session.
* ``write_root``: the directory writes are pre-approved under. Set to the creation directory by
  default, changed only by the user (``StateDB.set_session_write_root``), inherited by children and
  only narrowing. NULL on a session without an active directory.

No depth column: the one delegation depth counter is ``delegate_runtime['delegation_depth']``, read
through ``scigent.delegation.depth.session_depth`` (owner decision X3, one source).

Purely additive and reversible: no backfill (every existing row is a non-code session) and no index
(both columns are read by primary key only). The downgrade drops both columns; nothing else is lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a3f7c2e9d4b1"
down_revision: str | Sequence[str] | None = "c4a9e1f7b2d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("active_dir", sa.Text(), nullable=True))
    op.add_column("sessions", sa.Column("write_root", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("sessions", "write_root")
    op.drop_column("sessions", "active_dir")
