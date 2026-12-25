"""Alembic revision e5c1a9d3f7b2 (``project_memory.pinned`` / ``project_memory.reinforcement_count``):
the standing the L5 prompt layer selects project facts by.

No Postgres here: the revision's upgrade and downgrade EXECUTE against sqlite (plain ``ADD COLUMN`` /
``DROP COLUMN``), are rendered offline for Postgres, and the real chain run lives in
``test_migration_upgrade_pg.py`` (``SCIGENT_TEST_PG``).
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

from scigent.state.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "e5c1a9d3f7b2"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_24_2300-{_REVISION_ID}_project_memory_standing.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("project_memory_standing_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_ledger_v2_and_is_the_single_head() -> None:
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "b7d2e4f6a8c1"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    assert ScriptDirectory.from_config(cfg).get_heads() == [_REVISION_ID]
    head_bytes = (_ROOT / "alembic" / "HEAD").read_bytes()
    assert b"\r" not in head_bytes
    lines = [line.strip() for line in head_bytes.decode().splitlines() if line.strip() and not line.startswith("#")]
    assert lines == [_REVISION_ID]


def _columns(conn: sa.Connection) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(conn).get_columns("project_memory")}


def test_upgrade_then_downgrade_executes_and_round_trips() -> None:
    module = _load_revision()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        # The pre-revision shape (only what the revision touches matters).
        conn.execute(sa.text("CREATE TABLE project_memory (id INTEGER PRIMARY KEY, content VARCHAR NOT NULL)"))
        conn.execute(sa.text("INSERT INTO project_memory VALUES (1, 'uses polars')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        cols = _columns(conn)
        assert not cols["pinned"]["nullable"] and isinstance(cols["pinned"]["type"], sa.Boolean)
        assert not cols["reinforcement_count"]["nullable"] and isinstance(
            cols["reinforcement_count"]["type"], sa.Integer
        )
        # an existing fact reads as unpinned and never reinforced
        assert conn.execute(sa.text("SELECT pinned, reinforcement_count FROM project_memory")).one() == (0, 0)
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        cols = _columns(conn)
        assert "pinned" not in cols and "reinforcement_count" not in cols
        assert conn.execute(sa.text("SELECT content FROM project_memory")).scalar_one() == "uses polars"


def test_postgres_render_is_additive_and_its_downgrade_drops_only_the_two_columns() -> None:
    module = _load_revision()

    def render(fn) -> list[str]:
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
        with Operations.context(context):
            fn()
        return [s.strip() for s in buffer.getvalue().split(";") if s.strip()]

    assert render(module.upgrade) == [
        "ALTER TABLE project_memory ADD COLUMN pinned BOOLEAN DEFAULT false NOT NULL",
        "ALTER TABLE project_memory ADD COLUMN reinforcement_count INTEGER DEFAULT 0 NOT NULL",
    ]
    assert render(module.downgrade) == [
        "ALTER TABLE project_memory DROP COLUMN reinforcement_count",
        "ALTER TABLE project_memory DROP COLUMN pinned",
    ]


def test_models_mirror_the_revision() -> None:
    table = Base.metadata.tables["project_memory"]
    pinned, count = table.columns["pinned"], table.columns["reinforcement_count"]
    assert not pinned.nullable and isinstance(pinned.type, sa.Boolean)
    assert str(pinned.server_default.arg) == "false"
    assert not count.nullable and isinstance(count.type, sa.Integer)
    assert str(count.server_default.arg) == "0"
