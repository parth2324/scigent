"""The shared ``GraphView`` / ``GraphNodeItem`` / hover wiring (docs/SUBAGENTS_GRAPH.md §6), with a
minimal spy item so nothing ledger- or subagent-specific is involved."""

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QContextMenuEvent, QGuiApplication, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

from scigent.platforms.qt import flash
from scigent.platforms.qt.graph import (
    LOD_TEXT_MIN,
    GraphHoverCard,
    GraphNodeItem,
    GraphView,
    HoverController,
    LayoutParams,
    NodeSpec,
    Orientation,
)
from scigent.platforms.qt.graph.view import ANIMATION_MS

TD, LR = Orientation.TOP_DOWN, Orientation.LEFT_RIGHT
LR_PARAMS = LayoutParams(
    orientation=LR,
    node_w=216.0,
    node_h=64.0,
    sibling_gap=10.0,
    level_gap=40.0,
    root_gap=18.0,
    grid_min_children=None,
    row_wrap=None,
    root_wrap=None,
    parent_align="first",
)


class SpyItem(GraphNodeItem):
    def __init__(self, key: str) -> None:
        super().__init__(key, (10.0, 10.0), dark=False)
        self.calls: list[str] = []
        self.updates = 0

    def paint_content(self, painter: QPainter, rect: Any) -> None:
        self.calls.append("content")

    def paint_overview(self, painter: QPainter, rect: Any) -> None:
        self.calls.append("overview")
        super().paint_overview(painter, rect)


# r -> (a -> (a1, a2), b), r2
TREE = [
    NodeSpec("r", None),
    NodeSpec("a", "r"),
    NodeSpec("a1", "a"),
    NodeSpec("a2", "a"),
    NodeSpec("b", "r"),
    NodeSpec("r2", None),
]


def make_view(qtbot, params: LayoutParams, specs=TREE, *, size=(700, 500), reflow: bool = False) -> GraphView:
    view = GraphView(params, item_factory=SpyItem, reflow=reflow)
    qtbot.addWidget(view)
    view.resize(*size)
    view.show()
    qtbot.waitExposed(view)
    view.set_graph(specs)
    return view


def centre(view: GraphView, key: str) -> QPoint:
    rect = view.node_view_rect(key)
    assert rect is not None
    return rect.center().toPoint()


# ------------------------------------------------------------------------------------------ zoom / fit
@pytest.mark.parametrize("orientation", [TD, LR])
def test_fit_zoom_clamps_and_show_start(qtbot, orientation) -> None:
    params = LayoutParams(orientation=orientation) if orientation is TD else LR_PARAMS
    many = [NodeSpec("r", None)] + [NodeSpec(f"c{i}", "r") for i in range(40)]
    view = make_view(qtbot, params, many, size=(400, 300))
    view.fit_all()
    assert GraphView.MIN_ZOOM <= view.zoom() <= 1.0
    view.set_zoom(99)
    assert view.zoom() == pytest.approx(GraphView.MAX_ZOOM)
    view.set_zoom(0.0001)
    assert view.zoom() == pytest.approx(GraphView.MIN_ZOOM)
    view.show_start()
    rect = view.node_view_rect("r")
    assert view.zoom() >= view.readable_floor() - 1e-9  # fitted readably, or 100 % at the start
    if orientation is TD:
        assert 0 <= rect.top() <= 40  # first root at the top
    else:
        assert 0 <= rect.left() <= 40 and 0 <= rect.top() <= 40  # first root at the left (top-left)
    assert view.untouched


def _all_in_view(view: GraphView) -> bool:
    vp = view.viewport().rect()
    for key in view.items_by_id:
        r = view.node_view_rect(key)
        if r is None or r.left() < 0 or r.top() < 0 or r.right() > vp.width() or r.bottom() > vp.height():
            return False
    return True


def test_readable_floor_keeps_body_text_at_nine_px() -> None:
    from PySide6.QtGui import QFontInfo

    from scigent.platforms.qt.graph.view import READABLE_TEXT_PX

    px = QFontInfo(QGuiApplication.font()).pixelSize()
    floor = GraphView.readable_floor()
    assert floor == pytest.approx(min(1.0, READABLE_TEXT_PX / px))
    assert px * floor >= READABLE_TEXT_PX - 1e-6


