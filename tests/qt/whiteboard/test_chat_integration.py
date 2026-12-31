"""The whiteboard inside ChatView: the composer button, the open setting, session following and the pre-send push."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from qt.whiteboard.input_support import drag
from scigent.platforms.qt.chat.view import ChatView, whiteboard_open_key
from scigent.platforms.qt.workers import wait_for_pool

SID = "sess_blank"
WAIT_MS = 5000


@pytest.fixture
def chat(fake_core, hub, qtbot):
    view = ChatView(fake_core, hub)
    qtbot.addWidget(view)
    view.resize(1000, 700)
    view.show()
    qtbot.waitExposed(view)
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: view.whiteboard.canvas.board() is not None, timeout=WAIT_MS)
    yield view
    view.whiteboard.push_timer.stop()
    wait_for_pool(WAIT_MS)


def test_button_sits_right_after_attach(chat) -> None:
    composer = chat.composer
    row = composer._row
    assert composer.whiteboard_button.objectName() == "whiteboardButton"
    assert row.indexOf(composer.whiteboard_button) == row.indexOf(composer.attach_button) + 1
    assert composer.whiteboard_button.isCheckable() and composer.whiteboard_button.toolTip() == "Whiteboard"


def test_toggle_shows_and_hides_the_pane_and_stores_the_setting(chat, qtbot) -> None:
    assert not chat.whiteboard.isVisible()
    chat.composer.whiteboard_button.click()
    assert chat.whiteboard.isVisible() and QSettings().value(whiteboard_open_key(SID), False, bool)
    assert chat.whiteboard.geometry() == chat.rect().marginsRemoved(chat.layout().contentsMargins())
    chat.composer.whiteboard_button.click()
    assert not chat.whiteboard.isVisible() and not QSettings().value(whiteboard_open_key(SID), True, bool)


def test_open_setting_is_restored(fake_core, hub, qtbot) -> None:
    QSettings().setValue(whiteboard_open_key(SID), True)
    hub.set_active_session(SID)
    view = ChatView(fake_core, hub)
    qtbot.addWidget(view)
    view.show()
    assert view.whiteboard.isVisible() and view.composer.whiteboard_button.isChecked()
    view.whiteboard.push_timer.stop()


def test_open_state_is_per_session(chat) -> None:
    chat.set_whiteboard_open(True)
    chat.set_session("sess_lactate")
    assert not chat.whiteboard_open and not chat.composer.whiteboard_button.isChecked()
    chat.set_session(SID)
    assert chat.whiteboard_open and chat.composer.whiteboard_button.isChecked()
    chat.set_whiteboard_open(False)


def test_set_session_reaches_the_pane(chat, qtbot) -> None:
    assert chat.whiteboard.session_id == SID
    chat.set_session("sess_lactate")
    assert chat.whiteboard.session_id == "sess_lactate"


def test_sending_after_drawing_pushes_first(chat, fake_core, qtbot) -> None:
    chat.set_whiteboard_open(True)
    board = chat.whiteboard.canvas.board()
    board.add_stroke([(10, 10), (80, 30)], 1.0)
    chat.whiteboard.canvas.boardChanged.emit()
    chat.composer.edit.setPlainText("look at the board")
    chat.composer.submit()
    qtbot.waitUntil(lambda: any(n == "send_message" for n, _a in fake_core.calls), timeout=WAIT_MS)
    names = [n for n, _a in fake_core.calls]
    assert names.index("push_whiteboard") < names.index("send_message")
    assert not board.changed()
    QApplication.processEvents()


def test_closed_board_is_not_pushed(chat, fake_core, qtbot) -> None:
    chat.set_whiteboard_open(True)
    assert chat.whiteboard.push_timer.isActive()
    board = chat.whiteboard.canvas.board()
    board.add_stroke([(10, 10), (80, 30)], 1.0)
    chat.set_whiteboard_open(False)
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 1, timeout=WAIT_MS)
    assert not chat.whiteboard.push_timer.isActive() and not board.changed()
    board.add_stroke([(20, 20), (90, 40)], 1.0)
    chat.composer.edit.setPlainText("no board")
    chat.composer.submit()
    qtbot.waitUntil(lambda: any(n == "send_message" for n, _a in fake_core.calls), timeout=WAIT_MS)
    assert len(fake_core.whiteboard_pushes) == 1


def test_ctrl_z_undoes_whichever_of_composer_and_board_has_focus(chat, qtbot) -> None:
    chat.set_whiteboard_open(True)
    canvas = chat.whiteboard.canvas
    board = canvas.board()
    drag(canvas, [(20, 20), (120, 20)])
    assert len(board.strokes) == 1
    edit = chat.composer.edit
    edit.setFocus()
    qtbot.waitUntil(edit.hasFocus, timeout=WAIT_MS)
    qtbot.keyClicks(edit, "hi")
    qtbot.keyClick(edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert edit.toPlainText() != "hi"
    assert len(board.strokes) == 1 and canvas.can_undo()
    typed = edit.toPlainText()
    canvas.setFocus()
    qtbot.waitUntil(canvas.hasFocus, timeout=WAIT_MS)
    qtbot.keyClick(canvas, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert not board.strokes and edit.toPlainText() == typed
