"""Alembic revision f2b8d4a6c0e3 drops ``sessions.write_root`` (the session reach has no user-set root)."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "f2b8d4a6c0e3"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_29_1200-{_REVISION_ID}_drop_session_write_root.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("drop_session_write_root_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_project_memory_standing_and_is_the_single_head() -> None:
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "e5c1a9d3f7b2"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    assert ScriptDirectory.from_config(cfg).get_heads() == [_REVISION_ID]


def test_upgrade_drops_the_column_and_downgrade_restores_it_empty() -> None:
    module = _load_revision()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE sessions (id VARCHAR PRIMARY KEY, active_dir TEXT, write_root TEXT)"))
        conn.execute(sa.text("INSERT INTO sessions VALUES ('s1', '/repo', '/repo')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        assert "write_root" not in {c["name"] for c in sa.inspect(conn).get_columns("sessions")}
        assert conn.execute(sa.text("SELECT id, active_dir FROM sessions")).one() == ("s1", "/repo")
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        assert conn.execute(sa.text("SELECT write_root FROM sessions")).scalar_one() is None


def test_postgres_render() -> None:
    module = _load_revision()

    def render(fn) -> list[str]:
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
        with Operations.context(context):
            fn()
        return [s.strip() for s in buffer.getvalue().split(";") if s.strip()]

    assert render(module.upgrade) == ["ALTER TABLE sessions DROP COLUMN write_root"]
    assert render(module.downgrade) == ["ALTER TABLE sessions ADD COLUMN write_root TEXT"]
