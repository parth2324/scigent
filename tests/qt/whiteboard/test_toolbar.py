"""WhiteboardToolbar: tools, colour and width switching, Fit, Clear with confirmation, and Close."""

from __future__ import annotations

from PySide6.QtWidgets import QMessageBox, QToolButton

from qt.whiteboard.input_support import drag
from scigent.platforms.qt.whiteboard.toolbar import BUTTON_PX, CLEAR_QUESTION, WhiteboardToolbar
from scigent.whiteboard.model import COLOURS, WIDTHS, Board


def _toolbar(canvas, qtbot) -> WhiteboardToolbar:
    bar = WhiteboardToolbar(canvas)
    qtbot.addWidget(bar)
    return bar


def test_buttons_and_object_names(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    names = {b.objectName() for b in bar.findChildren(QToolButton)}
    expected = {"whiteboardPen", "whiteboardSelect", "whiteboardErase", "whiteboardUndo", "whiteboardRedo"}
    expected |= {"whiteboardFit", "whiteboardClear"}
    expected |= {f"whiteboardColour_{n}" for n in COLOURS} | {f"whiteboardWidth_{n}" for n in WIDTHS}
    assert names == expected
    assert bar.colour_buttons["red"].toolTip() == "red"
    assert [bar.width_buttons[n].toolTip() for n in WIDTHS] == ["Thin", "Medium", "Thick"]
    assert bar.pen_button.isChecked() and bar.colour_buttons["black"].isChecked()
    assert bar.width_buttons["medium"].isChecked()


def test_colour_and_width_switch_the_pen(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    board = canvas.board()
    with qtbot.waitSignal(canvas.boardChanged):
        bar.colour_buttons["red"].click()
    bar.width_buttons["thick"].click()
    assert (board.pen_colour, board.pen_width) == ("red", "thick")
    assert [e.kind for e in board.events] == ["pen", "pen"]
    stroke = board.add_stroke([(1, 1), (5, 5)], 1.0)
    assert (stroke.colour, stroke.width) == ("red", "thick")
    assert bar.colour_buttons["red"].isChecked() and bar.width_buttons["thick"].isChecked()


def test_toolbar_mirrors_a_new_board(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    board = Board.new(now=0.0)
    board.set_pen("green", "thin")
    canvas.set_board(board)
    bar.sync()
    assert bar.colour_buttons["green"].isChecked() and bar.width_buttons["thin"].isChecked()
    canvas.set_board(None)
    bar.sync()
    assert not bar.colour_buttons["green"].isEnabled() and not bar.fit_button.isEnabled()


def test_tool_buttons_follow_the_canvas(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    bar.select_button.click()
    assert canvas.tool() == "select"
    bar.erase_button.click()
    assert canvas.tool() == "erase"
    canvas.set_tool("pen")
    assert bar.pen_button.isChecked()
    canvas.set_tool("erase")
    assert bar.erase_button.isChecked()


def test_undo_and_redo_buttons_are_enabled_only_when_possible(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    board = canvas.board()
    assert not bar.undo_button.isEnabled() and not bar.redo_button.isEnabled()
    drag(canvas, [(20, 20), (80, 20)])
    assert bar.undo_button.isEnabled() and not bar.redo_button.isEnabled()
    bar.undo_button.click()
    assert not board.strokes and not bar.undo_button.isEnabled() and bar.redo_button.isEnabled()
    bar.redo_button.click()
    assert [s.id for s in board.strokes] == ["s1"] and bar.undo_button.isEnabled()
    assert not bar.redo_button.isEnabled()


def test_clear_asks_first(canvas, qtbot, monkeypatch) -> None:
    bar = _toolbar(canvas, qtbot)
    board = canvas.board()
    assert not bar.clear_button.isEnabled()
    board.add_stroke([(1, 1), (5, 5)], 1.0)
    bar.sync()
    assert bar.clear_button.isEnabled()
    asked: list[str] = []
    answer = QMessageBox.StandardButton.No

    def question(_parent, _title, text, *_a, **_k):
        asked.append(text)
        return answer

    monkeypatch.setattr(QMessageBox, "question", question)
    bar.clear_button.click()
    assert asked == [CLEAR_QUESTION] and len(board.strokes) == 1
    answer = QMessageBox.StandardButton.Yes
    with qtbot.waitSignal(canvas.boardChanged):
        bar.clear_button.click()
    assert not board.strokes and board.events[-1].kind == "clear"


def test_there_is_no_close_button(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    assert bar.findChild(QToolButton, "whiteboardClose") is None


def test_every_button_is_a_uniform_square_icon(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    for b in bar.findChildren(QToolButton):
        assert not b.text() and not b.icon().isNull() and b.accessibleName() == b.toolTip()
        assert (b.minimumSize(), b.maximumSize()) == (b.size(), b.size()) and b.width() == b.height() == BUTTON_PX


def test_narrow_toolbar_wraps_and_keeps_every_button_visible(canvas, qtbot) -> None:
    bar = _toolbar(canvas, qtbot)
    bar.resize(240, bar.heightForWidth(240))
    bar.show()
    qtbot.waitExposed(bar)
    assert bar.minimumSizeHint().width() <= 240 and bar.heightForWidth(240) > BUTTON_PX
    assert all(bar.rect().contains(b.geometry()) for b in bar.findChildren(QToolButton))
