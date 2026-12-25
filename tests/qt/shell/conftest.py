"""Shell test fixtures: isolated QSettings, a MainWindow factory with a recording notification sink."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

from scigent.platforms.qt.shell.main_window import MainWindow
from scigent.platforms.qt.shell.notifier import Toast


@pytest.fixture(autouse=True)
def _isolated_default_settings(tmp_path: Path) -> Iterator[None]:
    """Any ``QSettings()`` built without a path (e.g. by ``Bootstrap``) writes under tmp, never the user's store."""
    old_format = QSettings.defaultFormat()
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path / "default-settings"))
    yield
    QSettings.setDefaultFormat(old_format)


@pytest.fixture
def settings_path(tmp_path: Path) -> Path:
    return tmp_path / "shell.ini"


class StubChat(QWidget):
    """Stand-in central chat for the shell's unit tests.

    It keeps them independent of the chat workstream. The real ChatView is exercised by the
    ``real_chat=True`` tests. A composer QLineEdit lets the focus shortcut be asserted.
    """

    def __init__(self, core: Any, hub: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("StubChat")
        self.composer = QLineEdit(self)
        self.composer.setObjectName("StubComposer")
        QVBoxLayout(self).addWidget(self.composer)

    def focus_composer(self) -> None:
        self.composer.setFocus(Qt.FocusReason.ShortcutFocusReason)


class WindowKit:
    def __init__(self, settings_path: Path) -> None:
        self.settings_path = settings_path
        self.toasts: list[Toast] = []
        self.window_active = False
        self.windows: list[MainWindow] = []

    def settings(self) -> QSettings:
        return QSettings(str(self.settings_path), QSettings.Format.IniFormat)

    def make(self, core: Any, hub: Any, *, real_chat: bool = False, **kw: Any) -> MainWindow:
        if not real_chat:
            kw.setdefault("chat_factory", StubChat)
        kw.setdefault("settings", self.settings())
        kw.setdefault("notification_sink", self.toasts.append)
        kw.setdefault("is_window_active", lambda: self.window_active)
        kw.setdefault("use_tray", False)
        window = MainWindow(core, hub, **kw)
        self.windows.append(window)
        return window

    def close_all(self) -> None:
        for w in self.windows:
            try:
                w._close_confirmed = True  # never leave a confirm box open at teardown
                if w.close_prompt is not None:
                    w.close_prompt.reject()
                w.close()
                w.deleteLater()
            except RuntimeError:
                pass
        QApplication.processEvents()


@pytest.fixture
def kit(settings_path: Path) -> Iterator[WindowKit]:
    k = WindowKit(settings_path)
    yield k
    k.close_all()


@pytest.fixture
def make_window(kit: WindowKit, hub: Any) -> Callable[..., MainWindow]:
    def make(core: Any, **kw: Any) -> MainWindow:
        return kit.make(core, hub, **kw)

    return make
