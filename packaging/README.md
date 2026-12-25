# Scigent desktop packaging

Three OS builds of one bundle layout, started by one launcher. Clicking the app opens the native
**Qt window** (PySide6, core running in-process). It is the only UI: no process serves HTTP, and
sharing a session is a static HTML file written by the window's "Export Share…" action.

| OS | Artifact(s) | Build script | CI workflow |
|---|---|---|---|
| Linux x86_64/aarch64 | `Scigent-<ver>-<arch>.AppImage`, `Scigent-<ver>-linux-<arch>.tar.gz` | `linux/build_linux.sh` | `.github/workflows/package-linux.yml` |
| macOS 14+ (host arch, arm64 in CI) | `Scigent.app` inside `Scigent-<ver>-macos-<arch>.dmg` | `macos/build_macos.sh` | `.github/workflows/package-macos.yml` |
| Windows x64 | `Scigent-<ver>-windows-x64-setup.exe` (Inno Setup, per-user), `Scigent-<ver>-windows-x64.zip` (run `Scigent.exe`) | `windows/build_windows.ps1` | `.github/workflows/package-windows.yml` |

Outputs go to `packaging/build/<os>/`, which is git-ignored. Open decisions are listed in [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md).

## Bundle layout (all OSes)

```
<root>/                      Linux: AppDir root    macOS: Scigent.app/Contents/Resources    Windows: install dir
  bundle.json                build metadata; its presence switches the launcher to "bundle mode"
  python/                    relocatable CPython 3.12 (python-build-standalone via `uv python install`)
                             + every scigent dependency + the `qt` extra (PySide6-Essentials, Pygments)
                             + keyring, installed into its site-packages
  icons/                     copied (not rendered) from the committed branding/icons/: scigent.ico,
                             scigent.icns, png/, hicolor/, svg/, template/, scigent.png (= png/scigent-512.png)
                             and brand/ (branding/svg/*.svg). The OS scripts and the launcher splash read it.
  pgsql/                     PostgreSQL 17 + pgvector (bin/ lib/ share/)
  app/                       scigent/ alembic/ alembic.ini   (source layout, see below)
  launcher/                  launch.py + scigent_launcher/   (this directory's launcher/)
```

`app/` keeps the repo's source layout because `scigent/state/db.py` finds `alembic.ini` as a sibling of the `scigent/` package. The installed `scigent` wheel is removed after its dependencies are installed, which leaves `app/` as the only copy (it reaches the children through `PYTHONPATH`).

Versions are pinned in [`versions.env`](versions.env); the Qt pin (`PySide6-Essentials==6.12.1`) lives in
the `qt` extra of `pyproject.toml` and is mirrored there as `PYSIDE6_VERSION`.

**Bundle size delta of the Qt UI.** PySide6-Essentials + shiboken6 6.12.1 install to about
190 MB on win_arm64 (measured). `build_bundle.py` prunes Qt's developer tools (Designer,
Assistant, Linguist, qmlls, ...), which brings that to 177 MB. Wheel sizes are 82 MB (win_amd64),
85 MB (manylinux x86_64) and 116 MB (macOS universal2, so expect roughly twice the Windows size
installed). Compressed artifacts grow by roughly the wheel size. That is small next to torch.
The Linux AppImage also carries about 0.3 MB of xcb-util libraries (see below).

## How startup works

`launcher/launch.py`, using the bundled interpreter with `-s -E`. The Qt desktop window is the only UI;
`--ui` picks between it and a headless check:

