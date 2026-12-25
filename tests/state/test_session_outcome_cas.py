"""DL-3: ``StateDB.set_session_outcome`` / ``set_session_status`` never move a TERMINAL row.

A background child the rail reaped as ``timeout`` keeps running until its stop lands; its late
``completed`` (or the ``interrupted`` its torn-down run stamps) must not overwrite the reap. Runs on the
sqlite harness in ``state/ledger_support.py``; the SQL is portable (no Postgres-only syntax).
"""

from __future__ import annotations

import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db


def _row(db, session_id: str) -> dict:
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        return dict(
            conn.execute(
                sa.text("SELECT status, exit_reason, ended_at FROM sessions WHERE id = :id"), {"id": session_id}
            )
            .mappings()
            .one()
        )


def test_first_terminal_outcome_wins() -> None:
    db = make_sqlite_state_db()
    add_session(db, "c1")

    assert db.set_session_outcome("c1", status="timeout", exit_reason="child_timeout") is True
    assert db.set_session_outcome("c1", status="completed", exit_reason="completed") is False

    row = _row(db, "c1")
    assert (row["status"], row["exit_reason"]) == ("timeout", "child_timeout")
    assert row["ended_at"]


def test_nonterminal_rows_still_take_an_outcome() -> None:
    db = make_sqlite_state_db()
    for sid, status in (
        ("fresh", None),
        ("active", "active"),
        ("intr", "interrupted"),
        ("park", "awaiting_background"),
    ):
        add_session(db, sid)
        if status is not None:
            assert db.set_session_status(sid, status) is True
        assert db.set_session_outcome(sid, status="completed", exit_reason="completed") is True
        assert _row(db, sid)["status"] == "completed"


def test_status_setter_cannot_reopen_a_terminal_row() -> None:
    db = make_sqlite_state_db()
    add_session(db, "c2")
    db.set_session_outcome("c2", status="timeout", exit_reason="child_timeout")

    assert db.set_session_status("c2", "interrupted") is False
    assert _row(db, "c2")["status"] == "timeout"
