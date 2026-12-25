"""Launcher CLI: strictly ordered boot (DB -> core -> UI), supervision, reverse-order shutdown.

Two run modes share the boot stages (``_Boot``):

* ``qt`` (default, the only UI): ``_run_qt`` -> ``qt_shell.run_app``. Qt owns the main thread;
  credentials, PostgreSQL and migrations run on a worker thread; the core then runs *in this process*.
* ``none`` (``--ui none`` / ``--smoke-test``): ``_run_headless``. No window: PostgreSQL, migrations,
  then the boot-and-exit check ``python -m scigent.session_host.smoke`` as a child bounded by
  ``--core-timeout``; the launcher exits with its code.

Signal handlers live in ``main()`` (the main thread on every OS) and only set ``stop_event``.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scigent_launcher import __version__, claude_cli, procs
from scigent_launcher.core import child_env, migrate, migrate_argv, smoke_argv
from scigent_launcher.paths import IS_WINDOWS, Layout, UserDirs, discover_layout, user_dirs
from scigent_launcher.postgres import Postgres, StageError, initdb_argv, server_flags
from scigent_launcher.secrets_store import SecretStore
from scigent_launcher.setup import apply, interactive_terminal
from scigent_launcher.state import DEFAULT_UI, LOOPBACK, Settings, pick_port, port_free

log = logging.getLogger("scigent_launcher")

FOCUS_REQUEST = "focus.request"  # a second launch asks the running qt window to come to the front
UI_CHOICES = ("qt", "none")  # qt = the desktop window; none = headless boot-and-exit check (never saved)

# First-run template for <SCIGENT_HOME>/.env, which the app itself loads at import
# (scigent/onboarding.py maybe_autoload_env -> apply_env_file_to_environ).
ENV_TEMPLATE = """# Scigent user configuration, loaded by Scigent at startup (KEY=VALUE, '#' comments).
# Database/listen settings are managed by the desktop launcher and are ignored here.
# Prefer `--setup` for LLM credentials: it stores them in your OS keychain. This file is
# readable/writable by the agent's own code-execution tool, so avoid long-lived secrets here.
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scigent-launcher",
        description=(
            "Start Scigent: PostgreSQL -> migrations -> the desktop window (core in-process). "
            "--ui none / --smoke-test runs a headless boot-and-exit check instead."
        ),
    )
    action = p.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="print the resolved boot plan and exit; changes nothing")
    action.add_argument(
        "--smoke-test", action="store_true",
        help="headless check: PostgreSQL, migrations, boot the core without a window, shut down, exit 0/1 (CI); "
        "same as --ui none",
    )  # fmt: skip
    action.add_argument(
        "--ui-smoke", action="store_true",
        help="boot the Qt window path (PostgreSQL, migrations, in-process core, main window), close it, exit 0/1 (CI)",
    )  # fmt: skip
    action.add_argument("--stop", action="store_true", help="ask a running launcher to shut down and wait for it")
    action.add_argument("--status", action="store_true", help="report whether a launcher is running (pid)")
    action.add_argument(
        "--claude-setup-token", action="store_true",
        help="run `claude setup-token` (Claude subscription sign-in) in this terminal and store the token",
    )  # fmt: skip
    p.add_argument(
        "--setup", action="store_true",
        help="(re)open the credential setup dialog in the desktop window before starting (--ui none only reports)",
    )  # fmt: skip
    p.add_argument(
        "--ui", choices=UI_CHOICES,
        help=f"qt = desktop window (default {DEFAULT_UI}); none = headless boot-and-exit check, like --smoke-test "
        "(this run only; never saved)",
    )  # fmt: skip
    p.add_argument("--data-dir", type=Path, help="keep all data/config/logs under this directory (portable mode)")
    p.add_argument("--pg-port", type=int, help="preferred PostgreSQL port (default: last used, else 55432)")
    p.add_argument("--bundle-root", type=Path, help=argparse.SUPPRESS)
    # CI: with --ui-smoke, boot the real window path through the shipped entry point (stub / AppRun /
    # Scigent.exe) with the scripted FakeCore: no PostgreSQL, no migrations, no credentials.
    p.add_argument("--fake-core", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--stop-timeout", type=float, default=90.0,
        help="with --stop: seconds to wait for the running instance to finish its shutdown (default 90)",
    )  # fmt: skip
    p.add_argument("--pg-bin", type=Path, help="PostgreSQL bin dir (dev mode; default: pg_config/PATH)")
    p.add_argument(
        "--python", type=Path, help="interpreter for alembic + the headless check (dev mode; default: this one)"
    )
    p.add_argument(
        "--core-timeout", type=float, default=600,
        help="--ui none / --smoke-test: seconds the headless check may take (default 600)",
    )  # fmt: skip
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _setup_logging(logs_dir: Path | None, verbose: bool) -> None:
    root = logging.getLogger("scigent_launcher")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if sys.stderr is not None:  # None under pythonw.exe (Windows GUI shortcut)
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(fmt)
        root.addHandler(h)
    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            logs_dir / "launcher.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)