def test_left_right_fits_the_whole_graph_when_readable(qtbot) -> None:
    view = make_view(qtbot, LR_PARAMS, size=(700, 500))
    rect = view.scene().sceneRect()
    view.resize(int(rect.width() * 0.85) + 4, int(rect.height() * 0.85) + 4)  # fits at 0.85 only
    qtbot.wait(20)
    assert view.untouched
    assert view.readable_floor() - 1e-9 <= view.zoom() < 1.0
    assert _all_in_view(view)
    assert view.horizontalScrollBar().maximum() == 0 and view.verticalScrollBar().maximum() == 0


def test_left_right_too_wide_fits_the_height_anchored_at_the_root(qtbot) -> None:
    deep = [NodeSpec("n0", None)] + [NodeSpec(f"n{i}", f"n{i - 1}") for i in range(1, 6)]  # a long chain
    view = make_view(qtbot, LR_PARAMS, deep, size=(400, 300))
    assert view.zoom() == pytest.approx(1.0)  # the height fits at 100 %: no shrinking toward the floor
    r = view.node_view_rect("n0")
    assert 0 <= r.left() <= 40 and 0 <= r.top() <= 40
    assert view.horizontalScrollBar().maximum() > 0


def test_top_down_fits_the_width_and_keeps_the_top(qtbot) -> None:
    wide = [NodeSpec("r", None)] + [NodeSpec(f"c{i}", "r") for i in range(3)]
    params = LayoutParams(grid_min_children=None)
    view = make_view(qtbot, params, wide, size=(700, 500))
    rect = view.scene().sceneRect()
    view.resize(int(rect.width() * 0.9), 500)
    qtbot.wait(20)
    assert view.readable_floor() - 1e-9 <= view.zoom() < 1.0
    assert view.horizontalScrollBar().maximum() == 0
    assert _all_in_view(view)
    assert 0 <= view.node_view_rect("r").top() <= 40  # top anchored


def test_top_down_below_the_floor_opens_at_100_percent(qtbot) -> None:
    wide = [NodeSpec("r", None)] + [NodeSpec(f"c{i}", "r") for i in range(4)]
    view = make_view(qtbot, LayoutParams(grid_min_children=None, row_wrap=None), wide, size=(300, 400))
    assert view.zoom() == pytest.approx(1.0)
    assert view.untouched


def test_reflow_wraps_rows_to_the_viewport_and_opens_with_every_card_in_view(qtbot) -> None:
    wide = [NodeSpec("r", None)] + [NodeSpec(f"s{i}", "r") for i in range(4)]
    wide += [NodeSpec(f"s{i}x", f"s{i}") for i in range(4)]  # subtrees: no grid, they wrap as rows
    view = make_view(qtbot, LayoutParams(), wide, size=(430, 700), reflow=True)
    qtbot.wait(20)
    assert view.layout_params.row_wrap is not None and view.layout_params.row_wrap < LayoutParams().row_wrap
    assert view.zoom() >= view.readable_floor() - 1e-9
    assert view.horizontalScrollBar().maximum() == 0
    assert _all_in_view(view) or view.verticalScrollBar().maximum() > 0
    vp = view.viewport().rect()
    for key in view.items_by_id:  # nothing is cut left or right
        r = view.node_view_rect(key)
        assert r.left() >= 0 and r.right() <= vp.width(), key
    # a wider viewport (still untouched) re-wraps to more cards per row
    before = view.layout_params
    view.resize(1100, 700)
    qtbot.wait(20)
    assert view.layout_params.row_wrap > before.row_wrap
    assert view.untouched and view.horizontalScrollBar().maximum() == 0


def test_a_manual_zoom_sticks_across_a_resize(qtbot) -> None:
    wide = [NodeSpec("r", None)] + [NodeSpec(f"s{i}", "r") for i in range(4)]
    wide += [NodeSpec(f"s{i}x", f"s{i}") for i in range(4)]
    view = make_view(qtbot, LayoutParams(), wide, size=(430, 700), reflow=True)
    view.set_zoom(1.3)
    assert not view.untouched
    params = view.layout_params
    view.resize(900, 600)
    qtbot.wait(20)
    assert view.zoom() == pytest.approx(1.3)
    assert view.layout_params == params  # no re-wrap under the user's zoom
    assert not view.untouched


