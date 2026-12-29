"""QApplication bootstrap: native style, colour-scheme following, splash, core start, main window.

Order (the GUI thread never blocks on the core):

1. ``QApplication`` with the platform's native style (Windows 11 / macOS / Fusion on Linux).
2. A splash is shown immediately.
3. ``core.start(hub)`` runs on a worker thread (``workers.run_async``); its ``coreStatusChanged``
   posts update the splash message.
4. On success the main window (``shell.main_window.MainWindow(core, hub)``; a minimal fallback while
   the shell workstream lands) is shown and the splash closes. On failure a dialog explains it.
5. After the event loop exits, ``core.shutdown()`` runs on a worker thread while a small "Shutting
   down…" splash keeps the process responsive (the memory sweep can take a while).

Single instance: a second launch hands activation to the running one (``shell.single_instance``) and
exits; ``--no-single-instance`` (or ``SCIGENT_QT_NO_SINGLE_INSTANCE=1``) disables the guard.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import threading
from collections.abc import Callable

from PySide6.QtCore import QEventLoop, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QSplashScreen,
    QStyleFactory,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt.contracts import CoreFacade, CoreStatus, SessionSummary
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.workers import run_async, wait_for_pool

logger = logging.getLogger(__name__)

APP_NAME = "Scigent"
ORG_NAME = "Scigent"

# ------------------------------------------------------------------------------------------- style


#: Application property: the base QStyle's name (see :func:`create_application`).
STYLE_NAME_PROPERTY = "scigentBaseStyle"


def preferred_style_name(platform: str | None = None) -> str | None:
    """The native style key for this platform, or None to keep Qt's default."""
    platform = platform or sys.platform
    keys = {k.lower(): k for k in QStyleFactory.keys()}
    if platform.startswith("win"):
        candidates = ("windows11", "windowsvista", "fusion")
    elif platform == "darwin":
        candidates = ("macos", "fusion")
    else:
        candidates = ("fusion",)
    return next((keys[c] for c in candidates if c in keys), None)


def apply_color_scheme(app: QApplication, scheme: Qt.ColorScheme | None = None) -> None:
    """Follow the system light/dark scheme and lay the fixed accent palette on top (live).

    ``scheme`` overrides the detected one (tests, offscreen); the Settings theme override
    (``rendering.theme.set_scheme_override``) wins over both. The platform palette is restored
    first, so the native style stays in charge of everything the theme does not tint. When the
    effective palette stays light while the scheme is dark (Fusion on some Linux desktops, the
    offscreen platform) the theme's complete dark base palette is used instead. Then
    ``theme.tinted_palette`` sets the accent roles (selection, links, Accent) and
    ``theme.apply_app_stylesheet`` installs the scheme's property-scoped stylesheet. Widgets that cache
    colours re-render on ``QGuiApplication.styleHints().colorSchemeChanged``.
    """
    from scigent.platforms.qt.rendering import theme

    theme.sync_palette_from_env()  # SCIGENT_QT_PALETTE (a no-op unless it changed)
    app.setPalette(QPalette())  # back to the platform/style palette
    scheme = theme.effective_scheme(scheme)
    dark = scheme == Qt.ColorScheme.Dark
    base = app.palette()
    effective_is_dark = base.color(QPalette.ColorRole.Window).lightness() < 128
    if dark and not effective_is_dark:
        base = theme.dark_base_palette()
    elif not dark and effective_is_dark and scheme == Qt.ColorScheme.Light:
        base = app.style().standardPalette()  # forced light while the platform is dark
        if base.color(QPalette.ColorRole.Window).lightness() < 128:
            base = QPalette(QColor(theme.LIGHT.window))
    if scheme == Qt.ColorScheme.Unknown:
        dark = effective_is_dark
    app.setPalette(theme.tinted_palette(base, dark=dark))
    app.setProperty(_PALETTE_OVERRIDE, True)
    theme.apply_app_stylesheet(app, dark)  # property-scoped QSS (variants, panes); idempotent


_PALETTE_OVERRIDE = "scigentDarkPaletteOverride"


#: Windows taskbar grouping / notification identity (packaging should stamp the same id on shortcuts).
WINDOWS_APP_USER_MODEL_ID = "Scigent.Desktop"


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001 - cosmetic (taskbar icon grouping); never fatal
        pass


