"""BoardCanvas: drawing, selecting, moving, deleting, panning and zooming through synthetic input."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QKeyEvent

from qt.whiteboard.input_support import click, drag, key, mouse, wheel
from scigent.platforms.qt.rendering.theme import palette
from scigent.platforms.qt.whiteboard import canvas as canvas_module
from scigent.whiteboard.hit import HIT_PX, polyline_distance
from scigent.whiteboard.model import COLOURS, WIDTHS, Board

SHIFT = Qt.KeyboardModifier.ShiftModifier
CTRL = Qt.KeyboardModifier.ControlModifier
PAPER = QColor(palette().paper).rgb()


def _line(board: Board, a: tuple[float, float], b: tuple[float, float]) -> str:
    stroke = board.add_stroke([a, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2), b], 1.0, now=1.0)
    assert stroke is not None
    return stroke.id


def test_pen_drag_adds_one_stroke_with_a_hull_and_a_click_adds_a_dot(canvas, qtbot) -> None:
    board = canvas.board()
    with qtbot.waitSignal(canvas.boardChanged):
        drag(canvas, [(20 + i * 4, 40 + i) for i in range(30)])
    (stroke,) = board.strokes
    assert len(stroke.points) == 30 and 2 <= len(stroke.hull) < 30
    assert (stroke.colour, stroke.width) == ("black", "medium")
    assert [e.kind for e in board.events] == ["add"]
    click(canvas, (200, 200))
    dot = board.strokes[-1]
    assert dot.points == [(200.0, 200.0)] and dot.hull == [(200.0, 200.0)]
    assert [s.id for s in board.strokes] == ["s1", "s2"]


def test_select_click_shift_click_and_miss(canvas) -> None:
    board = canvas.board()
    a = _line(board, (20, 20), (120, 20))
    b = _line(board, (20, 100), (120, 100))
    canvas.set_tool("select")
    click(canvas, (60, 24))
    assert canvas.selection() == (a,)
    click(canvas, (60, 98), SHIFT)
    assert canvas.selection() == (a, b)
    click(canvas, (60, 98), SHIFT)
    assert canvas.selection() == (a,)
    click(canvas, (300, 250))
    assert canvas.selection() == ()


def test_select_picks_the_nearest_stroke(canvas) -> None:
    board = canvas.board()
    _line(board, (20, 50), (200, 50))
    near = _line(board, (20, 56), (200, 56))
    canvas.set_tool("select")
    click(canvas, (100, 57))
    assert canvas.selection() == (near,)


@pytest.mark.parametrize("zoom", [1.0, 2.0])
def test_drag_records_one_move_in_board_units(canvas, zoom: float) -> None:
    board = canvas.board()
    sid = _line(board, (20, 20), (80, 20))
    canvas.set_view((0.0, 0.0), zoom)
    canvas.set_tool("select")
    start = canvas.to_screen((50, 20))
    drag(canvas, [(start.x(), start.y()), (start.x() + 10, start.y() + 5), (start.x() + 40, start.y() - 60)])
    (move,) = [e for e in board.events if e.kind == "move"]
    assert move.ids == (sid,)
    assert move.dx == pytest.approx(40 / zoom) and move.dy == pytest.approx(-60 / zoom)
    assert board.stroke(sid).dx == pytest.approx(40 / zoom)


def test_dragging_moves_the_whole_selection_as_one_event(canvas) -> None:
    board = canvas.board()
    a = _line(board, (20, 20), (120, 20))
    b = _line(board, (20, 100), (120, 100))
    canvas.set_tool("select")
    click(canvas, (60, 20))
    click(canvas, (60, 100), SHIFT)
    drag(canvas, [(60, 100), (90, 130)])
    (move,) = [e for e in board.events if e.kind == "move"]
    assert set(move.ids) == {a, b} and (move.dx, move.dy) == (30.0, 30.0)


def test_delete_and_escape(canvas) -> None:
    board = canvas.board()
    a = _line(board, (20, 20), (120, 20))
    b = _line(board, (20, 100), (120, 100))
    canvas.set_tool("select")
    click(canvas, (60, 20))
    assert key(canvas, Qt.Key.Key_Delete).isAccepted()
    assert [s.id for s in board.strokes] == [b] and board.events[-1].ids == (a,)
    click(canvas, (60, 100))
    assert canvas.selection() == (b,)
    event = key(canvas, Qt.Key.Key_Escape)
    assert event.isAccepted() and canvas.selection() == ()
    assert [s.id for s in board.strokes] == [b]


def test_tool_keys(canvas) -> None:
    key(canvas, Qt.Key.Key_V)
    assert canvas.tool() == "select"
    key(canvas, Qt.Key.Key_E)
    assert canvas.tool() == "erase"
    key(canvas, Qt.Key.Key_P)
    assert canvas.tool() == "pen"


@pytest.mark.parametrize("zoom", [1.0, 2.0])
def test_hits_reach_three_screen_pixels_past_the_ink_edge(canvas, zoom: float) -> None:
    board = canvas.board()
    sid = _line(board, (20, 50), (120, 50))
    canvas.set_view((0.0, 0.0), zoom)
    canvas.set_tool("select")
    edge = canvas.to_screen((70, 50 + WIDTHS["medium"] / 2))
    assert HIT_PX == 3
    click(canvas, (edge.x(), edge.y() + 3.2))
    assert canvas.selection() == ()
    click(canvas, (edge.x(), edge.y() + 2.8))
    assert canvas.selection() == (sid,)


def test_eraser_click_deletes_the_whole_stroke(canvas, qtbot) -> None:
    board = canvas.board()
    _line(board, (20, 20), (300, 20))
    keep = _line(board, (20, 100), (300, 100))
    canvas.set_tool("erase")
    with qtbot.waitSignal(canvas.boardChanged):
        click(canvas, (40, 22))
    assert [s.id for s in board.strokes] == [keep]
    assert board.events[-1].kind == "delete" and board.events[-1].ids == ("s1",)


def test_a_fast_eraser_drag_takes_every_crossed_stroke_live_then_as_one_step(canvas) -> None:
    board = canvas.board()
    ids = [_line(board, (x, 20), (x, 200)) for x in (60, 64, 150, 240)]
    miss = _line(board, (20, 260), (380, 260))
    canvas.set_tool("erase")
    canvas.repaint()
    assert canvas.grab().toImage().pixelColor(150, 100).rgb() != PAPER
    mouse(canvas, QEvent.Type.MouseButtonPress, (10, 100))
    mouse(canvas, QEvent.Type.MouseMove, (390, 110))
    assert len(board.strokes) == 5 and board.events[-1].kind == "add"
    canvas.repaint()
    assert canvas.grab().toImage().pixelColor(150, 100).rgb() == PAPER
    mouse(canvas, QEvent.Type.MouseButtonRelease, (390, 110))
    assert [s.id for s in board.strokes] == [miss]
    erase = board.events[-1]
    assert (erase.kind, erase.ids) == ("delete", tuple(ids))
    assert [e.kind for e in board.events].count("delete") == 1
    key(canvas, Qt.Key.Key_Z, CTRL)
    assert [s.id for s in board.strokes] == [*ids, miss]
    assert (board.events[-1].kind, board.events[-1].ids) == ("restore", tuple(ids))
    assert not canvas.can_undo()


def test_undo_and_redo_keys_cover_add_move_delete_and_clear(canvas, qtbot) -> None:
    board = canvas.board()
    drag(canvas, [(20, 20), (120, 20)])
    drag(canvas, [(20, 200), (120, 200)])
    canvas.set_tool("select")
    drag(canvas, [(60, 20), (60, 80)])
    click(canvas, (60, 200))
    key(canvas, Qt.Key.Key_Delete)
    canvas.clear_board()
    assert not board.strokes
    with qtbot.waitSignal(canvas.boardChanged):
        assert key(canvas, Qt.Key.Key_Z, CTRL).isAccepted()
    assert [(s.id, s.dy) for s in board.strokes] == [("s1", 60)]
    key(canvas, Qt.Key.Key_Z, CTRL)
    assert [s.id for s in board.strokes] == ["s1", "s2"]
    key(canvas, Qt.Key.Key_Z, CTRL)
    key(canvas, Qt.Key.Key_Z, CTRL)
    assert [(s.id, s.dy) for s in board.strokes] == [("s1", 0)]
    key(canvas, Qt.Key.Key_Z, CTRL)
    assert not board.strokes and not canvas.can_undo()
    kinds = ["add", "add", "move", "delete", "clear", "restore", "restore", "move", "delete", "delete"]
    assert [e.kind for e in board.events] == kinds
    key(canvas, Qt.Key.Key_Z, CTRL | SHIFT)
    key(canvas, Qt.Key.Key_Y, CTRL)
    assert [(s.id, s.dy) for s in board.strokes] == [("s1", 0), ("s2", 0)]
    for _ in range(3):
        key(canvas, Qt.Key.Key_Y, CTRL)
    assert not board.strokes and board.events[-1].kind == "clear" and not canvas.can_redo()
    key(canvas, Qt.Key.Key_Z, CTRL)
    canvas.set_tool("pen")
    drag(canvas, [(20, 260), (120, 260)])
    assert not canvas.can_redo() and [s.id for s in board.strokes] == ["s1", "s3"]


def test_undo_drops_vanished_ids_from_the_selection(canvas) -> None:
    board = canvas.board()
    drag(canvas, [(20, 20), (120, 20)])
    canvas.set_tool("select")
    click(canvas, (60, 20))
    assert canvas.selection() == ("s1",)
    canvas.undo()
    assert canvas.selection() == () and not board.strokes


def test_selection_is_a_glow_over_the_real_path(canvas, monkeypatch) -> None:
    board = canvas.board()
    points = [(20.0 + i * 3, 40.0 + (i % 5) * 4) for i in range(40)]
    stroke = board.add_stroke(points, 4.0)
    assert len(stroke.hull) < len(points)
    canvas.set_view((0.0, 0.0), 2.0)
    canvas.set_tool("select")
    canvas._selection = [stroke.id]
    drawn = []
    real = canvas_module._draw_path

    def record(p, path, colour, width, dot):
        drawn.append((path.elementCount(), QColor(colour), width))
        real(p, path, colour, width, dot)

    monkeypatch.setattr(canvas_module, "_draw_path", record)
    canvas.repaint()
    ink, glow = drawn
    assert ink == (len(points), QColor(COLOURS["black"]), WIDTHS["medium"])
    accent = QColor(palette().accent)
    assert glow[0] == len(points) and glow[2] == WIDTHS["medium"] + canvas_module.GLOW_PX / 2
    assert glow[1].rgb() == accent.rgb() and 0 < glow[1].alpha() < 255


def test_ctrl_wheel_zooms_about_the_cursor(canvas) -> None:
    canvas.set_view((10.0, -30.0), 1.0)
    cursor = (150.0, 120.0)
    before = canvas.to_board(QPointF(*cursor))
    wheel(canvas, cursor, 240, CTRL)
    assert canvas.zoom() == pytest.approx(1.0015**240)
    after = canvas.to_board(QPointF(*cursor))
    assert after == pytest.approx(before)
    wheel(canvas, cursor, -100000, CTRL)
    assert canvas.zoom() == pytest.approx(0.1)


def test_plain_wheel_scrolls_without_zooming(canvas) -> None:
    wheel(canvas, (100, 100), -120)
    assert canvas.zoom() == 1.0 and canvas.origin()[1] > 0


def test_middle_drag_pans_and_keeps_strokes(canvas) -> None:
    board = canvas.board()
    _line(board, (20, 20), (120, 20))
    drag(canvas, [(200, 200), (150, 180), (100, 150)], button=Qt.MouseButton.MiddleButton)
    assert canvas.origin() == pytest.approx((100.0, 50.0))
    assert len(board.strokes) == 1 and board.events[-1].kind == "add"


def test_space_drag_pans_with_the_pen(canvas) -> None:
    board = canvas.board()
    key(canvas, Qt.Key.Key_Space)
    drag(canvas, [(100, 100), (60, 100)])
    canvas.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
    assert canvas.origin() == pytest.approx((40.0, 0.0)) and not board.strokes
    drag(canvas, [(10, 10), (30, 30)])
    assert len(board.strokes) == 1


def test_fit_empty_and_with_strokes(canvas) -> None:
    canvas.set_view((500.0, 500.0), 3.0)
    canvas.fit()
    assert canvas.origin() == (0.0, 0.0) and canvas.zoom() == 1.0
    board = canvas.board()
    _line(board, (1000, 1000), (3000, 2000))
    canvas.fit()
    assert canvas.zoom() < 1.0
    x0, y0, x1, y1 = board.bounds()
    top_left, bottom_right = canvas.to_screen((x0, y0)), canvas.to_screen((x1, y1))
    assert top_left.x() >= 23.9 and top_left.y() >= 23.9
    assert bottom_right.x() <= canvas.width() - 23.9 and bottom_right.y() <= canvas.height() - 23.9
    board2 = Board.new(now=0.0)
    _line(board2, (10, 10), (20, 20))
    canvas.set_board(board2)
    assert canvas.zoom() == 1.0


def test_no_board_is_blank_and_disabled(canvas) -> None:
    canvas.set_board(None)
    assert not canvas.isEnabled() and canvas.board() is None
    mouse(canvas, QEvent.Type.MouseButtonPress, (10, 10))
    canvas.repaint()


def test_ink_far_from_a_coarse_hull_is_still_hit_and_erased(canvas) -> None:
    board = canvas.board()
    points = [(20 + x, 150 + 0.0012 * (x - 100) ** 2) for x in range(0, 201, 2)]
    stroke = board.add_stroke(points, 16.0)
    assert stroke is not None
    far = max(points, key=lambda q: polyline_distance(q, stroke.hull))
    assert polyline_distance(far, stroke.hull) > HIT_PX + WIDTHS["medium"]
    canvas.set_view((0.0, 0.0), 1.0)
    canvas.set_tool("select")
    click(canvas, far)
    assert canvas.selection() == (stroke.id,)
    canvas.set_tool("erase")
    click(canvas, far)
    assert not board.strokes


def test_undo_and_redo_wait_for_a_gesture_to_end(canvas) -> None:
    board = canvas.board()
    drag(canvas, [(20, 20), (120, 20)])
    mouse(canvas, QEvent.Type.MouseButtonPress, (20, 100))
    mouse(canvas, QEvent.Type.MouseMove, (80, 100))
    key(canvas, Qt.Key.Key_Z, CTRL)
    mouse(canvas, QEvent.Type.MouseButtonRelease, (80, 100))
    assert [s.id for s in board.strokes] == ["s1", "s2"]
    canvas.set_tool("erase")
    mouse(canvas, QEvent.Type.MouseButtonPress, (60, 20))
    canvas.undo()
    assert len(board.strokes) == 2
    mouse(canvas, QEvent.Type.MouseButtonRelease, (60, 20))
    assert [s.id for s in board.strokes] == ["s2"]
    canvas.set_tool("select")
    click(canvas, (50, 100))
    mouse(canvas, QEvent.Type.MouseButtonPress, (50, 100))
    mouse(canvas, QEvent.Type.MouseMove, (50, 140))
    canvas.undo()
    mouse(canvas, QEvent.Type.MouseButtonRelease, (50, 140))
    assert [(s.id, s.dy) for s in board.strokes] == [("s2", 40)]


def test_escape_cancels_an_erase_drag(canvas) -> None:
    board = canvas.board()
    sid = _line(board, (60, 20), (60, 200))
    canvas.set_tool("erase")
    mouse(canvas, QEvent.Type.MouseButtonPress, (10, 100))
    mouse(canvas, QEvent.Type.MouseMove, (200, 100))
    key(canvas, Qt.Key.Key_Escape)
    mouse(canvas, QEvent.Type.MouseButtonRelease, (200, 100))
    assert [s.id for s in board.strokes] == [sid] and not canvas.can_undo()


def test_eraser_tool_shows_an_eraser_cursor(canvas) -> None:
    canvas.set_tool("erase")
    cursor = canvas.cursor()
    assert cursor.shape() == Qt.CursorShape.BitmapCursor and not cursor.pixmap().isNull()
    assert cursor.hotSpot().x() < cursor.hotSpot().y()
    canvas.set_tool("pen")
    assert canvas.cursor().shape() == Qt.CursorShape.CrossCursor