# ------------------------------------------------------------------------------------------ mouse
def test_click_activates_drag_does_not_and_ctrl_toggles(qtbot) -> None:
    view = make_view(qtbot, LayoutParams())
    vp = view.viewport()
    with qtbot.waitSignal(view.nodeActivated, timeout=1000) as sig:
        QTest.mouseClick(vp, Qt.MouseButton.LeftButton, pos=centre(view, "a"))
    assert sig.args == ["a"] and view.selected_keys() == {"a"} and view.current_key() == "a"
    assert view.items_by_id["a"].selected
    fired: list[str] = []
    view.nodeActivated.connect(fired.append)
    start = centre(view, "b")
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(vp, start + QPoint(10, 0))
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=start + QPoint(10, 0))
    assert fired == []
    view.set_zoom(1.0)
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, pos=centre(view, "b"))
    assert fired == [] and view.selected_keys() == {"a", "b"}
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, pos=centre(view, "a"))
    assert fired == [] and view.selected_keys() == {"b"}
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pos=centre(view, "a2"))
    assert fired == [] and {"b", "a", "a1", "a2"} <= view.selected_keys()


def test_context_menu_selects_an_unselected_node_first(qtbot) -> None:
    view = make_view(qtbot, LayoutParams())
    local = centre(view, "a1")
    ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local, view.viewport().mapToGlobal(local))
    with qtbot.waitSignal(view.nodeContextRequested, timeout=1000) as sig:
        view.contextMenuEvent(ev)
    assert sig.args[0] == "a1" and view.selected_keys() == {"a1"}


