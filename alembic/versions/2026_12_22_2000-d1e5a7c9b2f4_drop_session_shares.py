"""drop_session_shares: hosted share links are gone; share is a static HTML export only.

Revision ID: d1e5a7c9b2f4
Revises: 8a6c0e2f4b91
Create Date: 2026-12-22 20:00:00+00:00

The web platform (and with it every hosted share-link route: publish, list, revoke, redeem and the
token-gated reads) was removed (docs/WEB_REMOVAL.md). A share is now only the static export built
by ``scigent/share/export.py``, which freezes its tree with ``StateDB.freeze_share_pin`` inside one
transaction and reads and writes no share row. ``session_shares`` therefore has no writer and no
reader, so it is dropped; its index, check constraints and the ``root_session_id`` foreign key go
with it.

Downgrade is irreversible (pre-release, same policy as 8a6c0e2f4b91): the rows were capability
grants for links that no longer resolve, so there is nothing worth recreating.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d1e5a7c9b2f4"
down_revision: str | Sequence[str] | None = "8a6c0e2f4b91"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS session_shares")


def downgrade() -> None:
    raise NotImplementedError(
        "d1e5a7c9b2f4 is irreversible: hosted share links were removed and session_shares is not recreated"
    )
