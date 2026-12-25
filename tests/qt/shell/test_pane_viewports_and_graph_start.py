"""Phase B review fixes, shell level: viewports sit on their pane's fill; graphs open uncut; glyph toolbars.

* UI_POLISH §3.4: an item / graph viewport inside a surface pane takes the PANE fill (no square
  ``window_base`` well inside the rounded card), in both schemes and after a live scheme switch.
* SUBAGENTS_GRAPH ``show_start``: the ledger graph, opened at the default drawer width, re-wraps to the
  drawer and opens with EVERY card in view at a readable zoom and no horizontal scroll bar; it re-chooses
  its start view on a resize while untouched, and a manual zoom sticks across one.
* UI_POLISH §4.5: the Subagents toolbar uses the code-drawn glyphs, not native ``QStyle`` icons.
"""

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QCheckBox

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt.delegation import panels as delegation_panels
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workspace import panels as workspace_panels

SPECS = [*workspace_panels.WORKSPACE_PANELS, *delegation_panels.SPECS]


def _shown(qtbot, make_window, core, hub, **kw: Any):
    w = make_window(core, panel_specs=SPECS, **kw)
    w.resize(1400, 860)
    w.show()
    qtbot.waitExposed(w)
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=5000)
    return w


def _assert_on_pane_fill(view: Any) -> None:
    pane = panes.pane_for(view)
    assert isinstance(pane, PaneFrame), view.objectName()
    fill = pane.fill_color()
    vp = view.viewport()
    assert vp.palette().color(QPalette.ColorRole.Base) == fill, view.objectName()
    assert view.palette().color(QPalette.ColorRole.Base) == fill, view.objectName()
    if hasattr(view, "backgroundBrush"):
        assert view.backgroundBrush().color() == fill, view.objectName()
    # what is actually painted: a pixel of the viewport far from any card / row
    img = vp.grab().toImage()
    probe = img.pixelColor(img.width() - 3, img.height() - 3)
    assert probe.name() == fill.name(), (view.objectName(), probe.name(), fill.name())


def _assert_rail_matches_its_frame(w) -> None:
    """No box of another colour inside the rail pane: the frame's padding (edge + 4) and the rail's
    own area (left edge of the rail widget, mid height) paint the same pixel."""
    frame = w.pane_frames["rail"]
    img = frame.grab().toImage()
    rail_geo = w.rail.geometry()
    y = rail_geo.center().y()
    edge = img.pixelColor(4, y)
    inside = img.pixelColor(rail_geo.left() + 1, y)
    assert edge.name() == frame.fill_color().name(), (edge.name(), frame.fill_color().name())
    assert inside.name() == edge.name(), (inside.name(), edge.name())
    assert not w.rail.autoFillBackground()


@pytest.mark.parametrize("dark", [False, True])
def test_list_and_graph_viewports_take_the_pane_fill(qtbot, make_window, fake_core, hub, dark) -> None:
    from scigent.platforms.qt.app import apply_color_scheme

    app = QApplication.instance()
    scheme = Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light
    theme.set_scheme_override("dark" if dark else "light")
    apply_color_scheme(app, scheme)
    try:
        w = _shown(qtbot, make_window, fake_core, hub)
        w.show_session("sess_lactate")
        qtbot.waitUntil(lambda: hub.active_session_id == "sess_lactate", timeout=5000)
        w.reveal_panel("subagents")
        w.open_drawer("ledger")
        qtbot.wait(300)
        assert w.pane_frames["rail"].fill_role == "surface"
        _assert_on_pane_fill(w.rail.view)
        _assert_rail_matches_its_frame(w)
        _assert_on_pane_fill(w.panels["ledger"].view)
        _assert_on_pane_fill(w.panels["subagents"].graph)

        # a live scheme switch re-fills them
        other = Qt.ColorScheme.Light if dark else Qt.ColorScheme.Dark
        theme.set_scheme_override("light" if dark else "dark")
        apply_color_scheme(app, other)
        qtbot.wait(100)
        _assert_on_pane_fill(w.rail.view)
        _assert_rail_matches_its_frame(w)
        _assert_on_pane_fill(w.panels["ledger"].view)
    finally:
        theme.set_scheme_override(None)
        apply_color_scheme(app, Qt.ColorScheme.Light)


def test_ledger_graph_opens_with_no_card_cut_by_the_left_edge(qtbot, make_window, fake_core, hub) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.show_session("sess_lactate")
    qtbot.waitUntil(lambda: hub.active_session_id == "sess_lactate", timeout=5000)
    w.open_drawer("ledger")
    view = w.panels["ledger"].view
    qtbot.waitUntil(lambda: bool(view.items_by_id), timeout=5000)
    qtbot.wait(200)
    pad = theme.SHAPE.pane_padding
    vp = view.viewport().rect()
    for key in view.items_by_id:
        r = view.node_view_rect(key)
        assert r is not None
        if r.right() > 0 and r.left() < vp.width():  # (partly) visible
            assert r.left() >= pad - 1, (key, r.left())
    assert view.untouched


