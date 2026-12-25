"""The global bottom drawer (Usage + minimal Settings) and the themed surfaces of the v2 shell."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolButton

from scigent.platforms.qt.app import apply_color_scheme
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell.bottom_drawer import DEFAULT_EFFORT_KEY, DEFAULT_MODEL_KEY, THEME_KEY, default_runtime


def _wait_loaded(qtbot, window, hub) -> None:
    qtbot.waitUntil(lambda: window.rail.loaded and bool(hub.active_session_id), timeout=5000)


@pytest.fixture(autouse=True)
def _system_theme(qapp):
    yield
    theme.set_scheme_override("system")
    apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def test_usage_tab_lists_cost_per_session_and_total(qtbot, hub, fake_core, make_window, shot) -> None:
    w = make_window(fake_core)
    w.resize(1200, 760)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.open_bottom("usage")
    usage = w.usage
    qtbot.waitUntil(lambda: usage.table.topLevelItemCount() == len(w.rail.model.summaries()), timeout=3000)
    total = sum(s.total_cost_usd or 0.0 for s in w.rail.model.summaries())
    assert f"${total:,.2f}" in usage.total_label.text()
    assert "running turn" in usage.live_label.text() and "running subagent" in usage.live_label.text()
    # tokens + capacity arrive from CoreFacade.usage_snapshot (polled off the GUI thread)
    qtbot.waitUntil(lambda: usage.snapshot is not None, timeout=3000)
    assert "Processes:" in usage.capacity_label.text() and "back-off" in usage.capacity_label.text()
    assert "tokens" in usage.total_label.text()
    first = usage.table.topLevelItem(0)
    assert first.text(0) == "Screen 6 knockout candidates"  # most expensive first
    assert first.text(2) not in ("", "—")  # the Tokens column
    # the same human status words as the rail (never raw core words like "interrupting")
    labels = {usage.table.topLevelItem(i).text(1) for i in range(usage.table.topLevelItemCount())}
    assert labels <= {"Idle", "Running", "Failed", "Archived"}
    assert "Needs answer" not in labels  # ask_user is gone (LEDGER_ONLY.md D2)
    shot(w, "shell_bottom_usage")


def test_usage_pane_keeps_the_fallback_note_without_a_snapshot(qtbot) -> None:
    from scigent.platforms.qt.shell.bottom_drawer import UsagePane

    class NoUsage:
        def usage_snapshot(self, session_ids=()):
            return None

    pane = UsagePane(lambda: [], lambda: (0, 0), core=NoUsage())
    qtbot.addWidget(pane)
    pane.show()
    qtbot.wait(200)
    assert pane.capacity_label.text() == UsagePane.FALLBACK_NOTE


def test_settings_theme_override_switches_live_and_persists(qtbot, hub, fake_core, make_window, kit, shot) -> None:
    w = make_window(fake_core)
    w.resize(1200, 760)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.open_bottom("settings")
    pane = w.settings_pane
    pane.theme_combo.setCurrentIndex(pane.theme_combo.findData("dark"))
    pane.theme_combo.activated.emit(pane.theme_combo.currentIndex())
    assert theme.is_dark() and theme.scheme_override() == "dark"
    app = QApplication.instance()
    assert app.palette().color(QPalette.ColorRole.Window).lightness() < 128
    # the rail and drawers sit on the dark surface fill
    assert w.rail.palette().color(QPalette.ColorRole.Window).name().upper() == theme.DARK.surface
    assert kit.settings().value(THEME_KEY) == "dark"
    shot(w, "shell_bottom_settings_dark")

    pane.theme_combo.setCurrentIndex(pane.theme_combo.findData("light"))
    pane.theme_combo.activated.emit(pane.theme_combo.currentIndex())
    assert not theme.is_dark()
    assert app.palette().color(QPalette.ColorRole.Window).lightness() >= 128
    assert w.rail.palette().color(QPalette.ColorRole.Window).name().upper() == theme.LIGHT.surface

    # a new window applies the persisted choice at startup
    w.settings_pane.theme_combo.setCurrentIndex(pane.theme_combo.findData("dark"))
    w.settings_pane.theme_combo.activated.emit(w.settings_pane.theme_combo.currentIndex())
    theme.set_scheme_override("system")
    w2 = make_window(fake_core)
    assert theme.scheme_override() == "dark" and w2.settings_pane.theme_mode() == "dark"


def test_default_model_and_effort_apply_to_new_sessions(qtbot, hub, fake_core, make_window, kit) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    pane = w.settings_pane
    pane.model_combo.setCurrentIndex(pane.model_combo.findData("claude-sonnet-5"))
    pane.model_combo.activated.emit(pane.model_combo.currentIndex())
    pane.effort_combo.setCurrentIndex(pane.effort_combo.findData("low"))
    pane.effort_combo.activated.emit(pane.effort_combo.currentIndex())
    assert default_runtime(kit.settings()) == {"host_model": "claude-sonnet-5", "host_effort": "low"}
    assert kit.settings().value(DEFAULT_MODEL_KEY) == "claude-sonnet-5"
    w.act_new.trigger()
    runtime = {"host_model": "claude-sonnet-5", "host_effort": "low"}
    qtbot.waitUntil(lambda: ("create_session", (runtime,)) in fake_core.calls, timeout=3000)
    sid = hub.active_session_id
    qtbot.waitUntil(lambda: fake_core.get_runtime_controls(hub.active_session_id).host_effort == "low", timeout=3000)
    assert sid
    pane.effort_combo.setCurrentIndex(0)  # back to "Core default"
    pane.effort_combo.activated.emit(0)
    assert kit.settings().value(DEFAULT_EFFORT_KEY) == ""
    assert default_runtime(kit.settings()) == {"host_model": "claude-sonnet-5"}


def test_settings_reset_layout_and_folders(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    w.open_drawer("files")
    w.set_rail_visible(False)
    w.open_bottom("settings")
    resets = []
    w.layoutReset.connect(lambda: resets.append(True))
    w.settings_pane.reset_button.click()
    assert resets == [True]
    assert w.rail.isVisible() and not w.bottom.isVisible()
    # the default includes the session's Ledger pane (when a session is active)
    assert w.drawer.isVisible() == bool(hub.active_session_id)
    if w.drawer.isVisible():
        assert w.drawer.current_tab_id() == "ledger"
    w.settings_pane.data_button.click()
    w.settings_pane.settings_button.click()
    assert len(w.settings_pane.opened) == 2  # offscreen: recorded, no file manager launched
    # one size, one variant, one class for every settings button ("Reset layout" is not the odd one)
    buttons = (w.settings_pane.reset_button, w.settings_pane.data_button, w.settings_pane.settings_button)
    assert {type(b) for b in buttons} == {QToolButton}
    assert {b.property("variant") for b in buttons} == {"flat"}
    assert len({b.size().toTuple() for b in buttons}) == 1
    assert all(b.height() >= theme.SHAPE.button_h and b.sizeHint().width() <= b.width() for b in buttons)
    assert w.settings_pane.reset_button.accessibleName() == "Reset layout"
    assert w.settings_pane.data_button.accessibleName() == "Open data & logs folder"
    assert w.settings_pane.opened[1] == w.settings_pane.settings_folder()


def test_reset_layout_moves_focus_out_of_the_hidden_settings_drawer(qtbot, hub, fake_core, make_window) -> None:
    """Settings > Reset layout hides the bottom drawer that holds the focused button: the keyboard lands
    on the composer, not on whatever widget Qt picks (it once landed on the delegation status line)."""
    w = make_window(fake_core)
    w.resize(1200, 760)
    w.show()
    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=3000)
    _wait_loaded(qtbot, w, hub)
    w.open_bottom("settings")
    reset = w.settings_pane.reset_button
    reset.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(reset.hasFocus, timeout=2000)
    QTest.keyClick(reset, Qt.Key.Key_Space)  # a keyboard activation, as a Tab user would
    assert not w.bottom.isVisible()
    focused = QApplication.focusWidget()
    composer = w.chat.view.composer
    assert focused is not None and (focused is composer or composer.isAncestorOf(focused)), focused
    # hiding the drawer by its toggle does the same; a focus elsewhere is left alone
    w.open_bottom("settings")
    reset.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(reset.hasFocus, timeout=2000)
    w.set_bottom_visible(False)
    focused = QApplication.focusWidget()
    assert focused is not None and (focused is composer or composer.isAncestorOf(focused)), focused
    w.rail.setFocus(Qt.FocusReason.OtherFocusReason)
    before = QApplication.focusWidget()
    w.open_bottom("usage")
    w.set_bottom_visible(False)
    assert QApplication.focusWidget() is before
