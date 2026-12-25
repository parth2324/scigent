"""Where things are: the installed bundle (read-only) and the per-user data dirs (writable).

Bundle layout (identical on every OS; produced by ``packaging/build_bundle.py``)::

    <root>/bundle.json      build metadata; its presence marks "bundle mode"
    <root>/python/          relocatable CPython (python-build-standalone) + all app deps
    <root>/pgsql/           PostgreSQL bin/ lib/ share/ with pgvector installed
    <root>/app/             scigent/ alembic/ alembic.ini  (source layout: scigent/state/db.py
                            locates alembic.ini as a sibling of the scigent/ package)
    <root>/launcher/        this package + launch.py
    <root>/icons/           copied from branding/icons (scigent.ico/.icns/.png, png/, hicolor/,
                            svg/, template/) + brand/ (branding/svg/*.svg, currentColor kept)

Without ``bundle.json`` the launcher runs in "dev mode" against the repository checkout it lives
in (``<repo>/packaging/launcher/...``), the current interpreter, and a Postgres found on PATH.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "Scigent"  # user-visible; also the Windows/macOS directory name
APP_ID = "scigent"  # lowercase id for XDG dirs

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
EXE = ".exe" if IS_WINDOWS else ""

_LAUNCHER_DIR = Path(__file__).resolve().parent.parent  # .../launcher


@dataclass(frozen=True)
class Layout:
    mode: str  # "bundle" | "dev"
    root: Path
    python: Path  # interpreter for alembic + the headless smoke child (console variant on Windows)
    app_dir: Path  # goes on the children's PYTHONPATH; contains scigent/ and alembic.ini
    pg_bin: Path | None  # None => not found (reported by preflight)

    @property
    def alembic_ini(self) -> Path:
        return self.app_dir / "alembic.ini"

    def pg_tool(self, name: str) -> Path:
        if self.pg_bin is None:
            raise FileNotFoundError(f"PostgreSQL binaries not found (needed: {name})")
        return self.pg_bin / f"{name}{EXE}"


def _console_python(exe: Path) -> Path:
    """On Windows the GUI shortcut runs pythonw.exe; children use python.exe (+ CREATE_NO_WINDOW)."""
    if IS_WINDOWS and exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.exists():
            return candidate
    return exe


def _bundle_python(root: Path) -> Path:
    if IS_WINDOWS:
        return root / "python" / "python.exe"
    return root / "python" / "bin" / "python3"


def _has_server_tools(bindir: Path) -> bool:
    # A client-only pg_config (e.g. Strawberry Perl's on Windows) reports a bindir with no server.
    return (bindir / f"pg_ctl{EXE}").is_file() and (bindir / f"postgres{EXE}").is_file()


def _find_pg_bin_on_path() -> Path | None:
    pg_config = shutil.which("pg_config")
    if pg_config:
        import subprocess

        try:
            out = subprocess.run([pg_config, "--bindir"], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                bindir = Path(out.stdout.strip())
                if _has_server_tools(bindir):
                    return bindir
        except (OSError, subprocess.SubprocessError):
            pass
    postgres = shutil.which("postgres")
    if postgres and _has_server_tools(Path(postgres).parent):
        return Path(postgres).parent
    return None


def discover_layout(
    bundle_root: Path | None = None,
    pg_bin: Path | None = None,
    python: Path | None = None,
    app_dir: Path | None = None,
) -> Layout:
    root = bundle_root or Path(os.environ.get("SCIGENT_LAUNCHER_BUNDLE_ROOT") or _LAUNCHER_DIR.parent)
    if (root / "bundle.json").exists():
        return Layout(
            mode="bundle",
            root=root,
            python=python or _bundle_python(root),
            app_dir=app_dir or root / "app",
            pg_bin=pg_bin or root / "pgsql" / "bin",
        )
    # Dev mode: launcher lives at <repo>/packaging/launcher.
    repo = app_dir or _LAUNCHER_DIR.parent.parent
    return Layout(
        mode="dev",
        root=repo,
        python=python or _console_python(Path(sys.executable)),
        app_dir=repo,
        pg_bin=pg_bin or _find_pg_bin_on_path(),
    )


def _default_root() -> Path:
    return Path(os.environ.get("SCIGENT_LAUNCHER_BUNDLE_ROOT") or _LAUNCHER_DIR.parent)


def icons_dir(bundle_root: Path | None = None) -> Path:
    """``<bundle>/icons`` in bundle mode; ``<repo>/branding/icons`` in dev mode (same ``png/`` set).

    Path only (no Qt, no ``scigent`` import, no Postgres probe): the launcher brands its splash
    and dialogs before the app is importable. The directory may not exist; callers degrade.
    """
    root = bundle_root or _default_root()
    if (root / "bundle.json").exists():
        return root / "icons"
    return _LAUNCHER_DIR.parent.parent / "branding" / "icons"


def brand_svg(name: str, bundle_root: Path | None = None) -> Path:
    """``scigent-<name>.svg`` (mark, wordmark, logo): ``<bundle>/icons/brand`` or ``<repo>/branding/svg``."""
    root = bundle_root or _default_root()
    if (root / "bundle.json").exists():
        return root / "icons" / "brand" / f"scigent-{name}.svg"
    return _LAUNCHER_DIR.parent.parent / "branding" / "svg" / f"scigent-{name}.svg"


@dataclass(frozen=True)
class UserDirs:
    data: Path  # durable app data: pgdata/, home/ (SCIGENT_HOME)
    config: Path  # launcher.json (ports, generated DB password)
    logs: Path
    run: Path  # runtime state: launcher.pid.json, stop.request

    @property
    def pgdata(self) -> Path:
        return self.data / "pgdata"

    @property
    def scigent_home(self) -> Path:
        return self.data / "home"

    def all(self) -> list[Path]:
        return [self.data, self.config, self.logs, self.run]


def user_dirs(override: Path | None = None) -> UserDirs:
    """Per-OS conventional locations; ``override`` (``--data-dir``) puts everything under one root."""
    override = override or (
        Path(os.environ["SCIGENT_LAUNCHER_DATA_DIR"]) if os.environ.get("SCIGENT_LAUNCHER_DATA_DIR") else None
    )
    if override:
        base = override.expanduser().resolve()
        return UserDirs(data=base, config=base / "config", logs=base / "logs", run=base / "run")

    home = Path.home()
    if IS_WINDOWS:
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / APP_NAME
        roaming = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / APP_NAME
        return UserDirs(data=local, config=roaming, logs=local / "logs", run=local / "run")
    if IS_MACOS:
        support = home / "Library" / "Application Support" / APP_NAME
        return UserDirs(
            data=support, config=support / "config", logs=home / "Library" / "Logs" / APP_NAME, run=support / "run"
        )

    def xdg(var: str, default: Path) -> Path:
        value = os.environ.get(var, "").strip()
        return Path(value) if value and Path(value).is_absolute() else default

    data = xdg("XDG_DATA_HOME", home / ".local" / "share") / APP_ID
    config = xdg("XDG_CONFIG_HOME", home / ".config") / APP_ID
    state = xdg("XDG_STATE_HOME", home / ".local" / "state") / APP_ID
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    run = Path(runtime) / APP_ID if runtime else state / "run"
    return UserDirs(data=data, config=config, logs=state / "logs", run=run)