def test_graph_view_rechooses_its_start_view_on_resize_while_untouched(qtbot, make_window, fake_core, hub) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.show_session("sess_lactate")
    qtbot.waitUntil(lambda: hub.active_session_id == "sess_lactate", timeout=5000)
    w.open_drawer("ledger")
    view = w.panels["ledger"].view
    qtbot.waitUntil(lambda: bool(view.items_by_id), timeout=5000)
    rect = view.scene().sceneRect()
    sizes = w.chat_split.sizes()
    total = sum(sizes)
    w.chat_split.setSizes([total - int(rect.width()) - 80, int(rect.width()) + 80])  # wide enough to fit
    qtbot.wait(200)
    assert view.untouched
    vp = view.viewport().rect()
    assert view.zoom() >= view.readable_floor() - 1e-9
    assert view.horizontalScrollBar().maximum() == 0
    for key in view.items_by_id:
        r = view.node_view_rect(key)
        assert r.left() >= 0 and r.right() <= vp.width(), key


def _open_ledger(qtbot, w, hub) -> Any:
    w.show_session("sess_lactate")
    qtbot.waitUntil(lambda: hub.active_session_id == "sess_lactate", timeout=5000)
    w.open_drawer("ledger")
    view = w.panels["ledger"].view
    qtbot.waitUntil(lambda: bool(view.items_by_id), timeout=5000)
    qtbot.wait(200)
    return view


def test_ledger_graph_opens_fully_in_view_at_the_default_drawer_width(qtbot, make_window, fake_core, hub) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    view = _open_ledger(qtbot, w, hub)
    assert view.untouched
    assert view.zoom() >= view.readable_floor() - 1e-9  # body text stays >= READABLE_TEXT_PX
    assert view.horizontalScrollBar().maximum() == 0
    assert not view.horizontalScrollBar().isVisible()
    vp = view.viewport().rect()
    ring = view.zoom() * 3.0  # GraphNodeItem.OUTLINE_MARGIN: the flash ring is not clipped either
    for key in view.items_by_id:
        r = view.node_view_rect(key)
        assert r is not None
        assert r.left() - ring >= 0 and r.right() + ring <= vp.width(), (key, r, vp)
        assert r.top() - ring >= 0 and r.bottom() + ring <= vp.height(), (key, r, vp)


def test_a_manual_ledger_zoom_sticks_across_a_drawer_resize(qtbot, make_window, fake_core, hub) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    view = _open_ledger(qtbot, w, hub)
    view.zoom_by(1.2)  # the toolbar's "+"
    zoom, params = view.zoom(), view.layout_params
    assert not view.untouched
    sizes = w.chat_split.sizes()
    total = sum(sizes)
    w.chat_split.setSizes([total - 760, 760])
    qtbot.wait(200)
    assert view.zoom() == pytest.approx(zoom)
    assert view.layout_params == params  # not re-wrapped under the user's zoom
    assert not view.untouched


def test_subagents_toolbar_uses_code_drawn_glyphs(qtbot, make_window, fake_core, hub) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.reveal_panel("subagents")
    panel = w.panels["subagents"]

    def same(icon, name: str, role: str = "muted") -> bool:
        a = icon.pixmap(18, 18).toImage()
        b = chrome.glyph_icon(name, role=role).pixmap(18, 18).toImage()
        return a == b

    assert same(panel.act_open.icon(), "open")
    assert same(panel.act_stop.icon(), "stop", "danger")
    assert same(panel.act_resume.icon(), "play")
    assert same(panel.act_refresh.icon(), "refresh")


def test_ledger_summary_has_its_own_row_and_is_never_squeezed(qtbot, make_window, fake_core, hub) -> None:
    w = _shown(qtbot, make_window, fake_core, hub)
    w.show_session("sess_lactate")
    qtbot.waitUntil(lambda: hub.active_session_id == "sess_lactate", timeout=5000)
    w.open_drawer("ledger")
    panel = w.panels["ledger"]
    qtbot.waitUntil(lambda: "node" in panel.summary.text(), timeout=5000)
    assert panel.summary.width() >= 120
    assert panel.summary.toolTip() == panel.summary.text()
    # an "Add note here" error is shown in the same row (and its tooltip)
    panel.summary.setText("Could not add the note: boom")
    assert panel.summary.toolTip() == "Could not add the note: boom"
    assert panel.summary.elided_text().startswith("Could not add")


def test_dark_fusion_check_indicators_get_a_visible_frame(qtbot, make_window, fake_core, hub) -> None:
    from scigent.platforms.qt.app import apply_color_scheme

    app = QApplication.instance()
    if not panes.is_fusion():
        pytest.skip("only Fusion draws the indicator frame from Window")
    theme.set_scheme_override("dark")
    apply_color_scheme(app, Qt.ColorScheme.Dark)
    try:
        w = _shown(qtbot, make_window, fake_core, hub)
        # the rail has no checkbox any more (archived is a drop-up); the Files panel's filter box sits
        # on the side drawer's surface fill the same way
        box = w.drawer.findChild(QCheckBox, None)
        assert box is not None
        fill = w.pane_frames["drawer"].fill_color()
        frame = box.palette().color(QPalette.ColorRole.Window).darker(140)
        # visibly lighter than the fill (the frame Fusion draws)
        assert frame.lightness() - fill.lightness() >= 25, (frame.name(), fill.name())
    finally:
        theme.set_scheme_override(None)
        apply_color_scheme(app, Qt.ColorScheme.Light)
