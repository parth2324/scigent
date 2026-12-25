"""No menu bar: the bottom-left three-line button opens a short one-column pop-over of window commands."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QAccessible, QAction, QActionGroup, QColor, QHoverEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import ProjectSummary
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.shell.main_window import MENU_FOOTER, MENU_GROUPS
from scigent.platforms.qt.shell.menu_popover import (
    FOCUS_CONTRAST,
    TEXT_CONTRAST,
    MenuPopover,
    MenuRow,
    action_label,
    contrast_ratio,
    focus_indicator_color,
    hint_color,
    mnemonic,
    shortcut_hint,
)

SPECS: list = []
_CTRL_SHIFT = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier


def _shown(qtbot, make_window, fake_core, hub):
    w = make_window(fake_core, panel_specs=SPECS)
    w.show()
    qtbot.waitExposed(w)
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=5000)
    return w


def _rect_in_window(w, widget) -> QRect:
    return QRect(widget.mapTo(w, QPoint(0, 0)), widget.size())


def test_menu_button_is_borderless_bottom_left_beside_archived(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    button = w.menu_button
    assert button.isVisible() and button.property("variant") == "icon" and button.accessibleName() == "Menu"
    assert w.rail.isAncestorOf(button)
    r = _rect_in_window(w, button)
    rail = _rect_in_window(w, w.rail)
    assert r.left() - rail.left() < 40 and rail.bottom() - r.bottom() < 40  # the rail's bottom-left corner
    archived = w.rail.archived_button
    qtbot.waitUntil(archived.isVisible, timeout=3000)  # FakeCore has one archived session
    a = _rect_in_window(w, archived)
    assert not r.intersects(a) and r.right() < a.left()  # beside it, no overlap
    assert abs(r.center().y() - a.center().y()) <= 4  # one row
    # the drop-up opens ABOVE that row, never over the button
    w.rail.set_archived_open(True)
    qtbot.waitUntil(w.rail.archived_view.isVisible, timeout=3000)
    assert not _rect_in_window(w, w.rail.archived_view).intersects(_rect_in_window(w, button))


def test_collapsed_rail_keeps_the_menu_in_the_stub(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.set_rail_visible(False)
    assert not w.menu_button.isVisible() and w.stub_menu_button.isVisible()
    stub = _rect_in_window(w, w.rail_stub)
    sb = _rect_in_window(w, w.stub_menu_button)
    assert stub.bottom() - sb.bottom() < 30  # at the bottom of the stub
    pop = w.open_menu()
    assert pop.isVisible()
    pop.hide()
    w.stub_menu_button.click()
    qtbot.waitUntil(lambda: w.menu_popover.isVisible(), timeout=2000)
    w.menu_popover.hide()


def test_popover_lists_exactly_the_pruned_commands_in_one_column(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.menu_button.click()
    pop = w.menu_popover
    assert isinstance(pop, MenuPopover)
    qtbot.waitUntil(pop.isVisible, timeout=2000)
    # small section labels for Session / View / Help; the footer (Settings, Quit) has none
    assert list(pop.headers) == ["Session", "View", "Help"] and MENU_FOOTER in MENU_GROUPS
    assert [h.text() for h in pop.headers.values()] == ["SESSION", "VIEW", "HELP"]
    assert len(pop.dividers) == 1
    assert pop.actions_in_order() == [
        w.act_new_project,
        w.act_rename,
        w.act_archive,
        w.act_export_share,
        w.move_menu.menuAction(),
        w.act_toggle_bottom,
        w.act_data_browser,
        w.act_reset_layout,
        w.act_shortcuts,
        w.act_about,
        w.act_settings,
        w.act_quit,
    ]
    removed = [
        w.act_close,
        w.act_new,
        w.act_find,
        w.act_next,
        w.act_prev,
        w.act_focus_composer,
        w.act_stop,
        w.rail_toggle,
        w.act_toggle_drawer,
        *w.drawer_actions.values(),
        w.act_minimize,
        w.act_full_screen,
    ]
    for action in removed:
        assert pop.row_for(action) is None, action.text()
        assert action.isSeparator() or action in w.actions(), action.text()  # still registered on the window
    # one column: every row shares the left edge, and the groups run top to bottom
    lefts = {r.mapTo(pop, QPoint(0, 0)).x() for r in pop.rows}
    assert len(lefts) == 1
    tops = [r.mapTo(pop, QPoint(0, 0)).y() for r in pop.rows]
    assert tops == sorted(tops)
    widths = {r.width() for r in pop.rows}
    assert len(widths) == 1  # no ragged column: one width for every row
    # shortcut hints and stripped mnemonics
    native = QKeySequence.SequenceFormat.NativeText
    bottom_row = pop.row_for(w.act_toggle_bottom)
    assert shortcut_hint(w.act_toggle_bottom) == w.act_toggle_bottom.shortcuts()[0].toString(native)
    assert bottom_row.text() == "Usage & Settings"
    assert shortcut_hint(w.act_toggle_bottom) in bottom_row.accessibleDescription()
    assert action_label(w.act_toggle_bottom) == "Usage & Settings"
    # the submenu row
    move_row = pop.row_for(w.move_menu.menuAction())
    assert move_row is not None and move_row.is_submenu()
    pop.grab()
    pop.hide()


def test_checkable_rows_show_state_and_disabled_rows_do_nothing(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu()
    row = pop.row_for(w.act_toggle_bottom)
    iface = QAccessible.queryAccessibleInterface(row)
    assert iface.role() == QAccessible.Role.MenuItem
    assert iface.state().checkable and not iface.state().checked
    w.set_bottom_visible(True)
    assert QAccessible.queryAccessibleInterface(row).state().checked
    w.set_bottom_visible(False)
    w.act_reset_layout.setEnabled(False)
    reset_row = pop.row_for(w.act_reset_layout)
    assert not reset_row.isEnabled()
    fired: list[bool] = []
    w.act_reset_layout.triggered.connect(lambda *_: fired.append(True))
    pop.activate(reset_row)
    QApplication.processEvents()
    assert fired == [] and pop.isVisible()
    w.act_reset_layout.setEnabled(True)
    pop.hide()


def test_activating_a_row_closes_then_triggers(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu()
    assert not w.bottom_visible()
    qtbot.mouseClick(pop.row_for(w.act_toggle_bottom), Qt.MouseButton.LeftButton)
    assert not pop.isVisible()
    qtbot.waitUntil(w.bottom_visible, timeout=2000)
    # a submenu row pops its QMenu (filled on aboutToShow)
    pop = w.open_menu()
    pop.activate(pop.row_for(w.move_menu.menuAction()))
    qtbot.waitUntil(w.move_menu.isVisible, timeout=2000)
    assert [a.text() for a in w.move_menu.actions() if a.text()]
    w.move_menu.hide()


def test_keyboard_navigation_and_escape(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu(keyboard=True)
    qtbot.waitUntil(lambda: pop.focused_row() is not None, timeout=2000)
    enabled = [r for r in pop.rows if r.isEnabled() and not r.isHidden()]
    assert pop.focused_row() is enabled[0]
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Down)
    assert pop.focused_row() is enabled[1]
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Up)
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Up)  # wraps to the last row
    assert pop.focused_row() is enabled[-1]
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Home)
    assert pop.focused_row() is enabled[0]
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_End)
    assert pop.focused_row() is enabled[-1]
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Left)  # one column: Left / Right do not move
    assert pop.focused_row() is enabled[-1] and pop.isVisible()
    # Enter activates the focused row
    target = pop.row_for(w.act_toggle_bottom)
    target.setFocus()
    qtbot.keyClick(target, Qt.Key.Key_Return)
    qtbot.waitUntil(w.bottom_visible, timeout=2000)
    # Right opens a submenu row
    pop = w.open_menu(keyboard=True)
    move_row = pop.row_for(w.move_menu.menuAction())
    move_row.setFocus()
    qtbot.keyClick(move_row, Qt.Key.Key_Right)
    qtbot.waitUntil(w.move_menu.isVisible, timeout=2000)
    w.move_menu.hide()
    pop = w.open_menu(keyboard=True)
    qtbot.keyClick(pop.focused_row() or pop, Qt.Key.Key_Escape)
    assert not pop.isVisible()


def test_f10_ctrl_shift_p_and_alt_close_the_open_popover(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    for key, mods in ((Qt.Key.Key_F10, Qt.KeyboardModifier.NoModifier), (Qt.Key.Key_P, _CTRL_SHIFT)):
        pop = w.open_menu(keyboard=True)
        qtbot.waitUntil(lambda p=pop: p.focused_row() is not None, timeout=2000)
        qtbot.keyClick(pop.focused_row(), key, mods)
        assert not pop.isVisible(), key
    pop = w.open_menu(keyboard=True)
    qtbot.waitUntil(lambda: pop.focused_row() is not None, timeout=2000)
    row = pop.focused_row()
    qtbot.keyPress(row, Qt.Key.Key_Alt, Qt.KeyboardModifier.AltModifier)
    qtbot.keyRelease(row, Qt.Key.Key_Alt)
    assert not pop.isVisible()
    qtbot.wait(50)
    assert not pop.isVisible()  # the main window's Alt tap did not reopen it
    # a letter that is no row's mnemonic neither closes nor reopens
    pop = w.open_menu(keyboard=True)
    qtbot.waitUntil(lambda: pop.focused_row() is not None, timeout=2000)
    assert not pop.rows_for_mnemonic("z")
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Z)
    assert pop.isVisible()
    pop.hide()


def test_focus_ring_comes_back_after_a_keyboard_popover_round_trip(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=3000)
    button = w.menu_button
    ring = chrome.install_focus_ring(button, SHAPE.radius_button)  # the one set_variant gave it
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(lambda: button.hasFocus() and ring.isVisible(), timeout=2000)
    pop = w.open_menu(button, keyboard=True)
    qtbot.waitUntil(lambda: pop.focused_row() is not None, timeout=2000)
    assert not ring.isVisible()
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_Escape)
    assert not pop.isVisible()
    qtbot.waitUntil(button.hasFocus, timeout=2000)
    qtbot.waitUntil(ring.isVisible, timeout=2000)
    # a mouse press forgets the keyboard: after a click-open round trip there is no ring
    qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    assert not ring.isVisible()
    qtbot.mouseRelease(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(pop.isVisible, timeout=2000)
    qtbot.keyClick(pop.focused_row() or pop, Qt.Key.Key_Escape)
    qtbot.waitUntil(button.hasFocus, timeout=2000)
    qtbot.wait(50)
    assert not ring.isVisible()


def test_shortcuts_work_with_the_popover_closed(qtbot, hub, fake_core, make_window) -> None:
    """Every action stays on the window: the shortcut map holds them without any menu open."""
    w = _shown(qtbot, make_window, fake_core, hub)
    assert w.menu_popover is None  # never opened
    for group in w.menu_groups.values():
        for action in group:
            if action.shortcuts() and isinstance(action, QAction) and action.menu() is None:
                assert action in w.actions(), action_label(action)
    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=3000)
    w.act_focus_composer.trigger()
    qtbot.keyClick(QApplication.focusWidget() or w, Qt.Key.Key_J, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(w.bottom_visible, timeout=2000)


def test_rows_paint_in_both_states(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu()
    for row in pop.rows[:5]:
        assert isinstance(row, MenuRow) and row.sizeHint().height() > 0
        row.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        row.grab()
        row.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
    pop.hide()


def test_keyboard_opens_the_menu_f10_ctrl_shift_p_and_lone_alt(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    assert QKeySequence("F10") in w.act_menu.shortcuts() and QKeySequence("Ctrl+Shift+P") in w.act_menu.shortcuts()
    assert "F10" in w.menu_button.toolTip() and "Ctrl+Shift+P" in w.menu_button.toolTip()
    assert "Menu" in dict(w.shortcut_rows())
    w.act_menu.trigger()
    pop = w.menu_popover
    assert pop is not None and pop.isVisible()
    assert pop.focused_row() is not None  # keyboard=True: the first row has focus
    pop.hide()
    # Alt pressed and released alone opens it; Alt+key does not
    target = w.rail.view
    qtbot.keyPress(target, Qt.Key.Key_Alt, Qt.KeyboardModifier.AltModifier)
    qtbot.keyRelease(target, Qt.Key.Key_Alt)
    qtbot.waitUntil(pop.isVisible, timeout=2000)
    pop.hide()
    qtbot.keyPress(target, Qt.Key.Key_Alt, Qt.KeyboardModifier.AltModifier)
    qtbot.keyPress(target, Qt.Key.Key_X, Qt.KeyboardModifier.AltModifier)
    qtbot.keyRelease(target, Qt.Key.Key_X, Qt.KeyboardModifier.AltModifier)
    qtbot.keyRelease(target, Qt.Key.Key_Alt)
    qtbot.wait(50)
    assert not pop.isVisible()


def test_menu_button_looks_pressed_while_open_and_rows_have_one_home(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    # a plain button (a checkable one is announced as a toggle): setDown gives the pressed look
    assert not w.menu_button.isCheckable() and not w.menu_button.isDown()
    assert QAccessible.queryAccessibleInterface(w.menu_button).role() == QAccessible.Role.Button
    w.menu_button.click()
    pop = w.menu_popover
    qtbot.waitUntil(pop.isVisible, timeout=2000)
    assert w.menu_button.isDown() and not w.stub_menu_button.isDown()
    pop.hide()
    assert not w.menu_button.isDown()
    # every row has one home
    groups = {title: [pop.row_for(a) for a in w.menu_groups[title] if not a.isSeparator()] for title in MENU_GROUPS}
    assert w.act_toggle_bottom in w.menu_groups["View"] and w.act_settings in w.menu_groups[MENU_FOOTER]
    assert len(pop.rows) == sum(len(rows) for rows in groups.values())  # no duplicate rows


def test_collapsed_stub_has_no_mark(qtbot, hub, fake_core, make_window) -> None:
    """The S lives in the session pane's background now: the stub keeps only its chevron and the menu."""
    w = _shown(qtbot, make_window, fake_core, hub)
    w.set_rail_visible(False)
    assert not hasattr(w, "rail_mark")
    assert w.rail_stub.findChild(QWidget, "RailStubMark") is None
    assert w.expand_rail_button.isVisible() and w.stub_menu_button.isVisible()