* **`--ui qt` (default):** the launcher process *is* the app. Qt owns the main thread (macOS requires
  that; it's done the same everywhere). A splash appears before anything else. Stages 0–2a run on a
  worker thread. The core then runs **in this process** (`scigent.platforms.qt` `RealCore`, which
  constructs the gateway and a `scigent.session_host.SessionHost` on a private event loop; no HTTP
  anywhere). Crash isolation comes from the separate `claude` CLI worker processes and PostgreSQL,
  which run in their own processes.
* **`--ui none` / `--smoke-test`:** headless boot-and-exit. Stages 1–2 (PostgreSQL, migrations), then
  `python -m scigent.session_host.smoke` (constructs the gateway and session host, starts and closes
  them) under a `--core-timeout` budget; the launcher exits with its code and stops PostgreSQL. No
  window, and nothing about the run is saved to `launcher.json`.

The stages:

0. **Credentials (first run or `--setup`)**: if no Claude credential exists, the launcher asks for one. Under `qt` this is a native dialog over the splash (same validation and backend choice; `qt_setup.py`). Otherwise it uses getpass prompts when a terminal is attached. You can enter a Claude subscription token (`CLAUDE_CODE_OAUTH_TOKEN`, created with `--claude-setup-token`), an `ANTHROPIC_API_KEY`, or both, plus an `OPENAI_API_KEY`. Values go to the OS keychain (`keyring`), or to a 0600 `credentials.env` if no keychain is available. A token selects `SCIGENT_WORKER_BACKEND=claude_code`; when that backend is in use, the launcher checks that the Claude Code CLI exists (bundled in the claude-agent-sdk wheel, else found on the system).
1. **DB server**: on first run, `initdb` (scram-sha-256, random superuser password, `--no-locale`, UTF8). Then it starts `postgres` on `127.0.0.1:<pg port>` with Unix sockets off (Windows goes through `pg_ctl start`, which drops an elevated token). It waits for `pg_isready`, creates database `scigent` with `psql` (which also confirms the password works), and checks that `vector` is available.
2. **Core**: runs `python -m alembic -c app/alembic.ini upgrade head` (child process). Then:
   * `qt`: the core's environment (listed below) is applied to this process, the CWD moves to `SCIGENT_HOME`, and only then is `scigent` imported, on the worker thread (`import scigent` reads `.env` files). `RealCore.start` runs on the Qt IO pool. Core logging goes to `core.log`, and native crashes (faulthandler) go to `crash.log`.
   * `none`: the smoke child above, with the same environment.
3. **UI** (`qt`): the main window (`MainWindow`) replaces the splash. Native style (windows11 / macOS / Fusion), and light/dark follows the system live.

The launcher then supervises: a 500 ms `QTimer` on the GUI thread watches signals (the handlers live in `main()` and only set an event), `stop.request` (`--stop`), `focus.request` (a second launch raises the running window) and PostgreSQL's liveness. Closing the window, Cmd+Q (Qt's macOS app menu), Ctrl-C, SIGTERM, `--stop` or PostgreSQL dying all take the same path: the window shows "Stopping Scigent…", then `core.shutdown()` runs (the memory sweep, deliberately not time-bounded), then PostgreSQL stops (fast) and the pidfile is removed. The GUI thread keeps painting throughout, because every step runs on a thread while events are pumped.

A second launch while one is running hands off and exits: it raises the running window. A pidfile left by an old browser-UI instance is never opened in a browser; the launcher logs "already running (pid N, url U); stop it with --stop" and exits 0.

If the Qt UI can't start (no PySide6 in a dev venv, no display, or missing X11 libraries on Linux, which are checked with `ldd` before Qt can abort), the launcher stops with an error dialog that says why. There is no other UI to fall back to.

Environment the launcher gives the core (names come from `scigent/config.py`):
`SCIGENT_HOME`, `SCIGENT_DB_HOST=127.0.0.1`, `SCIGENT_DB_PORT`, `SCIGENT_DB_USER=postgres`, `SCIGENT_DB_PASSWORD`, `SCIGENT_DB_NAME=scigent`, `SCIGENT_DISABLE_ORG_HYDRATION=1`, `DISABLE_AUTOUPDATER=1`, `PYTHONPATH=<root>/app`, stored credentials, and `SCIGENT_WORKER_BACKEND` if setup chose one. Inherited `SCIGENT_DATABASE_URL`, `SCIGENT_DB_*`, the obsolete `SCIGENT_WEB_HOST/LISTEN_PORT` and `SCIGENT_CONFIG_SSM_ENV` are dropped so a developer's shell can't redirect the desktop app. A credential you export yourself takes precedence over the stored one.

The PostgreSQL port sticks between runs. The default is 55432, not 5432, so it won't collide with a developer's own server; the launcher moves to the next free port only when the saved one is in use.

### Launcher commands

