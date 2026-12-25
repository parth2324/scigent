"""Back up the state DB, then apply pending Alembic migrations (X6).

One process owns the upgrade step: the process that starts the app/core. In the packaged app that is
the launcher's migrate child (``python -m scigent.state.backup upgrade``); in a dev checkout it is the
``StateDB`` constructor of a process whose config says ``db_migrate_on_init``. Every other process
verifies only and refuses to start when the DB is behind (:class:`MigrationsPendingError`).

When migrations are pending and the DB already holds a stamped schema, the owner takes a timestamped
backup first and keeps the newest :data:`DEFAULT_KEEP`:

* PostgreSQL: ``pg_dump --format=custom`` of the whole database (``SCIGENT_DB_PG_DUMP``, which the
  launcher pins to the bundled ``pg_dump``, else ``pg_dump`` on PATH). The password reaches it through
  ``PGPASSWORD`` only, never argv or a log line.
* SQLite: a copy of the database file made with SQLite's online backup API (consistent under WAL).

No backup, no migration: a backup failure raises :class:`BackupError` and leaves the schema untouched.
A fresh database (no Alembic stamp) has nothing to protect and is migrated without a backup.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from alembic import command
from scigent.state.schema_contract import SchemaContractError

logger = logging.getLogger(__name__)

#: Backups kept per directory; older ones are pruned after each successful backup.
DEFAULT_KEEP = 5
#: Every backup file name starts with this; pruning only ever touches files that match it.
BACKUP_PREFIX = "scigent-db-"
_SUFFIXES = {"postgresql": ".dump", "sqlite": ".sqlite3"}
_BACKUP_NAME_RE = re.compile(rf"^{re.escape(BACKUP_PREFIX)}\d{{8}}T\d{{12}}Z(?:-[A-Za-z0-9_]+)?(?:\.dump|\.sqlite3)$")
_PG_DUMP_TIMEOUT_S = 3600


class BackupError(RuntimeError):
    """A pre-migration backup could not be taken; migrations were not applied."""


class MigrationsPendingError(SchemaContractError):
    """This process verifies only and the DB is behind this build's Alembic head."""


class SchemaAheadError(SchemaContractError):
    """The DB is stamped with a revision this build does not know (a newer build migrated it)."""


@dataclass(frozen=True)
class MigrationStatus:
    current: frozenset[str]
    expected: frozenset[str]
    unknown: frozenset[str]  # current revisions absent from this build's script directory

    @property
    def fresh(self) -> bool:
        """No Alembic stamp: an empty database (nothing to back up)."""
        return not self.current

    @property
    def pending(self) -> bool:
        return not self.unknown and self.current != self.expected


def migration_status(
    connection: sa.Connection, alembic_config: AlembicConfig, *, version_table_schema: str | None
) -> MigrationStatus:
    """Read the DB's Alembic stamp and compare it with this build's heads (read-only)."""
    script = ScriptDirectory.from_config(alembic_config)
    expected = frozenset(script.get_heads())
    opts: dict[str, Any] = {"version_table_schema": version_table_schema} if version_table_schema else {}
    current = frozenset(MigrationContext.configure(connection, opts=opts).get_current_heads())
    unknown = set()
    for rev in current:
        try:
            if script.get_revision(rev) is None:
                unknown.add(rev)
        except Exception:  # noqa: BLE001 - alembic raises several types for an unknown revision
            unknown.add(rev)
    return MigrationStatus(current=current, expected=expected, unknown=frozenset(unknown))