# ------------------------------------------------------------------------------- review fixes (menu)


def _hover(row: MenuRow) -> None:
    pos = QPointF(row.rect().center())
    glob = QPointF(row.mapToGlobal(row.rect().center()))
    QApplication.sendEvent(row, QHoverEvent(QEvent.Type.HoverEnter, pos, glob, QPointF(-1, -1)))


def test_one_active_row_hover_moves_the_keyboard_focus(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu(keyboard=True)
    qtbot.waitUntil(lambda: pop.focused_row() is not None, timeout=2000)
    first = pop.focused_row()
    other = pop.row_for(w.act_reset_layout)
    _hover(other)
    assert pop.focused_row() is other and other.is_active() and not first.is_active()
    assert [r for r in pop.rows if r.is_active()] == [other]  # never two highlighted rows
    other.grab()
    pop.hide()


@pytest.mark.parametrize("name", [None, *theme.available_palettes()])
@pytest.mark.parametrize("dark", [False, True])
def test_focus_indicator_and_hints_meet_aa_contrast(name, dark) -> None:
    resolved = theme.resolve_palette(None if name is None else theme.load_palette_data(name))
    t = resolved.dark if dark else resolved.light
    card = QColor(t.window_base)
    fill = t.pressed_fill()
    a = fill.alphaF()
    active_bg = QColor.fromRgbF(*(fc * a + bc * (1 - a) for fc, bc in zip(fill.getRgbF()[:3], card.getRgbF()[:3])))
    assert contrast_ratio(focus_indicator_color(t), active_bg) >= FOCUS_CONTRAST
    assert contrast_ratio(hint_color(t, active=True), active_bg) >= TEXT_CONTRAST
    assert contrast_ratio(hint_color(t, active=False), card) >= TEXT_CONTRAST
    assert contrast_ratio(t.text, active_bg) >= TEXT_CONTRAST


def test_builtin_light_hint_is_lifted_on_the_active_row() -> None:
    t = theme.resolve_palette(None).light
    assert hint_color(t, active=False) == QColor(t.muted)  # muted where it already reads
    assert contrast_ratio(hint_color(t, active=True), QColor(t.window_base)) >= TEXT_CONTRAST


def test_right_opens_the_submenu_with_its_first_item_and_left_or_escape_come_back(
    qtbot, hub, fake_core, make_window
) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    for back in (Qt.Key.Key_Left, Qt.Key.Key_Escape):
        pop = w.open_menu(keyboard=True)
        move_row = pop.row_for(w.move_menu.menuAction())
        move_row.setFocus()
        qtbot.keyClick(move_row, Qt.Key.Key_Right)
        qtbot.waitUntil(w.move_menu.isVisible, timeout=2000)
        qtbot.waitUntil(lambda: w.move_menu.activeAction() is not None, timeout=2000)
        first = next(a for a in w.move_menu.actions() if a.isEnabled() and not a.isSeparator())
        assert w.move_menu.activeAction() is first
        qtbot.keyClick(w.move_menu, back)
        qtbot.waitUntil(lambda: pop.isVisible() and not w.move_menu.isVisible(), timeout=2000)
        qtbot.waitUntil(lambda p=pop, r=move_row: p.focused_row() is r, timeout=2000)
        assert w.menu_button.isDown()  # the pop-over is back on its button
    pop.hide()
    # a click-opened submenu has no active item (QMenu convention)
    pop = w.open_menu()
    pop.activate(pop.row_for(w.move_menu.menuAction()))
    qtbot.waitUntil(w.move_menu.isVisible, timeout=2000)
    assert w.move_menu.activeAction() is None
    w.move_menu.hide()


def test_mnemonics_are_unique_and_a_letter_activates_its_row(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu(keyboard=True)
    letters = [mnemonic(r.action) for r in pop.rows]
    assert all(letters) and len(set(letters)) == len(letters), letters
    assert mnemonic(w.act_reset_layout) == "l" and mnemonic(w.act_about) == "b" and mnemonic(w.act_quit) == "q"
    assert all(r.show_mnemonic for r in pop.rows)  # keyboard-opened: underlined
    pop.row_for(w.act_rename).grab()
    qtbot.waitUntil(lambda: pop.focused_row() is not None, timeout=2000)
    qtbot.keyClick(pop.focused_row(), Qt.Key.Key_U)  # Usage & Settings
    assert not pop.isVisible()
    qtbot.waitUntil(w.bottom_visible, timeout=2000)
    pop = w.open_menu()
    assert not any(r.show_mnemonic for r in pop.rows)  # mouse-opened: no underlines
    pop.hide()


def test_a_shared_letter_cycles_the_focus() -> None:
    a1, a2 = QAction("&Alpha"), QAction("A&pple")
    a3 = QAction("&Another")
    pop = MenuPopover([("G", [a1, a2, a3])])
    assert [r.action for r in pop.rows_for_mnemonic("a")] == [a1, a3]
    pop.deleteLater()


def test_popover_and_rows_have_menu_roles(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    pop = w.open_menu()
    assert QAccessible.queryAccessibleInterface(pop).role() == QAccessible.Role.PopupMenu
    move = QAccessible.queryAccessibleInterface(pop.row_for(w.move_menu.menuAction()))
    assert move.role() == QAccessible.Role.MenuItem and move.state().hasPopup
    rename = QAccessible.queryAccessibleInterface(pop.row_for(w.act_rename))
    assert not rename.state().checkable and rename.text(QAccessible.Text.Name) == "Rename Session…"
    assert rename.text(QAccessible.Text.Accelerator) == shortcut_hint(w.act_rename)
    pop.hide()


def test_move_to_project_follows_the_rail_order_without_leaking_groups(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    projects = [
        ProjectSummary(id="p-b", name="Beta", sort_key=0.0),
        ProjectSummary(id="p-a", name="Alpha", sort_key=1.0),
    ]
    w.rail._projects = list(projects)  # noqa: SLF001 - the rail's loaded projects, in the user's order
    w.rail.proxy.set_projects(projects)
    for _ in range(3):
        w._populate_move_menu()  # noqa: SLF001 - what aboutToShow runs on each opening
    names = [a.text() for a in w.move_menu.actions() if a.isCheckable()]
    assert names == ["Beta", "Alpha"]  # the rail's sort_key order, not alphabetical
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(w.move_menu.findChildren(QActionGroup)) == 1
