"""A sqlite-backed StateDB for the session-ledger tests (no Postgres in this dev env).

Builds only the tables the ledger store touches from ``Base.metadata`` (the same models the
Alembic revision mirrors) with ``PRAGMA foreign_keys=ON``, so the composite parent FK, the CHECK
constraints and the partial unique index fire for real. What this cannot prove — Postgres row locks
(``FOR UPDATE`` is a no-op on sqlite) and the migration executing — is covered structurally in
``test_session_ledger_schema.py``; a Postgres-backed run is still owed.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

from scigent.state.db import StateDB
from scigent.state.models import Base

LEDGER_TABLES = (
    "users",
    "projects",
    "session_contexts",
    "sessions",
    "messages",
    "session_messages",
    "session_ledger_nodes",
    "tool_audit",
    "reasoning_traces",
)


def make_sqlite_state_db() -> StateDB:
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @sa.event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn: Any, _record: Any) -> None:
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in LEDGER_TABLES])
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO users(id, name) VALUES (1, 'local')"))
        conn.execute(sa.text("INSERT INTO projects(id, user_id, name, is_default) VALUES (1, 1, 'default', 1)"))
    db = StateDB.__new__(StateDB)
    db._engine = engine  # type: ignore[attr-defined]
    return db


def add_session(db: StateDB, session_id: str, *, last_turn_id: int = 0) -> None:
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(
            sa.text("INSERT INTO sessions(id, user_id, project_id, last_turn_id) VALUES (:id, 1, 1, :turn)"),
            {"id": session_id, "turn": last_turn_id},
        )


def add_message(db: StateDB, session_id: str, *, role: str, turn_id: int, text: str) -> int:
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        message_id = conn.execute(
            sa.text(
                "INSERT INTO messages(turn_id, role, content, ingress_text) "
                "VALUES (:turn, :role, :content, :ingress) RETURNING id"
            ),
            {"turn": turn_id, "role": role, "content": text, "ingress": text if role == "user" else None},
        ).scalar_one()
        conn.execute(
            sa.text("INSERT INTO session_messages(message_id, session_id) VALUES (:mid, :sid)"),
            {"mid": message_id, "sid": session_id},
        )
    return int(message_id)


def add_tool_audit(db: StateDB, session_id: str, *, tool_name: str, turn_id: int, ok: bool = True) -> int:
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        return int(
            conn.execute(
                sa.text(
                    "INSERT INTO tool_audit(session_id, user_id, tool_name, success, effective_ok, turn_id) "
                    "VALUES (:sid, 1, :tool, :ok, :ok, :turn) RETURNING id"
                ),
                {"sid": session_id, "tool": tool_name, "ok": ok, "turn": turn_id},
            ).scalar_one()
        )
