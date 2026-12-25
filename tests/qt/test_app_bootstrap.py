"""App bootstrap: splash → core.start on a worker → main window; and a self-closing process smoke."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication, QMainWindow

from scigent.platforms.qt import app as qt_app
from scigent.platforms.qt.fake_core import FakeCore


def test_preferred_style_names() -> None:
    assert qt_app.preferred_style_name("linux") in ("Fusion", None)
    assert qt_app.preferred_style_name("win32") in ("windows11", "windowsvista", "Fusion", None)


def test_bootstrap_shows_window_after_core_starts_off_thread(qapp, hub, recorder, qtbot, shot) -> None:
    started_on: list[bool] = []
    core = FakeCore(delay_scale=0, start_delay_s=0)
    real_start = core.start

    def start(h):
        started_on.append(QThread.currentThread() is qapp.thread())
        real_start(h)

    core.start = start  # type: ignore[method-assign]
    boot = qt_app.Bootstrap(core, hub, window_factory=qt_app.FallbackWindow)
    with qtbot.waitSignal(boot.ready, timeout=8000) as blocker:
        boot.start()
    window = blocker.args[0]
    assert isinstance(window, QMainWindow) and window.isVisible()
    assert started_on == [False], "core.start must run off the GUI thread"
    assert boot.splash is None
    qtbot.waitUntil(lambda: window.sessions.count() == 4, timeout=5000)
    shot(window, "bootstrap_fallback_window")
    window.close()
    core.shutdown()


def test_bootstrap_reports_core_failure(qapp, hub, qtbot) -> None:
    class Broken(FakeCore):
        def start(self, hub):  # noqa: ARG002
            raise RuntimeError("database unreachable")

    boot = qt_app.Bootstrap(Broken(delay_scale=0), hub, window_factory=qt_app.FallbackWindow)
    with qtbot.waitSignal(boot.failed, timeout=5000) as blocker:
        boot.start()
    assert "database unreachable" in blocker.args[0]
    assert boot.window is None and boot.splash is None


def test_create_application_sets_identity(qapp) -> None:
    app = qt_app.create_application()
    assert app is QApplication.instance()
    assert app.applicationName() == "Scigent"


def test_module_entry_point_self_closes(tmp_path) -> None:
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "scigent.platforms.qt",
            "--fake-core",
            "--fake-delay-scale",
            "0",
            "--quit-after-ms",
            "1500",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]


def test_signals_and_session_end_quit_through_the_normal_path(qtbot, monkeypatch) -> None:
    """SIGTERM/SIGINT and logout (commitDataRequest) -> a confirmed quit; the caller's finally sweeps."""
    import signal

    from PySide6.QtWidgets import QApplication

    from scigent.platforms.qt import app as qtapp

    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    quits: list[int] = []
    confirmed: list[int] = []

    class Window:
        def confirm_quit(self) -> None:
            confirmed.append(1)

    app = QApplication.instance()
    monkeypatch.setattr(app, "quit", lambda: quits.append(1))
    keep = qtapp.install_quit_hooks(app, lambda: Window())
    try:
        assert any(isinstance(o, type(keep[0])) and o.isActive() for o in keep)  # the wake-up timer runs
        signal.raise_signal(signal.SIGTERM)
        qtbot.waitUntil(lambda: quits == [1], timeout=2000)
        assert confirmed == [1]
    finally:
        for obj in keep:
            obj.stop()
            obj.deleteLater()
        for s, h in saved.items():
            signal.signal(s, h)


def test_bootstrap_has_no_web_option(qapp, hub) -> None:
    """The desktop window is the only UI: no ``with_web`` option, no ``--with-web`` flag."""
    import inspect

    assert "with_web" not in inspect.signature(qt_app.Bootstrap).parameters
    with pytest.raises(TypeError):
        qt_app.Bootstrap(FakeCore(delay_scale=0), hub, with_web=True, show_splash=False)
    parser = qt_app.build_arg_parser()
    assert not any("--with-web" in a.option_strings for a in parser._actions)  # noqa: SLF001
    assert qt_app.WINDOWS_APP_USER_MODEL_ID == "Scigent.Desktop"
