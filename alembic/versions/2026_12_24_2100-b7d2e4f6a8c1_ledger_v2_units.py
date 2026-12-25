"""ledger_v2_units: contract units and verdicts in the session ledger (ledger v2, B1).

Revision ID: b7d2e4f6a8c1
Revises: a3f7c2e9d4b1
Create Date: 2026-12-24 21:00:00+00:00

No new table: contract units reuse ``session_ledger_nodes`` (docs/plans/LEDGER_V2_PLAN.md s3.1).
This revision widens the two vocabulary CHECKs:

* ``ck_session_ledger_nodes_kind`` gains ``contract``, ``criteria``, ``criterion``, ``sub_result``,
  ``update``, ``issue``, ``verdict`` and ``unit``;
* ``ck_session_ledger_nodes_source_kind`` gains ``envelope`` (structured reply envelopes) and
  ``check`` (contract-check verdicts).

Both CHECK bodies are frozen literals here (never derived from the live Python vocabularies), so
this revision means the same thing forever; ``tests/state/test_session_ledger_schema.py`` pins that
they agree with ``scigent.state.session_ledger`` today.

Downgrade: the rows the old CHECKs would refuse are deleted (any new kind, and any row sourced from
an envelope or a check). Both same-session FKs (``parent_id`` and ``folded_into``) are ``ON DELETE
CASCADE``, so a surviving row that points at a deleted row (an artifact parented under a contract,
a node folded into a unit) is detached first (pointer set to NULL) rather than cascade-deleted.
Then the old CHECKs are restored.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b7d2e4f6a8c1"
down_revision: str | Sequence[str] | None = "a3f7c2e9d4b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "session_ledger_nodes"

_KIND_CHECK = (
    "kind IN ('goal', 'question', 'decision', 'fact', 'result', 'artifact', 'note', 'group', "
    "'contract', 'criteria', 'criterion', 'sub_result', 'update', 'issue', 'verdict', 'unit')"
)
_SOURCE_KIND_CHECK = "source_kind IN ('turn', 'tool', 'delegation', 'user', 'file', 'fold', 'envelope', 'check')"

_OLD_KIND_CHECK = "kind IN ('goal', 'question', 'decision', 'fact', 'result', 'artifact', 'note', 'group')"
_OLD_SOURCE_KIND_CHECK = "source_kind IN ('turn', 'tool', 'delegation', 'user', 'file', 'fold')"


def _new_rows(alias: str) -> str:
    """The rows the old CHECKs refuse, as a predicate over ``alias``."""
    return (
        f"({alias}.kind IN ('contract', 'criteria', 'criterion', 'sub_result', 'update', 'issue', "
        f"'verdict', 'unit') OR {alias}.source_kind IN ('envelope', 'check'))"
    )


def _replace_checks(kind_check: str, source_kind_check: str) -> None:
    op.drop_constraint("ck_session_ledger_nodes_kind", _TABLE, type_="check")
    op.create_check_constraint("ck_session_ledger_nodes_kind", _TABLE, kind_check)
    op.drop_constraint("ck_session_ledger_nodes_source_kind", _TABLE, type_="check")
    op.create_check_constraint("ck_session_ledger_nodes_source_kind", _TABLE, source_kind_check)


def upgrade() -> None:
    _replace_checks(_KIND_CHECK, _SOURCE_KIND_CHECK)


def downgrade() -> None:
    for column in ("folded_into", "parent_id"):
        op.execute(
            f"UPDATE {_TABLE} SET {column} = NULL "
            f"WHERE NOT {_new_rows(_TABLE)} AND EXISTS (SELECT 1 FROM {_TABLE} d "
            f"WHERE d.session_id = {_TABLE}.session_id AND d.node_id = {_TABLE}.{column} AND {_new_rows('d')})"
        )
    op.execute(f"DELETE FROM {_TABLE} WHERE {_new_rows(_TABLE)}")
    _replace_checks(_OLD_KIND_CHECK, _OLD_SOURCE_KIND_CHECK)
