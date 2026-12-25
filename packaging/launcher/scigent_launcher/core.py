"""Stage 2: schema migration, the core environment, and the headless smoke child.

The desktop app runs the core in-process (``cli.enter_core_env`` applies :func:`child_env` to the
launcher itself); only the migrate step and the ``--ui none`` / ``--smoke-test`` check run as children.

X6: the launcher is the one owner of the schema upgrade. Its migrate child
(``python -m scigent.state.backup upgrade``) backs the state DB up with the bundled ``pg_dump`` and
then applies pending migrations; the in-process core, the smoke child and everything they spawn get
``SCIGENT_DB_MIGRATE_ON_INIT=0`` and only verify.
Every variable set here is read by the app; see scigent/config.py (``SCIGENT_DB_*``,
``SCIGENT_HOME``) and scigent/credentials/org_config.py (``SCIGENT_DISABLE_ORG_HYDRATION``).
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from scigent_launcher import procs
from scigent_launcher.paths import Layout
from scigent_launcher.postgres import StageError
from scigent_launcher.state import DB_USER, LOOPBACK

log = logging.getLogger("scigent_launcher")

# Inherited variables the launcher owns outright. Dropped from the parent environment so a stray
# shell export (e.g. a developer's SCIGENT_DATABASE_URL pointing at RDS) cannot redirect the
# desktop app. SCIGENT_DATABASE_URL would otherwise win over every component knob (config.py).
_OWNED_PREFIXES = ("SCIGENT_DB_",)
_OWNED_KEYS = {
    "SCIGENT_DATABASE_URL",
    # No longer set (the browser UI and its server are gone); still scrubbed so a stray dev export
    # never reaches the app.
    "SCIGENT_WEB_HOST",
    "SCIGENT_WEB_LISTEN_PORT",
    "SCIGENT_CONFIG_SSM_ENV",  # desktop app is local/offline: never hydrate from the AWS org store
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "VIRTUAL_ENV",
}

# Tells the core (scigent/onboarding.py LAUNCHER_OWNED_ENV) that this environment is launcher-owned,
# so ``maybe_autoload_env`` skips the CWD ``.env`` walk-up. Spelled as a literal: the launcher must
# not import scigent before enter_core_env. test_launcher_env_ownership.py pins it to the core's name.
# Owned keys the launcher does not set (SCIGENT_DATABASE_URL, PYTHONHOME, ...) are refused from
# ``<SCIGENT_HOME>/.env`` by the core's env-file denylist, so an agent-written file cannot re-inject them.
LAUNCHER_OWNED_ENV = "SCIGENT_LAUNCHER_OWNED"


def child_env(
    layout: Layout,
    *,
    scigent_home: Path,
    pg_port: int,
    password: str,
    db_name: str,
    credentials: dict[str, str] | None = None,
    worker_backend: str = "",
    claude_cli_path: Path | None = None,
) -> dict[str, str]:
    """Environment for alembic, the in-process core and the headless smoke child.

    Stored credentials and the setup-chosen worker backend fill in only where the user's own
    process environment has no non-empty value (an explicit export always wins).
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _OWNED_KEYS and not any(k.startswith(p) for p in _OWNED_PREFIXES)
    }
    env.update(
        {
            "PYTHONPATH": str(layout.app_dir),
            "PYTHONNOUSERSITE": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "SCIGENT_HOME": str(scigent_home),
            "SCIGENT_DB_HOST": LOOPBACK,
            "SCIGENT_DB_PORT": str(pg_port),
            "SCIGENT_DB_USER": DB_USER,
            "SCIGENT_DB_PASSWORD": password,
            "SCIGENT_DB_NAME": db_name,
            # The rest of the owned SCIGENT_DB_* family, pinned so a <SCIGENT_HOME>/.env cannot
            # fill them in after the scrub above. Migrate-on-init is OFF: the migrate step (the one
            # upgrade owner, X6) has already backed up and migrated; the core and its children verify.
            "SCIGENT_DB_DIALECT": "postgresql",
            "SCIGENT_DB_SCHEMA": "scigent",
            "SCIGENT_DB_MIGRATE_ON_INIT": "0",
            # Pre-migration backups (scigent/state/backup.py): the bundled pg_dump, and a backup
            # directory inside the user's data dir. Pinned for the same reason as the rest.
            "SCIGENT_DB_PG_DUMP": pg_dump_for(layout),
            "SCIGENT_DB_BACKUP_DIR": str(scigent_home / "backups" / "db"),
            "SCIGENT_DISABLE_ORG_HYDRATION": "1",
            LAUNCHER_OWNED_ENV: "1",
            # Plan 2.8: the desktop app always sizes caps for a shared desktop (auto already
            # resolves to desktop; this pins it). An explicit export still wins.
            "SCIGENT_CAPACITY_PROFILE": env_default("SCIGENT_CAPACITY_PROFILE", "desktop"),
            # The SDK-bundled Claude Code CLI lives in the (possibly read-only) bundle; updates
            # ship with app releases, never by self-update.
            "DISABLE_AUTOUPDATER": "1",
        }
    )
    for key, value in (credentials or {}).items():
        if value and not env.get(key, "").strip():
            env[key] = value
    if worker_backend and not env.get("SCIGENT_WORKER_BACKEND", "").strip():
        env["SCIGENT_WORKER_BACKEND"] = worker_backend
    # The app passes this to claude-agent-sdk as cli_path (scigent.config.resolve_claude_cli_path);
    # required where the SDK's own lookup fails (no bundled CLI on Windows ARM64, .cmd shims refused).
    if claude_cli_path and not env.get("SCIGENT_CLAUDE_CLI_PATH", "").strip():
        env["SCIGENT_CLAUDE_CLI_PATH"] = str(claude_cli_path)
    return env


def env_default(key: str, default: str) -> str:
    return os.environ.get(key, "").strip() or default


def migrate_argv(layout: Layout) -> list[str]:
    """Back up (if migrations are pending) and upgrade; scigent/state/backup.py ``main``."""
    return [str(layout.python), "-s", "-m", "scigent.state.backup", "upgrade"]


def pg_dump_for(layout: Layout) -> str:
    """The ``pg_dump`` next to the Postgres the launcher runs (same major version as the server).

    Without a Postgres bin dir (preflight reports that) it is the bare name, resolved on PATH.
    """
    return str(layout.pg_tool("pg_dump")) if layout.pg_bin is not None else "pg_dump"


def smoke_argv(python: Path) -> list[str]:
    """The headless boot-and-exit check (scigent/session_host/smoke.py): gateway + session host, no UI."""
    return [str(python), "-m", "scigent.session_host.smoke"]


def migrate(layout: Layout, env: dict[str, str], log_path: Path, cwd: Path) -> None:
    log.info("checking the database schema (backup, then upgrade, if migrations are pending)")
    try:
        code = procs.run_logged(migrate_argv(layout), log_path=log_path, env=env, cwd=cwd, timeout=3600)
    except subprocess.TimeoutExpired as exc:
        raise StageError(f"the database backup/upgrade timed out. See {log_path}") from exc
    if code != 0:
        raise StageError(f"the database backup/upgrade failed (exit {code}). See {log_path}\n{procs.tail(log_path)}")
