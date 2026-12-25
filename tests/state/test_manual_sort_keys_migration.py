"""Alembic revision d7e679558adf (``sessions.sort_key`` / ``projects.sort_key``) and the StateDB
sort-key store behind the desktop rail's persistent manual order.

No Postgres here: the revision's upgrade and downgrade EXECUTE against sqlite (both are plain
``ADD COLUMN`` / ``DROP COLUMN``), are rendered offline for Postgres, and the real chain run lives in
``test_migration_upgrade_pg.py`` (``SCIGENT_TEST_PG``). The store methods run on the sqlite StateDB
harness from ``ledger_support.py``.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.state.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "d7e679558adf"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_23_1200-{_REVISION_ID}_manual_sort_keys.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("manual_sort_keys_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- the revision --------------------------------------------------------------------------------


def test_revision_chains_after_drop_session_shares() -> None:
    # c4a9e1f7b2d3 (provider_neutral_model_checks) chains after it; the HEAD pin lives in
    # test_provider_neutral_model_checks_migration.py.
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "d1e5a7c9b2f4"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    assert ScriptDirectory.from_config(cfg).get_revision("c4a9e1f7b2d3").down_revision == _REVISION_ID


def _columns(conn: sa.Connection, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(conn).get_columns(table)}


def test_upgrade_then_downgrade_executes_and_round_trips() -> None:
    module = _load_revision()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        # The pre-revision shape of the two tables (only what the revision touches matters).
        conn.execute(sa.text("CREATE TABLE projects (id INTEGER PRIMARY KEY, user_id INTEGER, name VARCHAR)"))
        conn.execute(sa.text("CREATE TABLE sessions (id VARCHAR PRIMARY KEY, user_id INTEGER, project_id INTEGER)"))
        conn.execute(sa.text("INSERT INTO projects VALUES (1, 1, 'default')"))
        conn.execute(sa.text("INSERT INTO sessions VALUES ('s1', 1, 1)"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        for table in ("sessions", "projects"):
            col = _columns(conn, table)["sort_key"]
            assert col["nullable"] and isinstance(col["type"], sa.Float)
        # existing rows are unplaced (no backfill), and the column takes a fractional key
        assert conn.execute(sa.text("SELECT sort_key FROM sessions")).scalar_one() is None
        conn.execute(sa.text("UPDATE sessions SET sort_key = 1.5"))
        assert conn.execute(sa.text("SELECT sort_key FROM sessions")).scalar_one() == 1.5
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        assert "sort_key" not in _columns(conn, "sessions") and "sort_key" not in _columns(conn, "projects")
        assert conn.execute(sa.text("SELECT id FROM sessions")).scalar_one() == "s1"  # rows survive


def test_postgres_render_is_additive_and_its_downgrade_drops_only_the_sort_keys() -> None:
    module = _load_revision()

    def render(fn) -> list[str]:
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
        with Operations.context(context):
            fn()
        return [s.strip() for s in buffer.getvalue().split(";") if s.strip()]

    assert render(module.upgrade) == [
        "ALTER TABLE sessions ADD COLUMN sort_key FLOAT",
        "ALTER TABLE projects ADD COLUMN sort_key FLOAT",
    ]
    assert render(module.downgrade) == [
        "ALTER TABLE projects DROP COLUMN sort_key",
        "ALTER TABLE sessions DROP COLUMN sort_key",
    ]


def test_models_mirror_the_revision() -> None:
    for table in ("sessions", "projects"):
        col = Base.metadata.tables[table].columns["sort_key"]
        assert col.nullable and isinstance(col.type, sa.Float) and col.server_default is None


# ---- the StateDB store ---------------------------------------------------------------------------


def _db_with_two_users():
    db = make_sqlite_state_db()
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        # sqlite ignores the index's ``postgresql_where`` (one DEFAULT per user), leaving a plain
        # UNIQUE(user_id) that would allow one project per user; drop it for this fixture.
        conn.execute(sa.text("DROP INDEX uq_projects_one_default_per_user"))
        conn.execute(sa.text("INSERT INTO users(id, name) VALUES (2, 'other')"))
        conn.execute(sa.text("INSERT INTO projects(id, user_id, name, is_default) VALUES (2, 1, 'p2', 0)"))
        conn.execute(sa.text("INSERT INTO projects(id, user_id, name, is_default) VALUES (3, 1, 'p3', 0)"))
        conn.execute(sa.text("INSERT INTO projects(id, user_id, name, is_default) VALUES (9, 2, 'theirs', 1)"))
        conn.execute(sa.text("INSERT INTO sessions(id, user_id, project_id) VALUES ('foreign', 2, 9)"))
    for sid in ("a", "b", "c"):
        add_session(db, sid)
    return db


def test_session_sort_keys_round_trip_clear_and_ownership() -> None:
    db = _db_with_two_users()
    assert db.session_sort_keys(["a", "b", "c", "foreign", "missing"], 1) == {"a": None, "b": None, "c": None}
    assert db.set_session_sort_keys({"c": 0.0, "a": 1.0, "foreign": 0.0, "missing": 2.0}, 1) == 2
    assert db.session_sort_keys(["a", "b", "c"], 1) == {"a": 1.0, "b": None, "c": 0.0}
    assert db.session_sort_keys(["foreign"], 2) == {"foreign": None}  # another user's row is untouched
    assert db.set_session_sort_keys({"a": None}, 1) == 1
    assert db.session_sort_keys(["a"], 1) == {"a": None}
    assert db.session_sort_keys([], 1) == {}


def test_project_sort_keys_are_listed_and_ownership_scoped() -> None:
    db = _db_with_two_users()
    assert [(r["id"], r["sort_key"]) for r in db.list_projects(1)] == [(1, None), (2, None), (3, None)]
    assert db.set_project_sort_keys({3: 0.0, 2: 1.0, 9: 0.0}, 1) == 2
    # the listing stays oldest first (ordering is the facade's job); the keys ride along
    assert [(r["id"], r["sort_key"]) for r in db.list_projects(1)] == [(1, None), (2, 1.0), (3, 0.0)]
    assert [r["sort_key"] for r in db.list_projects(2)] == [None]
    assert db.set_project_sort_keys({2: None}, 1) == 1
    assert {r["id"]: r["sort_key"] for r in db.list_projects(1)}[2] is None


def test_project_session_sort_keys_reads_the_whole_owned_bucket_unplaced_first() -> None:
    db = _db_with_two_users()
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(sa.text("INSERT INTO sessions(id, user_id, project_id) VALUES ('d', 1, 2)"))
    db.set_session_sort_keys({"c": 1.0, "a": 0.0, "d": 0.0}, 1)
    # every member of project 1 (archived / old ones too: no recency window), placed ones by key
    assert db.project_session_sort_keys(1, 1) == [("b", None), ("a", 0.0), ("c", 1.0)]
    assert db.project_session_sort_keys(2, 1) == [("d", 0.0)]
    assert db.project_session_sort_keys(9, 1) == []  # another user's project reads as empty
    assert db.project_session_sort_keys(1, 2) == []


def _sqlite_delete_ready(db) -> None:  # type: ignore[no-untyped-def]
    """Let ``StateDB.delete_project``'s Postgres SQL run on the sqlite harness: ``FOR UPDATE`` is a
    row lock (a no-op here), GREATEST/LEAST get scalar shims, and the dependent tables exist."""
    engine = db._engine  # type: ignore[attr-defined]

    @sa.event.listens_for(engine, "before_cursor_execute", retval=True)
    def _strip_row_locks(_conn, _cursor, statement, params, _context, _many):  # type: ignore[no-untyped-def]
        return statement.replace(" FOR UPDATE", ""), params

    def _pick(fn):  # type: ignore[no-untyped-def]
        return lambda *xs: fn([x for x in xs if x is not None]) if any(x is not None for x in xs) else None

    raw = engine.raw_connection()  # StaticPool: one connection, so the functions stick
    try:
        raw.driver_connection.create_function("GREATEST", -1, _pick(max))
        raw.driver_connection.create_function("LEAST", -1, _pick(min))
    finally:
        raw.close()
    tables = ("skill_usage", "user_findings", "project_memory", "campaigns", "tool_result_cache", "user_prefs")
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[t] for t in tables])
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE session_context_embeddings (context_id INTEGER, project_id INTEGER)"))


def test_delete_project_unplaces_the_reparented_sessions_in_the_same_transaction() -> None:
    db = _db_with_two_users()
    _sqlite_delete_ready(db)
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(sa.text("UPDATE sessions SET project_id = 2 WHERE id IN ('a', 'b')"))
    db.set_session_sort_keys({"a": 0.0, "b": 1.0, "c": 0.0}, 1)
    assert db.delete_project(2, 1) is True
    # the old project's keys mean nothing in `default`: the moved rows are unplaced (listed on top),
    # and the default bucket's own placed row keeps its key
    assert db.project_session_sort_keys(1, 1) == [("a", None), ("b", None), ("c", 0.0)]
    assert db.session_sort_keys(["foreign"], 2) == {"foreign": None}


def test_move_session_to_project_clears_the_key_only_on_a_bucket_change() -> None:
    # The move is one Postgres ``UPDATE ... FROM ... RETURNING prior.*`` that sqlite cannot run (its
    # RETURNING may not name the FROM subquery), so pin the clause structurally.
    import inspect
    import re

    from scigent.state.db import StateDB

    source = inspect.getsource(StateDB.move_session_to_project)
    statement = re.search(r'"UPDATE sessions s SET (.*?)"\s*"FROM', source, re.S)
    assert statement is not None
    set_clause = re.sub(r'"\s*"', "", statement.group(1))
    assert "sort_key = CASE WHEN prior.project_id = :pid THEN s.sort_key ELSE NULL END" in set_clause