def _rotate(path: Path, max_bytes: int = 20_000_000) -> Path:
    """Child logs are appended across runs; roll once over ``max_bytes``."""
    if path.exists() and path.stat().st_size > max_bytes:
        os.replace(path, path.with_suffix(path.suffix + ".1"))
    return path


# -- single instance ------------------------------------------------------------------------------
def _pidfile(dirs: UserDirs) -> Path:
    return dirs.run / "launcher.pid.json"


def _running_instance(dirs: UserDirs) -> dict | None:
    try:
        info = json.loads(_pidfile(dirs).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if procs.pid_alive(int(info.get("pid", 0))) else None


def _write_pidfile(dirs: UserDirs, info: dict) -> None:
    _pidfile(dirs).write_text(json.dumps(info), encoding="utf-8")


def _pid_info(ui: str) -> dict:
    """The single-instance marker: no URL (nothing is served); ``ui`` lets a second launch hand off."""
    return {"pid": os.getpid(), "ui": ui, "url": ""}


def _remove_own_pidfile(dirs: UserDirs) -> None:
    """Delete the pidfile only while it still names THIS process (never a later instance's)."""
    path = _pidfile(dirs)
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if int(info.get("pid", 0) or 0) == os.getpid():
        path.unlink(missing_ok=True)


class InstanceLock:
    """An exclusive OS lock on ``run/launcher.lock``, held for the life of the process.

    Taken on the main thread before any Qt or boot work, so two launches in the same instant (a
    double-click, a dock double-activation) can never both boot: the loser forwards to the winner.
    The OS drops the lock when the process dies, so a crash never leaves a stale lock behind.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")  # noqa: SIM115 - held until release()
        try:
            if IS_WINDOWS:
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if IS_WINDOWS:
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


def _instance_lock(dirs: UserDirs) -> InstanceLock:
    return InstanceLock(dirs.run / "launcher.lock")


# -- plan -----------------------------------------------------------------------------------------
def _redact(argv: list[str]) -> str:
    return " ".join(f'"{a}"' if " " in a else a for a in argv)


def print_plan(layout: Layout, dirs: UserDirs, settings: Settings, pg_port: int, ui: str) -> None:
    qt = ui == "qt"
    qt_problem = None
    if qt:
        from scigent_launcher import qt_shell

        qt_problem = qt_shell.preflight(layout, in_process=False)
    pg_ok = layout.pg_bin is not None and layout.pg_tool("postgres").exists()
    first_run = not (dirs.pgdata / "PG_VERSION").exists()
    backend = os.environ.get("SCIGENT_WORKER_BACKEND", "").strip().lower() or settings.worker_backend or "claude_code"
    cli, cli_source = claude_cli.find(layout)
    lines = [
        f"scigent launcher {__version__} -- boot plan (dry run; nothing is started or written)",
        f"  mode            : {layout.mode} (root {layout.root})",
        f"  python          : {layout.python} {'[ok]' if layout.python.exists() else '[MISSING]'}",
        f"  app dir         : {layout.app_dir} {'[ok]' if (layout.app_dir / 'scigent').is_dir() else '[MISSING]'}",
        f"  postgres bin    : {layout.pg_bin} {'[ok]' if pg_ok else '[MISSING]'}",
        f"  data dir        : {dirs.data}",
        f"  config dir      : {dirs.config}",
        f"  logs dir        : {dirs.logs}",
        f"  runtime dir     : {dirs.run}",
        "",
        "Stage 0 -- credentials",
        f"  0a store: {SecretStore(dirs.config).backend}; setup "
        + ("done" if settings.setup_done else _setup_front_end(qt)),
        f"  0b worker backend: {backend}" + (" (CLI preflight required)" if backend == "claude_code" else ""),
        f"  0c Claude Code CLI: {cli_source}{': ' + str(cli) if cli else ' -- ' + claude_cli.INSTALL_HINT}",
        "",
        "Stage 1 -- DB server",
    ]
    if first_run:
        pw = (
            "existing password from launcher.json"
            if settings.db_password
            else "generate random superuser password -> launcher.json"
        )
        lines += [
            f"  1a first run: {pw}",
            "      "
            + _redact(initdb_argv(layout, dirs.pgdata, Path("<tmp-pwfile>")) if layout.pg_bin else ["initdb", "..."]),
        ]
    else:
        lines.append(f"  1a pgdata initialized ({dirs.pgdata}); skip initdb")
    if IS_WINDOWS:  # see Postgres.start: pg_ctl drops an elevated token
        pg_cmd = [
            str(layout.pg_tool("pg_ctl")) if layout.pg_bin else "pg_ctl",
            "start", "-W", "-D", str(dirs.pgdata), "-l", str(dirs.logs / "postgres.log"),
            "-o", " ".join(server_flags(pg_port)),
        ]  # fmt: skip
    else:
        pg_cmd = [str(layout.pg_tool("postgres")) if layout.pg_bin else "postgres", "-D", str(dirs.pgdata)]
        pg_cmd += server_flags(pg_port)
    env_line = (
        f"     env: SCIGENT_HOME={dirs.scigent_home} SCIGENT_DB_HOST={LOOPBACK} SCIGENT_DB_PORT={pg_port} "
        f"SCIGENT_DB_USER=postgres SCIGENT_DB_PASSWORD=*** SCIGENT_DB_NAME={settings.db_name} "
        f"SCIGENT_DISABLE_ORG_HYDRATION=1 PYTHONPATH={layout.app_dir}"
    )
    lines += [
        "  1b " + _redact(pg_cmd),
        f"  1c wait until ready: connect {LOOPBACK}:{pg_port} (pg_isready); then psql verifies the stored password",
        f"  1d ensure database '{settings.db_name}' exists; verify pgvector is available",
        "",
    ]
    if qt and qt_problem:
        lines += [f"  (desktop window unavailable: {qt_problem}; this run would stop with that error)"]
    elif qt:
        lines += _qt_plan(layout, dirs, env_line)
    else:
        lines += [
            "Stage 2 -- headless check (no window)",
            "  2a " + _redact(migrate_argv(layout)),
            "  2b " + _redact(smoke_argv(layout.python)) + "  (bounded by --core-timeout)",
            env_line,
            f"     log: {dirs.logs / 'core.log'}",
            "",
            "Shutdown: the check exits -> postgres (fast); the launcher exits with the check's code.",
        ]
    print("\n".join(lines))


def _setup_front_end(qt: bool) -> str:
    if qt:
        return "pending (first run: a setup dialog in the Scigent window; terminal: --claude-setup-token)"
    return "pending (headless: no prompt; set up credentials in the desktop window or with --claude-setup-token)"


def _qt_plan(layout: Layout, dirs: UserDirs, env_line: str) -> list[str]:
    try:
        from importlib.metadata import version

        pyside = f"PySide6-Essentials {version('PySide6-Essentials')}"
    except Exception:  # noqa: BLE001 - informational only
        pyside = "PySide6 (version unknown)"
    return [
        "Main thread: Qt event loop (splash first); stages 0-2 run on a worker thread; signals,",
        "  --stop (stop.request) and a second launch (focus.request) are polled every 500 ms.",
        "",
        "Stage 2 -- core, in this process (qt shell)",
        "  2a " + _redact(migrate_argv(layout)),
        "  2b apply the core environment to this process, chdir SCIGENT_HOME, then import scigent:",
        env_line,
        "  2c RealCore.start on a worker thread: ScigentGateway in-process (claude CLI workers stay child processes)",
        f"     core logs: {dirs.logs / 'core.log'} (native crashes: {dirs.logs / 'crash.log'})",
        "",
        "Stage 3 -- UI",
        f"  3a {pyside}: native style, light/dark follows the system",
        "  3b main window (scigent.platforms.qt.shell.main_window.MainWindow); splash closes",
        "",
        "Shutdown (window close, Cmd+Q, Ctrl-C, SIGTERM, `--stop`, or postgres exiting): core.shutdown()",
        "  (memory sweep, window shows 'Stopping') -> postgres (fast) -> pidfile.",
    ]


# -- run ------------------------------------------------------------------------------------------
class Stack:
    """Started components, stopped in reverse order exactly once."""

    def __init__(self) -> None:
        self._stops: list[tuple[str, Callable[[], None]]] = []
        self._lock = threading.Lock()

    def push(self, name: str, stop: Callable[[], None]) -> None:
        with self._lock:
            self._stops.append((name, stop))

    def shutdown(self) -> None:
        with self._lock:
            while self._stops:
                name, stop = self._stops.pop()
                try:
                    stop()
                except Exception:  # noqa: BLE001 — keep stopping the rest
                    log.exception("error while stopping %s", name)


class _Stopped(Exception):
    """A stop was requested while booting (signal, --stop, or the setup step was abandoned)."""


def requested_ui(args: argparse.Namespace) -> str:
    """The mode for this run: --ui-smoke -> qt; --smoke-test -> none; else --ui (default qt). Never saved."""
    if getattr(args, "ui_smoke", False):
        return "qt"
    if args.smoke_test:
        return "none"
    return args.ui or DEFAULT_UI


def forward_to_running(other: dict, requested: str, dirs: UserDirs, args: argparse.Namespace) -> int:
    """A second launch: hand off to the running instance and exit. Never opens a browser."""
    if args.smoke_test or getattr(args, "ui_smoke", False) or requested == "none":
        log.info("Scigent is already running (pid %s); the check cannot run alongside it", other.get("pid"))
        return 1
    if other.get("ui") == "qt":
        log.info("Scigent is already running (pid %s, desktop window)", other.get("pid"))
        dirs.run.mkdir(parents=True, exist_ok=True)
        (dirs.run / FOCUS_REQUEST).write_text("focus\n", encoding="utf-8")  # polled by qt_shell's supervisor
        log.info("asked the running Scigent window to come to the front")
        return 0
    # A launcher from before the browser UI was removed (pidfile ui "browser"), or a headless check.
    log.info(
        "Scigent is already running (pid %s, url %s); stop it with --stop", other.get("pid"), other.get("url") or "-"
    )
    return 0


@dataclass
class _Boot:
    """The stages both run modes share: port + pidfile, credentials, PostgreSQL, the core env."""

    args: argparse.Namespace
    layout: Layout
    dirs: UserDirs
    settings: Settings
    settings_path: Path
    env_file: Path
    stack: Stack
    stop_event: threading.Event
    ui: str
    pg: Postgres | None = None
    adopted: tuple[int, int] | None = None

    def claim(self) -> None:
        """Sticky PostgreSQL port (state.py) and the single-instance marker."""
        s = self.settings
        self.pg = Postgres(
            self.layout, self.dirs.pgdata, port=0, password=s.db_password,
            log_path=_rotate(self.dirs.logs / "postgres.log"),
        )  # fmt: skip
        self.adopted = self.pg.running_postmaster()
        s.pg_port = self.adopted[1] if self.adopted else pick_port(self.args.pg_port or s.pg_port)
        self.pg.port = s.pg_port
        s.save(self.settings_path)  # pg_port + the DB password; nothing about the UI mode is saved
        _write_pidfile(self.dirs, _pid_info(self.ui))  # first written when the lock was taken
        self.stack.push("pidfile", lambda: _remove_own_pidfile(self.dirs))

    def credentials(self, ask: Callable[[SecretStore, dict[str, str]], None]) -> tuple[dict[str, str], Path | None]:
        """Stage 0. ``ask`` runs the mode-specific setup front end; returns (credentials, cli)."""
        store = SecretStore(self.dirs.config)
        credentials = store.load()
        if self.args.setup or (not self.settings.setup_done and not _has_llm_credential(credentials, self.env_file)):
            if self.args.smoke_test or self.args.ui_smoke:
                log.warning("no LLM credentials configured; smoke test continues without them")
            else:
                ask(store, credentials)
                self.settings.save(self.settings_path)
                if self.stop_event.is_set():
                    raise _Stopped()
                credentials = store.load()
        backend = (
            os.environ.get("SCIGENT_WORKER_BACKEND", "").strip().lower()
            or self.settings.worker_backend
            or "claude_code"
        )
        return credentials, _preflight_claude_cli(self.layout, backend, credentials)

    def database(self) -> Postgres:
        """Stage 1."""
        pg = self.pg
        assert pg is not None, "claim() first"
        if not pg.initialized():
            pg.initdb()
        elif not self.adopted:
            pg.check_major_version()
        pg.start()
        self.stack.push("postgres", pg.stop)
        pg.wait_ready()
        pg.ensure_database(self.settings.db_name)
        return pg

    def core_env(self, credentials: dict[str, str], claude_cli_path: Path | None) -> dict[str, str]:
        assert self.pg is not None
        return child_env(
            self.layout,
            scigent_home=self.dirs.scigent_home,
            pg_port=self.pg.port,
            password=self.settings.db_password,
            db_name=self.settings.db_name,
            credentials=credentials,
            worker_backend=self.settings.worker_backend,
            claude_cli_path=claude_cli_path,
        )


def run(args: argparse.Namespace, layout: Layout, dirs: UserDirs, stop_event: threading.Event | None = None) -> int:
    stop_event = stop_event or threading.Event()
    for d in dirs.all():
        d.mkdir(parents=True, exist_ok=True)
    dirs.scigent_home.mkdir(parents=True, exist_ok=True)

    settings_path = dirs.config / "launcher.json"
    settings = Settings.load(settings_path)
    ui = requested_ui(args)  # this run only

    lock = _instance_lock(dirs)
    if not lock.acquire():
        # Another launcher holds the lock: it may not have written its pidfile yet (it took the lock
        # a moment ago), so give it a few seconds before forwarding.
        other = None
        deadline = time.monotonic() + 5.0
        while other is None and time.monotonic() < deadline:
            other = _running_instance(dirs)
            if other is None:
                time.sleep(0.1)
        return forward_to_running(other or {"pid": "?", "ui": "qt"}, ui, dirs, args)
    try:
        other = _running_instance(dirs)  # a pre-lock launcher version still running
        if other:
            return forward_to_running(other, ui, dirs, args)
        _write_pidfile(dirs, _pid_info(ui))
        try:
            return _run_locked(args, layout, dirs, stop_event, settings, settings_path, ui)
        finally:
            _remove_own_pidfile(dirs)
    finally:
        lock.release()


def _run_locked(
    args: argparse.Namespace,
    layout: Layout,
    dirs: UserDirs,
    stop_event: threading.Event,
    settings: Settings,
    settings_path: Path,
    ui: str,
) -> int:
    if ui == "qt":
        from scigent_launcher import qt_shell

        reason = qt_shell.preflight(layout)
        if reason:  # the desktop window is the only UI: no fallback, a clear error (dialog via main)
            raise StageError(f"the Scigent window cannot start: {reason}")

    if settings.ensure_password() and (dirs.pgdata / "PG_VERSION").exists():
        raise StageError(
            f"{settings_path} lost its DB password but {dirs.pgdata} exists; restore it or move pgdata aside."
        )

    env_file = dirs.scigent_home / ".env"
    if not env_file.exists():
        env_file.write_text(ENV_TEMPLATE, encoding="utf-8")

    stop_file = dirs.run / "stop.request"
    focus_file = dirs.run / FOCUS_REQUEST
    stop_file.unlink(missing_ok=True)
    focus_file.unlink(missing_ok=True)
    boot = _Boot(args, layout, dirs, settings, settings_path, env_file, Stack(), stop_event, ui)
    if ui == "qt":
        return _run_qt(boot, stop_file, focus_file)
    try:
        return _run_headless(boot, stop_file)
    except _Stopped:
        return 1
    finally:
        boot.stack.shutdown()
        stop_file.unlink(missing_ok=True)
        log.info("stopped")


def _run_headless(b: _Boot, stop_file: Path) -> int:
    """none / --smoke-test: PostgreSQL, migrations, then the boot-and-exit check as a child process.

    Never prompts for credentials (an unattended check uses what is already saved); returns the
    check's exit code. ``--core-timeout`` bounds the check; a signal or ``--stop`` ends it early.
    """
    args, layout, dirs = b.args, b.layout, b.dirs
    b.claim()

    def ask(_store: SecretStore, _existing: dict[str, str]) -> None:
        log.warning(
            "no LLM credentials configured; set them up in the Scigent window or with %s --claude-setup-token",
            self_command(layout),
        )

    credentials, claude_cli_path = b.credentials(ask)
    b.database()
    env = b.core_env(credentials, claude_cli_path)
    migrate(layout, env, _rotate(dirs.logs / "migrate.log"), cwd=dirs.scigent_home)
    if b.stop_event.is_set():
        raise _Stopped()

    log_path = _rotate(dirs.logs / "core.log")
    log.info("running the headless check (timeout %.0fs)", args.core_timeout)
    proc = procs.spawn(smoke_argv(layout.python), log_path=log_path, env=env, cwd=dirs.scigent_home)
    deadline = time.monotonic() + args.core_timeout
    try:
        while True:
            try:
                code = proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if b.stop_event.is_set() or stop_file.exists():
                log.info("stop requested during the headless check")
                raise _Stopped()
            if time.monotonic() >= deadline:
                raise StageError(f"the headless check did not finish within {args.core_timeout:.0f}s. See {log_path}")
    finally:
        procs.stop(proc, name="headless check", grace_s=10)  # returns at once if it already exited
    if code != 0:
        log.error("the headless check failed (exit %s). See %s\n%s", code, log_path, procs.tail(log_path))
        return code
    log.info("headless check passed")
    return 0


def _run_qt(b: _Boot, stop_file: Path, focus_file: Path) -> int:
    """qt: this process is the app. Boot stages on a worker thread; the core runs in-process."""
    from scigent_launcher import qt_shell

    layout, dirs, settings = b.layout, b.dirs, b.settings

    def boot(handle: qt_shell.BootHandle) -> None:
        if b.args.fake_core:
            # CI entry-point smoke: the real window path with the scripted core; nothing else boots.
            handle.status("Loading Scigent (fake core)…")
            handle.run_on_gui(lambda: _add_app_dir(layout))
            preimport_qt_app()
            return
        handle.status("Checking credentials…")
        b.claim()

        def ask(store: SecretStore, existing: dict[str, str]) -> None:
            cli, source = claude_cli.find(layout)
            result = handle.ask_setup(
                existing,
                backend=store.backend,
                setup_cmd=f"{self_command(layout)} --claude-setup-token",
                cli_status=f"{source}: {cli}" if cli else f"not found -- install with: {claude_cli.INSTALL_HINT}",
                prefer=settings.worker_backend,
            )
            if result is not None:
                apply(result, store, settings)

        credentials, claude_cli_path = b.credentials(ask)
        handle.check_cancelled()
        handle.status("Starting the database…")
        b.database()
        handle.check_cancelled()
        env = b.core_env(credentials, claude_cli_path)
        handle.status("Updating the database schema…")
        migrate(layout, env, _rotate(dirs.logs / "migrate.log"), cwd=dirs.scigent_home)
        handle.check_cancelled()
        handle.status("Loading Scigent…")
        # os.environ / chdir are process-global and the GUI thread reads them (Qt's qgetenv,
        # fontconfig, the platform plugin): mutate them on the GUI thread, never from this worker.
        handle.run_on_gui(lambda: enter_core_env(layout, dirs, env))
        preimport_qt_app()

    def alive() -> str | None:
        if b.args.fake_core:
            return None
        if b.pg is not None and not b.pg.alive():
            return f"The database (PostgreSQL) stopped unexpectedly. See {b.pg.log_path}"
        return None

    options = qt_shell.QtOptions(
        smoke=b.args.ui_smoke,
        dialogs=not b.args.ui_smoke,
        logs_dir=dirs.logs,
        fake_core=bool(b.args.fake_core),
    )
    try:
        code = qt_shell.run_app(
            boot=boot,
            shutdown=b.stack.shutdown,
            alive=alive,
            stop_event=b.stop_event,
            stop_file=stop_file,
            focus_file=focus_file,
            options=options,
        )
        if b.args.ui_smoke and code == 0:
            log.info("UI smoke test passed")
        return code
    finally:
        b.stack.shutdown()  # idempotent; run_app already stopped the stack unless it never got that far
        stop_file.unlink(missing_ok=True)
        focus_file.unlink(missing_ok=True)
        log.info("stopped")


def enter_core_env(layout: Layout, dirs: UserDirs, env: dict[str, str]) -> None:
    """Give *this* process exactly the core environment (core.child_env) before the core is imported.

    Must run before the first ``import scigent``: the package reads the environment at import
    (scigent/onboarding.py ``maybe_autoload_env``: the nearest ``.env`` from the CWD, then
    ``<SCIGENT_HOME>/.env``, both filling only unset/blank keys). ``env`` carries the launcher
    marker (core.LAUNCHER_OWNED_ENV), so the CWD walk-up is skipped and only ``<SCIGENT_HOME>/.env``
    fills gaps, minus the keys the core refuses from env files. The CWD still moves to
    SCIGENT_HOME, as the headless check's does.
    """
    for key in [k for k in os.environ if k not in env]:
        del os.environ[key]
    os.environ.update(env)
    _add_app_dir(layout)
    os.chdir(dirs.scigent_home)


def _add_app_dir(layout: Layout) -> None:
    app_dir = str(layout.app_dir)
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)


def preimport_qt_app() -> None:
    """Import the Qt UI + in-process core on the boot worker so the GUI thread never waits on imports.
    (These modules create no QObjects at import time.)"""
    import importlib

    importlib.import_module("scigent.platforms.qt.app")
    for optional in ("scigent.platforms.qt.core.real_core", "scigent.platforms.qt.shell.main_window"):
        try:
            importlib.import_module(optional)
        except ModuleNotFoundError as exc:
            log.warning("optional Qt module %s unavailable: %s", optional, exc)


# -- credentials / Claude Code CLI --------------------------------------------------------------
def _has_llm_credential(stored: dict[str, str], env_file: Path) -> bool:
    names = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
    if any(stored.get(k) or os.environ.get(k, "").strip() for k in names):
        return True
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any(
        ln.split("=", 1)[0].strip() in names and ln.split("=", 1)[1].strip()
        for ln in lines
        if "=" in ln and not ln.lstrip().startswith("#")
    )


def self_command(layout: Layout) -> str:
    """How a user re-invokes this launcher from a terminal (shown in setup guidance)."""
    if os.environ.get("APPIMAGE"):
        return f'"{os.environ["APPIMAGE"]}"'
    macos_exe = layout.root.parent / "MacOS" / "Scigent"
    if layout.mode == "bundle" and macos_exe.exists():
        return f'"{macos_exe}"'
    script = Path(__file__).resolve().parent.parent / "launch.py"
    return f'"{layout.python}" "{script}"'


def _preflight_claude_cli(layout: Layout, backend: str, credentials: dict[str, str]) -> Path | None:
    """Locate the CLI for the claude_code backend; the path is exported to core as SCIGENT_CLAUDE_CLI_PATH."""
    if backend != "claude_code":
        return None
    cli, source = claude_cli.find(layout)
    if cli is None:
        raise StageError(
            "SCIGENT_WORKER_BACKEND=claude_code needs the Claude Code CLI, but it is neither bundled with "
            f"claude-agent-sdk nor installed. Install it with:  {claude_cli.INSTALL_HINT}. "
            "Or re-run setup with an Anthropic API key (--setup)."
        )
    log.info("Claude Code CLI (%s): %s", source, cli)
    if not (credentials.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")):
        log.warning("claude_code backend without CLAUDE_CODE_OAUTH_TOKEN: the worker falls back to ANTHROPIC_API_KEY")
    return cli


def claude_setup_token(layout: Layout, dirs: UserDirs) -> int:
    """Interactive: `claude setup-token`, then paste the printed token into the keychain."""
    if not interactive_terminal():
        print("--claude-setup-token needs an interactive terminal.", file=sys.stderr)
        return 2
    cli, source = claude_cli.find(layout)
    if cli is None:
        print(f"Claude Code CLI not found. Install it with:  {claude_cli.INSTALL_HINT}", file=sys.stderr)
        return 1
    print(f"Running {cli} setup-token ({source}) -- sign in with your Claude subscription.")
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")}
    import getpass
    import subprocess

    subprocess.run([str(cli), "setup-token"], env=env, check=False)
    print()
    token = getpass.getpass("Paste the token printed above (input hidden; Enter to cancel): ").strip()
    if not token:
        return 1
    if not token.startswith("sk-ant-"):
        print("That does not look like a Claude token (sk-ant-...); not saved.", file=sys.stderr)
        return 1
    store = SecretStore(dirs.config)
    store.save({"CLAUDE_CODE_OAUTH_TOKEN": token})
    settings_path = dirs.config / "launcher.json"
    settings = Settings.load(settings_path)
    settings.setup_done = True
    settings.worker_backend = "claude_code"
    settings.save(settings_path)
    print(f"Saved to {store.backend}. Scigent will use your Claude subscription (restart Scigent if running).")
    return 0


def request_stop(dirs: UserDirs, timeout_s: float = 90) -> int:
    info = _running_instance(dirs)
    if not info:
        print("Scigent is not running.")
        return 0
    dirs.run.mkdir(parents=True, exist_ok=True)
    (dirs.run / "stop.request").write_text("stop\n", encoding="utf-8")
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not procs.pid_alive(int(info["pid"])):
            print("Scigent stopped.")
            return 0
        time.sleep(0.5)
    print(f"Scigent (pid {info['pid']}) did not stop within {timeout_s:.0f}s.", file=sys.stderr)
    return 1


def status(dirs: UserDirs) -> int:
    """Pid only: the core runs inside the window process (no HTTP endpoint to probe)."""
    info = _running_instance(dirs)
    if not info:
        print("Scigent is not running.")
        return 3
    kind = "desktop window" if info.get("ui") == "qt" else f"ui {info.get('ui') or 'unknown'}"
    print(f"Scigent running: pid {info['pid']} ({kind})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dirs = user_dirs(args.data_dir)
    layout = discover_layout(args.bundle_root, pg_bin=args.pg_bin, python=args.python)

    if args.dry_run:
        _setup_logging(None, args.verbose)
        settings = Settings.load(dirs.config / "launcher.json")
        pg_port = settings.pg_port if port_free(settings.pg_port) else pick_port(settings.pg_port)
        print_plan(layout, dirs, settings, args.pg_port or pg_port, requested_ui(args))
        return 0
    if args.fake_core and not args.ui_smoke:
        print("--fake-core is a CI switch for --ui-smoke only.", file=sys.stderr)
        return 2
    if args.stop:
        return request_stop(dirs, timeout_s=args.stop_timeout)
    if args.status:
        return status(dirs)
    if args.claude_setup_token:
        return claude_setup_token(layout, dirs)

    _setup_logging(dirs.logs, args.verbose)
    log.info("scigent launcher %s (%s mode, root %s)", __version__, layout.mode, layout.root)
    stop_event = threading.Event()
    install_signal_handlers(stop_event)
    quiet = args.smoke_test or args.ui_smoke
    try:
        return run(args, layout, dirs, stop_event)
    except StageError as exc:
        log.error("%s", exc)
        if not quiet:
            _notify_failure(str(exc), dirs)
        return 1
    except FileNotFoundError as exc:
        log.error("missing component: %s", exc)
        if not quiet:
            _notify_failure(str(exc), dirs)
        return 1
    except Exception as exc:  # noqa: BLE001 - pythonw/Finder/desktop launches have no console
        log.exception("Scigent failed unexpectedly")
        if not quiet:
            _notify_failure(f"{type(exc).__name__}: {exc}", dirs)
        return 1


def install_signal_handlers(stop_event: threading.Event) -> None:
    """Main thread only (Python's rule). Handlers just set ``stop_event``: the headless check's wait
    loop and the qt shell's supervise timer both watch it, so shutdown always runs the normal path."""

    def _on_signal(signum, _frame):  # noqa: ARG001
        log.info("signal %s received; shutting down", signum)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None), getattr(signal, "SIGBREAK", None)):
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):  # not the main thread (embedders, tests)
                log.debug("cannot install a handler for signal %s", sig)


