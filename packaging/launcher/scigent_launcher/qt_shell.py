"""The ``qt`` shell: this launcher process *becomes* the Scigent desktop app.

Only this module imports PySide6, and only when the ``qt`` shell runs (``cli.run`` imports it
lazily), so ``--ui none``/``--dry-run``/``--smoke-test`` never load Qt.

Thread model. Qt owns the main thread on every OS (macOS requires it). Launcher work moves to a
worker thread; supervision becomes a ``QTimer`` on the GUI thread::

    main thread (Qt)                              boot worker ("scigent-boot")
    ----------------                              -----------------------------
    signal handlers -> stop_event  (cli.main)
    QApplication + splash  (no scigent import yet)
    start worker  ───────────────────────────►    boot(handle): credentials (a Qt dialog via
                                                  handle.ask_setup), PostgreSQL, migrations,
                                                  core environment, then import the Qt package
                                                  (``import scigent`` reads the environment)
    ◄─────────────────────────── booted ──────
    create_application (native style, light/dark), EventHub, RealCore, Bootstrap:
    core.start on the IO pool -> MainWindow, splash.finish
    supervise tick (500 ms): stop_event (signals), stop.request (--stop), focus.request
    (second launch), alive() (PostgreSQL); window close / Cmd+Q (Qt's macOS app menu) -> app.quit()
    app.exec() returns -> reverse shutdown, GUI kept painting throughout:
      core.shutdown() (memory sweep) -> IO pool drained -> worker joined -> stack.shutdown()
      (PostgreSQL fast stop, pidfile)

The GUI thread never blocks: every slow step runs on a thread while a local event loop spins.
Python signal handlers only run when the interpreter gets control, which the supervise tick
guarantees while Qt's C++ event loop is running.
"""

from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scigent_launcher import paths
from scigent_launcher.paths import APP_NAME, IS_WINDOWS, Layout
from scigent_launcher.setup import SetupResult

log = logging.getLogger("scigent_launcher")

#: Taskbar grouping / toast identity. Must equal ``scigent.platforms.qt.app.WINDOWS_APP_USER_MODEL_ID``
#: and the ``AppUserModelID`` on the Windows shortcuts (scigent.iss); a test pins all three.
WINDOWS_APP_USER_MODEL_ID = "Scigent.Desktop"
#: Organisation/application names: QSettings (window layout) is keyed by these, so they must match
#: ``scigent.platforms.qt.app`` (``APP_NAME``/``ORG_NAME``) or the saved layout is lost.
QT_ORG_NAME = APP_NAME

#: Linux: matches packaging/linux/scigent.desktop (Wayland app_id; StartupWMClass on X11 via AppRun).
DESKTOP_FILE_NAME = "scigent"

SUPERVISE_MS = 500
QT_APP_MODULE = "scigent/platforms/qt/app.py"


# ------------------------------------------------------------------------------------- preflight
def preflight(layout: Layout, *, in_process: bool = True) -> str | None:
    """Why the Qt shell cannot run here, or None. Never imports scigent (its import reads the env).

    ``in_process=False`` (``--dry-run``) checks the Qt import in a child interpreter so a plan
    printout never loads Qt into this process.
    """
    return preflight_for_app_dir(layout.app_dir, in_process=in_process)


#: What the Qt shell imports first; failing here (old glibc, missing libEGL/libGL/libfontconfig, a
#: broken wheel) must become a startup error with a readable reason, not a traceback nobody sees.
QT_IMPORT_PROBE = "import PySide6.QtCore, PySide6.QtGui, PySide6.QtWidgets, PySide6.QtSvg"


def preflight_for_app_dir(app_dir: Path, *, in_process: bool = True) -> str | None:
    import importlib.util

    if importlib.util.find_spec("PySide6") is None:
        return "PySide6 is not installed in this interpreter (install the `qt` extra: pip install -e '.[qt]')"
    if not (app_dir / QT_APP_MODULE).is_file():
        return f"the Qt UI package is missing from {app_dir}"
    if sys.platform.startswith("linux"):
        problem = _linux_display_preflight()
        if problem:
            return problem
    return qt_import_problem(in_process=in_process)