def default_backup_dir(env: Mapping[str, str] | None = None) -> Path:
    """``SCIGENT_DB_BACKUP_DIR`` if set, else ``<SCIGENT_HOME>/backups/db``.

    Both knobs sit under the launcher-owned ``SCIGENT_DB_`` prefix: the desktop launcher scrubs and pins
    them, so neither an inherited export nor ``<SCIGENT_HOME>/.env`` can redirect them there.
    """
    env = os.environ if env is None else env
    explicit = env.get("SCIGENT_DB_BACKUP_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = env.get("SCIGENT_HOME", "").strip()
    return (Path(home).expanduser() if home else Path.home() / ".scigent_v2") / "backups" / "db"


def find_pg_dump(env: Mapping[str, str] | None = None) -> Path | None:
    """The ``pg_dump`` to use: ``SCIGENT_DB_PG_DUMP`` (a path, or a bare program name looked up on
    PATH), else ``pg_dump`` on PATH. ``None`` when it does not resolve to an existing file."""
    env = os.environ if env is None else env
    explicit = env.get("SCIGENT_DB_PG_DUMP", "").strip()
    if explicit and (os.sep in explicit or "/" in explicit):
        path = Path(explicit).expanduser()
        return path if path.is_file() else None
    found = shutil.which(explicit or "pg_dump")
    return Path(found) if found else None


def _backup_name(dialect: str, label: str, now: datetime) -> str:
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    tag = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_")[:40]
    return f"{BACKUP_PREFIX}{stamp}{'-' + tag if tag else ''}{_SUFFIXES[dialect]}"


def prune_backups(backup_dir: Path, keep: int = DEFAULT_KEEP) -> list[Path]:
    """Delete all but the newest ``keep`` backups (by the timestamp in their names); return the removed."""
    if keep < 1:
        raise ValueError("keep must be >= 1")
    if not backup_dir.is_dir():
        return []
    backups = sorted(p for p in backup_dir.iterdir() if p.is_file() and _BACKUP_NAME_RE.match(p.name))
    stale = backups[:-keep]
    for path in stale:
        path.unlink(missing_ok=True)
    return stale


def _scrub(text: str, secret: str | None) -> str:
    return text.replace(secret, "***") if secret else text


def _backup_sqlite(url: sa.URL, dest: Path) -> None:
    database = url.database
    if not database or database == ":memory:" or not Path(database).is_file():
        raise BackupError(f"cannot back up SQLite database {database!r}: not a file on disk")
    src = sqlite3.connect(f"{Path(database).resolve().as_uri()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(str(dest))
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


def _backup_postgres(
    url: sa.URL,
    dest: Path,
    *,
    pg_dump: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    tool = pg_dump or find_pg_dump()
    if tool is None:
        raise BackupError(
            "pg_dump was not found, so the state DB cannot be backed up before migrating. Install the "
            "PostgreSQL client tools or point SCIGENT_DB_PG_DUMP at pg_dump, then start Scigent again."
        )
    argv = [str(tool), "--format=custom", "--no-password", f"--file={dest}"]
    if url.host:
        argv.append(f"--host={url.host}")
    if url.port:
        argv.append(f"--port={url.port}")
    if url.username:
        argv.append(f"--username={url.username}")
    argv.append(f"--dbname={url.database or 'postgres'}")
    env = dict(os.environ)
    env.setdefault("PGCONNECT_TIMEOUT", "15")
    if url.password:
        env["PGPASSWORD"] = str(url.password)
    try:
        result = runner(argv, env=env, capture_output=True, text=True, timeout=_PG_DUMP_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError(f"pg_dump could not run: {_scrub(str(exc), url.password)}") from None
    if result.returncode != 0:
        stderr = _scrub((result.stderr or "").strip(), url.password)[-2000:]
        raise BackupError(f"pg_dump failed (exit {result.returncode}): {stderr or 'no output'}")
    if not dest.is_file():
        raise BackupError("pg_dump reported success but wrote no backup file")


def backup_database(
    url: sa.URL,
    backup_dir: Path,
    *,
    keep: int = DEFAULT_KEEP,
    label: str = "",
    pg_dump: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    now: datetime | None = None,
) -> Path:
    """Write one timestamped backup of the database at ``url`` into ``backup_dir``; prune to ``keep``.

    The file is written under a hidden ``.partial`` name and renamed into place only when complete, so a
    crash mid-backup never leaves a truncated file that looks like a good backup (nor counts toward
    ``keep``).
    """
    dialect = url.get_backend_name()
    if dialect not in _SUFFIXES:
        raise BackupError(f"no backup method for database dialect {dialect!r}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    final = backup_dir / _backup_name(dialect, label, now or datetime.now(timezone.utc))
    partial = backup_dir / f".{final.name}.partial"
    partial.unlink(missing_ok=True)
    try:
        if dialect == "sqlite":
            _backup_sqlite(url, partial)
        else:
            _backup_postgres(url, partial, pg_dump=pg_dump, runner=runner)
        os.replace(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    removed = prune_backups(backup_dir, keep)
    logger.info("state DB backed up to %s (pruned %d old backup(s))", final, len(removed))
    return final


@dataclass(frozen=True)
class UpgradeResult:
    status: MigrationStatus
    upgraded: bool
    backup: Path | None


def upgrade_to_head(
    engine: sa.Engine,
    alembic_config: AlembicConfig,
    *,
    owner: bool,
    version_table_schema: str | None,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_KEEP,
    backup: Callable[..., Path] = backup_database,
    upgrade: Callable[[AlembicConfig, str], None] = command.upgrade,
) -> UpgradeResult:
    """Apply pending migrations after a backup if this process owns the upgrade; otherwise only verify.

    Raises :class:`SchemaAheadError` when the DB carries a revision this build does not know,
    :class:`MigrationsPendingError` when it is behind and ``owner`` is false, and :class:`BackupError`
    (schema untouched) when the pre-migration backup fails. The caller still runs the full schema
    contract afterwards; this function only decides whether and how to move the stamp.
    """
    with engine.connect() as connection:
        status = migration_status(connection, alembic_config, version_table_schema=version_table_schema)
    if status.unknown:
        raise SchemaAheadError(
            f"The state DB is stamped with revision(s) {sorted(status.unknown)!r} that this build does not "
            f"know (this build's heads: {sorted(status.expected)!r}). A newer Scigent migrated it; run "
            "that version, or restore a backup from before the upgrade. Refusing to start."
        )
    if not status.pending:
        return UpgradeResult(status=status, upgraded=False, backup=None)
    if not owner:
        raise MigrationsPendingError(
            f"The state DB is behind this build (DB heads {sorted(status.current)!r}, expected "
            f"{sorted(status.expected)!r}). This process only verifies the schema; migrations are applied, "
            "after a backup, by the process that starts Scigent (the desktop launcher, or a local dev "
            "process with SCIGENT_DB_MIGRATE_ON_INIT=1). Start Scigent that way, or run "
            "`python -m scigent.state.backup upgrade`, then retry."
        )
    taken: Path | None = None
    if not status.fresh:
        taken = backup(
            engine.url,
            backup_dir or default_backup_dir(),
            keep=keep,
            label="from_" + "_".join(sorted(status.current)),
        )
    logger.info("applying state DB migrations %s -> %s", sorted(status.current), sorted(status.expected))
    upgrade(alembic_config, "head")
    return UpgradeResult(status=status, upgraded=True, backup=taken)


def main(argv: list[str] | None = None) -> int:
    """``python -m scigent.state.backup upgrade|backup`` against the configured state DB (owner role)."""
    parser = argparse.ArgumentParser(prog="python -m scigent.state.backup", description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("upgrade", "backup"))
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    parser.add_argument("--backup-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    from scigent.config import ScigentConfig
    from scigent.state.db import alembic_config_for
    from scigent.state.engine import make_engine

    cfg = ScigentConfig.from_env()
    engine = make_engine(cfg)
    try:
        if args.action == "backup":
            path = backup_database(engine.url, args.backup_dir or default_backup_dir(), keep=args.keep)
            print(f"backup written: {path}")
            return 0
        result = upgrade_to_head(
            engine,
            alembic_config_for(engine),
            owner=True,
            version_table_schema=cfg.db_schema,
            backup_dir=args.backup_dir,
            keep=args.keep,
        )
    except (BackupError, SchemaContractError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    if result.upgraded:
        where = f"; backup: {result.backup}" if result.backup else " (fresh database, no backup needed)"
        print(f"state DB migrated to {sorted(result.status.expected)}{where}")
    else:
        print(f"state DB already at {sorted(result.status.expected)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
