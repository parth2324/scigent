"""X6: back up, then migrate, at startup; non-owners verify only (scigent/state/backup.py).

SQLite drives the real Alembic upgrade path through a two-revision script directory written to
``tmp_path``; the Postgres backup runs against a fake ``pg_dump`` runner (no server, no real dump).
"""

from __future__ import annotations

import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.config import Config as AlembicConfig

from alembic import command
from scigent.state import backup as bk
from scigent.state.schema_contract import SchemaContractError

_ENV_PY = """
from alembic import context

engine = context.config.attributes["state_db_engine"]
with engine.begin() as connection:
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()
"""

_REV = """
from alembic import op

revision = {rev!r}
down_revision = {down!r}
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE TABLE {table} (id INTEGER PRIMARY KEY)")


def downgrade():
    op.execute("DROP TABLE {table}")
"""


@pytest.fixture
def db(tmp_path: Path) -> tuple[sa.Engine, AlembicConfig]:
    scripts = tmp_path / "migrations"
    (scripts / "versions").mkdir(parents=True)
    (scripts / "env.py").write_text(_ENV_PY, encoding="utf-8")
    (scripts / "versions" / "r1.py").write_text(_REV.format(rev="r1", down=None, table="t1"), encoding="utf-8")
    (scripts / "versions" / "r2.py").write_text(_REV.format(rev="r2", down="r1", table="t2"), encoding="utf-8")
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'state.db').as_posix()}")
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(scripts))
    cfg.attributes["state_db_engine"] = engine
    yield engine, cfg
    engine.dispose()


def _heads(engine: sa.Engine) -> set[str]:
    with engine.connect() as conn:
        return {row[0] for row in conn.execute(sa.text("SELECT version_num FROM alembic_version"))}


def test_fresh_db_is_migrated_without_a_backup(db, tmp_path: Path) -> None:
    engine, cfg = db
    result = bk.upgrade_to_head(engine, cfg, owner=True, version_table_schema=None, backup_dir=tmp_path / "bk")
    assert result.upgraded and result.backup is None and result.status.fresh
    assert _heads(engine) == {"r2"}
    assert not (tmp_path / "bk").exists()


