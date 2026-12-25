"""Stage 1: the bundled PostgreSQL server (first-run initdb, start, readiness, database, stop).

The server listens on 127.0.0.1 only (TCP, scram-sha-256) with Unix sockets disabled: the
per-user data dir on macOS is too long for ``sun_path`` and TCP behaves the same on every OS.
Settings are passed as ``-c`` flags at start, so changing the port never needs a conf edit.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from scigent_launcher import procs
from scigent_launcher.paths import IS_WINDOWS, Layout
from scigent_launcher.state import DB_USER, LOOPBACK

log = logging.getLogger("scigent_launcher")
_IDENT = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class StageError(RuntimeError):
    """A boot stage failed; message is user-facing."""


def server_flags(port: int) -> list[str]:
    return [
        "-c", f"port={port}",
        "-c", f"listen_addresses={LOOPBACK}",
        "-c", "unix_socket_directories=",
        "-c", "logging_collector=off",  # stderr already goes to the launcher's postgres.log
    ]  # fmt: skip


def initdb_argv(layout: Layout, pgdata: Path, pwfile: Path) -> list[str]:
    return [
        str(layout.pg_tool("initdb")),
        "-D", str(pgdata),
        "-U", DB_USER,
        f"--pwfile={pwfile}",
        "--auth=scram-sha-256",
        "--encoding=UTF8",
        "--no-locale",  # locale names differ per OS; C collation is portable and deterministic
        "--no-instructions",
    ]  # fmt: skip


@dataclass
class Postgres:
    layout: Layout
    pgdata: Path
    port: int
    password: str
    log_path: Path
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    proc: subprocess.Popen | None = None
    adopted_pid: int | None = None
    windows_ctl: bool = False  # started through pg_ctl (Windows); supervised via postmaster.pid

    # -- first run ------------------------------------------------------------------------------
    def initialized(self) -> bool:
        return (self.pgdata / "PG_VERSION").exists()

    def check_major_version(self) -> None:
        """A cluster is only readable by the major version that created it. A bundle that moves to a
        new PG major needs pg_upgrade or dump/restore (not automated yet; see OPEN_QUESTIONS.md)."""
        cluster = (self.pgdata / "PG_VERSION").read_text(encoding="utf-8").strip()
        out = subprocess.run(
            [str(self.layout.pg_tool("postgres")), "--version"], capture_output=True, text=True, timeout=30
        ).stdout
        match = re.search(r"(\d+)(?:\.\d+)?", out)
        bundled = match.group(1) if match else ""
        if bundled and cluster != bundled:
            raise StageError(
                f"Your Scigent database ({self.pgdata}) was created by PostgreSQL {cluster}, but this build "
                f"ships PostgreSQL {bundled}. Keep the previous Scigent version or migrate the data first."
            )

    def initdb(self) -> None:
        self.pgdata.parent.mkdir(parents=True, exist_ok=True)
        if self.pgdata.exists() and any(self.pgdata.iterdir()):
            raise StageError(f"{self.pgdata} exists, is not empty, and has no PG_VERSION. Move it aside and relaunch.")
        fd, name = tempfile.mkstemp(prefix="scigent-pw-", dir=self.pgdata.parent)
        pwfile = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(self.password + "\n")
            log.info("first run: initdb %s", self.pgdata)
            code = procs.run_logged(
                initdb_argv(self.layout, self.pgdata, pwfile), log_path=self.log_path, env=self.env, timeout=300
            )
        finally:
            pwfile.unlink(missing_ok=True)
        if code != 0:
            raise StageError(f"initdb failed (exit {code}). See {self.log_path}\n{procs.tail(self.log_path)}")

    # -- start / adopt --------------------------------------------------------------------------
    def running_postmaster(self) -> tuple[int, int] | None:
        """(pid, port) of a live postmaster already serving our data dir (e.g. after a launcher crash)."""
        pidfile = self.pgdata / "postmaster.pid"
        try:
            lines = pidfile.read_text(encoding="utf-8", errors="replace").splitlines()
            pid, port = int(lines[0]), int(lines[3])
        except (OSError, ValueError, IndexError):
            return None
        return (pid, port) if procs.pid_alive(pid) else None

    def start(self) -> None:
        existing = self.running_postmaster()
        if existing:
            self.adopted_pid, self.port = existing
            log.warning("adopting already-running postgres pid %s on port %s", *existing)
            return
        log.info("starting postgres on %s:%s", LOOPBACK, self.port)
        if IS_WINDOWS:
            # postgres.exe refuses to run under a token with Administrators enabled (e.g. UAC off,
            # CI runners); pg_ctl re-launches it with a restricted token. -W: return immediately,
            # readiness is probed below and the postmaster pid read from postmaster.pid.
            argv = [
                str(self.layout.pg_tool("pg_ctl")), "start", "-W", "-D", str(self.pgdata),
                "-l", str(self.log_path), "-o", " ".join(server_flags(self.port)),
            ]  # fmt: skip
            ctl_log = self.log_path.with_name("pg_ctl.log")
            code = procs.run_logged(argv, log_path=ctl_log, env=self.env, timeout=60)
            if code != 0:
                raise StageError(f"pg_ctl start failed (exit {code}). See {ctl_log}\n{procs.tail(ctl_log)}")
            self.windows_ctl = True
            return
        argv = [str(self.layout.pg_tool("postgres")), "-D", str(self.pgdata), *server_flags(self.port)]
        self.proc = procs.spawn(argv, log_path=self.log_path, env=self.env)

    def alive(self) -> bool:
        if self.proc is not None:
            return self.proc.poll() is None
        if self.adopted_pid is not None:
            return procs.pid_alive(self.adopted_pid)
        return False

    def wait_ready(self, timeout_s: float = 60) -> None:
        deadline = time.monotonic() + timeout_s
        last_err = ""
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise StageError(
                    f"postgres exited during startup (code {self.proc.returncode}). "
                    f"See {self.log_path}\n{procs.tail(self.log_path)}"
                )
            ok, last_err = self._probe()
            if ok:
                if self.proc is None and self.adopted_pid is None:
                    running = self.running_postmaster()
                    self.adopted_pid = running[0] if running else None
                log.info("postgres ready")
                return
            time.sleep(0.5)
        raise StageError(f"postgres not ready after {timeout_s:.0f}s: {last_err}. See {self.log_path}")

    def _probe(self) -> tuple[bool, str]:
        argv = [str(self.layout.pg_tool("pg_isready")), "-h", LOOPBACK, "-p", str(self.port), "-U", DB_USER, "-t", "2"]
        try:
            res = subprocess.run(argv, capture_output=True, text=True, env=self.env, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        return res.returncode == 0, res.stdout.strip()

    def psql(self, dbname: str, query: str) -> str:
        """Run one statement with the bundled psql (no client driver needed in the launcher)."""
        argv = [
            str(self.layout.pg_tool("psql")), "-X", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1",
            "-h", LOOPBACK, "-p", str(self.port), "-U", DB_USER, "-d", dbname, "-c", query,
        ]  # fmt: skip
        env = {**self.env, "PGPASSWORD": self.password, "PGCONNECT_TIMEOUT": "5"}
        res = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=120)
        if res.returncode != 0:
            raise StageError(f"psql failed ({query.split()[0]}): {res.stderr.strip()}")
        return res.stdout.strip()

    # -- database -------------------------------------------------------------------------------
    def ensure_database(self, name: str) -> None:
        """CREATE DATABASE if missing and check pgvector is installable (the first migration
        issues ``CREATE EXTENSION vector``; we do not create it ourselves so the migration owns it).
        Also proves the stored password authenticates (scram-sha-256)."""
        if not _IDENT.fullmatch(name):
            raise StageError(f"invalid database name {name!r}")
        if not self.psql("postgres", f"SELECT 1 FROM pg_database WHERE datname = '{name}'"):
            log.info("creating database %s", name)
            self.psql("postgres", f"CREATE DATABASE \"{name}\" TEMPLATE template0 ENCODING 'UTF8'")
        if not self.psql(name, "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"):
            raise StageError("pgvector ('vector' extension) is missing from the bundled PostgreSQL build.")

    # -- stop -----------------------------------------------------------------------------------
    def stop(self) -> None:
        """Fast shutdown (rolls back open transactions, checkpoints, exits)."""
        if self.proc is None and self.adopted_pid is None and not self.windows_ctl:
            return
        log.info("stopping postgres")
        if self.proc is not None and not IS_WINDOWS:
            import signal

            procs.stop(self.proc, name="postgres", grace_s=30, soft_signal=signal.SIGINT)  # SIGINT = fast
            return
        # Windows (no POSIX signals) or an adopted postmaster we have no Popen for: pg_ctl signals
        # the postmaster through its own mechanism (named event on Windows).
        argv = [str(self.layout.pg_tool("pg_ctl")), "stop", "-D", str(self.pgdata), "-m", "fast", "-w", "-t", "30"]
        try:
            subprocess.run(argv, env=self.env, capture_output=True, timeout=45)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("pg_ctl stop failed: %s", exc)
        if self.proc is not None:
            procs.stop(self.proc, name="postgres", grace_s=10)
