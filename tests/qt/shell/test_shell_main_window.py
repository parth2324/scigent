"""MainWindow against FakeCore: rail | chat pane + side drawer, bottom drawer, menus, shortcuts, persistence."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QDockWidget,
    QLabel,
    QMenuBar,
    QMessageBox,
    QSplitter,
    QStatusBar,
    QWidget,
)

from scigent.platforms.qt import panels
from scigent.platforms.qt.contracts import CoreStatus
from scigent.platforms.qt.panels import PanelSpec
from scigent.platforms.qt.shell import main_window as mw
from scigent.platforms.qt.shell.chat_host import ChatHost, PlaceholderChat, resolve_chat_view
from scigent.platforms.qt.shell.drawers import (
    SIDE_DRAWER_TABS,
    DrawerTabSpec,
    SideDrawer,
    build_tab_specs,
)
from scigent.platforms.qt.shell.main_window import LAYOUT_VERSION, MainWindow


class _Panel(QLabel):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setObjectName(f"panel.{text}")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)


def _spec(pid: str, **kw) -> PanelSpec:
    return PanelSpec(id=pid, title=pid.title(), factory=lambda core, hub, pid=pid: _Panel(pid), **kw)


# Shortcuts live only on PanelSpec (as the real workspace/delegation specs carry them): a drawer tab
# takes its first panel's. Ledger is its own FIRST tab (open by default for a session).
SPECS = [
    _spec("subagents", group="delegation", order=10, shortcut="Ctrl+Shift+D"),
    _spec("files", group="workspace", order=10, shortcut="Ctrl+Shift+E"),
    _spec("artifacts", group="workspace", order=30, shortcut="Ctrl+Shift+A"),
    _spec("ledger", group="workspace", order=40, shortcut="Ctrl+Shift+L"),
    _spec("extra", group="workspace", order=90, shortcut="Ctrl+Shift+X"),  # not in the tab table
]


def _wait_loaded(qtbot, window: MainWindow, hub) -> None:
    qtbot.waitUntil(lambda: window.rail.loaded and bool(hub.active_session_id), timeout=5000)


def _find_field_focused() -> bool:
    focus = QApplication.focusWidget()
    return focus is not None and focus.objectName() == "SessionSearch" and focus.isVisible()


def _menu(window: MainWindow, name: str) -> list:
    """The actions of one window-menu group (the menu pop-over's group ``name``)."""
    return window.menu_actions(name.title())


# ------------------------------------------------------------------------------------ construction


def test_default_layout_is_rail_chat_and_composer_only(qtbot, hub, fake_core, make_window, shot) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)

    assert w.chat.view.objectName() == "StubChat" and isinstance(w.chat, ChatHost)
    assert not w.findChildren(QDockWidget), "the v2 shell builds purpose-built panes, never docks"
    # rail | chat pane (chat | side drawer) over the bottom drawer
    frames = w.pane_frames
    assert set(frames) == {"rail", "stub", "chat", "drawer", "drawer_stub", "bottom"}
    assert w.hsplit.widget(0) is frames["stub"] is w.rail_stub and w.hsplit.widget(2) is w.chat_split
    assert w.hsplit.widget(1) is frames["rail"] and frames["rail"].content() is w.rail  # the rail sits in a pane
    assert frames["chat"] is w.chat and frames["drawer"] is w.drawer and frames["bottom"] is w.bottom
    assert w.rail_stub.isHidden()  # the slim "»" strip only replaces a collapsed rail
    assert w.chat_split.widget(0) is w.chat and w.chat_split.widget(1) is w.drawer
    assert w.chat_split.widget(2) is frames["drawer_stub"] is w.drawer_stub  # the slim right-edge strip
    assert w.findChild(QStatusBar) is None  # no bottom status strip (Usage & Settings is in the window menu)
    assert w.vsplit.widget(0) is w.hsplit and w.vsplit.widget(1) is w.bottom
    # the ONE exception to hidden-by-default drawers: the session's Ledger pane opens with it
    assert w.rail.isVisible() and not w.bottom.isVisible()
    qtbot.waitUntil(lambda: w.drawer.isVisible() and w.drawer.current_tab_id() == "ledger", timeout=3000)
    # every registered panel was built once and hosted in a drawer tab
    for spec in SPECS:
        assert w.panels[spec.id].objectName() == f"panel.{spec.id}"
        assert spec.id in w.drawer.panel_tab
    assert w.drawer.tab_ids() == ["ledger", "subagents", "files", "artifacts", "extra"]
    assert w.drawer.panel_tab["files"] == "files" and w.drawer.panel_tab["ledger"] == "ledger"
    # opened items are chat-pane tabs, never drawer content: no viewer / transcript area in any drawer
    assert "viewer" not in w.drawer.panel_tab and "subagent_transcripts" not in w.drawer.panel_tab

    ids = w.rail.visible_session_ids()
    assert "sess_archived" not in ids and len(ids) == 4
    assert hub.active_session_id == ids[0] == w.rail.current_session_id()
    # the rail groups by project, so the top row is the first project's newest session
    first = w.rail.model.summary(ids[0])
    assert first is not None and first.project_id is not None
    assert w.windowTitle() == first.title
    shot(w, "shell_main_window")


