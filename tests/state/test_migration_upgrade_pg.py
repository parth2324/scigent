"""Run the Alembic chain against a real Postgres (HARNESS_AUDIT ST-1).

Skipped unless ``SCIGENT_TEST_PG`` holds a ``postgresql+psycopg://`` URL for a server the test may
create and drop schemas in. Each test works in a fresh throwaway schema (never the configured
``scigent`` schema) and drops it afterwards.

Flow: upgrade to the last revision whose downgrade is implemented (``5b8e1d3c7a24``), downgrade to
base, then ``upgrade head`` (which runs the irreversible ``8a6c0e2f4b91`` and ``d1e5a7c9b2f4``),
then ``assert_schema_contract``. A downgrade past ``d1e5a7c9b2f4`` must refuse and keep the stamp;
the later ``d7e679558adf`` (manual sort keys) downgrades and re-upgrades cleanly.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from alembic import command
from scigent.state.schema_contract import assert_schema_contract

_ROOT = Path(__file__).resolve().parents[2]
_PG_URL = os.environ.get("SCIGENT_TEST_PG", "").strip()
_LAST_REVERSIBLE = "5b8e1d3c7a24"
_LAST_IRREVERSIBLE = "d1e5a7c9b2f4"  # drop session_shares; every later revision is reversible

pytestmark = pytest.mark.skipif(not _PG_URL, reason="SCIGENT_TEST_PG (a Postgres URL) is not set")


@pytest.fixture
def pg_schema(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sa.Engine, str]]:
    schema = f"scigent_mig_{uuid.uuid4().hex[:12]}"
    # env.py reads the version-table schema from ScigentConfig; point it at the throwaway schema.
    monkeypatch.setenv("SCIGENT_DB_SCHEMA", schema)
    engine = sa.create_engine(_PG_URL, future=True)

    @sa.event.listens_for(engine, "connect")
    def _pin_search_path(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}", public')
        dbapi_connection.commit()

    with engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    try:
        yield engine, schema
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def _alembic_config(engine: sa.Engine) -> Config:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    cfg.attributes["state_db_engine"] = engine
    return cfg


def _current(engine: sa.Engine, schema: str) -> set[str]:
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"version_table_schema": schema})
        return set(context.get_current_heads())


def test_upgrade_head_on_an_empty_schema_satisfies_the_schema_contract(pg_schema) -> None:
    engine, schema = pg_schema
    cfg = _alembic_config(engine)
    heads = set(ScriptDirectory.from_config(cfg).get_heads())

    command.upgrade(cfg, _LAST_REVERSIBLE)
    assert _current(engine, schema) == {_LAST_REVERSIBLE}
    command.downgrade(cfg, "base")
    assert _current(engine, schema) == set()

    command.upgrade(cfg, "head")
    assert _current(engine, schema) == heads
    with engine.connect() as connection:
        assert_schema_contract(connection, alembic_config=cfg, schema=schema)
        tables = set(sa.inspect(connection).get_table_names(schema=schema))
    assert "session_ledger_nodes" in tables
    assert not tables & {"session_artifacts", "session_artifact_revisions", "research_memos", "session_shares"}


def test_downgrade_past_the_last_irreversible_revision_is_refused_and_keeps_the_stamp(pg_schema) -> None:
    engine, schema = pg_schema
    cfg = _alembic_config(engine)
    command.upgrade(cfg, "head")
    # manual_sort_keys (d7e679558adf) is reversible: head -> d1e5a7c9b2f4 drops the sort keys.
    command.downgrade(cfg, _LAST_IRREVERSIBLE)
    assert _current(engine, schema) == {_LAST_IRREVERSIBLE}
    with engine.connect() as connection:
        inspector = sa.inspect(connection)
        for table in ("sessions", "projects"):
            assert "sort_key" not in {c["name"] for c in inspector.get_columns(table, schema=schema)}
    with pytest.raises(NotImplementedError):
        command.downgrade(cfg, "-1")
    assert _current(engine, schema) == {_LAST_IRREVERSIBLE}
    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert_schema_contract(connection, alembic_config=cfg, schema=schema)