```
launch.py                 start everything in the Scigent window (default --ui qt)
launch.py --dry-run       print the resolved boot plan (paths, ports, commands, Qt/thread plan); writes nothing
launch.py --smoke-test    headless: postgres, migrations, scigent.session_host.smoke, shut down; exit 0/1 (CI) (= --ui none)
launch.py --ui-smoke      boot the Qt path (postgres, migrations, in-process core, main window), close, exit 0/1 (CI)
launch.py --setup         re-run the credential step
launch.py --claude-setup-token   run `claude setup-token` in this terminal and store the token
launch.py --status | --stop
launch.py --ui qt|none    (never saved)
launch.py --data-dir DIR | --pg-port N | --core-timeout S
```

`--no-browser`, `--with-web` and `--port` were removed with the browser UI; passing them is a usage error (exit 2).

Entry points (all start the Qt window by default):

| OS | Entry | Notes |
|---|---|---|
| Windows | `Scigent.exe` (installer shortcuts: Scigent, Stop Scigent, Scigent setup; portable zip) | GUI-subsystem C stub (`windows/scigent_stub.c` + `scigent.rc`): runs `python\pythonw.exe -s -E launcher\launch.py <args>` with no console, waits, and forwards the exit code. It carries the icon and version resource. AppUserModelID `Scigent.Desktop` is set by the stub, the Python process and the shortcuts, so the taskbar, pins and toasts group as Scigent (a test pins all three). `Scigent.cmd` is the console entry for troubleshooting. Built with MSVC in CI (clang/MinGW fallback). |
| macOS | `Scigent.app/Contents/MacOS/Scigent` | C stub (`macos/scigent_stub.c`) that **embeds** the bundled libpython (`-s -E` equivalent, `sys.executable` = `Resources/python/bin/python3`), so `NSBundle.mainBundle` is Scigent.app: Dock/menu name "Scigent", Quit/Cmd+Q, `.icns` icon. `Info.plist`: `LSMinimumSystemVersion` 14.0 (Qt 6.12's floor, `MACOS_MIN_VERSION`), `NSHighResolutionCapable`, `NSRequiresAquaSystemAppearance=false` (Dark Mode). Compiled by `build_macos.sh` with the Xcode CLT; its libpython reference is rewritten to `@executable_path/../Resources/python/lib`. |
| Linux | `AppRun` (AppImage/tarball), `scigent.desktop` | On Wayland sessions `QT_QPA_PLATFORM=wayland;xcb` (Wayland first, XWayland fallback); an explicit `QT_QPA_PLATFORM` wins. `StartupWMClass`/`RESOURCE_NAME`/`desktopFileName` = `scigent` group the window with the menu entry. |

**Linux runtime libraries.** PySide6's wheels carry Qt but link a few system libraries. Desktop distros have
`libX11/libxcb`, `libEGL/libGL`, `fontconfig`, `libxkbcommon` and `dbus`. The xcb-util family is often missing,
above all **`libxcb-cursor0`**, which Qt ≥ 6.5's X11 plugin requires. `build_linux.sh` therefore bundles
`libxcb-cursor`, `-icccm`, `-image`, `-keysyms`, `-render-util`, `-util` and `libxkbcommon-x11` into
`PySide6/Qt/lib` (MIT, about 0.3 MB). If anything is still missing, the launcher detects it (`ldd` on the xcb
plugin) and stops with an error naming the install command
(`sudo apt install libxcb-cursor0 libxkbcommon-x11-0 libegl1 libfontconfig1 ...`). Qt 6.12's Linux wheels need
**glibc ≥ 2.34 (x86_64) / ≥ 2.39 (aarch64)**.

**Dev mode**: if no `bundle.json` is present, the launcher runs against this repo checkout with the current interpreter and a Postgres found through `pg_config`/`PATH` (or `--pg-bin`). For example: `python packaging/launcher/launch.py --dry-run`. The Qt shell needs the `qt` extra in that interpreter (`pip install -e '.[qt]'`, which the scripts below do). The Qt UI alone, without the launcher or a database: `python -m scigent.platforms.qt --fake-core`.

**Tests**: `QT_QPA_PLATFORM=offscreen python -m pytest packaging/launcher/tests` covers the CLI flags, settings migration (`ui=browser` → desktop), hand-off, the dry-run plan, and `qt_shell.run_app` end to end with FakeCore (boot thread, stop/focus requests, signals, a dying component, cancellation, the setup dialog, and reverse shutdown). `python packaging/qt_smoke.py --bundle-root <bundle>` is the headless FakeCore smoke CI runs inside each built bundle.

## Where data lives

| | Linux (XDG) | macOS | Windows |
|---|---|---|---|
| DB cluster (`pgdata/`), app home (`home/` = `SCIGENT_HOME`) | `~/.local/share/scigent/` | `~/Library/Application Support/Scigent/` | `%LOCALAPPDATA%\Scigent\` |
| `launcher.json` (ports, generated DB password), `credentials.env` (fallback only) | `~/.config/scigent/` | `…/Application Support/Scigent/config/` | `%APPDATA%\Scigent\` |
| Logs: `launcher.log`, `postgres.log`, `migrate.log`, `core.log`, `crash.log` | `~/.local/state/scigent/logs/` | `~/Library/Logs/Scigent/` | `%LOCALAPPDATA%\Scigent\logs\` |
| Runtime (`launcher.pid.json`, `stop.request`, `focus.request`) | `$XDG_RUNTIME_DIR/scigent/` | `…/Scigent/run/` | `%LOCALAPPDATA%\Scigent\run\` |
| Secrets | OS keychain, service "Scigent" | Keychain, service "Scigent" | Credential Manager, "Scigent" | 

`--data-dir DIR` (or `SCIGENT_LAUNCHER_DATA_DIR`) puts all of these under one directory, which gives a portable mode. Uninstalling never deletes user data. To reset, quit Scigent and delete `pgdata/` together with `launcher.json`.

## Run from source with a script (no build)

A source checkout runs the same way as the packaged app. Each script prepares `.venv` with
`scigent[qt]` (via `uv` if present, otherwise `venv` + `pip`; re-installed when `pyproject.toml`
changes; if PySide6 has no wheel for the host, the script exits 1 because the desktop app cannot run
there, and `pip install -e .` still gives the CLI), finds PostgreSQL 17 (pgvector must be installed
for it), and then hands off to this launcher in dev mode, which runs the same boot: DB → core → the
Qt window.

| OS | Command |
|---|---|
| Windows | `.\scigent.ps1`  (blocked scripts: `powershell -ExecutionPolicy Bypass -File .\scigent.ps1`) |
| macOS | `./scigent.zsh` (or `./scigent.sh`) |
| Linux | `./scigent.sh` |

All launcher options pass through (`--dry-run`, `--status`, `--stop`, `--setup`, `--smoke-test`, `--data-dir DIR`, …).
Env knobs: `SCIGENT_PG_BIN`, `SCIGENT_PYTHON`, `SCIGENT_CLAUDE_CLI_PATH`, `SCIGENT_SKIP_INSTALL=1`.
`scigent.sh` holds the logic for both POSIX scripts.
Prerequisites you install yourself: Python ≥ 3.12 (or `uv`), PostgreSQL 17 + pgvector, and the Claude Code CLI for the default `claude_code` worker (if no CLI is found, the
script falls back to a VS Code Claude Code extension's binary).

## Building locally

Every build needs `uv` and Python 3.11 or later on PATH. Builds are host-native: each OS builds its own artifact, with no cross-compiling.

**Linux** (Ubuntu 22.04 or older glibc is best for portability):
```
sudo apt-get install -y build-essential zlib1g-dev patchelf file curl \
  libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-util1 libxkbcommon-x11-0
bash packaging/linux/build_linux.sh            # [--pg-prefix DIR] [--extras document]
```

**macOS** (Xcode command-line tools; they also compile the `Contents/MacOS/Scigent` stub):
```
bash packaging/macos/build_macos.sh            # ad-hoc signed
MACOS_SIGN_IDENTITY="Developer ID Application: …" MACOS_NOTARY_PROFILE=… bash packaging/macos/build_macos.sh
```

**Windows**: run from an *x64 Native Tools* PowerShell, since pgvector and the `Scigent.exe` stub are built with MSVC (the stub falls back to clang/MinGW + windres). You also need Inno Setup 6.
```
pwsh packaging/windows/build_windows.ps1       # [-NoInstaller] [-Extras report]
```

The first build compiles PostgreSQL and pgvector (on Windows: downloads EDB binaries and compiles pgvector) into `packaging/build/<os>/pgsql-*`. Later builds reuse it. `build_bundle.py` can also be run directly to assemble a bundle directory.

CI follows the same scripts, caches the Postgres build, uploads artifacts, and then checks the built bundle with:
* `--smoke-test`: headless boot-and-exit (postgres, migrations, `scigent.session_host.smoke`); non-blocking on every OS until its first green run (OPEN_QUESTIONS.md);
* `qt_smoke.py`: the Qt path with FakeCore, offscreen; blocking on every OS;
* the launcher tests, under the bundled interpreter;
* `--ui-smoke`: the Qt path, full stack, offscreen; non-blocking until its first green run;
* on Windows, a `Scigent.exe --dry-run` stub check. The optional secret `PACKAGING_DEPS_TOKEN` lets CI read private git dependencies from `[tool.uv.sources]`. The macOS signing secrets are described in OPEN_QUESTIONS.md.

> **Old checkouts.** Git leaves the removed browser UI's ignored files (`scigent/platforms/web/frontend/node_modules`, `dist/`) on disk. `build_bundle.py` refuses to build while `scigent/platforms/web` exists; delete it once: `rm -rf scigent/platforms/web` (PowerShell: `Remove-Item -Recurse -Force scigent/platforms/web`).

> If you commit from Windows, the shell scripts lose their exec bit. Workflows and scripts call them through `bash`, so they work anyway. To fix the bit itself: `git update-index --chmod=+x packaging/**/*.sh packaging/linux/AppRun` (`Contents/MacOS/Scigent` is now compiled, not a script).

## PostgreSQL + pgvector bundling

| OS | Server | pgvector | Relocation |
|---|---|---|---|
| Linux | built from the postgresql.org source tarball (sha256 checked) with `--without-icu/readline/openssl/llvm`, so it needs only libc/libm/libz at runtime | built from source against that server, `OPTFLAGS=""` (no `-march=native`) | `patchelf` RUNPATH `$ORIGIN/../lib` |
| macOS | same source build, `MACOSX_DEPLOYMENT_TARGET=12.0` | same | install names rewritten to `@rpath`, then ad-hoc re-signed |
| Windows | EnterpriseDB "binaries" zip (the build behind the official installer), with pgAdmin/StackBuilder/docs/symbols removed and the VC++ runtime DLLs shipped next to it | `nmake /F Makefile.win` against that zip's headers/libs | none needed (DLLs sit beside the exes) |

Licensing: PostgreSQL and pgvector both use the PostgreSQL License (permissive, redistributable). EDB's zip bundles OpenSSL, ICU, libxml2, zlib and others under their own permissive licenses. The VC++ runtime DLLs are Microsoft-redistributable. `postgres/selftest_postgres.sh` (and the end of the Windows script) copies the built prefix to a new path, runs initdb, starts the server, runs `CREATE EXTENSION vector` and a distance query, and stops it. This proves the build is relocatable and that pgvector works.

Alternatives considered: zonky embedded-postgres binaries don't include the headers/pgxs needed to build pgvector. Postgres.app can't be redistributed as a plain prefix and is macOS-only. Docker would bring back a dependency on a container runtime.

## UI and the `ui=browser` settings migration

The Qt window is the only UI (the web/browser platform was removed). Only `qt_shell.py`/`qt_setup.py`
import PySide6, and only on a `qt` run, so `--dry-run` and `--smoke-test` never load Qt.

`launcher.json` no longer stores a UI choice: the `ui`, `ui_explicit` and `core_port` fields are gone.
A file written by an older launcher that saved `"ui": "browser"` (or any value other than `"qt"`) logs
one INFO line, "the browser UI was removed; Scigent now opens the desktop window", and opens the desktop
window. (The line repeats on each run until something saves `launcher.json`.) The obsolete keys are ignored on load and dropped on the next save. Nothing else needs migrating:
the PostgreSQL port, the generated DB password and stored credentials carry over unchanged.