# ------------------------------------------------------------------------------------------ keyboard
@pytest.mark.parametrize(
    ("orientation", "deeper", "shallower", "prev", "nxt"),
    [
        (TD, Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Left, Qt.Key.Key_Right),
        (LR, Qt.Key.Key_Right, Qt.Key.Key_Left, Qt.Key.Key_Up, Qt.Key.Key_Down),
    ],
)
def test_keyboard_navigation_follows_the_orientation(qtbot, orientation, deeper, shallower, prev, nxt) -> None:
    view = make_view(qtbot, LayoutParams(orientation=orientation) if orientation is TD else LR_PARAMS)
    view.setFocus()
    seen: list[str] = []
    view.currentChanged.connect(seen.append)
    QTest.keyClick(view, Qt.Key.Key_Home)
    assert view.current_key() == "r"
    QTest.keyClick(view, deeper)
    assert view.current_key() == "a"
    QTest.keyClick(view, deeper)
    assert view.current_key() == "a1"
    QTest.keyClick(view, nxt)
    assert view.current_key() == "a2"
    QTest.keyClick(view, nxt)  # no next sibling: the nearest node at the same depth by breadth
    assert view.current_key() == "a2"  # nothing further along at depth 2
    QTest.keyClick(view, shallower)
    assert view.current_key() == "a"
    QTest.keyClick(view, nxt)
    assert view.current_key() == "b"
    QTest.keyClick(view, prev)
    assert view.current_key() == "a"
    QTest.keyClick(view, Qt.Key.Key_End)
    assert view.current_key() == "r2"
    assert seen[:3] == ["r", "a", "a1"]
    assert view.accessibleName()  # announced for screen readers
    with qtbot.waitSignal(view.nodeActivated, timeout=1000) as sig:
        QTest.keyClick(view, Qt.Key.Key_Return)
    assert sig.args == ["r2"]
    with qtbot.waitSignal(view.nodeContextRequested, timeout=1000) as ctx:
        QTest.keyClick(view, Qt.Key.Key_Menu)
    assert ctx.args[0] == "r2"
    with qtbot.waitSignal(view.nodeContextRequested, timeout=1000):
        QTest.keyClick(view, Qt.Key.Key_F10, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClick(view, Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
    assert "r2" not in view.selected_keys()
    QTest.keyClick(view, Qt.Key.Key_Space)
    assert "r2" in view.selected_keys()


def test_navigation_scrolls_the_current_node_into_view(qtbot) -> None:
    chain = [NodeSpec("n0", None)] + [NodeSpec(f"n{i}", f"n{i - 1}") for i in range(1, 30)]
    view = make_view(qtbot, LR_PARAMS, chain, size=(400, 300))
    view.set_zoom(1.0)
    view.setFocus()
    QTest.keyClick(view, Qt.Key.Key_End)
    rect = view.node_view_rect("n29")
    assert view.viewport().rect().intersects(rect.toRect())


# ------------------------------------------------------------------------------------------ apply
def test_apply_without_animation_jumps(qtbot) -> None:
    view = make_view(qtbot, LR_PARAMS)
    lay = view.apply([*TREE, NodeSpec("a3", "a")], animate=False)
    for key, (x, y) in lay.positions.items():
        item = view.items_by_id[key]
        assert (item.pos().x(), item.pos().y()) == (x, y) and item.opacity() == 1.0
    lay = view.apply([s for s in TREE if s.key != "b"], animate=False)
    assert "b" not in view.items_by_id and "a3" not in view.items_by_id
    assert len([i for i in view.scene().items() if isinstance(i, GraphNodeItem)]) == len(lay.positions)


def test_apply_animates_new_items_out_of_their_parent(qtbot) -> None:
    view = make_view(qtbot, LR_PARAMS)
    parent_pos = view.items_by_id["a"].pos()
    lay = view.apply([*TREE, NodeSpec("a3", "a")], animate=True)
    new = view.items_by_id["a3"]
    assert new.opacity() == 0.0 and (new.pos().x(), new.pos().y()) == (parent_pos.x(), parent_pos.y())
    assert view.animator.running
    # wait on the animation itself, not a fixed sleep: a loaded machine delays the timer ticks
    qtbot.waitUntil(lambda: not view.animator.running, timeout=ANIMATION_MS + 5000)
    for key, (x, y) in lay.positions.items():
        item = view.items_by_id[key]
        assert (item.pos().x(), item.pos().y()) == pytest.approx((x, y)) and item.opacity() == 1.0
    # a removed item fades out, then leaves the scene
    view.apply(TREE, animate=True)
    assert "a3" not in view.items_by_id
    qtbot.waitUntil(
        lambda: len([i for i in view.scene().items() if isinstance(i, GraphNodeItem)]) == len(TREE),
        timeout=ANIMATION_MS + 5000,
    )
    assert not view.animator.running


def test_apply_during_an_animation_restarts_from_where_items_are(qtbot) -> None:
    view = make_view(qtbot, LR_PARAMS)
    view.apply([*TREE, NodeSpec("a3", "a")], animate=True)
    qtbot.wait(ANIMATION_MS // 3)
    mid = view.items_by_id["a3"].pos()
    lay = view.apply([*TREE, NodeSpec("a3", "a"), NodeSpec("a4", "a")], animate=True)
    here = view.items_by_id["a3"].pos()
    assert (here.x(), here.y()) == (mid.x(), mid.y())  # no jump
    qtbot.waitUntil(lambda: not view.animator.running, timeout=ANIMATION_MS + 5000)
    assert view.items_by_id["a4"].pos().y() == pytest.approx(lay.positions["a4"][1])


def test_reduced_motion_jumps(qtbot, monkeypatch) -> None:
    monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "1")
    view = make_view(qtbot, LR_PARAMS)
    lay = view.apply([*TREE, NodeSpec("a3", "a")])
    assert not view.animator.running
    assert view.items_by_id["a3"].pos().y() == lay.positions["a3"][1]


def test_live_growth_keeps_a_panned_viewport_still(qtbot) -> None:
    many = [NodeSpec("r", None)] + [NodeSpec(f"c{i:02d}", "r") for i in range(30)]
    view = make_view(qtbot, LR_PARAMS, many, size=(400, 260))
    view.set_zoom(1.0)
    view.verticalScrollBar().setValue(view.verticalScrollBar().value() + 120)  # the user pans
    assert not view.untouched
    before = view.mapToScene(view.viewport().rect().topLeft())
    view.apply([*many, NodeSpec("c99", "r")], animate=False)  # inserted far below
    after = view.mapToScene(view.viewport().rect().topLeft())
    assert (after.x(), after.y()) == pytest.approx((before.x(), before.y()), abs=1.0)


def test_untouched_viewport_follows_growth(qtbot) -> None:
    view = make_view(qtbot, LR_PARAMS, size=(700, 500))
    view.show_start()
    assert view.untouched
    view.apply([*TREE, NodeSpec("a3", "a")], animate=False)
    assert view.untouched  # re-ran show_start (fit), still untouched


# ------------------------------------------------------------------------------------------ repaint
def test_update_nodes_repaints_only_those_items(qtbot, monkeypatch) -> None:
    view = make_view(qtbot, LayoutParams())
    counts: dict[str, int] = {}
    for key, item in view.items_by_id.items():
        monkeypatch.setattr(item, "update", lambda *a, k=key: counts.__setitem__(k, counts.get(k, 0) + 1))
    view.update_nodes({"a1"})
    assert counts == {"a1": 1}


def test_low_zoom_paints_the_overview_box(qtbot) -> None:
    view = make_view(qtbot, LayoutParams())
    item: SpyItem = view.items_by_id["a"]  # type: ignore[assignment]
    view.set_zoom(0.2)
    assert 0.2 < LOD_TEXT_MIN
    item.calls.clear()
    view.viewport().update()
    qtbot.waitUntil(lambda: bool(item.calls), timeout=1000)
    assert "overview" in item.calls and "content" not in item.calls
    view.set_zoom(1.0)
    item.calls.clear()
    view.viewport().update()
    qtbot.waitUntil(lambda: bool(item.calls), timeout=1000)
    assert "content" in item.calls and "overview" not in item.calls


def test_selected_frame_is_the_accent(qtbot) -> None:
    from scigent.platforms.qt.rendering import theme

    view = make_view(qtbot, LayoutParams(node_w=60.0, node_h=40.0), [NodeSpec("x", None)])
    item = view.items_by_id["x"]
    item.set_size((60.0, 40.0))
    item.set_state(selected=True)
    pm = QPixmap(80, 60)
    pm.fill(Qt.GlobalColor.white)
    p = QPainter(pm)
    p.translate(10, 10)
    from PySide6.QtWidgets import QStyleOptionGraphicsItem

    item.paint(p, QStyleOptionGraphicsItem())
    p.end()
    img = pm.toImage()
    accent = theme.accent_color(dark=False)
    edge = img.pixelColor(10 + 30, 10 + 1)  # the top border, mid-width
    assert abs(edge.red() - accent.red()) < 40 and abs(edge.blue() - accent.blue()) < 40


# ------------------------------------------------------------------------------------------ hover
def test_hover_controller_delay_stay_and_grace(qtbot) -> None:
    view = make_view(qtbot, LayoutParams(node_w=120.0, node_h=50.0))
    card = GraphHoverCard(view)
    QLabel("hello", card).resize(100, 30)
    card.resize(120, 40)
    filled: list[str] = []
    hover = HoverController(view, card, lambda k: filled.append(k) or True, delay_ms=60)
    view._set_hover("a")
    assert not card.isVisible()
    qtbot.waitUntil(lambda: card.isVisible() and card.key == "a", timeout=1000)
    assert filled == ["a"]
    view._set_hover("")  # pointer left the node ...
    QTest.mouseMove(card, QPoint(5, 5))
    card.enterEvent(None)  # ... onto the card: stays
    qtbot.wait(card.hide_timer.interval() + 80)
    assert card.isVisible()
    card.leaveEvent(None)
    qtbot.waitUntil(lambda: not card.isVisible(), timeout=1000)
    assert hover.show_now("a") and card.isVisible()
    view.nodeActivated.emit("a")  # a click hides it
    assert not card.isVisible()


def test_hover_card_flips_at_the_screen_edge(qtbot) -> None:
    screen = QGuiApplication.primaryScreen()
    avail = screen.availableGeometry()
    for orientation in (LR, TD):
        card = GraphHoverCard(orientation=orientation)
        qtbot.addWidget(card)
        card.setFixedSize(200, 120)
        node = QRect(avail.right() - 150, avail.bottom() - 60, 140, 50)
        if orientation is LR:
            card.show_at(QPoint(node.right() + 6, node.top()), node_rect=node)
            assert card.geometry().right() < node.left()  # flipped to the LEFT of the node
        else:
            card.show_at(QPoint(node.left(), node.bottom() + 6), node_rect=node)
            assert card.geometry().bottom() < node.top()  # flipped ABOVE the node
        card.hide()


# ------------------------------------------------------------------------------------------ no dashed borders
def test_card_frames_are_always_solid() -> None:
    """Calm at rest: no dashed borders anywhere. The ``dashed`` parameter and the ``frame_dashed`` hook
    are gone, and a frame is painted with a solid pen whatever the state."""
    import inspect

    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QPen

    from scigent.platforms.qt.graph import items

    assert "dashed" not in inspect.signature(items.paint_card_frame).parameters
    assert not hasattr(GraphNodeItem, "frame_dashed")

    styles: list[Qt.PenStyle] = []

    class _Spy(QPainter):
        def setPen(self, pen: Any) -> None:  # noqa: N802 - Qt override
            if isinstance(pen, QPen):
                styles.append(pen.style())
            super().setPen(pen)

    pix = QPixmap(80, 60)
    p = _Spy(pix)
    for selected, hovered in ((False, False), (True, False), (False, True)):
        items.paint_card_frame(
            p,
            QRectF(4, 4, 60, 40),
            QColor("#ffffff"),
            QColor("#888888"),
            radius=8.0,
            selected=selected,
            hovered=hovered,
            accent=QColor("#4f46e5"),
        )
    p.end()
    assert Qt.PenStyle.DashLine not in styles
