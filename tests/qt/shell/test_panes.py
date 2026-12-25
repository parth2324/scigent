"""Rounded panes and the ONE active-pane ring (UI_POLISH.md §3, UI_PHASE_B.md §2.3 / WS2)."""

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import panes
from scigent.platforms.qt.panels import PanelSpec
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme


class _AreaPanel(QLabel):
    """A NoFocus panel (like a graph's empty area): a press takes no focus."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setObjectName(f"panel.{text}")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMinimumSize(120, 120)


class _TreePanel(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("panel.tree")
        self.tree = QTreeWidget(self)
        QVBoxLayout(self).addWidget(self.tree)


SPECS = [
    PanelSpec(id="ledger", title="Ledger", factory=lambda core, hub: _AreaPanel("ledger"), group="workspace"),
    PanelSpec(id="subagents", title="Subagents", factory=lambda core, hub: _AreaPanel("subagents"), group="x"),
    PanelSpec(id="files", title="Files", factory=lambda core, hub: _TreePanel(), group="workspace"),
]


def _wait_loaded(qtbot, window, hub) -> None:
    qtbot.waitUntil(lambda: window.rail.loaded and bool(hub.active_session_id), timeout=5000)


def _shown(qtbot, make_window, core, hub, **kw: Any):
    w = make_window(core, **kw)
    w.resize(1400, 860)
    w.show()
    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=2000)
    _wait_loaded(qtbot, w, hub)
    return w


def _active(w: QWidget) -> QWidget | None:
    return panes.tracker().active_pane(w)


def _composer_pane(w) -> QWidget:
    composer = w.chat.view.composer
    pane = panes.pane_for(composer.edit if hasattr(composer, "edit") else composer)
    assert pane is not None
    return pane


# ------------------------------------------------------------------------------------ the frame
def test_pane_frame_paints_a_rounded_card_with_hairline_or_accent(qtbot) -> None:
    host = QWidget()
    qtbot.addWidget(host)
    lay = QVBoxLayout(host)
    frame = PaneFrame(fill_role="surface")
    frame.set_content(QLineEdit())
    lay.addWidget(frame)
    host.resize(240, 120)
    host.show()
    qtbot.waitExposed(host)
    assert frame.radius == theme.SHAPE.radius_pane and frame.rings and frame.fill_role == "surface"
    pad = frame.contentsMargins()
    assert pad.left() == theme.SHAPE.pane_padding and pad.top() == theme.SHAPE.pane_padding
    assert frame.property(panes.PROP_PANE) is True and frame.property(panes.PROP_RINGS) is True
    assert isinstance(frame.content(), QLineEdit) and not frame.is_active()

    t = theme.palette()
    border, width = frame.border_spec(dpr=1.0)
    assert border == t.hairline() and width == theme.snap_px(theme.SHAPE.border_rest, 1.0)
    host.setPalette(QPalette(QColor(t.paper).darker(150)))  # a backdrop unlike the pane fill
    rest = host.grab().toImage()
    origin = frame.geometry().topLeft()
    # the corner is cut by the radius (the backdrop shows); inside, the card is the fill
    assert rest.pixelColor(origin) != QColor(t.surface)
    assert rest.pixelColor(origin + QPoint(frame.width() // 2, frame.height() - 4)) == QColor(t.surface)

    panes.tracker().activate(frame)
    assert frame.is_active()
    border, width = frame.border_spec(dpr=1.0)
    assert border == QColor(t.accent) and width == theme.snap_px(theme.SHAPE.border_active, 1.0)
    active = host.grab().toImage()
    mid_top = active.pixelColor(origin + QPoint(frame.width() // 2, 0))
    assert abs(mid_top.hue() - QColor(t.accent).hue()) <= 12 and mid_top.saturation() > 80  # accent stroke


def test_flatten_scroll_areas_drops_frames_and_takes_the_pane_fill(qtbot) -> None:
    frame = PaneFrame(fill_role="surface")
    qtbot.addWidget(frame)
    panel = _TreePanel()
    frame.set_content(panel)
    from PySide6.QtWidgets import QComboBox

    combo = QComboBox(panel)
    combo.addItems(["a", "b"])
    popup_view = combo.view()
    popup_shape = popup_view.frameShape()
    panes.flatten_scroll_areas(panel)
    assert panel.tree.frameShape() == QTreeWidget.Shape.NoFrame
    assert panel.tree.palette().color(QPalette.ColorRole.Base).name().upper() == theme.palette().surface
    assert popup_view.frameShape() == popup_shape  # a combo's popup list is left alone


# ------------------------------------------------------------------------------------ the rules
def test_composer_focus_rings_only_the_composer(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub, real_chat=True)
    composer = w.chat.view.composer
    assert isinstance(composer, PaneFrame), "the composer is a pane nested in the chat pane"
    composer.edit.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(composer.edit.hasFocus, timeout=2000)
    qtbot.waitUntil(lambda: _active(w) is composer, timeout=2000)
    assert panes.active_panes(w) == [composer]
    assert not w.chat.is_active() and panes.pane_for(composer.parentWidget()) is w.chat

    # focus in the transcript (the chat pane, outside the composer) rings the chat pane instead
    w.chat.view.transcript.setFocus(Qt.FocusReason.MouseFocusReason)
    qtbot.waitUntil(lambda: _active(w) is w.chat, timeout=2000)
    assert panes.active_panes(w) == [w.chat]


def test_a_click_on_a_nofocus_area_rings_the_drawer(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub, panel_specs=SPECS)
    w.open_drawer("ledger")
    w.focus_composer()
    qtbot.waitUntil(w.chat.view.composer.hasFocus, timeout=2000)
    qtbot.waitUntil(lambda: _active(w) is w.chat, timeout=2000)
    area = w.panels["ledger"]
    QTest.mouseClick(area, Qt.MouseButton.LeftButton, pos=QPoint(20, 20))
    assert _active(w) is w.drawer and w.drawer.is_active()
    assert w.chat.view.composer.hasFocus()  # the press took no focus, but the ring moved
    assert panes.active_panes(w) == [w.drawer]
    # the bottom drawer rings the same way, and only one pane of the window is active
    w.open_bottom("usage")
    QTest.mouseClick(w.usage.total_label, Qt.MouseButton.LeftButton)
    assert _active(w) is w.bottom and panes.active_panes(w) == [w.bottom]


def test_menus_popups_dialogs_and_the_rail_do_not_move_the_ring(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub, panel_specs=SPECS)
    w.open_drawer("ledger")
    w.focus_composer()
    qtbot.waitUntil(w.chat.view.composer.hasFocus, timeout=2000)
    QTest.mouseClick(w.panels["ledger"], Qt.MouseButton.LeftButton, pos=QPoint(20, 20))
    assert _active(w) is w.drawer

    # a popup menu: pressing inside it and closing it (focus comes back) leaves the ring alone
    menu = QMenu(w)
    menu.addAction("One")
    menu.popup(w.mapToGlobal(QPoint(200, 200)))
    qtbot.waitExposed(menu)
    QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
    menu.close()
    QApplication.processEvents()
    assert _active(w) is w.drawer

    # a dialog takes the focus and gives it back on close: still the drawer
    box = QMessageBox(w)
    box.setText("Hello")
    box.open()
    qtbot.waitExposed(box)
    box.activateWindow()
    QApplication.processEvents()
    assert _active(w) is w.drawer
    box.accept()
    w.activateWindow()
    qtbot.waitUntil(w.isActiveWindow, timeout=2000)
    QApplication.processEvents()
    assert _active(w) is w.drawer

    # the rail never rings: focus and clicks there keep the ring where it is
    rail = w.pane_frames["rail"]
    assert rail.property(panes.PROP_RINGS) is False and w.pane_frames["stub"].property(panes.PROP_RINGS) is False
    w.rail.view.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(w.rail.view.hasFocus, timeout=2000)
    # click empty space below the last row (a row click switches session, which activates the chat)
    view = w.rail.view
    model = view.model()
    last = model.index(model.rowCount() - 1, 0)
    empty_y = min(view.visualRect(last).bottom() + 4, view.viewport().height() - 2)
    assert not view.indexAt(QPoint(5, empty_y)).isValid()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(5, empty_y))
    assert _active(w) is w.drawer and not rail.is_active()
    panes.tracker().activate(rail)  # even an explicit request is ignored
    assert _active(w) is w.drawer and not rail.is_active()


def test_one_active_pane_per_window_and_a_node_window_has_its_own(qtbot, hub, fake_core, make_window) -> None:
    from scigent.platforms.qt.workspace.ledger_node_window import open_ledger_node_window

    w = _shown(qtbot, make_window, fake_core, hub, panel_specs=SPECS)
    qtbot.waitUntil(lambda: _active(w) is not None, timeout=2000)
    sid = hub.active_session_id
    ledger = fake_core.get_ledger(sid)
    node = next(n for n in ledger.nodes if n.kind != "group")
    win = open_ledger_node_window(fake_core, hub, ledger, node, w)
    qtbot.waitExposed(win)
    try:
        card = win.content_card
        assert isinstance(card, PaneFrame) and card.fill_role == "window_base"
        qtbot.waitUntil(lambda: _active(win) is card, timeout=2000)
        assert panes.active_panes(win) == [card]
        assert len(panes.active_panes(w)) == 1 and _active(w) is not card  # the main window keeps its own
        # the card rings only while its window is the active window
        win.activateWindow()
        qtbot.waitUntil(win.isActiveWindow, timeout=2000)
        assert card.ring_active()
        w.activateWindow()
        qtbot.waitUntil(w.isActiveWindow, timeout=2000)
        qtbot.waitUntil(lambda: not card.ring_active(), timeout=2000)
        assert card.border_spec(dpr=1.0)[0] == theme.palette().hairline()
        assert f"border-radius: {theme.SHAPE.radius_badge}px" in win.kind_badge.styleSheet()
        assert win.ask_button.property("variant") == "primary"
        assert {b.property("variant") for b in (win.fork_button, win.jump_button, win.status_button)} == {"flat"}
    finally:
        win.close()


def test_a_deactivated_window_dims_the_ring(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub, real_chat=True)
    qtbot.waitUntil(lambda: _active(w) is not None, timeout=2000)
    pane = _active(w)
    assert pane.property(panes.PROP_WINDOW_ACTIVE) is True
    full = pane.border_spec(dpr=1.0)[0]
    assert full.alphaF() == pytest.approx(1.0)
    QApplication.sendEvent(w, QEvent(QEvent.Type.WindowDeactivate))
    assert pane.property(panes.PROP_WINDOW_ACTIVE) is False and pane.is_active()  # still the active pane
    dim = pane.border_spec(dpr=1.0)[0]
    assert dim.alphaF() == pytest.approx(panes.INACTIVE_RING_ALPHA, abs=0.01)
    assert dim.rgb() == full.rgb()  # the same accent, only fainter
    QApplication.sendEvent(w, QEvent(QEvent.Type.WindowActivate))
    assert pane.property(panes.PROP_WINDOW_ACTIVE) is True
    assert pane.border_spec(dpr=1.0)[0].alphaF() == pytest.approx(1.0)


def test_the_composer_is_active_at_startup_and_on_session_switch(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub, real_chat=True)
    composer_pane = _composer_pane(w)
    qtbot.waitUntil(lambda: _active(w) is composer_pane, timeout=3000)
    # move the ring elsewhere, then switch session: the composer is active again
    QTest.mouseClick(w.chat.view.transcript.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(30, 30))
    qtbot.waitUntil(lambda: _active(w) is w.chat, timeout=2000)
    other = next(sid for sid in w.rail.visible_session_ids() if sid != hub.active_session_id)
    w.show_session(other)
    qtbot.waitUntil(lambda: hub.active_session_id == other, timeout=3000)
    qtbot.waitUntil(lambda: _active(w) is composer_pane, timeout=3000)
    assert panes.active_panes(w) == [composer_pane]


def test_gutters_root_margins_and_pane_frames(qtbot, hub, fake_core, make_window) -> None:
    w = _shown(qtbot, make_window, fake_core, hub, panel_specs=SPECS)
    gutter = theme.SHAPE.pane_gutter
    assert gutter == 6
    for split in (w.hsplit, w.chat_split, w.vsplit):
        assert split.handleWidth() == gutter and split.property("paneGutter") is True
    # one panel per tab: subagent transcripts are chat-pane tabs now, no inner split below the graph
    assert w.drawer.pages["subagents"].splitter is None
    margins = w.centralWidget().layout().contentsMargins()
    assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (gutter,) * 4

    frames = w.pane_frames
    assert {k: (f.fill_role, f.rings) for k, f in frames.items()} == {
        "rail": ("surface", False),
        "stub": ("surface", False),
        "chat": ("window_base", True),
        "drawer": ("surface", True),
        "drawer_stub": ("surface", False),
        "bottom": ("surface", True),
    }
    # toggles act on the frames
    w.set_rail_visible(False)
    assert frames["rail"].isHidden() and not frames["stub"].isHidden()
    assert w.expand_rail_button.property("variant") == "icon" and not w.expand_rail_button.icon().isNull()
    w.set_rail_visible(True)
    assert not frames["rail"].isHidden() and frames["stub"].isHidden()
    # the side drawer collapses to its own stub (mirroring the rail's)
    w.set_drawer_visible(False)
    assert frames["drawer"].isHidden() and not frames["drawer_stub"].isHidden()
    assert w.expand_drawer_button.property("variant") == "icon" and not w.expand_drawer_button.icon().isNull()
    w.set_drawer_visible(True)
    assert not frames["drawer"].isHidden() and frames["drawer_stub"].isHidden()
    # drawer chrome: icon collapse / close buttons, flat folder buttons, flattened panels
    assert w.drawer.collapse_button.property("variant") == "icon" and not w.drawer.collapse_button.icon().isNull()
    assert w.bottom.close_button.property("variant") == "icon"
    assert w.settings_pane.data_button.property("variant") == "flat"
    assert w.panels["files"].tree.frameShape() == QTreeWidget.Shape.NoFrame
    w.open_drawer("files")
    QApplication.processEvents()
    tree_base = w.panels["files"].tree.palette().color(QPalette.ColorRole.Base)
    assert tree_base.name().upper() == theme.palette().surface


def test_about_uses_the_branding_dialog(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    box = w.show_about()
    try:
        assert box.objectName() == "AboutBox" and not box.iconPixmap().isNull()
    finally:
        box.close()
