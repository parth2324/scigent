"""Bootstrap → MainWindow, single-instance activation, non-freezing shutdown, icons."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt import app as qt_app
from scigent.platforms.qt.fake_core import FakeCore
from scigent.platforms.qt.shell import single_instance
from scigent.platforms.qt.shell.icons import app_icon, badge_icon
from scigent.platforms.qt.shell.main_window import MainWindow


def test_bootstrap_opens_the_shell_main_window(qapp, hub, qtbot, shot) -> None:
    core = FakeCore(delay_scale=0, start_delay_s=0)
    boot = qt_app.Bootstrap(core, hub)  # default factory → shell.main_window.MainWindow
    try:
        with qtbot.waitSignal(boot.ready, timeout=8000) as blocker:
            boot.start()
        window = blocker.args[0]
        assert isinstance(window, MainWindow) and window.isVisible()
        assert boot.splash is None
        qtbot.waitUntil(
            lambda: (window.core_status is not None and window.core_status.state == "ready") or window.rail.loaded,
            timeout=5000,
        )
        qtbot.waitUntil(lambda: bool(hub.active_session_id), timeout=5000)
        window.notifier.hide_tray()
        shot(window, "shell_bootstrap_main_window")
        window._close_confirmed = True
        window.close()
    finally:
        core.shutdown()


def test_bring_to_front_raises_window_or_splash(qapp, hub, qtbot) -> None:
    core = FakeCore(delay_scale=0, start_delay_s=0)

    class Boot:
        window = None
        splash = None

    boot = Boot()
    qt_app.bring_to_front(boot)  # nothing yet: no crash
    w = MainWindow(core, hub, use_tray=False, restore_layout=False)
    qtbot.addWidget(w)
    w.show()
    w.showMinimized()
    boot.window = w
    qt_app.bring_to_front(boot)
    qtbot.waitUntil(lambda: not w.isMinimized(), timeout=2000)
    assert w.isVisible()


#: A second "launch" that only loads single_instance.py (``import scigent`` costs seconds). The client runs
#: on its process's main thread, exactly like a real second launch — a QLocalSocket on a plain Python
#: thread without a Qt event loop is not a supported setup on Windows and made this test flaky.
_CLIENT = """
import importlib.util, sys, time
from PySide6.QtCore import QCoreApplication
app = QCoreApplication([])
spec = importlib.util.spec_from_file_location("si", sys.argv[1])
si = importlib.util.module_from_spec(spec)
spec.loader.exec_module(si)
t = time.monotonic()
ok = si.notify_running_instance(sys.argv[2], timeout_ms=3000)
print(ok, round(time.monotonic() - t, 3))
"""


def _client(key: str) -> subprocess.Popen[str]:
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    return subprocess.Popen(
        [sys.executable, "-c", _CLIENT, single_instance.__file__, key],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _pump_until_exit(proc: subprocess.Popen[str], timeout_s: float = 30) -> tuple[str, str]:
    deadline = time.monotonic() + timeout_s
    while proc.poll() is None and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    if proc.poll() is None:
        proc.kill()
        raise AssertionError("client did not exit")
    return proc.communicate(timeout=10)


def test_single_instance_activation_handshake(qapp, qtbot) -> None:
    key = f"scigent-qt-test-{uuid.uuid4().hex[:8]}"
    guard = single_instance.SingleInstance(key)
    assert guard.listen()
    activated: list[bool] = []
    guard.activationRequested.connect(lambda: activated.append(True))
    try:
        for _ in range(2):  # the server keeps serving after the first hand-off
            activated.clear()
            out, err = _pump_until_exit(_client(key))
            ok, elapsed = out.split()
            assert ok == "True", err[-2000:]
            # the server's ack ends the handshake promptly (no timeout path)
            assert float(elapsed) < 2.0
            qtbot.waitUntil(lambda: bool(activated), timeout=3000)
    finally:
        guard.close()
    assert not guard._conns
    assert single_instance.notify_running_instance(key, timeout_ms=200) is False


def test_instance_key_is_per_kind_and_overridable(monkeypatch) -> None:
    monkeypatch.delenv("SCIGENT_QT_INSTANCE_KEY", raising=False)
    assert single_instance.instance_key("real") != single_instance.instance_key("fake")
    monkeypatch.setenv("SCIGENT_QT_INSTANCE_KEY", "custom-key")
    assert single_instance.instance_key("real") == "custom-key"


def test_second_launch_hands_off_and_exits(qapp, qtbot) -> None:
    key = f"scigent-qt-test-{uuid.uuid4().hex[:8]}"
    guard = single_instance.SingleInstance(key)
    assert guard.listen()
    activated: list[bool] = []
    guard.activationRequested.connect(lambda: activated.append(True))
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", SCIGENT_QT_INSTANCE_KEY=key)
    env.pop("SCIGENT_QT_NO_SINGLE_INSTANCE", None)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "scigent.platforms.qt", "--fake-core", "--quit-after-ms", "15000"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 90
        while proc.poll() is None and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        if proc.poll() is None:
            proc.kill()
            raise AssertionError("second instance did not exit")
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err[-2000:]
        qtbot.waitUntil(lambda: bool(activated), timeout=3000)
    finally:
        guard.close()


def test_shutdown_core_keeps_the_gui_responsive(qapp, qtbot) -> None:
    class SlowCore:
        def __init__(self) -> None:
            self.thread_is_gui: list[bool] = []

        def shutdown(self) -> None:
            self.thread_is_gui.append(threading.current_thread() is threading.main_thread())
            time.sleep(0.8)

    core = SlowCore()
    ticks: list[int] = []
    from PySide6.QtCore import QTimer

    timer = QTimer()
    timer.setInterval(50)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    started = time.monotonic()
    qt_app.shutdown_core(core)  # type: ignore[arg-type]
    timer.stop()
    assert time.monotonic() - started >= 0.7
    assert core.thread_is_gui == [False]
    assert len(ticks) >= 5, "the GUI event loop must keep running during shutdown"


def test_shutdown_core_swallows_errors(qapp) -> None:
    class Broken:
        def shutdown(self) -> None:
            raise RuntimeError("boom")

    qt_app.shutdown_core(Broken(), show_progress=False)  # type: ignore[arg-type]


def test_icons() -> None:
    icon = app_icon()
    assert not icon.isNull() and icon.availableSizes()
    assert not badge_icon(icon, 2).isNull()
    assert badge_icon(icon, 0) is icon


def test_native_title_bar_shows_the_app_icon(qapp, hub, qtbot) -> None:
    """The window has the native frame and keeps the app icon (title bar, taskbar, Alt+Tab)."""
    core = FakeCore(delay_scale=0, start_delay_s=0)
    w = MainWindow(core, hub, use_tray=False, restore_layout=False)
    try:
        assert not w.windowFlags() & Qt.WindowType.FramelessWindowHint and w.menuWidget() is None
        assert not w.windowIcon().isNull()
        w.show()
        qtbot.waitExposed(w)
        assert not w.windowIcon().isNull()
    finally:
        w._close_confirmed = True
        w.close()
        core.shutdown()
