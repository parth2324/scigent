"""Full assembly: the real MainWindow with every built-in panel and the real chat view over FakeCore.

These are the integrate-stage checks that the workstreams fit together: every registered panel builds
(no ``_PanelError`` placeholders) inside a side-drawer tab, the real chat view is hosted (no placeholder),
the one-line delegation status appears only when the active session has children and opens the Subagents
tab, open-file / open-child / ledger-node opens land in the chat pane's tabs (never a drawer), and a fan-out started from the composer path
reaches the subagents tree live (and the one-line status counts it).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt import panels as panel_registry
from scigent.platforms.qt.shell.main_window import MainWindow, _PanelError

EXPECTED_PANELS = {"subagents", "files", "artifacts", "ledger"}
#: Ledger-only (LEDGER_ONLY.md 4.7): the Brief, Memo and Reports panels are gone; the viewer and the
#: subagent transcripts are chat-pane tabs now (``center_tabs``), not panels.
REMOVED_PANELS = {"brief", "memo", "reports", "viewer", "subagent_transcripts"}


@pytest.fixture
def window(qtbot, hub, fake_core, tmp_path: Path) -> Iterator[MainWindow]:
    panel_registry._reset_for_tests()
    import scigent.platforms.qt.delegation.panels as dpanels
    import scigent.platforms.qt.workspace.panels as wpanels

    dpanels.register()
    wpanels.register()
    settings = QSettings(str(tmp_path / "full.ini"), QSettings.Format.IniFormat)
    w = MainWindow(fake_core, hub, settings=settings, use_tray=False, notification_sink=lambda _t: None)
    w.show()
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=8000)
    yield w
    w._close_confirmed = True
    w.close()
    w.deleteLater()
    QApplication.processEvents()


def test_every_builtin_panel_is_built_and_the_real_chat_is_hosted(window: MainWindow) -> None:
    assert EXPECTED_PANELS <= set(window.panels) and not REMOVED_PANELS & set(window.panels)
    for pid, widget in window.panels.items():
        assert not isinstance(widget, _PanelError), pid
        assert pid in window.panel_toggles and pid in window.drawer.panel_tab
    assert window.drawer.tab_ids() == ["ledger", "subagents", "files", "artifacts"]
    assert not window.chat.is_placeholder
    assert type(window.chat.view).__name__ == "ChatView"
    # default: rail + chat + composer, plus the session's Ledger pane (open by default, closeable)
    assert window.rail.isVisible() and not window.bottom.isVisible()
    assert window.drawer.isVisible() and window.drawer.current_tab_id() == "ledger"


def test_delegation_status_line_always_docks_and_counts_the_active_children(qtbot, hub, window: MainWindow) -> None:
    line = window.delegation_status
    assert line is not None
    window.show_session("sess_blank")
    qtbot.waitUntil(lambda: line.isVisible() and line.text() == "0 active", timeout=3000)  # calm grey 0
    window.show_session("sess_fanout")
    qtbot.waitUntil(lambda: "6 done" in line.accessibleName(), timeout=5000)
    assert "1 failed" in line.accessibleName() and "1 stopped" in line.accessibleName()
    assert line.text() == f"{window.panels['subagents'].model.summary.running} active"
    assert window.drawer.current_tab_id() == "ledger"  # on demand: the status line does not switch the drawer
    line.click()
    assert window.drawer.isVisible() and window.drawer.current_tab_id() == "subagents"


def test_open_intents_open_chat_pane_tabs_per_session(qtbot, hub, fake_core, window: MainWindow) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from scigent.platforms.qt.delegation.transcript import ChildTranscriptTab
    from scigent.platforms.qt.workspace.ledger_node_window import LedgerNodeWindow
    from scigent.platforms.qt.workspace.viewer import FileView

    center = window.center
    window.show_session("sess_lactate")
    window.set_drawer_visible(False)
    assert not center.bar_visible() and center.current_widget() is window.chat.view  # chat only: no tab bar
    hub.request_open_file("sess_lactate", "analysis/fit_model.py")
    view = center.current_widget()
    assert isinstance(view, FileView) and center.bar_visible()
    assert not window.drawer.isVisible() and not window.bottom.isVisible()  # no drawer opens for a viewer
    qtbot.waitUntil(lambda: view.content is not None, timeout=3000)
    assert center.bar.tabText(0) == "Chat" and center.bar.tabButton(0, center.bar.ButtonPosition.RightSide) is None
    assert center.bar.tabText(1) == "fit_model.py" and center.bar.tabToolTip(1).startswith("fit_model.py")
    # a ledger node (left-click in the Ledger panel) opens as a tab too, not a window
    ledger_panel = window.panels["ledger"]
    qtbot.waitUntil(lambda: ledger_panel.ledger is not None, timeout=3000)
    node = next(n for n in ledger_panel.ledger.nodes if n.kind != "group")
    node_view = ledger_panel.open_node_window(node.node_id)
    assert isinstance(node_view, LedgerNodeWindow) and not node_view.isWindow()
    assert center.current() == ("ledger_node", node.node_id)
    # re-opening focuses the existing tab; a new tab opens right after the current one
    hub.request_open_file("sess_lactate", "analysis/fit_model.py")
    assert center.current() == ("file", "analysis/fit_model.py") and len(center.entries()) == 2
    hub.request_open_file("sess_lactate", "README.md")
    assert [e.key for e in center.entries()] == ["analysis/fit_model.py", "README.md", node.node_id]

    # another session has its own (empty) tab set; coming back restores this one and its current tab
    window.show_session("sess_fanout")
    assert not center.bar_visible() and center.current_widget() is window.chat.view
    child = fake_core.list_children("sess_fanout")[0]
    hub.request_open_child(child.id)
    tab = center.current_widget()
    assert isinstance(tab, ChildTranscriptTab) and tab.child_id == child.id and not window.drawer.isVisible()
    qtbot.waitUntil(lambda: center.bar.tabText(1) == child.title, timeout=3000)  # retitled once looked up
    window.show_session("sess_lactate")
    assert center.current() == ("file", "README.md") and len(center.entries()) == 3

    # Ctrl+Tab / Ctrl+Shift+Tab cycle (wrapping through Chat); Ctrl+W closes a non-chat tab
    window.activateWindow()
    QTest.keyClick(window, Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
    assert center.current() == ("ledger_node", node.node_id)
    QTest.keyClick(window, Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
    assert center.chat_is_current()
    QTest.keyClick(window, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert center.current() == ("ledger_node", node.node_id)
    QTest.keyClick(window, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
    assert center.current() == ("file", "README.md") and len(center.entries()) == 2 and window.isVisible()
    # middle-click closes; closing the last extra tab hides the bar and the chat fills the pane
    rect = center.bar.tabRect(1)
    QTest.mouseClick(center.bar, Qt.MouseButton.MiddleButton, pos=rect.center())
    assert [e.key for e in center.entries()] == ["README.md"]
    center.bar.tabButton(1, center.bar.ButtonPosition.RightSide).click()
    assert center.entries() == [] and not center.bar_visible() and center.current_widget() is window.chat.view
    # on the Chat tab Ctrl+W keeps its meaning (close the window); not exercised here: it would quit
    labels = dict(window.shortcut_rows())
    assert labels["Next Tab"] == "Ctrl+Tab" and labels["Previous Tab"] == "Ctrl+Shift+Tab"


def test_open_tabs_persist_across_restart_lazily(qtbot, hub, fake_core, window: MainWindow, tmp_path) -> None:
    from scigent.platforms.qt.shell.center_tabs import STATE_KEY

    window.show_session("sess_lactate")
    hub.request_open_file("sess_lactate", "README.md")
    hub.request_open_file("sess_lactate", "analysis/fit_model.py")
    window.center.show_chat()
    window.show_session("sess_fanout")
    child = fake_core.list_children("sess_fanout")[0]
    hub.request_open_child(child.id)
    window.show_session("sess_lactate")
    assert window.settings.value(STATE_KEY)
    window.save_layout()
    settings = QSettings(window.settings.fileName(), QSettings.Format.IniFormat)
    w2 = MainWindow(fake_core, hub, settings=settings, use_tray=False, notification_sink=lambda _t: None)
    try:
        center = w2.center
        assert [e.key for e in center.entries("sess_lactate")] == ["README.md", "analysis/fit_model.py"]
        assert all(e.widget is None for e in center.entries("sess_fanout"))  # lazy: nothing built yet
        assert center.chat_is_current()  # the Chat tab was current for sess_lactate
        hub.set_active_session("sess_fanout")
        assert center.current() == ("subagent", child.id) and center.current_widget() is not w2.chat.view
    finally:
        w2._close_confirmed = True
        w2.close()
        w2.deleteLater()


def test_live_fanout_reaches_the_tree_and_the_status_line(qtbot, hub, fake_core, window: MainWindow) -> None:
    window.show_session("sess_blank")
    fake_core.send_message("sess_blank", "please fan out the screen")
    panel = window.panels["subagents"]
    qtbot.waitUntil(lambda: panel.has_children, timeout=8000)
    qtbot.waitUntil(lambda: "No subagents" not in window.delegation_status.accessibleName(), timeout=8000)
    qtbot.waitUntil(lambda: fake_core.turn_status("sess_blank").state == "idle", timeout=20000)
    qtbot.waitUntil(lambda: panel.model.summary.running == 0, timeout=20000)
    total = panel.model.summary.total
    assert total == 8  # 6 children + 2 grandchildren: the line counts the whole tree
    assert f"{panel.model.summary.done} done" in window.delegation_status.accessibleName()
    assert window.delegation_status.text() == "0 active"
