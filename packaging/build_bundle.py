#!/usr/bin/env python3
"""Assemble the OS-neutral scigent bundle directory (python/ pgsql/ app/ launcher/ bundle.json).

Called by packaging/{linux,macos,windows}/build_*.  Runs on the build host's Python >= 3.11
(stdlib only) and needs ``uv`` on PATH. Builds for the host OS/arch only: the bundled CPython
and every compiled wheel are host-native.

Steps
  1. python/   ``uv python install`` (python-build-standalone: relocatable CPython, PSF + MIT)
  2. deps      ``uv pip install <repo>[qt,...]`` into that interpreter (honours [tool.uv.sources],
               i.e. the CPU-only torch index on Linux and the git-pinned forks), then uninstall the
               ``scigent`` dist itself: the app runs from app/ in source layout because
               scigent/state/db.py resolves alembic.ini as a sibling of the scigent/ package.
               The ``qt`` extra (PySide6-Essentials + Pygments) is always installed: the native
               window is the default UI. Qt's developer tools (Designer, Linguist, qml* ...) are
               pruned; the Qt imports the app needs are verified.
  2b. icons    copied, never rendered, from the committed branding/icons/ (built by
               branding/tools/make_icons.py): icons/{scigent.ico, scigent.icns, png/, hicolor/,
               svg/, template/} + icons/scigent.png (= png/scigent-512.png) + icons/brand/
               (= branding/svg/*.svg). The OS build scripts and the launcher read these. The Qt
               window icon ships with app/ (the committed scigent/platforms/qt/shell/resources/).
  3. app/      scigent/, alembic/, alembic.ini, LICENSE, pyproject.toml
  4. launcher/ packaging/launcher
  5. pgsql/    copied from --pg-prefix (built by packaging/postgres/*)
  6. byte-compile app/ + launcher/ (read-only installs such as AppImage cannot write pycache)
  7. bundle.json

Example:
  python packaging/build_bundle.py --out packaging/build/linux/AppDir --pg-prefix packaging/build/pg
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import tomllib

PACKAGING = Path(__file__).resolve().parent
REPO = PACKAGING.parent
IS_WINDOWS = sys.platform == "win32"
EXE = ".exe" if IS_WINDOWS else ""


def sh(*argv: str | Path, env: dict | None = None, cwd: Path | None = None) -> None:
    print("+", " ".join(map(str, argv)), flush=True)
    subprocess.run([str(a) for a in argv], check=True, env=env, cwd=cwd)


def versions() -> dict[str, str]:
    out = {}
    for line in (PACKAGING / "versions.env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def bundled_python(out: Path) -> Path:
    return out / "python" / ("python.exe" if IS_WINDOWS else "bin/python3")


def step_python(out: Path, work: Path, version: str) -> Path:
    dest = out / "python"
    if dest.exists():
        shutil.rmtree(dest)
    install_dir = work / "uv-python"
    env = dict(os.environ, UV_PYTHON_INSTALL_DIR=str(install_dir))
    sh("uv", "python", "install", version, env=env)
    candidates = sorted(p for p in install_dir.glob(f"cpython-{version}*") if p.is_dir() and not p.is_symlink())
    if not candidates:
        sys.exit(f"uv did not produce a cpython-{version}* directory under {install_dir}")
    shutil.copytree(candidates[-1], dest, symlinks=True)
    for marker in dest.rglob("EXTERNALLY-MANAGED"):
        marker.unlink()  # this interpreter is private to the bundle; we install into it directly
    py = bundled_python(out)
    sh(py, "-c", "import sys, ssl, sqlite3; print(sys.version)")
    return py


#: Always installed: the desktop UI. Extra extras (--extras) are added to it.
REQUIRED_EXTRAS = ("qt",)
#: Qt developer tools shipped inside the PySide6-Essentials wheel that the app never runs
#: (Designer/Linguist/Assistant GUIs, QML tooling). Matched on the file stem, any OS (.exe/.app/none).
QT_DEV_TOOLS = {
    "designer", "assistant", "linguist", "lupdate", "lrelease", "qmlls", "qmlformat", "qmllint",
    "qmlcachegen", "qmltyperegistrar", "qmlimportscanner", "qmlprofiler", "qmltestrunner", "qsb",
    "balsam", "balsamui", "svgtoqml", "androiddeployqt", "androidtestrunner",
}  # fmt: skip
#: Parts of the PySide6-Essentials wheel a QtWidgets app never loads at run time: C++ headers and
#: binding-generator inputs, QML modules (no QtQuick UI), and type stubs. Paths relative to the
#: PySide6 package. QtQuick*/QtQml* LIBRARIES stay: whether QtWidgets/QtSvg/QtNetwork link them is not
#: verified per platform yet (QT_IMPORT_CHECK would catch a wrong prune; OPEN_QUESTIONS.md).
QT_UNUSED_DIRS = ("include", "typesystems", "glue", "scripts", "examples", "Qt/qml", "qml")
QT_UNUSED_GLOBS = ("*.pyi",)
QT_IMPORT_CHECK = (
    "import PySide6, PySide6.QtCore, PySide6.QtGui, PySide6.QtWidgets, PySide6.QtSvg, PySide6.QtNetwork; "
    "import pygments, pypdfium2; print('PySide6', PySide6.__version__, 'Qt', PySide6.QtCore.qVersion())"
)


def extras_with_required(extras: str) -> str:
    chosen = [e.strip() for e in extras.split(",") if e.strip()]
    return ",".join(dict.fromkeys([*REQUIRED_EXTRAS, *chosen]))


def _tree_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink())


def pyside_dir(py: Path) -> Path:
    out = subprocess.run(
        [str(py), "-s", "-c", "import importlib.util as u, pathlib as p; print(p.Path(u.find_spec('PySide6').origin).parent)"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    return Path(out)


def step_qt(py: Path) -> dict[str, int]:
    """Prune what a QtWidgets app never runs from the PySide6 wheel (developer tools, headers,
    binding-generator inputs, QML modules, stubs) and verify the imports the UI needs.

    Returns ``{"before": bytes, "after": bytes}`` for bundle.json. (Translations stay: Qt's own
    dialogs use them. macOS universal2 thinning happens in build_macos.sh, per target arch.)
    """
    root = pyside_dir(py)
    before = _tree_size(root)
    removed = []
    for base in (root, root / "Qt" / "bin", root / "Qt" / "libexec"):
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            stem = entry.name.lower().removesuffix(".exe").removesuffix(".app")
            if stem in QT_DEV_TOOLS:
                shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
                removed.append(entry.name)
    for rel in QT_UNUSED_DIRS:
        target = root / rel
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
            removed.append(rel + "/")
    stubs = [f for pattern in QT_UNUSED_GLOBS for f in root.rglob(pattern) if f.is_file()]
    for f in stubs:
        f.unlink()
    if stubs:
        removed.append(f"{len(stubs)} stub files")
    after = _tree_size(root)
    print(f"PySide6: pruned {sorted(removed)}; {before / 1e6:.0f} MB -> {after / 1e6:.0f} MB on disk", flush=True)
    sh(py, "-s", "-c", QT_IMPORT_CHECK)
    return {"before": before, "after": after}


BRANDING = REPO / "branding"
#: Files and trees copied from branding/icons/ into <bundle>/icons/ (docs/UI_PHASE_B.md §2.8).
ICON_FILES = ("scigent.ico", "scigent.icns")
ICON_TREES = ("png", "hicolor", "svg", "template")


def step_icons(out: Path, branding: Path = BRANDING) -> Path:
    """Copy the committed icon set into <bundle>/icons/ (no rendering, no Qt on the build host)."""
    src = branding / "icons"
    icons = out / "icons"
    if icons.exists():
        shutil.rmtree(icons)
    icons.mkdir(parents=True)
    for name in ICON_FILES:
        if not (src / name).is_file():
            sys.exit(f"{src / name} missing -- run branding/tools/make_icons.py")
        shutil.copy2(src / name, icons / name)
    for name in ICON_TREES:
        shutil.copytree(src / name, icons / name)
    shutil.copy2(src / "png" / "scigent-512.png", icons / "scigent.png")  # AppImage root, launcher
    brand = icons / "brand"
    brand.mkdir()
    for svg in sorted((branding / "svg").glob("*.svg")):
        shutil.copy2(svg, brand / svg.name)  # currentColor kept; the launcher splash tints it
    return icons


def step_deps(py: Path, extras: str) -> None:
    extras = extras_with_required(extras)
    target = f"{REPO}[{extras}]" if extras else str(REPO)
    common = ["--python", str(py), "--break-system-packages"]
    # keyring: launcher-only dependency (OS keychain for LLM credentials; see secrets_store.py).
    sh("uv", "pip", "install", *common, "--link-mode=copy", "--compile-bytecode", target, "keyring>=25")
    # psutil is a core dependency (process-tree kill + capacity probes); fail the build, not the
    # first session, if the bundled interpreter cannot import it.
    sh(py, "-s", "-c", "import psutil; print('psutil', psutil.__version__)")
    # Keep the dependencies, drop the installed scigent copy: app/ is the one that runs.
    sh("uv", "pip", "uninstall", *common, "scigent")


def check_claude_cli(py: Path, allow_missing: bool) -> None:
    """claude-agent-sdk's per-platform wheels embed the Claude Code CLI at _bundled/claude[.exe];
    the pure-Python fallback wheel (unsupported platforms) does not."""
    probe = (
        "import importlib.util as u, pathlib as p, sys; s = u.find_spec('claude_agent_sdk'); "
        "b = p.Path(s.origin).parent / '_bundled' / ('claude.exe' if sys.platform == 'win32' else 'claude'); "
        "print(b if b.is_file() else '')"
    )
    found = subprocess.run([str(py), "-s", "-c", probe], capture_output=True, text=True, check=True).stdout.strip()
    if found:
        print(f"Claude Code CLI bundled by claude-agent-sdk: {found}", flush=True)
    elif allow_missing:
        print(
            "WARNING: claude-agent-sdk has no bundled CLI on this platform; claude_code backend needs a system `claude`"
        )
    else:
        sys.exit(
            "claude-agent-sdk installed without its bundled Claude Code CLI (pure wheel?). Use --allow-missing-claude-cli to accept."
        )


def _ignore_for_app(directory: str, names: list[str]) -> set[str]:
    # node_modules: a checkout from before the browser UI was removed (2026-12-22) can still hold an
    # ignored frontend tree; never ship it.
    return {n for n in names if n in {"__pycache__", ".pytest_cache", "node_modules"} or n.endswith(".pyc")}


#: The removed browser platform. Git leaves its IGNORED files (node_modules/, dist/) behind in an old
#: checkout; copying them would silently ship hundreds of MB of stale frontend.
LEFTOVER_WEB = REPO / "scigent" / "platforms" / "web"


def step_app(out: Path) -> None:
    app = out / "app"
    if app.exists():
        shutil.rmtree(app)
    if LEFTOVER_WEB.exists():
        sys.exit(f"remove the left-over {LEFTOVER_WEB} (the browser UI was removed; it holds only ignored build files)")
    app.mkdir(parents=True)
    shutil.copytree(REPO / "scigent", app / "scigent", ignore=_ignore_for_app)
    shutil.copytree(REPO / "alembic", app / "alembic", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("alembic.ini", "LICENSE", "pyproject.toml"):
        shutil.copy2(REPO / name, app / name)


def step_launcher(out: Path) -> None:
    dest = out / "launcher"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(PACKAGING / "launcher", dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"))


def step_postgres(out: Path, prefix: Path) -> str:
    for tool in ("postgres", "initdb", "pg_ctl", "pg_isready"):
        if not (prefix / "bin" / f"{tool}{EXE}").exists():
            sys.exit(f"{prefix}/bin/{tool}{EXE} missing -- build it with packaging/postgres/*")
    if not (prefix / "share" / "extension" / "vector.control").exists():
        sys.exit(f"pgvector missing from {prefix}/share/extension")
    dest = out / "pgsql"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(prefix, dest, symlinks=True, ignore=shutil.ignore_patterns("include", "doc", "*.pdb", "pgAdmin*"))
    res = subprocess.run(
        [str(dest / "bin" / f"postgres{EXE}"), "--version"], capture_output=True, text=True, check=True
    )
    print(res.stdout.strip(), flush=True)
    return res.stdout.strip()


def git_sha() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True, help="bundle root to (re)create")
    ap.add_argument("--work", type=Path, help="scratch dir (default: <out>/../work)")
    ap.add_argument("--pg-prefix", type=Path, help="PostgreSQL+pgvector install prefix to embed")
    ap.add_argument(
        "--extras", default="", help="additional scigent extras, e.g. 'document' (the 'qt' extra is always installed)"
    )
    ap.add_argument("--skip-python", action="store_true", help="reuse an existing <out>/python")
    ap.add_argument("--skip-postgres", action="store_true", help="for launcher-only testing")
    ap.add_argument("--allow-missing-claude-cli", action="store_true")
    args = ap.parse_args()

    v = versions()
    out: Path = args.out.resolve()
    work = (args.work or out.parent / "work").resolve()
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    if args.skip_python:
        py = bundled_python(out)
        if not py.exists():
            sys.exit(f"--skip-python but {py} does not exist")
    else:
        py = step_python(out, work, v["PYTHON_VERSION"])
        step_deps(py, args.extras)
    qt_sizes = step_qt(py)
    check_claude_cli(py, args.allow_missing_claude_cli)
    step_app(out)
    step_launcher(out)
    step_icons(out)
    pg_version = "none"
    if not args.skip_postgres:
        if not args.pg_prefix:
            sys.exit("--pg-prefix is required (or --skip-postgres)")
        pg_version = step_postgres(out, args.pg_prefix.resolve())

    sh(py, "-m", "compileall", "-q", "-j", "0", out / "app", out / "launcher")

    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    meta = {
        "name": "Scigent",
        "version": project["version"],
        "git_sha": git_sha(),
        "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "platform": f"{sys.platform}-{platform.machine().lower()}",
        "python": subprocess.run(
            [str(py), "-c", "import sys;print(sys.version.split()[0])"], capture_output=True, text=True
        ).stdout.strip(),
        "postgres": pg_version,
        "pgvector": v["PGVECTOR_VERSION"],
        "extras": extras_with_required(args.extras),
        "pyside6": subprocess.run(
            [str(py), "-s", "-c", "import PySide6; print(PySide6.__version__)"], capture_output=True, text=True
        ).stdout.strip(),
        "pyside6_bytes": qt_sizes,  # PySide6 package size before/after pruning
    }
    (out / "bundle.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta, indent=2))
    sh(py, "-s", "-E", out / "launcher" / "launch.py", "--dry-run", "--data-dir", work / "dryrun-data")
    return 0


if __name__ == "__main__":
    sys.exit(main())