def create_application(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance()
    if app is None:
        _set_windows_app_id()
        app = QApplication(argv if argv is not None else sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(ORG_NAME)
    app.setApplicationDisplayName(APP_NAME)
    try:
        from scigent.platforms.qt.shell.icons import app_icon

        app.setWindowIcon(app_icon())
    except ImportError:  # pragma: no cover - shell not installed
        pass
    explicit_style = "-style" in (argv or []) or os.environ.get("QT_STYLE_OVERRIDE")
    if not explicit_style:
        # The windows11/windowsvista styles need the Windows platform theme; under the offscreen platform
        # (headless tests, CI screenshots) they paint white-on-light text. Fusion is the honest stand-in.
        offscreen = QGuiApplication.platformName() == "offscreen"
        style = preferred_style_name("linux" if offscreen else None)
        if style:
            app.setStyle(style)
    # The base style's name, recorded before the app stylesheet wraps it (QStyleSheetStyle reports no
    # name); ``panes.is_fusion`` reads it.
    app.setProperty(STYLE_NAME_PROPERTY, app.style().name() if app.style() is not None else "")
    apply_color_scheme(app)
    if not app.property(_SCHEME_HOOKED):
        # Once per QApplication: the launcher builds its own app and then calls this again, and tests
        # call it repeatedly; each extra connection would re-apply the palette on every scheme change.
        app.setProperty(_SCHEME_HOOKED, True)
        QGuiApplication.styleHints().colorSchemeChanged.connect(lambda scheme: apply_color_scheme(app, scheme))
    return app  # type: ignore[return-value]


_SCHEME_HOOKED = "scigentSchemeHooked"


def request_quit(window: object | None = None) -> None:
    """Quit without the "sessions are still running" prompt (OS shutdown, signals, --stop, smoke).

    Qt 6's ``quit()`` asks every window to close; the main window would veto that with its prompt.
    """
    confirm = getattr(window, "confirm_quit", None)
    if callable(confirm):
        confirm()
    app = QApplication.instance()
    if app is not None:
        app.quit()


def install_quit_hooks(app: QApplication, window_of: Callable[[], object | None]) -> list[QObject]:
    """SIGINT/SIGTERM and OS session end -> a normal quit (the caller's ``finally`` runs the sweep).

    Python only runs signal handlers when the interpreter gets control, which Qt's C++ event loop
    never gives it on its own: a 200 ms no-op timer wakes it. ``commitDataRequest`` (logout/shutdown)
    confirms the quit so the main window does not veto it. Returns the objects to keep alive.
    """
    import signal

    def _on_signal(signum: int, _frame: object) -> None:
        logger.info("signal %s received; quitting", signum)
        QTimer.singleShot(0, lambda: request_quit(window_of()))

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):  # not the main thread (embedders, tests)
            logger.debug("cannot install a handler for signal %s", sig)
    wake = QTimer(app)
    wake.setObjectName("scigentSignalWake")
    wake.setInterval(200)
    wake.timeout.connect(lambda: None)
    wake.start()

    def _on_commit(manager: object) -> None:
        logger.info("session ending; quitting")
        request_quit(window_of())

    app.commitDataRequest.connect(_on_commit)
    return [wake]


# ------------------------------------------------------------------------------------------ splash


def _make_splash() -> QSplashScreen:
    """The branded splash (``shell.branding.splash_pixmap``): a rounded card, so the widget is translucent.

    The black hole orbits at busy speed while it shows (``branding.animate_splash``; still under reduced
    motion); the animation stops and frees itself when the splash hides.
    """
    from scigent.platforms.qt.rendering import theme
    from scigent.platforms.qt.shell import branding

    dark = theme.is_dark()
    splash = QSplashScreen(branding.splash_pixmap(dark))
    # X11 without a compositor renders translucent corners black: there the corners keep the opaque
    # Window fill instead (a square card is better than black corners).
    if QGuiApplication.platformName() != "xcb":
        splash.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    branding.animate_splash(splash, dark=dark)
    return splash


# ------------------------------------------------------------------------------- fallback window


class FallbackWindow(QMainWindow):
    """Minimal window used until ``shell.main_window.MainWindow`` exists: a session list + status."""

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("FallbackWindow")
        self.setWindowTitle(f"{APP_NAME} (shell not installed)")
        self._core, self._hub = core, hub
        body = QWidget(self)
        layout = QVBoxLayout(body)
        layout.addWidget(QLabel("Sessions"))
        self.sessions = QListWidget(body)
        layout.addWidget(self.sessions)
        self.setCentralWidget(body)
        self.resize(640, 480)
        hub.sessionsChanged.connect(self.refresh)
        hub.sessionUpserted.connect(lambda *_: self.refresh())
        hub.coreStatusChanged.connect(lambda st: self.statusBar().showMessage(f"{st.state}: {st.message}"))
        self.refresh()

    def refresh(self) -> None:
        run_async(self._core.list_sessions, on_result=self._fill, context=self)

    def _fill(self, rows: list[SessionSummary]) -> None:
        self.sessions.clear()
        for row in rows:
            item = QListWidgetItem(row.title or "Untitled session")
            item.setData(Qt.ItemDataRole.UserRole, row.id)
            self.sessions.addItem(item)


def _main_window_factory() -> Callable[[CoreFacade, EventHub], QMainWindow]:
    try:
        from scigent.platforms.qt.shell.main_window import MainWindow
    except ModuleNotFoundError as exc:
        if exc.name not in ("scigent.platforms.qt.shell.main_window",):
            raise
        logger.warning("shell.main_window not present; using the fallback window")
        return FallbackWindow
    return MainWindow


# ---------------------------------------------------------------------------------------- bootstrap


class Bootstrap(QObject):
    """Splash → core.start on a worker → main window. Usable from tests (no ``exec``)."""

    ready = Signal(object)  # the main window
    failed = Signal(str)

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        *,
        show_splash: bool = True,
        window_factory: Callable[[CoreFacade, EventHub], QMainWindow] | None = None,
    ) -> None:
        super().__init__()
        self.core, self.hub = core, hub
        self.window: QMainWindow | None = None
        self.splash: QSplashScreen | None = _make_splash() if show_splash else None
        self._window_factory = window_factory
        hub.coreStatusChanged.connect(self._on_status)

    def start(self) -> None:
        if self.splash is not None:
            self.splash.show()
            self._splash_message("Starting…")
        run_async(self.core.start, self.hub, on_result=self._on_started, on_error=self._on_failed)

    def _splash_message(self, text: str) -> None:
        if self.splash is not None:
            self.splash.showMessage(
                text,
                Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
                QApplication.palette().color(QPalette.ColorRole.WindowText),
            )

    def _on_status(self, status: CoreStatus) -> None:
        self._splash_message(status.message or status.state)

    def _on_started(self, _result: object) -> None:
        factory = self._window_factory or _main_window_factory()
        self.window = factory(self.core, self.hub)
        self.window.show()
        if self.splash is not None:
            self.splash.finish(self.window)  # hides it: its orbit stops and frees itself
            self.splash.deleteLater()
            self.splash = None
        self.ready.emit(self.window)

    def _on_failed(self, exc: BaseException) -> None:
        if self.splash is not None:
            self.splash.close()
            self.splash.deleteLater()
            self.splash = None
        message = f"{APP_NAME} could not start its core:\n\n{exc}"
        logger.error("core start failed: %s\n%s", exc, getattr(exc, "__scigent_tb__", ""))
        self.failed.emit(message)