def qt_import_problem(*, in_process: bool = True) -> str | None:
    """Actually load Qt's libraries (the import is what fails on an unsupported system)."""
    if in_process:
        try:
            exec(QT_IMPORT_PROBE, {})  # noqa: S102 - a fixed literal
        except (ImportError, OSError) as exc:
            return f"Qt cannot load on this system: {exc}"
        return None
    flags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW: no console flash from pythonw
    try:
        proc = subprocess.run(
            [sys.executable, "-s", "-c", QT_IMPORT_PROBE],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Qt import check failed to run: {exc}"
    if proc.returncode != 0:
        last = (proc.stderr or proc.stdout or "").strip().splitlines()
        return f"Qt cannot load on this system: {last[-1] if last else f'exit {proc.returncode}'}"
    return None


def _linux_display_preflight() -> str | None:
    platform = os.environ.get("QT_QPA_PLATFORM", "").strip()
    first = platform.split(";")[0].strip()
    if first in ("offscreen", "minimal", "vnc", "eglfs", "linuxfb"):
        return None
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no graphical session (neither DISPLAY nor WAYLAND_DISPLAY is set)"
    # Only the platform Qt will actually try FIRST matters: AppRun exports "wayland;xcb", and on a
    # Wayland session the xcb libraries are only a fallback, so their absence must not refuse Qt.
    if first == "wayland" and os.environ.get("WAYLAND_DISPLAY"):
        return None
    uses_xcb = first == "xcb" or (not first and not os.environ.get("WAYLAND_DISPLAY"))
    if first == "wayland" and not os.environ.get("WAYLAND_DISPLAY"):
        uses_xcb = "xcb" in platform  # no Wayland session: Qt falls back to the next entry
    if not uses_xcb:
        return None
    missing = missing_xcb_libraries()
    if missing:
        return (
            "Qt's X11 platform plugin needs system libraries that are missing: "
            + ", ".join(missing)
            + ". On Debian/Ubuntu: sudo apt install libxcb-cursor0 libxkbcommon-x11-0 libxcb-icccm4 "
            "libxcb-keysyms1 libxcb-image0 libxcb-render-util0 libegl1 libfontconfig1"
        )
    return None


def missing_xcb_libraries() -> list[str]:
    """``ldd`` the xcb platform plugin; Qt would otherwise abort with a message nobody sees."""
    import importlib.util

    spec = importlib.util.find_spec("PySide6")
    if spec is None or not spec.origin or not shutil.which("ldd"):
        return []
    plugin = Path(spec.origin).parent / "Qt" / "plugins" / "platforms" / "libqxcb.so"
    if not plugin.is_file():
        return []
    try:
        out = subprocess.run(["ldd", str(plugin)], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({ln.split("=>")[0].strip() for ln in out.splitlines() if "not found" in ln})


# ------------------------------------------------------------------------------------- contracts
@dataclass
class QtOptions:
    smoke: bool = False  # --ui-smoke: no dialogs, quit once the main window is up, exit 0/1
    smoke_linger_ms: int = 1500
    dialogs: bool = True
    logs_dir: Path | None = None
    fake_core: bool = False  # --ui-smoke --fake-core: FakeCore instead of RealCore (CI entry-point smoke)


@dataclass
class SmokeReport:
    window_class: str = ""
    booted: bool = False


class BootCancelled(Exception):
    pass


@dataclass
class _SetupRequest:
    existing: dict[str, str]
    backend: str
    setup_cmd: str
    cli_status: str
    prefer: str
    done: threading.Event = field(default_factory=threading.Event)
    result: SetupResult | None = None


@dataclass
class _GuiCall:
    fn: Callable[[], None]
    done: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None


class BootHandle:
    """What the boot worker may do to the UI. Every method is safe from any thread."""

    def __init__(self, bridge: Any, cancelled: threading.Event) -> None:
        self._bridge = bridge
        self.cancelled = cancelled

    def status(self, text: str) -> None:
        log.info("%s", text.replace("\u2026", "..."))  # consoles on legacy code pages
        self._bridge.status.emit(text)

    def check_cancelled(self) -> None:
        if self.cancelled.is_set():
            raise BootCancelled()

    def run_on_gui(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the GUI thread and wait for it (process-global mutations such as
        ``os.environ`` / ``chdir`` must not race the GUI thread's own reads of them)."""
        req = _GuiCall(fn)
        self._bridge.gui_call.emit(req)
        while not req.done.wait(0.2):
            if self.cancelled.is_set():
                raise BootCancelled()
        if req.error is not None:
            raise req.error

    def ask_setup(
        self, existing: dict[str, str], *, backend: str, setup_cmd: str, cli_status: str, prefer: str
    ) -> SetupResult | None:
        """Show the credential dialog on the GUI thread and wait for it. None = closed without saving."""
        req = _SetupRequest(existing, backend, setup_cmd, cli_status, prefer)
        self._bridge.setup_requested.emit(req)
        while not req.done.wait(0.2):
            if self.cancelled.is_set():
                raise BootCancelled()
        return req.result


# ----------------------------------------------------------------------------------------- app
def set_windows_app_id() -> None:
    if not IS_WINDOWS:
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_USER_MODEL_ID)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - cosmetic (taskbar grouping); never fatal
        pass


def _setup_core_logging(logs_dir: Path | None) -> None:
    """The in-process core logs to ``core.log`` (+ native crash traces)."""
    if logs_dir is None:
        return
    logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        logs_dir / "core.log", maxBytes=20_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(lambda r: not r.name.startswith("scigent_launcher"))  # those go to launcher.log
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    try:
        crash = open(logs_dir / "crash.log", "a", encoding="utf-8")  # noqa: SIM115 - lives as long as the process
        faulthandler.enable(file=crash, all_threads=True)
    except OSError:
        pass
    previous = sys.excepthook

    def _hook(exc_type, exc, tb):  # uncaught exceptions in Qt slots would otherwise vanish under pythonw
        logging.getLogger("scigent.qt").critical("uncaught exception", exc_info=(exc_type, exc, tb))
        if previous is not None and sys.stderr is not None:
            previous(exc_type, exc, tb)

    sys.excepthook = _hook


def run_app(
    *,
    boot: Callable[[BootHandle], None],
    shutdown: Callable[[], None],
    alive: Callable[[], str | None],
    stop_event: threading.Event,
    stop_file: Path,
    focus_file: Path,
    options: QtOptions,
    core_factory: Callable[[], Any] | None = None,
    report: SmokeReport | None = None,
) -> int:
    """Run the desktop app on this (main) thread until it quits; returns the process exit code.

    ``boot`` runs on a worker thread and must leave ``scigent.platforms.qt`` importable with the
    core's environment applied. ``alive`` is polled on the GUI thread once booted (cheap checks
    only) and returns a user-facing message when a supervised component died. ``shutdown`` stops
    what ``boot`` started (reverse order); it runs exactly once, off the GUI thread.
    """
    from PySide6.QtCore import QObject, Qt, QTimer, Signal
    from PySide6.QtWidgets import QApplication

    class _Bridge(QObject):
        status = Signal(str)
        booted = Signal()
        boot_failed = Signal(str)
        setup_requested = Signal(object)
        gui_call = Signal(object)

    _setup_core_logging(options.logs_dir)
    set_windows_app_id()
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(QT_ORG_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(DESKTOP_FILE_NAME)  # Wayland app_id / dock grouping with scigent.desktop
    app.setWindowIcon(_bundle_icon())  # splash, setup dialog, error boxes; the app re-sets it later
    app.setQuitOnLastWindowClosed(False)  # until the main window exists (the setup dialog must not quit us)

    splash_cache = _splash_cache_path(options)
    splash = _make_splash(cached=splash_cache)
    splash.show()
    _splash_text(splash, "Starting…")
    app.processEvents()

    bridge = _Bridge()
    handle = BootHandle(bridge, stop_event)
    state: dict[str, Any] = {
        "code": 0, "core": None, "boot": None, "guard": None, "dialog": None, "booted": False,
        "failing": False, "db_lost": False, "error_box": None,
    }  # fmt: skip
    report = report if report is not None else SmokeReport()

    def quit_with(code: int) -> None:
        if code and not state["code"]:
            state["code"] = code
        stop_event.set()  # the worker stops at its next checkpoint
        dialog = state["dialog"]
        if dialog is not None:
            dialog.reject()
        bootstrap = state["boot"]
        window = getattr(bootstrap, "window", None)
        confirm = getattr(window, "confirm_quit", None)
        if callable(confirm):
            confirm()  # Qt 6 asks windows to close on quit(); the main window must not veto this one
        app.quit()

    def fail(message: str, *, runtime: bool = False) -> None:
        """Report a fatal problem once, without a nested modal loop.

        Re-entrancy safe: the supervise tick keeps running (so --stop, signals and focus requests are
        still served) but never reports the same death twice. The box is non-modal (``open``); the app
        quits when it is dismissed, or right away for smoke/no-dialog runs.
        """
        if state["failing"]:
            return
        state["failing"] = True
        state["booted"] = False  # alive() is not polled again
        log.error("%s", message)
        if runtime and state["db_lost"]:
            mark = getattr(state["core"], "mark_database_lost", None)
            if callable(mark):
                mark()  # shutdown skips the memory sweep against a dead server
        if not options.dialogs or options.smoke:
            quit_with(1)
            return
        from PySide6.QtWidgets import QMessageBox

        logs = f"\n\nLogs: {options.logs_dir}" if options.logs_dir else ""
        headline = f"{APP_NAME} stopped unexpectedly." if runtime else f"{APP_NAME} could not start."
        box = QMessageBox(QMessageBox.Icon.Critical, APP_NAME, f"{headline}\n\n{message}{logs}")
        box.setObjectName("ScigentFatalBox")
        box.finished.connect(lambda _r: quit_with(1))
        state["error_box"] = box
        if state["code"] == 0:
            state["code"] = 1
        box.open()

    def on_status(text: str) -> None:
        if splash.isVisible():
            _splash_text(splash, text)

    def on_setup(req: _SetupRequest) -> None:
        if stop_event.is_set():
            req.done.set()
            return
        from scigent_launcher.qt_setup import CredentialsDialog

        dialog = CredentialsDialog(req)
        state["dialog"] = dialog
        try:
            dialog.exec()
            req.result = dialog.result_value
        finally:
            state["dialog"] = None
            req.done.set()

    def on_booted() -> None:
        if stop_event.is_set():
            return
        from scigent.platforms.qt import app as qtapp
        from scigent.platforms.qt.events import EventHub

        qtapp.create_application([sys.argv[0]])  # reuses our QApplication: native style, light/dark
        _refresh_splash(splash, splash_cache)  # scigent is importable now: the black-hole splash
        guard = _acquire_single_instance(lambda: bring_to_front())
        if guard is None:
            # Another Scigent window (a dev `python -m scigent.platforms.qt`, or a launch that slipped
            # past the launcher lock) owns the UI channel and was asked to come forward: never open a
            # second window and a second gateway on the same database.
            log.warning("another Scigent window is already running; it was asked to come to the front")
            quit_with(0)
            return
        state["guard"] = guard if guard is not _NO_GUARD else None
        hub = EventHub()
        try:
            if core_factory is not None:
                core = core_factory()
            else:
                core = qtapp.make_core(fake=options.fake_core, delay_scale=0.0 if options.fake_core else 1.0)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            fail(f"The desktop core is not available: {exc}")
            return
        state["core"] = core
        bootstrap = qtapp.Bootstrap(core, hub, show_splash=False)
        state["boot"] = bootstrap
        hub.coreStatusChanged.connect(lambda st: on_status(st.message or st.state))
        bootstrap.ready.connect(on_ready)
        bootstrap.failed.connect(fail)
        state["booted"] = True
        bootstrap.start()

    def on_ready(window: Any) -> None:
        report.window_class = type(window).__name__
        report.booted = True
        splash.finish(window)
        app.setQuitOnLastWindowClosed(True)
        log.info("Scigent window ready (%s)", report.window_class)
        if options.smoke:
            QTimer.singleShot(options.smoke_linger_ms, lambda: quit_with(0))

    def bring_to_front() -> None:
        bootstrap = state["boot"]
        if bootstrap is not None and bootstrap.window is not None:
            from scigent.platforms.qt.app import bring_to_front as raise_window

            raise_window(bootstrap)
        elif state["dialog"] is not None:
            state["dialog"].raise_()
            state["dialog"].activateWindow()
        else:
            splash.raise_()

    def supervise() -> None:
        if stop_event.is_set():
            log.info("shutdown requested")
            quit_with(0)
            return
        if stop_file.exists():
            log.info("stop requested")
            quit_with(0)
            return
        if focus_file.exists():
            focus_file.unlink(missing_ok=True)
            bring_to_front()
        if state["booted"] and not state["failing"]:
            problem = alive()
            if problem:
                state["db_lost"] = True  # alive() supervises PostgreSQL
                fail(problem, runtime=True)

    def on_gui_call(req: _GuiCall) -> None:
        try:
            req.fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the worker
            req.error = exc
        finally:
            req.done.set()

    def on_commit_data(_manager: Any) -> None:
        log.info("the desktop session is ending; shutting down")
        quit_with(0)

    bridge.gui_call.connect(on_gui_call, Qt.ConnectionType.QueuedConnection)
    app.commitDataRequest.connect(on_commit_data)
    bridge.status.connect(on_status, Qt.ConnectionType.QueuedConnection)
    bridge.setup_requested.connect(on_setup, Qt.ConnectionType.QueuedConnection)
    bridge.booted.connect(on_booted, Qt.ConnectionType.QueuedConnection)
    bridge.boot_failed.connect(fail, Qt.ConnectionType.QueuedConnection)

    def worker() -> None:
        try:
            boot(handle)
        except BootCancelled:
            log.info("boot cancelled")
            return
        except Exception as exc:  # noqa: BLE001 - every boot failure reaches the user
            if stop_event.is_set():
                log.info("boot interrupted by shutdown: %s", exc)
                return
            log.debug("boot failed", exc_info=True)
            bridge.boot_failed.emit(str(exc) or type(exc).__name__)
            return
        bridge.booted.emit()

    boot_thread = threading.Thread(target=worker, name="scigent-boot", daemon=True)
    timer = QTimer()
    timer.setInterval(SUPERVISE_MS)
    timer.timeout.connect(supervise)
    timer.start()
    boot_thread.start()
    try:
        app.exec()
    finally:
        # From here on nothing may end the process early: a window/splash closing must not post
        # another quit, and waits pump events by hand (run_pumping) instead of nesting QEventLoops,
        # which return at once while a quit is pending and would cut the memory sweep short.
        app.setQuitOnLastWindowClosed(False)
        timer.stop()
        stop_event.set()
        _stopping(splash, state)
        guard = state["guard"]
        if guard is not None:
            guard.close()  # a relaunch during the shutdown sweep starts fresh instead of waiting on us
        core = state["core"]
        if core is not None:
            run_pumping(core.shutdown, name="scigent-core-shutdown")  # memory sweep: deliberately unbounded
            from scigent.platforms.qt.workers import wait_for_pool

            run_pumping(lambda: wait_for_pool(5000), name="scigent-io-drain")
            try:
                from scigent.platforms.qt.app import release_app_resources

                release_app_resources()  # PDF documents, materialised temp files (GUI thread)
            except Exception:  # noqa: BLE001 - cleanup is best effort
                log.debug("releasing UI resources failed", exc_info=True)
        run_pumping(lambda: boot_thread.join(), name="scigent-boot-join")
        run_pumping(shutdown, name="scigent-stack-stop")
        splash.close()
    if options.smoke and not report.booted and not state["code"]:
        log.error("UI smoke: the main window never appeared")
        return 1
    return state["code"]


def run_pumping(fn: Callable[[], None], *, name: str, poll_s: float = 0.03) -> None:
    """Run ``fn`` on a thread while the GUI thread keeps processing events (never 'not responding').

    Returns only when ``fn`` has finished. Pumps with ``processEvents`` rather than a nested
    ``QEventLoop``: after ``QApplication.quit()`` (window closed, Cmd+Q, --stop) a nested loop can
    return immediately, and returning early would let interpreter exit kill ``fn`` mid-way.
    """
    from PySide6.QtCore import QCoreApplication

    done = threading.Event()

    def target() -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - shutdown keeps going
            log.exception("%s failed", name)
        finally:
            done.set()

    threading.Thread(target=target, name=name, daemon=True).start()
    while not done.wait(poll_s):
        QCoreApplication.processEvents()


#: ``_acquire_single_instance``: the channel could not be set up (no guard, but nobody else either).
_NO_GUARD = object()


def _acquire_single_instance(on_activate: Callable[[], None]) -> Any:
    """Also hold the Qt UI's own single-instance channel, so ``python -m scigent.platforms.qt`` and the
    launcher agree on who is running (the launcher's lock + pidfile + focus.request stay authoritative).

    Returns the guard, ``None`` when ANOTHER instance holds the channel (it was asked to come forward),
    or :data:`_NO_GUARD` when the channel is unavailable here.
    """
    try:
        from scigent.platforms.qt.shell import single_instance
    except ImportError:
        return _NO_GUARD
    try:
        guard = single_instance.acquire("real")
    except Exception:  # noqa: BLE001 - best effort
        log.debug("single-instance channel unavailable", exc_info=True)
        return _NO_GUARD
    if guard is not None:
        guard.activationRequested.connect(on_activate)
    return guard


# -------------------------------------------------------------------------------------- splash
#: Sizes of ``<icons>/png/scigent-N.png`` (branding/icons/png; the dark variants are not used here).
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512)
SPLASH_SIZE = (420, 220)
SPLASH_RADIUS = 14  # rounded card; launcher-local (scigent's theme tokens are not importable yet)
SPLASH_WORDMARK_WIDTH = 260
SPLASH_CACHE_NAME = "splash.png"


def _splash_cache_path(options: QtOptions) -> Path | None:
    """Where the app's own splash (``shell.branding.splash_pixmap``) is cached for the next launch.

    The black-hole mark is rendered by ``scigent``, which is not importable before boot, so the splash
    shown first is the one the previous launch rendered (QStandardPaths' cache dir, keyed by the
    organisation / application names set before the splash). Only for real launcher runs
    (``logs_dir`` set); None disables the cache (tests, embedded use).
    """
    if options.logs_dir is None:
        return None
    from PySide6.QtCore import QStandardPaths

    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
    return Path(location) / SPLASH_CACHE_NAME if location else None


def _cached_splash(cached: Path | None):
    """The cached splash pixmap (its device pixel ratio restored from the width), or None."""
    if cached is None or not cached.is_file():
        return None
    from PySide6.QtGui import QPixmap

    pixmap = QPixmap(str(cached))
    w, h = SPLASH_SIZE
    if pixmap.isNull() or pixmap.width() < w or abs(pixmap.width() * h - pixmap.height() * w) > pixmap.width():
        return None  # unreadable, or not a splash-shaped image
    pixmap.setDevicePixelRatio(pixmap.width() / w)
    return pixmap


def _refresh_splash(splash, cached: Path | None) -> None:
    """Once ``scigent`` is importable: show the app's splash, start its busy orbit, and cache the still
    frame for the next launch's start.

    The cached PNG is the still pose (``STATIC_ANGLE``), which is also the orbit's first frame, so the
    switch from the pre-import splash to the live one is seamless. The orbit stops and frees itself when the
    splash hides (``splash.finish`` once the main window shows); it never starts under reduced motion.
    Best effort: any failure keeps the splash already shown.
    """
    try:
        from scigent.platforms.qt.rendering import theme
        from scigent.platforms.qt.shell import branding

        dark = theme.is_dark()
        pixmap = branding.splash_pixmap(dark, splash.devicePixelRatioF() or None)
        splash.setPixmap(pixmap)
        branding.animate_splash(splash, dark=dark)
        if cached is not None:
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp.png")
            if pixmap.save(str(tmp), "PNG"):
                os.replace(tmp, cached)
    except Exception:  # noqa: BLE001 - cosmetic
        log.debug("splash refresh failed", exc_info=True)


def _bundle_icon(icons: Path | None = None):
    """Multi-size window icon from ``<bundle>/icons/png`` by path; an empty QIcon if none exist."""
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    icons = icons if icons is not None else paths.icons_dir()
    icon = QIcon()
    for n in ICON_SIZES:
        f = icons / "png" / f"scigent-{n}.png"
        if f.is_file():
            icon.addFile(str(f), QSize(n, n))
    return icon


def _wordmark_renderer(svg: Path, color: str):
    """QSvgRenderer for the wordmark with ``currentColor`` replaced, or None (missing/invalid/no QtSvg)."""
    try:
        from PySide6.QtCore import QByteArray
        from PySide6.QtSvg import QSvgRenderer

        data = svg.read_text(encoding="utf-8").replace("currentColor", color)
    except (ImportError, OSError, UnicodeDecodeError):
        return None
    renderer = QSvgRenderer(QByteArray(data.encode("utf-8")))
    return renderer if renderer.isValid() else None


def _splash_pixmap(wordmark: Path | None = None, cached: Path | None = None):
    """The previous launch's cached app splash; else the wordmark (or bold name) on a rounded card."""
    pixmap = _cached_splash(cached)
    if pixmap is not None:
        return pixmap
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPalette, QPen, QPixmap
    from PySide6.QtWidgets import QApplication

    w, h = SPLASH_SIZE
    pixmap = QPixmap(w, h)
    pixmap.fill(QColor(0, 0, 0, 0))
    pal = QApplication.palette()
    text = pal.color(QPalette.ColorRole.WindowText)
    renderer = _wordmark_renderer(wordmark if wordmark is not None else paths.brand_svg("wordmark"), text.name())
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        card = QPainterPath()
        card.addRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), SPLASH_RADIUS, SPLASH_RADIUS)
        painter.fillPath(card, pal.color(QPalette.ColorRole.Window))
        painter.setPen(QPen(pal.color(QPalette.ColorRole.Mid), 1))
        painter.drawPath(card)
        if renderer is not None:
            vb = renderer.viewBoxF()
            aspect = vb.height() / vb.width() if vb.width() > 0 else 0.125
            mw = float(SPLASH_WORDMARK_WIDTH)
            mh = mw * aspect
            renderer.render(painter, QRectF((w - mw) / 2, (h - mh) / 2 - 15, mw, mh))
        else:
            painter.setPen(text)
            font = QFont(painter.font())
            font.setPointSize(26)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(pixmap.rect().adjusted(0, -30, 0, 0), Qt.AlignmentFlag.AlignCenter, APP_NAME)
    finally:
        painter.end()
    return pixmap


def _make_splash(wordmark: Path | None = None, cached: Path | None = None):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QSplashScreen

    splash = QSplashScreen(_splash_pixmap(wordmark, cached))
    # rounded corners; not on X11 (xcb), where a compositor-less desktop renders them black
    if QGuiApplication.platformName() != "xcb":
        splash.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    return splash


def _splash_text(splash, text: str) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication

    splash.showMessage(
        text,
        Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
        QApplication.palette().color(QPalette.ColorRole.WindowText),
    )


def _stopping(splash, state: dict[str, Any]) -> None:
    bootstrap = state.get("boot")
    window = getattr(bootstrap, "window", None)
    if window is not None:
        window.hide()
    splash.show()
    splash.raise_()
    _splash_text(splash, f"Stopping {APP_NAME}…")


__all__ = [
    "BootHandle",
    "QtOptions",
    "BootCancelled",
    "SmokeReport",
    "WINDOWS_APP_USER_MODEL_ID",
    "preflight",
    "run_app",
    "run_pumping",
]
