"""Alembic revision 6a1c3e5b7d90 drops ``local_script_runs`` (the local script runner is gone)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "6a1c3e5b7d90"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_30_1200-{_REVISION_ID}_drop_local_script_runs.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("drop_local_script_runs_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_drop_session_write_root_and_is_the_single_head() -> None:
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "f2b8d4a6c0e3"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    assert ScriptDirectory.from_config(cfg).get_heads() == [_REVISION_ID]


def test_downgrade_restores_the_empty_table_and_upgrade_drops_it() -> None:
    module = _load_revision()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        inspector = sa.inspect(conn)
        assert "local_script_runs" in inspector.get_table_names()
        assert {i["name"] for i in inspector.get_indexes("local_script_runs")} == {
            "idx_local_script_runs_session",
            "idx_local_script_runs_delivery",
        }
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        assert "local_script_runs" not in sa.inspect(conn).get_table_names()