def make_core(*, fake: bool, delay_scale: float = 1.0) -> CoreFacade:
    if fake:
        from scigent.platforms.qt.fake_core import FakeCore

        return FakeCore(delay_scale=delay_scale)
    from scigent.platforms.qt.core.real_core import RealCore  # owned by the core workstream

    config = policy_config()
    return RealCore() if config is None else RealCore(config=config)


def policy_config(settings: QSettings | None = None) -> object | None:
    """``ScigentConfig`` with the Settings run policy applied, or None to let the core read its defaults.

    The policy is installed process-wide (:func:`scigent.config.set_process_overrides`), so the paths
    that enforce it (delegation depth, the fan-out gate, the capacity manager, the context budget that
    drives compression), which build their config
    with ``ScigentConfig.from_env()``, see the same values as the core. A stored policy the config
    rejects is logged and dropped: the core then boots from the environment alone (and reports any
    environment error itself, as before).
    """
    from scigent.platforms.qt.shell.bottom_drawer import policy_config_overrides

    overrides = policy_config_overrides(settings if settings is not None else QSettings())
    if not overrides:
        return None
    from scigent.config import set_process_overrides

    try:
        return set_process_overrides(overrides)
    except Exception as exc:  # noqa: BLE001 - a bad stored preference must never block the start
        logger.warning("ignoring the Settings run policy %s: %s", sorted(overrides), exc)
        return None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scigent.platforms.qt", description="SCIGENT desktop UI")
    parser.add_argument("--fake-core", action="store_true", help="scripted in-memory core (no DB, no models)")
    parser.add_argument("--fake-delay-scale", type=float, default=1.0, help="FakeCore pacing multiplier")
    parser.add_argument(
        "--no-single-instance",
        action="store_true",
        default=os.environ.get("SCIGENT_QT_NO_SINGLE_INSTANCE", "") not in ("", "0"),
        help="allow several windows/processes (default: a second launch focuses the running one)",
    )
    parser.add_argument(
        "--quit-after-ms",
        type=int,
        default=int(os.environ.get("SCIGENT_QT_QUIT_AFTER_MS", "0") or 0),
        help="quit automatically after N ms (smoke runs; 0 = never)",
    )
    return parser


def bring_to_front(boot: Bootstrap) -> None:
    """Activation requested by a second launch: raise the main window (or the splash while booting)."""
    window = boot.window
    if window is not None:
        hook = getattr(window, "bring_to_front", None)
        if callable(hook):
            hook()
        else:
            window.showNormal()
            window.raise_()
            window.activateWindow()
    elif boot.splash is not None:
        boot.splash.raise_()