def _no_controlling_tty() -> bool:
    try:
        with open("/dev/tty"):
            return False
    except OSError:
        return True


def _notify_failure(message: str, dirs: UserDirs) -> None:
    """Without a console (pythonw / Finder / desktop entry) a log line is invisible; show a dialog.

    Only when nobody can read stderr: Windows -> pythonw (stderr is None); macOS/Linux -> no
    controlling terminal and not under CI. Piped stderr (scripts, CI) never gets a modal dialog."""
    if os.environ.get("CI") or os.environ.get("SCIGENT_LAUNCHER_NO_DIALOG"):
        return
    if IS_WINDOWS:
        if sys.stderr is not None:
            return
    elif sys.stderr is not None and (sys.stderr.isatty() or not _no_controlling_tty()):
        return
    text = f"Scigent failed to start.\n\n{message.splitlines()[0]}\n\nLogs: {dirs.logs}"
    try:
        if IS_WINDOWS:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, text, "Scigent", 0x10)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            import subprocess

            script = f'display alert "Scigent" message {json.dumps(text)} as critical'
            subprocess.run(["osascript", "-e", script], timeout=120, check=False)
        else:
            import shutil
            import subprocess

            if shutil.which("notify-send"):
                subprocess.run(["notify-send", "-u", "critical", "Scigent", text], timeout=10, check=False)
    except Exception:  # noqa: BLE001 — best effort only
        pass
