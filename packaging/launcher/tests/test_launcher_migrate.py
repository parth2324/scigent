"""X6: the launcher is the single schema-upgrade owner; the core it starts verifies only."""

from __future__ import annotations

from pathlib import Path

from scigent_launcher import core
from scigent_launcher.paths import EXE, Layout


def _layout(tmp_path: Path, pg_bin: Path | None) -> Layout:
    return Layout(mode="bundle", root=tmp_path, python=tmp_path / "python", app_dir=tmp_path / "app", pg_bin=pg_bin)


def test_migrate_step_runs_the_backup_then_upgrade_entry(tmp_path: Path) -> None:
    argv = core.migrate_argv(_layout(tmp_path, tmp_path / "pgsql" / "bin"))
    assert argv[-3:] == ["-m", "scigent.state.backup", "upgrade"]
    assert "alembic" not in argv  # the bare alembic upgrade (no backup) is gone


def test_core_env_is_verify_only_and_pins_the_backup_tools(tmp_path: Path) -> None:
    layout = _layout(tmp_path, tmp_path / "pgsql" / "bin")
    env = core.child_env(layout, scigent_home=tmp_path / "home", pg_port=55999, password="p", db_name="d")
    assert env["SCIGENT_DB_MIGRATE_ON_INIT"] == "0"
    assert env["SCIGENT_DB_PG_DUMP"] == str(tmp_path / "pgsql" / "bin" / f"pg_dump{EXE}")
    assert env["SCIGENT_DB_BACKUP_DIR"] == str(tmp_path / "home" / "backups" / "db")


def test_without_a_postgres_bin_dir_pg_dump_resolves_on_path(tmp_path: Path) -> None:
    env = core.child_env(_layout(tmp_path, None), scigent_home=tmp_path / "home", pg_port=1, password="p", db_name="d")
    assert env["SCIGENT_DB_PG_DUMP"] == "pg_dump"


def test_inherited_backup_knobs_are_scrubbed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SCIGENT_DB_PG_DUMP", "C:/evil/pg_dump.exe")
    monkeypatch.setenv("SCIGENT_DB_BACKUP_DIR", "C:/evil")
    env = core.child_env(
        _layout(tmp_path, tmp_path / "bin"), scigent_home=tmp_path / "home", pg_port=1, password="p", db_name="d"
    )
    assert "evil" not in env["SCIGENT_DB_PG_DUMP"] and "evil" not in env["SCIGENT_DB_BACKUP_DIR"]