def shutdown_core(core: CoreFacade, *, show_progress: bool = True, poll_ms: int = 50) -> None:
    """Run ``core.shutdown()`` off the GUI thread, keeping a "Shutting down…" splash painted meanwhile.

    The GUI thread spins a local event loop until the shutdown thread ends, so the OS never marks the
    process as hung while the memory sweep runs. Exceptions are logged, never raised.
    """
    done = threading.Event()

    def run() -> None:
        try:
            core.shutdown()
        except Exception:  # noqa: BLE001 - shutdown must not mask the exit
            logger.exception("core shutdown failed")
        finally:
            done.set()

    thread = threading.Thread(target=run, name="scigent-qt-shutdown", daemon=True)
    thread.start()
    if done.wait(0.3):  # fast path: nothing to show
        return
    splash: QSplashScreen | None = None
    if show_progress and QApplication.instance() is not None:
        splash = _make_splash()
        splash.show()
        splash.showMessage(
            "Shutting down — saving session memory…",
            Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
            QApplication.palette().color(QPalette.ColorRole.WindowText),
        )
    loop = QEventLoop()
    timer = QTimer()
    timer.setInterval(poll_ms)
    timer.timeout.connect(lambda: done.is_set() and loop.quit())
    timer.start()
    if not done.is_set():
        loop.exec()
    timer.stop()
    if splash is not None:
        splash.close()
        splash.deleteLater()


def setup_core_log() -> None:
    """Write log records to ``logs_dir/core.log`` when the config enables it."""
    try:
        from scigent.config import ScigentConfig

        config = ScigentConfig.from_env()
        if not config.core_log_enabled:
            return
        config.logs_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            config.logs_dir / "core.log", maxBytes=20_000_000, backupCount=2, encoding="utf-8"
        )
    except Exception:  # noqa: BLE001 - logging setup must never stop the app from starting
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    args, qt_args = build_arg_parser().parse_known_args(sys.argv[1:] if argv is None else argv)
    setup_core_log()
    app = create_application([sys.argv[0], *qt_args])

    guard = None
    if not args.no_single_instance:
        from scigent.platforms.qt.shell import single_instance

        guard = single_instance.acquire("fake" if args.fake_core else "real")
        if guard is None:
            logger.info("another Scigent window is running; asked it to come to the front")
            return 0

    hub = EventHub()
    try:
        core = make_core(fake=args.fake_core, delay_scale=args.fake_delay_scale)
    except ModuleNotFoundError as exc:
        QMessageBox.critical(None, APP_NAME, f"The desktop core is not available ({exc}). Try --fake-core.")
        return 2

    exit_code = [0]
    boot = Bootstrap(core, hub)
    if guard is not None:
        guard.activationRequested.connect(lambda: bring_to_front(boot))

    def _fail(message: str) -> None:
        exit_code[0] = 1
        if args.quit_after_ms:
            app.quit()
            return
        QMessageBox.critical(None, APP_NAME, message)
        app.quit()

    boot.failed.connect(_fail)
    keep = install_quit_hooks(app, lambda: boot.window)
    if args.quit_after_ms:

        def _quit_when_ready() -> None:
            # A slow start (a loaded machine, a large font directory) may still be building the main
            # window: quitting then would let the half-built window veto the quit (no confirm_quit yet)
            # and leave the loop running. Wait for the window (or a failure, which quits by itself).
            if boot.window is None and not exit_code[0]:
                QTimer.singleShot(100, _quit_when_ready)
                return
            request_quit(boot.window)

        QTimer.singleShot(args.quit_after_ms, _quit_when_ready)
    boot.start()
    try:
        code = app.exec()
    finally:
        if guard is not None:
            guard.close()  # a new launch during the shutdown sweep starts fresh instead of waiting on us
        for obj in keep:
            obj.deleteLater()
        shutdown_core(core, show_progress=not args.quit_after_ms)
        wait_for_pool(5000)
        release_app_resources()
    return exit_code[0] or code


def release_app_resources() -> None:
    """Deterministic end-of-process cleanup on the GUI thread (after the worker pools drained)."""
    try:
        from scigent.platforms.qt.workspace._common import pdf_pool

        pdf_pool().waitForDone(5000)
    except Exception:  # noqa: BLE001 - cleanup is best effort
        logger.debug("pdf pool drain failed", exc_info=True)
    try:
        from scigent.platforms.qt import rendering

        rendering.clear_pdf_cache()
    except Exception:  # noqa: BLE001
        logger.debug("pdf cache cleanup failed", exc_info=True)
    try:
        from scigent.platforms.qt.workspace._common import cleanup_temp_dir

        cleanup_temp_dir()
    except Exception:  # noqa: BLE001
        logger.debug("temp dir cleanup failed", exc_info=True)