def test_builtin_panels_and_real_chat_resolution(qtbot, hub, fake_core, make_window, shot) -> None:
    w = make_window(fake_core, real_chat=True)  # registered panels + the chat workstream's real view
    w.resize(1500, 950)
    w.show()
    _wait_loaded(qtbot, w, hub)
    assert [s.id for s in w.panel_specs] == [s.id for s in panels.panels()]
    assert set(w.panels) == {s.id for s in w.panel_specs}
    assert [t.id for t in SIDE_DRAWER_TABS if t.id in w.drawer.pages] == w.drawer.tab_ids()[: len(w.drawer.pages)]
    assert w.chat.is_placeholder == (resolve_chat_view() is None)
    w.show_session("sess_fanout")
    qtbot.waitUntil(lambda: hub.active_session_id == "sess_fanout", timeout=3000)
    qtbot.waitUntil(lambda: w.delegation_status is not None and w.delegation_status.isVisible(), timeout=5000)
    w.open_drawer("subagents")
    qtbot.wait(300)
    shot(w, "shell_main_window_builtin_panels")


def test_menus_roles_and_shortcuts(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    assert list(w.menu_groups) == ["Session", "View", "Help", "Footer"]
    # no menu bar and no custom title bar (the native one): every action lives on the window
    assert w.findChild(QMenuBar) is None and w.menuWidget() is None
    assert not w.windowFlags() & Qt.WindowType.FramelessWindowHint
    for group in w.menu_groups.values():
        for action in group:
            assert action.isSeparator() or action in w.actions() or action is w.move_menu.menuAction()
    assert w.act_quit.menuRole() == w.act_quit.MenuRole.QuitRole
    assert w.act_about.menuRole() == w.act_about.MenuRole.AboutRole
    assert w.act_settings.menuRole() == w.act_settings.MenuRole.PreferencesRole
    assert [a.text() for a in _menu(w, "view")] == ["&Usage && Settings", "Stored &Data…", "Reset &Layout"]
    # the pane and drawer-tab toggles are keyboard-only now: on the window, not in the menu
    for action in (w.rail_toggle, w.act_toggle_drawer, *w.drawer_actions.values()):
        assert action in w.actions() and all(action not in g for g in w.menu_groups.values()), action.text()
    assert w.panel_toggles["subagents"] is w.drawer_actions["subagents"]
    assert w.panel_toggles["files"] is w.drawer_actions["files"]
    expected = {
        w.act_new: QKeySequence(QKeySequence.StandardKey.New),
        w.act_next: QKeySequence("Ctrl+PgDown"),
        w.act_prev: QKeySequence("Ctrl+PgUp"),
        w.act_focus_composer: QKeySequence("Ctrl+L"),
        w.act_stop: QKeySequence("Ctrl+."),
        w.rail_toggle: QKeySequence("Ctrl+B"),
        w.act_toggle_drawer: QKeySequence("Ctrl+Alt+B"),
        w.act_toggle_bottom: QKeySequence("Ctrl+J"),
        w.drawer_actions["subagents"]: QKeySequence("Ctrl+Shift+D"),
        w.drawer_actions["files"]: QKeySequence("Ctrl+Shift+E"),
        w.drawer_actions["artifacts"]: QKeySequence("Ctrl+Shift+A"),
        w.drawer_actions["extra"]: QKeySequence("Ctrl+Shift+X"),
        w.drawer_actions["ledger"]: QKeySequence("Ctrl+Shift+L"),
        w.act_menu: QKeySequence("F10"),
    }
    for action, seq in expected.items():
        assert seq in action.shortcuts(), action.text()
    # no two shell actions share a key
    seen: dict[str, str] = {}
    for action in w.actions():
        for seq in action.shortcuts():
            key = seq.toString()
            assert key not in seen, f"{key} bound to {seen.get(key)} and {action.objectName()}"
            seen[key] = action.objectName()
    rows = dict(w.shortcut_rows())
    assert "New Session" in rows and "Stop Turn" in rows and "Subagents" in rows
    native = QKeySequence.SequenceFormat.NativeText
    assert rows["Menu"] == f"F10, {QKeySequence('Ctrl+Shift+P').toString(native)}, Alt"
    # the keyboard-only window commands are listed too (their rows left the menu, not the window)
    assert rows["Close Window"] and rows["Minimize"] == QKeySequence("Ctrl+M").toString(native)
    assert rows["Enter Full Screen"] and rows["Quit"]
    # a StandardKey's media-key binding ("New") is not listed
    assert rows["New Session"] == QKeySequence("Ctrl+N").toString(native)
    # the rail's Alt+Up / Alt+Down reorder is discoverable here
    move = "Move session or project up / down"
    up, down = (QKeySequence(k).toString(native) for k in ("Alt+Up", "Alt+Down"))
    assert rows[move] == f"{up}, {down}"
    # actions with no shortcut and no menu row are gone (nothing unreachable stays registered)
    names = {a.objectName() for a in w.actions()}
    for dead in ("action.show_archived", "action.about_qt", "action.zoom", "action.edit.copy"):
        assert dead not in names, dead
    for action in w.actions():
        assert action.shortcuts() or any(action in g for g in w.menu_groups.values()), action.objectName()


def test_shortcuts_drive_navigation_rail_and_drawers(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    ids = w.rail.visible_session_ids()
    w.act_next.trigger()
    assert hub.active_session_id == ids[1]
    w.act_prev.trigger()
    w.act_prev.trigger()
    assert hub.active_session_id == ids[-1]  # wraps

    # the rail collapses fully (shortcut / its own button) and comes back
    w.rail_toggle.trigger()
    assert not w.rail.isVisible() and w.expand_rail_button.isVisible()
    w.expand_rail_button.click()
    assert w.rail.isVisible() and not w.expand_rail_button.isVisible() and w.rail_toggle.isChecked()
    w.rail.collapse_button.click()
    assert not w.rail.isVisible() and not w.rail_toggle.isChecked()
    w.act_find.trigger()  # finding a session brings the rail back
    assert w.rail.isVisible()

    # drawer tab shortcuts open the drawer at their tab; the same shortcut again hides it
    w.drawer_actions["artifacts"].trigger()
    assert w.drawer.isVisible() and w.drawer.current_tab_id() == "artifacts"
    assert w.drawer_actions["artifacts"].isChecked() and w.act_toggle_drawer.isChecked()
    w.drawer_actions["files"].trigger()
    assert w.drawer.isVisible() and w.drawer.current_tab_id() == "files"
    assert not w.drawer_actions["artifacts"].isChecked()
    w.drawer_actions["files"].trigger()
    assert not w.drawer.isVisible() and not w.act_toggle_drawer.isChecked()
    w.act_toggle_drawer.trigger()
    assert w.drawer.isVisible() and w.drawer.current_tab_id() == "files"  # remembered tab
    w.drawer.close_button.click()
    assert not w.drawer.isVisible()

    # the global bottom drawer: shortcut / menu action (toggles), settings action
    w.act_toggle_bottom.trigger()
    assert w.bottom.isVisible() and w.bottom.tab_id() == "usage"
    w.act_toggle_bottom.trigger()
    assert not w.bottom.isVisible()
    w.act_settings.trigger()
    assert w.bottom.isVisible() and w.bottom.tab_id() == "settings"

    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=2000)
    w.act_find.trigger()  # Session > Find Session…: the rail's find field takes focus
    qtbot.waitUntil(_find_field_focused, timeout=2000)
    w.act_focus_composer.trigger()
    qtbot.waitUntil(w.chat.view.composer.hasFocus, timeout=2000)


def test_new_session_is_created_selected_and_activated(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    before = set(w.rail.visible_session_ids())
    w.act_new.trigger()
    qtbot.waitUntil(lambda: len(w.rail.visible_session_ids()) == len(before) + 1, timeout=3000)
    new_id = (set(w.rail.visible_session_ids()) - before).pop()
    qtbot.waitUntil(lambda: hub.active_session_id == new_id, timeout=3000)
    # a new session has no project: it heads the no-project section (newest first)
    ids = w.rail.visible_session_ids()
    loose = [i for i in ids if (s := w.rail.model.summary(i)) is not None and s.project_id is None]
    assert loose[0] == new_id and ids.index(new_id) > 0
    assert w.windowTitle() == "New session"
    assert ("create_session", (None,)) in fake_core.calls  # no Settings defaults → core defaults


def test_open_intents_open_chat_pane_tabs_not_drawers(qtbot, hub, fake_core, make_window) -> None:
    import scigent.platforms.qt.delegation.panels  # noqa: F401 - registers the "subagent" item kind
    import scigent.platforms.qt.workspace.panels  # noqa: F401 - registers "file" / "ledger_node"

    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.show_session("sess_lactate")
    w.set_drawer_visible(False)
    hub.request_open_file("sess_lactate", "analysis/fit_model.py")
    assert not w.drawer.isVisible() and not w.bottom.isVisible()  # no drawer opens for a viewer
    assert w.center.current() == ("file", "analysis/fit_model.py") and w.center.bar_visible()
    hub.request_open_child("child_x")
    assert w.center.current() == ("subagent", "child_x") and not w.drawer.isVisible()
    assert [e.ident for e in w.center.entries()] == [("file", "analysis/fit_model.py"), ("subagent", "child_x")]


def test_tab_table_for_unlisted_panels() -> None:
    tabs = build_tab_specs(SPECS)
    assert [t.id for t in tabs] == ["ledger", "subagents", "files", "artifacts", "extra"]
    assert tabs[0].panels == ("ledger",) and tabs[0].shortcut == "Ctrl+Shift+L"
    assert tabs[1].panels == ("subagents",) and tabs[1].on_demand == ()
    assert tabs[2].panels == ("files",) and tabs[3].panels == ("artifacts",)


def test_drawer_hosts_split_and_inner_tabs(qtbot) -> None:
    widgets = {pid: _Panel(pid) for pid in ("files", "viewer", "artifacts", "ledger")}
    table = (
        DrawerTabSpec("files", "Files", ("files", "viewer")),
        DrawerTabSpec("artifacts", "Artifacts", ("artifacts", "ledger"), arrangement="tabs"),
    )
    drawer = SideDrawer(build_tab_specs([_spec(p) for p in widgets], table), widgets)
    qtbot.addWidget(drawer)
    drawer.show()
    files = drawer.pages["files"]
    assert isinstance(files.splitter, QSplitter) and files.splitter.count() == 2
    arts = drawer.pages["artifacts"]
    assert arts.inner_tabs is not None and arts.inner_tabs.count() == 2
    assert drawer.reveal_panel("ledger") == "artifacts"
    assert drawer.current_tab_id() == "artifacts" and arts.inner_tabs.currentWidget() is widgets["ledger"]


def test_broken_panel_factory_is_contained(qtbot, hub, fake_core, make_window) -> None:
    def boom(core, hub):
        raise RuntimeError("panel exploded")

    w = make_window(fake_core, panel_specs=[*SPECS, PanelSpec(id="broken", title="Broken", factory=boom)])
    w.show()
    assert "panel exploded" in w.panels["broken"].text()
    assert w.drawer.panel_tab["broken"] == "broken"


# ------------------------------------------------------------------------------------- chat host


def test_chat_host_uses_factory_and_falls_back(qtbot, hub, fake_core) -> None:
    class Chat(QWidget):
        focused = 0

        def __init__(self, core, hub, parent=None):
            super().__init__(parent)

        def focus_composer(self):
            Chat.focused += 1

    host = ChatHost(fake_core, hub, factory=Chat)
    qtbot.addWidget(host)
    assert not host.is_placeholder and isinstance(host.view, Chat)
    host.focus_composer()
    assert Chat.focused == 1

    def broken(core, hub, parent=None):
        raise ValueError("bad chat")

    host2 = ChatHost(fake_core, hub, factory=broken)
    qtbot.addWidget(host2)
    assert host2.is_placeholder and isinstance(host2.view, PlaceholderChat)


def test_placeholder_chat_streams_a_turn(qtbot, hub, fake_core) -> None:
    chat = PlaceholderChat(fake_core, hub)
    qtbot.addWidget(chat)
    hub.set_active_session("sess_blank")
    chat.composer.setText("hello there")
    chat._send()
    qtbot.waitUntil(
        lambda: "Logistic" in chat.transcript.toPlainText() or "fit" in chat.transcript.toPlainText(), timeout=8000
    )
    assert "You: hello there" in chat.transcript.toPlainText()


# ----------------------------------------------------------------------------- layout persistence


def test_layout_is_saved_and_restored(qtbot, hub, fake_core, make_window, kit) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.resize(1300, 820)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.open_drawer("artifacts")
    w.chat_split.setSizes([700, 520])
    w._remember_sizes()
    w.set_rail_visible(False)
    w.open_bottom("settings")
    w.act_next.trigger()
    active = hub.active_session_id
    w.close()
    assert not w.isVisible()
    s = QSettings(str(kit.settings_path), QSettings.Format.IniFormat)
    assert int(s.value("mainWindow/layoutVersion")) == LAYOUT_VERSION == 5
    assert s.value("mainWindow/lastSession") == active
    assert s.value("shell/drawerTab") == "artifacts" and int(s.value("shell/drawerWidth")) == 520
    assert s.value("shell/bottomTab") == "settings"

    hub.set_active_session("")  # a fresh launch has no active session yet
    w2 = make_window(fake_core, panel_specs=SPECS)
    w2.show()
    assert not w2.rail.isVisible() and w2.expand_rail_button.isVisible()
    assert not w2.drawer.isVisible() and not w2.bottom.isVisible()  # drawers always start hidden
    assert w2.drawer.current_tab_id() == "artifacts" and w2._drawer_width == 520
    w2.act_toggle_drawer.trigger()
    assert w2.drawer.current_tab_id() == "artifacts"
    qtbot.waitUntil(lambda: abs(w2.chat_split.sizes()[1] - 520) <= 2, timeout=2000)
    _wait_loaded(qtbot, w2, hub)
    assert hub.active_session_id == active  # the last session is reselected

    w2.act_reset_layout.trigger()
    assert w2.rail.isVisible() and not w2.bottom.isVisible()
    # the default layout of a session includes its Ledger pane
    assert w2.drawer.isVisible() and w2.drawer.current_tab_id() == "ledger" and w2.ledger_pane_open()


def test_v1_dock_layout_and_garbage_are_ignored(qtbot, hub, fake_core, make_window, kit) -> None:
    s = kit.settings()
    s.setValue("mainWindow/state", b"\x00old-dock-state")
    s.setValue("mainWindow/layoutVersion", 1)  # saved by the QDockWidget shell
    s.setValue("mainWindow/geometry", b"nope")
    s.setValue("shell/railVisible", False)
    s.sync()
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    assert w.restore_layout() is False
    assert w.rail.isVisible() and not w.drawer.isVisible() and w.width() > 300
    s.setValue("mainWindow/layoutVersion", LAYOUT_VERSION)
    s.setValue("shell/drawerWidth", "wide")
    s.setValue("shell/drawerTab", "no-such-tab")
    s.sync()
    w2 = make_window(fake_core, panel_specs=SPECS)
    assert w2.restore_layout() is True
    assert w2._drawer_width == mw.DEFAULT_DRAWER_WIDTH and w2.drawer.current_tab_id() == "ledger"


def test_panels_added_later_get_a_tab(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS[:3])
    w.show()
    w.close()
    w2 = make_window(fake_core, panel_specs=SPECS)  # a workstream registered more panels since
    w2.show()
    assert "artifacts" in w2.drawer.panel_tab and "extra" in w2.drawer.pages
    w2.reveal_panel("extra")
    assert w2.drawer.isVisible() and w2.drawer.current_tab_id() == "extra"


# ----------------------------------------------------------------------- ledger pane (open by default)


def _settings_value(kit, key: str):
    return QSettings(str(kit.settings_path), QSettings.Format.IniFormat).value(key)


def test_ledger_pane_opens_by_default_and_closing_it_is_remembered(qtbot, hub, fake_core, make_window, kit) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.resize(1300, 820)
    w.show()
    _wait_loaded(qtbot, w, hub)
    qtbot.waitUntil(lambda: w.drawer.isVisible() and w.drawer.current_tab_id() == "ledger", timeout=3000)
    assert w.ledger_pane_open()

    w.drawer.close_button.click()  # the user closes it while the Ledger shows
    assert not w.drawer.isVisible() and not w.ledger_pane_open()
    w.settings.sync()
    assert str(_settings_value(kit, mw.LEDGER_PANE_OPEN_KEY)).lower() == "false"  # GLOBAL key
    w.act_next.trigger()  # another session: stays closed
    qtbot.wait(50)
    assert not w.drawer.isVisible()
    before = set(w.rail.visible_session_ids())
    w.act_new.trigger()  # a new session: stays closed too
    qtbot.waitUntil(lambda: len(w.rail.visible_session_ids()) == len(before) + 1, timeout=3000)
    qtbot.wait(50)
    assert not w.drawer.isVisible()

    w.drawer_actions["ledger"].trigger()  # reopened from View → Ledger
    assert w.drawer.isVisible() and w.ledger_pane_open()
    w.open_drawer("files")
    w.drawer.close_button.click()  # closing the drawer on ANOTHER tab also closes the Ledger pane
    assert not w.ledger_pane_open()
    w.act_next.trigger()  # a session switch does not reopen it (it used to, on every switch)
    qtbot.wait(50)
    assert not w.drawer.isVisible()

    w.drawer_actions["ledger"].trigger()
    assert w.drawer.isVisible() and w.ledger_pane_open()
    w.drawer.close_button.click()
    w.close()
    hub.set_active_session("")
    w2 = make_window(fake_core, panel_specs=SPECS)  # a later launch: the choice is remembered
    w2.show()
    _wait_loaded(qtbot, w2, hub)
    qtbot.wait(50)
    assert not w2.ledger_pane_open() and not w2.drawer.isVisible()


def test_new_session_brings_the_ledger_tab_forward(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.resize(1300, 820)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.open_drawer("files")
    w.act_next.trigger()  # a plain switch does not take the user's tab away
    qtbot.wait(50)
    assert w.drawer.current_tab_id() == "files"
    before = set(w.rail.visible_session_ids())
    w.act_new.trigger()
    qtbot.waitUntil(lambda: len(w.rail.visible_session_ids()) == len(before) + 1, timeout=3000)
    qtbot.waitUntil(lambda: w.drawer.current_tab_id() == "ledger" and w.drawer.isVisible(), timeout=3000)


def test_window_built_before_show_opens_the_ledger_when_shown(qtbot, hub, fake_core, make_window) -> None:
    hub.set_active_session("sess_lactate")
    w = make_window(fake_core, panel_specs=SPECS)
    assert w.drawer.isHidden()  # not sized yet: deferred to the first show
    w.resize(1300, 820)
    w.show()
    assert w.drawer.isVisible() and w.drawer.current_tab_id() == "ledger"
    qtbot.waitUntil(lambda: w.chat_split.sizes()[1] > 200, timeout=2000)


# ------------------------------------------------------------------------------------ stop / close


@pytest.fixture
def slow_core(fake_core_factory):
    return fake_core_factory(delay_scale=1.0)


def test_stop_turn_interrupts_the_active_session(qtbot, hub, slow_core, make_window, recorder) -> None:
    w = make_window(slow_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.show_session("sess_blank")
    assert not w.act_stop.isEnabled()
    slow_core.send_message("sess_blank", "please analyse the growth data")
    qtbot.waitUntil(lambda: w.act_stop.isEnabled(), timeout=3000)
    assert "sess_blank" in w.running_session_ids()
    w.act_stop.trigger()
    qtbot.waitUntil(lambda: recorder.turn_states("sess_blank")[-1:] == ["idle"], timeout=8000)
    assert ("interrupt", ("sess_blank",)) in slow_core.calls
    qtbot.waitUntil(lambda: not w.act_stop.isEnabled(), timeout=3000)


def test_close_confirms_while_turns_run(qtbot, hub, slow_core, make_window, shot) -> None:
    w = make_window(slow_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    slow_core.send_message("sess_lactate", "fan out the knockout screen")
    qtbot.waitUntil(lambda: "sess_lactate" in w.running_session_ids(), timeout=3000)
    qtbot.waitUntil(lambda: bool(w.running_children()), timeout=5000)

    w.close()
    assert w.isVisible(), "close must be held while a turn runs"
    box = w.close_prompt
    assert isinstance(box, QMessageBox) and "still running" in box.text() and "subagent" in box.text()
    shot(w, "shell_confirm_quit")
    box.button(QMessageBox.StandardButton.Cancel).click()
    qtbot.waitUntil(lambda: w.close_prompt is None, timeout=2000)
    assert w.isVisible()

    w.close()
    box = w.close_prompt
    quit_button = next(b for b in box.buttons() if b.text() == "Quit")
    quit_button.click()
    qtbot.waitUntil(lambda: not w.isVisible(), timeout=2000)


def test_close_without_running_turns_is_immediate(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.close()
    assert not w.isVisible() and w.close_prompt is None


# ---------------------------------------------------------------------------------------- theme


def test_live_color_scheme_switch(qtbot, hub, fake_core, make_window, shot) -> None:
    """The offscreen platform cannot change the system scheme, so the change signal is emitted by hand.

    That is what the platform does on a live switch. The app's handler must then flip the palette.
    """
    from PySide6.QtGui import QPalette

    from scigent.platforms.qt.app import apply_color_scheme

    app = QApplication.instance()
    hints = QGuiApplication.styleHints()

    def window_lightness() -> int:
        return app.palette().color(QPalette.ColorRole.Window).lightness()

    def follow(scheme) -> None:
        apply_color_scheme(app, scheme)

    hints.colorSchemeChanged.connect(follow)
    w = make_window(fake_core, panel_specs=SPECS, real_chat=True)
    w.resize(1200, 760)
    w.show()
    _wait_loaded(qtbot, w, hub)
    try:
        hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        qtbot.wait(150)
        assert window_lightness() < 128
        shot(w, "shell_main_window_dark")
        hints.colorSchemeChanged.emit(Qt.ColorScheme.Light)
        qtbot.wait(150)
        assert window_lightness() >= 128
        shot(w, "shell_main_window_light")
    finally:
        hints.colorSchemeChanged.disconnect(follow)
        apply_color_scheme(app, Qt.ColorScheme.Light)


def test_shell_shortcut_table_is_complete() -> None:
    for key in ("new_session", "next_session", "prev_session", "focus_composer", "stop_turn", "toggle_rail"):
        assert mw.SHORTCUTS[key], key


# ------------------------------------------------------------------------------- round D: chrome


def test_menus_carry_usage_projects_and_find(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    footer = _menu(w, "footer")
    assert [a.objectName() for a in footer] == ["action.settings", "action.quit"]
    assert w.act_toggle_bottom.text() == "&Usage && Settings"
    session = _menu(w, "session")
    assert session == [w.act_new_project, w.act_rename, w.act_archive, w.act_export_share, w.move_menu.menuAction()]
    assert w.act_new_project.text() == "New &Project…"
    # Find Session / New Session / Show Archived left the menu but keep their keys on the window
    assert w.act_find.text() == "&Find Session…" and QKeySequence("Ctrl+K") in w.act_find.shortcuts()
    for action in (w.act_find, w.act_new, w.act_close, w.act_minimize):
        assert action in w.actions() and action not in session
    assert w.act_toggle_bottom in _menu(w, "view")
    # one home per action: no row appears in two groups
    homes: dict[int, str] = {}
    for group, actions in w.menu_groups.items():
        for action in actions:
            if not action.isSeparator():
                assert id(action) not in homes, f"{action.text()} in {homes.get(id(action))} and {group}"
                homes[id(action)] = group
    rows = dict(w.shortcut_rows())
    native = QKeySequence.SequenceFormat.NativeText
    for label, key in (
        ("Find Session…", "Ctrl+K"),
        ("Usage & Settings", "Ctrl+J"),
        ("Side Panel", "Ctrl+Alt+B"),
    ):
        assert QKeySequence(key).toString(native) in rows[label], label


def test_rail_round_d_api_is_wired(qtbot, hub, fake_core, make_window) -> None:
    """Projects, the archived drop-up, Find Session and the usage meter reach the window."""
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    assert w.act_new_project.isEnabled()
    calls: list[object] = []
    w.rail.prompt_new_project = lambda *a, **k: calls.append(a)
    w.set_rail_visible(False)
    w.act_new_project.trigger()
    assert calls == [()] and w.rail_visible()  # the rail comes back to show the prompt
    w.set_rail_visible(False)
    w.find_session()
    assert w.rail_visible() and w.rail.find_bar.isVisible()
    w.rail.usageRequested.emit()  # the rail header's meter
    assert w.bottom.isVisible() and w.bottom.tab_id() == "usage"


def test_session_menu_move_to_project_for_the_active_session(qtbot, hub, fake_core, make_window) -> None:
    """Keyboard path to filing a session: Session > Move to Project, rebuilt for the active session."""
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.show_session("sess_blank")
    qtbot.waitUntil(lambda: hub.active_session_id == "sess_blank", timeout=5000)
    assert w.move_menu.menuAction().isEnabled()
    w.move_menu.aboutToShow.emit()
    texts = [a.text() for a in w.move_menu.actions() if a.text()]
    assert texts == ["Hypoxia", "Methods", "New Project…", "Remove from Project"]
    next(a for a in w.move_menu.actions() if a.text() == "Methods").trigger()
    qtbot.waitUntil(lambda: w.rail.model.summary("sess_blank").project_id == "proj_methods", timeout=3000)


def test_new_project_needs_a_session_first(qtbot, hub, fake_core, make_window) -> None:
    """A fresh install (no sessions): the real core cannot store a project yet, so the action waits."""
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    assert w.act_new_project.isEnabled()
    w.rail.model.set_sessions([])
    assert not w.act_new_project.isEnabled() and "session" in w.act_new_project.toolTip().lower()


def test_collapsing_from_the_keyboard_keeps_the_place(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.activateWindow()
    w.open_drawer("ledger")
    w.drawer.collapse_button.setFocus(Qt.FocusReason.TabFocusReason)
    if not w.drawer.collapse_button.hasFocus():
        pytest.skip("offscreen window did not take focus")
    w.set_drawer_visible(False)
    assert w.expand_drawer_button.hasFocus()
    w.set_drawer_visible(True)
    assert w.drawer.collapse_button.hasFocus()
    w.rail.collapse_button.setFocus(Qt.FocusReason.TabFocusReason)
    w.set_rail_visible(False)
    assert w.expand_rail_button.hasFocus()
    w.set_rail_visible(True)
    assert w.rail.collapse_button.hasFocus()


def test_no_status_bar_and_transient_messages_are_recorded_or_toasted(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS, notification_sink=None, is_window_active=lambda: False)
    toasts: list[tuple[str, str, str]] = []
    w.chat.show_message = lambda title, body, level="info": toasts.append((title, body, level))
    w.show()
    _wait_loaded(qtbot, w, hub)

    w.reset_layout()  # plain info: recorded, never toasted
    assert w.last_status_message == "Layout reset" and toasts == []
    w._show_error(RuntimeError("provider refused"))
    assert w.last_status_message == "provider refused" and toasts[-1][1:] == ("provider refused", "error")
    hub.coreStatusChanged.emit(CoreStatus("degraded", "the gateway is slow"))
    hub.coreStatusChanged.emit(CoreStatus("degraded", "the gateway is slow"))  # once per distinct message
    assert [t for t in toasts if t[0] == "Core degraded"] == [("Core degraded", "the gateway is slow", "warning")]
    hub.coreStatusChanged.emit(CoreStatus("error", "the core stopped"))
    assert toasts[-1] == ("Core error", "the core stopped", "error")
    assert w.core_status is not None and w.core_status.state == "error"

    # the notifier's no-tray fallback toasts in the window
    assert w.notifier.tray is None
    from scigent.platforms.qt.shell import notifier as notifier_mod

    shown = w.notifier.show(notifier_mod.Toast("sess_lactate", "x", "Job finished", "Lactate"))
    assert shown and "Job finished" in w.last_status_message and toasts[-1] == ("Job finished", "Lactate", "info")
    assert w.findChild(QStatusBar) is None


def test_chat_host_show_message_uses_the_views_toasts(qtbot, hub, fake_core) -> None:
    class _Toasts:
        def __init__(self) -> None:
            self.shown: list[tuple[str, str, str]] = []

        def show_message(self, title: str, body: str, level: str = "error") -> None:
            self.shown.append((title, body, level))

    class _View(QWidget):
        def __init__(self, core, hub, parent=None) -> None:
            super().__init__(parent)
            self.toasts = _Toasts()

    host = ChatHost(fake_core, hub, factory=_View)
    qtbot.addWidget(host)
    host.show_message("Export Share", "Exported to x.html", "info")
    assert host.view.toasts.shown == [("Export Share", "Exported to x.html", "info")]
    plain = ChatHost(fake_core, hub, factory=lambda core, hub, parent: QWidget(parent))
    qtbot.addWidget(plain)
    plain.show_message("t", "b")  # no toast overlay: logged, never raises


def test_side_panel_collapses_to_a_stub_and_comes_back(qtbot, hub, fake_core, make_window, kit) -> None:
    from PySide6.QtCore import QEvent

    w = make_window(fake_core, panel_specs=SPECS)
    w.resize(1300, 820)
    w.show()
    _wait_loaded(qtbot, w, hub)
    qtbot.waitUntil(lambda: w.drawer.isVisible() and w.drawer.current_tab_id() == "ledger", timeout=3000)
    button = w.drawer.collapse_button
    assert w.drawer.close_button is button and button.objectName() == "SideDrawerCollapse"
    assert button.property("variant") == "icon" and not button.icon().isNull() and button.text() == ""
    assert button.toolTip() == "Collapse the side panel (Ctrl+Alt+B)"
    assert button.accessibleName() == "Collapse side panel"
    assert w.drawer_stub.isHidden()
    # hover-reveal: invisible at rest but laid out (keeps its space), shown on hover or keyboard focus
    assert button.isVisible() and button.width() > 0 and not w.drawer.collapse_revealed()
    QApplication.sendEvent(w.drawer, QEvent(QEvent.Type.Enter))
    assert w.drawer.collapse_revealed()
    QApplication.sendEvent(w.drawer, QEvent(QEvent.Type.Leave))
    assert not w.drawer.collapse_revealed()
    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=2000)
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(w.drawer.collapse_revealed, timeout=2000)

    button.click()  # collapse: the chat pane takes the space, the right-edge stub appears
    assert w.drawer.isHidden() and w.drawer_stub.isVisible() and not w.act_toggle_drawer.isChecked()
    assert not w.ledger_pane_open()
    stub_button = w.expand_drawer_button
    assert stub_button.objectName() == "ExpandDrawerButton" and stub_button.property("variant") == "icon"
    assert stub_button.toolTip() == "Show the side panel (Ctrl+Alt+B)" and not stub_button.icon().isNull()
    assert w.drawer_stub.rings is False and w.drawer_stub.fill_role == "surface"
    assert w.drawer_stub.width() <= theme_icon_button_plus_pad(w)
    assert w.drawer_stub.geometry().right() >= w.chat.geometry().right()  # on the right edge

    stub_button.click()  # the stub brings it back
    assert w.drawer.isVisible() and w.drawer_stub.isHidden() and w.ledger_pane_open()
    qtbot.waitUntil(lambda: w.chat_split.sizes()[1] > 200, timeout=2000)

    w.act_toggle_drawer.trigger()  # View > Side Panel collapses it too
    assert w.drawer.isHidden() and w.drawer_stub.isVisible()
    w.drawer_actions["files"].trigger()  # opening any tab restores it
    assert w.drawer.isVisible() and w.drawer.current_tab_id() == "files" and w.drawer_stub.isHidden()

    button.click()  # remembered: a later launch starts collapsed, with the stub
    w.settings.sync()
    assert str(_settings_value(kit, mw.LEDGER_PANE_OPEN_KEY)).lower() == "false"
    w.close()
    hub.set_active_session("")
    w2 = make_window(fake_core, panel_specs=SPECS)
    w2.show()
    _wait_loaded(qtbot, w2, hub)
    qtbot.wait(50)
    assert w2.drawer.isHidden() and w2.drawer_stub.isVisible()
    w2.reset_layout()  # Reset Layout re-opens the Ledger pane
    assert w2.drawer.isVisible() and w2.drawer_stub.isHidden()


def theme_icon_button_plus_pad(w: MainWindow) -> int:
    from scigent.platforms.qt.rendering import theme

    return theme.SHAPE.icon_button + 2 * w.drawer_stub.contentsMargins().left()


def test_restore_never_reopens_full_screen_and_drops_old_version_geometry(
    qtbot, hub, fake_core, make_window, kit
) -> None:
    """v4 (frameless) geometry put the native title bar off-screen; full screen must never be restored."""
    probe = QWidget()
    qtbot.addWidget(probe)
    probe.showFullScreen()
    s = kit.settings()
    s.setValue("mainWindow/geometry", probe.saveGeometry())
    s.setValue("mainWindow/layoutVersion", LAYOUT_VERSION)
    s.sync()
    w = make_window(fake_core, panel_specs=SPECS)
    w.restore_layout()
    assert not w.isFullScreen()
    s.setValue("mainWindow/layoutVersion", LAYOUT_VERSION - 1)  # an older layout: its geometry is ignored
    s.sync()
    w2 = make_window(fake_core, panel_specs=SPECS)
    assert w2.restore_layout() is False and not w2.isFullScreen()


def test_v4_layout_keeps_its_preferences_and_drops_only_its_geometry(qtbot, hub, fake_core, make_window, kit) -> None:
    """The v5 bump (native title bar) discards the frameless geometry, not the rail / drawer choices."""
    probe = QWidget()
    qtbot.addWidget(probe)
    probe.setGeometry(4000, 3000, 333, 222)  # far off-screen: must not come back
    s = kit.settings()
    s.setValue("mainWindow/layoutVersion", 4)
    s.setValue("mainWindow/geometry", probe.saveGeometry())
    s.setValue("shell/railVisible", False)
    s.setValue("shell/railWidth", 300)
    s.setValue("shell/drawerTab", "artifacts")
    s.setValue("shell/drawerWidth", 520)
    s.setValue("shell/bottomTab", "settings")
    s.setValue("shell/bottomHeight", 300)
    s.sync()
    w = make_window(fake_core, panel_specs=SPECS)
    assert w.restore_layout() is False  # not the current version: the geometry was not restored
    assert w.width() != 333 and w.x() < 4000
    assert not w.rail_visible() and w._rail_width == 300
    assert w.drawer.current_tab_id() == "artifacts" and w._drawer_width == 520 and w._drawer_width_chosen
    assert w.bottom.tab_id() == "settings" and w._bottom_height == 300