def test_owner_backs_up_before_applying_pending_migrations(db, tmp_path: Path) -> None:
    engine, cfg = db
    command.upgrade(cfg, "r1")
    order: list[str] = []

    def backup(url: sa.URL, backup_dir: Path, **kw: Any) -> Path:
        order.append("backup")
        return bk.backup_database(url, backup_dir, **kw)

    def upgrade(config: AlembicConfig, target: str) -> None:
        order.append("upgrade")
        command.upgrade(config, target)

    result = bk.upgrade_to_head(
        engine, cfg, owner=True, version_table_schema=None, backup_dir=tmp_path / "bk", backup=backup, upgrade=upgrade
    )
    assert order == ["backup", "upgrade"]
    assert result.upgraded and result.backup is not None and result.backup.parent == tmp_path / "bk"
    assert result.backup.name.startswith(bk.BACKUP_PREFIX) and result.backup.suffix == ".sqlite3"
    assert "from_r1" in result.backup.name
    assert _heads(engine) == {"r2"}
    # The backup is the pre-migration state: stamped r1, no t2.
    with sqlite3.connect(result.backup) as snap:
        assert snap.execute("SELECT version_num FROM alembic_version").fetchall() == [("r1",)]
        tables = {r[0] for r in snap.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "t1" in tables and "t2" not in tables


def test_non_owner_refuses_when_behind_and_touches_nothing(db, tmp_path: Path) -> None:
    engine, cfg = db
    command.upgrade(cfg, "r1")
    with pytest.raises(bk.MigrationsPendingError) as err:
        bk.upgrade_to_head(engine, cfg, owner=False, version_table_schema=None, backup_dir=tmp_path / "bk")
    assert isinstance(err.value, SchemaContractError)  # existing startup catchers still apply
    message = str(err.value)
    assert "behind" in message and "r1" in message and "r2" in message and "only verifies" in message
    assert _heads(engine) == {"r1"}
    assert not (tmp_path / "bk").exists()


def test_db_at_head_neither_backs_up_nor_upgrades(db, tmp_path: Path) -> None:
    engine, cfg = db
    command.upgrade(cfg, "head")

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not be called at head")

    for owner in (True, False):
        result = bk.upgrade_to_head(
            engine, cfg, owner=owner, version_table_schema=None, backup_dir=tmp_path, backup=boom, upgrade=boom
        )
        assert not result.upgraded and result.backup is None


def test_backup_failure_leaves_the_schema_untouched(db, tmp_path: Path) -> None:
    engine, cfg = db
    command.upgrade(cfg, "r1")

    def failing_backup(*_a: Any, **_k: Any) -> Path:
        raise bk.BackupError("disk full")

    with pytest.raises(bk.BackupError, match="disk full"):
        bk.upgrade_to_head(
            engine, cfg, owner=True, version_table_schema=None, backup_dir=tmp_path, backup=failing_backup
        )
    assert _heads(engine) == {"r1"}


def test_unknown_stamp_is_refused_as_ahead(db, tmp_path: Path) -> None:
    engine, cfg = db
    command.upgrade(cfg, "head")
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE alembic_version SET version_num = 'r9_from_a_newer_build'"))
    with pytest.raises(bk.SchemaAheadError, match="r9_from_a_newer_build"):
        bk.upgrade_to_head(engine, cfg, owner=True, version_table_schema=None, backup_dir=tmp_path)


def test_sqlite_backup_prunes_to_the_newest_five(tmp_path: Path) -> None:
    src = tmp_path / "s.db"
    with sqlite3.connect(src) as conn:
        conn.execute("CREATE TABLE x (v)")
    url = sa.make_url(f"sqlite:///{src.as_posix()}")
    out = tmp_path / "bk"
    out.mkdir()
    (out / "notes.txt").write_text("keep me", encoding="utf-8")  # not ours: never pruned
    start = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    made = [bk.backup_database(url, out, now=start + timedelta(minutes=i)) for i in range(7)]
    remaining = sorted(p.name for p in out.iterdir() if p.name.startswith(bk.BACKUP_PREFIX))
    assert remaining == sorted(p.name for p in made[-5:])
    assert (out / "notes.txt").exists()
    assert not list(out.glob(".*.partial"))


def test_sqlite_backup_refuses_a_memory_db(tmp_path: Path) -> None:
    with pytest.raises(bk.BackupError, match="not a file"):
        bk.backup_database(sa.make_url("sqlite://"), tmp_path)


def _pg_url() -> sa.URL:
    return sa.URL.create(
        "postgresql+psycopg", username="scigent", password="s3cret-pw", host="127.0.0.1", port=5433, database="app"
    )


def test_postgres_backup_runs_pg_dump_with_password_only_in_env(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def runner(argv: list[str], **kw: Any) -> SimpleNamespace:
        seen["argv"], seen["env"] = argv, kw["env"]
        out = next(a.split("=", 1)[1] for a in argv if a.startswith("--file="))
        Path(out).write_bytes(b"PGDMP")
        return SimpleNamespace(returncode=0, stderr="")

    tool = tmp_path / "pg_dump.exe"
    tool.write_bytes(b"")
    path = bk.backup_database(_pg_url(), tmp_path / "bk", pg_dump=tool, runner=runner, label="from_abc")
    assert path.is_file() and path.suffix == ".dump" and path.read_bytes() == b"PGDMP"
    argv = seen["argv"]
    assert argv[0] == str(tool) and "--format=custom" in argv and "--no-password" in argv
    assert {"--host=127.0.0.1", "--port=5433", "--username=scigent", "--dbname=app"} <= set(argv)
    assert not any("s3cret-pw" in a for a in argv)
    assert seen["env"]["PGPASSWORD"] == "s3cret-pw"


def test_postgres_backup_failure_is_scrubbed_and_leaves_no_file(tmp_path: Path) -> None:
    def runner(argv: list[str], **_kw: Any) -> SimpleNamespace:
        out = next(a.split("=", 1)[1] for a in argv if a.startswith("--file="))
        Path(out).write_bytes(b"partial")
        return SimpleNamespace(returncode=1, stderr="FATAL: password s3cret-pw rejected")

    tool = tmp_path / "pg_dump"
    tool.write_bytes(b"")
    with pytest.raises(bk.BackupError) as err:
        bk.backup_database(_pg_url(), tmp_path / "bk", pg_dump=tool, runner=runner)
    assert "s3cret-pw" not in str(err.value) and "exit 1" in str(err.value)
    assert list((tmp_path / "bk").iterdir()) == []


def test_postgres_backup_timeout_is_a_backup_error(tmp_path: Path) -> None:
    def runner(argv: list[str], **_kw: Any) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(argv, 1)

    tool = tmp_path / "pg_dump"
    tool.write_bytes(b"")
    with pytest.raises(bk.BackupError, match="could not run"):
        bk.backup_database(_pg_url(), tmp_path / "bk", pg_dump=tool, runner=runner)


def test_missing_pg_dump_refuses_with_guidance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCIGENT_DB_PG_DUMP", raising=False)
    monkeypatch.setattr(bk.shutil, "which", lambda _name: None)
    with pytest.raises(bk.BackupError, match="SCIGENT_DB_PG_DUMP"):
        bk.backup_database(_pg_url(), tmp_path / "bk")


def test_find_pg_dump_prefers_the_pinned_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = tmp_path / "bin" / "pg_dump.exe"
    tool.parent.mkdir()
    tool.write_bytes(b"")
    monkeypatch.setattr(bk.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "pg_dump" else None)
    assert bk.find_pg_dump({"SCIGENT_DB_PG_DUMP": str(tool)}) == tool
    # A pinned path that does not exist does NOT fall back to PATH.
    assert bk.find_pg_dump({"SCIGENT_DB_PG_DUMP": str(tmp_path / "nope" / "pg_dump")}) is None
    assert bk.find_pg_dump({"SCIGENT_DB_PG_DUMP": "pg_dump"}) == Path("/usr/bin/pg_dump")
    assert bk.find_pg_dump({}) == Path("/usr/bin/pg_dump")


def test_default_backup_dir(tmp_path: Path) -> None:
    assert bk.default_backup_dir({"SCIGENT_DB_BACKUP_DIR": str(tmp_path / "x")}) == tmp_path / "x"
    assert bk.default_backup_dir({"SCIGENT_HOME": str(tmp_path)}) == tmp_path / "backups" / "db"


def test_prune_rejects_keep_below_one(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        bk.prune_backups(tmp_path, keep=0)


def test_state_db_initialize_routes_through_upgrade_to_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """StateDB's startup uses the backup-then-upgrade path with ``db_migrate_on_init`` as the owner bit."""
    from scigent.state import db as db_mod

    calls: list[dict[str, Any]] = []
    order: list[str] = []

    def fake_upgrade(engine: Any, alembic_config: Any, **kw: Any) -> None:
        calls.append({"engine": engine, **kw})
        order.append("upgrade")

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def commit(self) -> None:
            return None

    engine = SimpleNamespace(connect=lambda: _Conn())
    monkeypatch.setattr(db_mod, "upgrade_to_head", fake_upgrade)
    monkeypatch.setattr(db_mod, "assert_schema_contract", lambda *_a, **_k: order.append("contract"))
    monkeypatch.setattr(db_mod.StateDB, "_seed_lookup_tables", staticmethod(lambda _c: order.append("seed")))
    monkeypatch.setattr(db_mod.StateDB, "_probe_pgvector", lambda _self: True)
    monkeypatch.setattr(db_mod.StateDB, "_alembic_config", lambda _self: object())

    monkeypatch.delenv("SCIGENT_DB_SCHEMA", raising=False)
    for raw, owner in (("1", True), ("0", False)):
        monkeypatch.setenv("SCIGENT_DB_MIGRATE_ON_INIT", raw)
        state = db_mod.StateDB.__new__(db_mod.StateDB)
        state._engine = engine
        state._initialize()
        assert calls[-1]["owner"] is owner and calls[-1]["engine"] is engine
        assert calls[-1]["version_table_schema"] == "scigent"
    assert order[:3] == ["upgrade", "contract", "seed"]


def test_launcher_entry_point_backs_up_and_upgrades(
    db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``python -m scigent.state.backup upgrade`` (the launcher's migrate step) is the owner path."""
    from scigent.state import db as db_mod
    from scigent.state import engine as engine_mod

    engine, cfg = db
    command.upgrade(cfg, "r1")
    monkeypatch.setattr(engine_mod, "make_engine", lambda _cfg: engine)
    monkeypatch.setattr(db_mod, "alembic_config_for", lambda _engine: cfg)
    monkeypatch.setattr(bk, "upgrade_to_head", _no_schema(bk.upgrade_to_head))
    monkeypatch.setenv("SCIGENT_DB_MIGRATE_ON_INIT", "0")  # the entry point is the owner regardless
    assert bk.main(["upgrade", "--backup-dir", str(tmp_path / "bk")]) == 0
    assert _heads(engine) == {"r2"}
    assert len(list((tmp_path / "bk").glob(f"{bk.BACKUP_PREFIX}*.sqlite3"))) == 1
    assert "migrated" in capsys.readouterr().out
    assert bk.main(["upgrade", "--backup-dir", str(tmp_path / "bk")]) == 0
    assert "already at" in capsys.readouterr().out


def _no_schema(fn: Any) -> Any:
    """SQLite has no schemas: drop the configured Postgres schema for the version table."""

    def wrapper(*a: Any, **kw: Any) -> Any:
        kw["version_table_schema"] = None
        return fn(*a, **kw)

    return wrapper
