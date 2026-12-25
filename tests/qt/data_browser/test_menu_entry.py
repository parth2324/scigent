"""The window menu's "Stored Data…" row opens the data browser."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from scigent.platforms.qt.data_browser import DataBrowserWindow
from scigent.platforms.qt.shell.main_window import MainWindow
from scigent.platforms.qt.shell.menu_popover import action_label


def _window(core: Any, hub: Any, tmp_path: Path) -> MainWindow:
    return MainWindow(
        core,
        hub,
        chat_factory=lambda core, hub, parent=None: QWidget(parent),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
        notification_sink=lambda _toast: None,
        is_window_active=lambda: False,
        use_tray=False,
    )


def test_stored_data_row_opens_the_browser(qtbot: Any, hub: Any, fake_core: Any, tmp_path: Path) -> None:
    w = _window(fake_core, hub, tmp_path)
    qtbot.addWidget(w)
    w.show()
    assert w.act_data_browser in w.menu_groups["View"]
    assert action_label(w.act_data_browser) == "Stored Data…"
    pop = w.open_menu()
    qtbot.waitUntil(pop.isVisible, timeout=2000)
    assert pop.row_for(w.act_data_browser) is not None
    pop.hide()
    w.act_data_browser.trigger()
    browsers = [x for x in QApplication.topLevelWidgets() if isinstance(x, DataBrowserWindow) and x.isVisible()]
    assert len(browsers) == 1 and browsers[0].core is fake_core
    assert w.open_data_browser() is browsers[0]  # a second open raises the same window
    browsers[0].close()
    w._close_confirmed = True
    w.close()
