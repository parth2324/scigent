"""The whiteboard-first layout: the board fills the chat view and the conversation floats over it."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPointF, QSettings, Qt
from PySide6.QtGui import QColor, QEnterEvent, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.composer import COLLAPSE_DELAY_MS
from scigent.platforms.qt.chat.view import OVERLAY_TRANSCRIPT_FRACTION, whiteboard_open_key
from scigent.platforms.qt.contracts import UserText
from scigent.platforms.qt.workers import wait_for_pool

SID = "sess_lactate"


@pytest.fixture
def chat(make_chat, fake_core, qtbot):
    view = make_chat(fake_core, SID, size=(1000, 760))
    qtbot.waitUntil(lambda: view.whiteboard.canvas.board() is not None, timeout=5000)
    yield view
    view.whiteboard.push_timer.stop()
    wait_for_pool(5000)


def _open(chat, qtbot) -> None:
    chat.set_whiteboard_open(True)
    chat.whiteboard.canvas.setFocus()
    qtbot.waitUntil(lambda: chat.composer.collapsed, timeout=COLLAPSE_DELAY_MS * 4)
    QApplication.processEvents()


def _hover(widget, inside: bool) -> None:
    if inside:
        QApplication.sendEvent(widget, QEnterEvent(QPointF(4, 4), QPointF(4, 4), QPointF(4, 4)))
    else:
        QApplication.sendEvent(widget, QEvent(QEvent.Type.Leave))


def test_open_fills_the_view_and_floats_the_conversation(chat, qtbot) -> None:
    _open(chat, qtbot)
    canvas = chat.whiteboard.canvas
    board_top = canvas.mapTo(chat, canvas.rect().topLeft()).y()
    board_bottom = canvas.mapTo(chat, canvas.rect().bottomLeft()).y()
    assert not chat.chat_body.isVisible() and chat.whiteboard.isVisible()
    assert chat.transcript.parent() is chat and chat.chat_bottom.parent() is chat
    assert chat.transcript.isVisible() and chat.composer.isVisible()
    assert chat.transcript.y() >= board_top
    assert 0 < chat.transcript.height() <= OVERLAY_TRANSCRIPT_FRACTION * canvas.height() + 1
    assert chat.chat_bottom.geometry().bottom() == board_bottom
    assert chat.transcript.geometry().bottom() < chat.chat_bottom.y()
    assert chat.whiteboard.toolbar.mapTo(chat, chat.whiteboard.toolbar.rect().bottomLeft()).y() < chat.transcript.y()


def test_close_restores_the_normal_layout(chat, qtbot) -> None:
    _open(chat, qtbot)
    chat.composer.whiteboard_button.click()
    QApplication.processEvents()
    assert chat.chat_body.isVisible() and not chat.whiteboard.isVisible()
    assert chat.transcript.parent() is chat.chat_body and chat.chat_bottom.parent() is chat.chat_body
    assert not chat.transcript.overlay_mode and not chat.transcript.renderer.overlay
    assert chat.transcript.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert not chat.composer.collapsible and not chat.composer.collapsed
    assert chat.composer.edit.isVisible()


def test_overlay_transcript_has_no_scroll_bar(chat, qtbot) -> None:
    _open(chat, qtbot)
    transcript = chat.transcript
    assert transcript.overlay_mode and transcript.renderer.overlay
    assert transcript.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert not transcript.verticalScrollBar().isVisible()
    assert transcript.verticalScrollBar().maximum() > 0
    assert transcript.stuck_to_bottom


def test_composer_collapses_and_expands_on_hover(chat, qtbot) -> None:
    _open(chat, qtbot)
    composer = chat.composer
    assert composer.collapsed and not composer.edit.isVisible()
    assert composer.whiteboard_button.isVisible() and composer.whiteboard_button.isChecked()
    _hover(composer, True)
    assert not composer.collapsed and composer.edit.isVisible()
    _hover(composer, False)
    assert not composer.collapsed
    qtbot.waitUntil(lambda: composer.collapsed, timeout=COLLAPSE_DELAY_MS * 4)


def test_composer_stays_open_with_focus_or_content(chat, qtbot) -> None:
    _open(chat, qtbot)
    composer = chat.composer
    composer.focus_input()
    assert not composer.collapsed
    QTest.qWait(COLLAPSE_DELAY_MS * 2)
    assert not composer.collapsed
    composer.edit.setPlainText("draft")
    chat.whiteboard.canvas.setFocus()
    QTest.qWait(COLLAPSE_DELAY_MS * 2)
    assert not composer.collapsed
    composer.edit.clear()
    qtbot.waitUntil(lambda: composer.collapsed, timeout=COLLAPSE_DELAY_MS * 4)


def test_typing_on_the_board_opens_the_composer(chat, qtbot) -> None:
    _open(chat, qtbot)
    QTest.keyClick(chat.whiteboard.canvas, Qt.Key.Key_H, Qt.KeyboardModifier.NoModifier, -1)
    assert not chat.composer.collapsed
    assert chat.composer.edit.toPlainText() == "h"


def test_tool_letters_type_into_the_composer(chat, qtbot) -> None:
    _open(chat, qtbot)
    canvas = chat.whiteboard.canvas
    QTest.keyClick(canvas, Qt.Key.Key_V, Qt.KeyboardModifier.NoModifier, -1)
    assert canvas.tool() == "pen" and chat.composer.edit.toPlainText() == "v"


def test_esc_on_the_idle_board_interrupts_a_busy_turn(chat, qtbot, monkeypatch) -> None:
    _open(chat, qtbot)
    calls = []
    monkeypatch.setattr(chat, "interrupt", lambda: calls.append(True))
    chat.composer.set_busy(True)
    QTest.keyClick(chat.whiteboard.canvas, Qt.Key.Key_Escape)
    assert calls == [True]


def test_focus_composer_unfolds_it(chat, qtbot) -> None:
    _open(chat, qtbot)
    chat.focus_composer()
    assert not chat.composer.collapsed and chat.composer.edit.hasFocus()


def test_focus_on_a_composer_button_unfolds_it(chat, qtbot) -> None:
    _open(chat, qtbot)
    chat.composer.attach_button.setFocus()
    assert not chat.composer.collapsed


def test_session_switch_keeps_the_board_focused(chat, qtbot) -> None:
    QSettings().setValue(whiteboard_open_key("sess_blank"), True)
    _open(chat, qtbot)
    chat.set_session("sess_blank")
    assert chat.whiteboard_open and chat.composer.collapsed


def test_open_board_keeps_the_composer_width(chat, qtbot) -> None:
    _open(chat, qtbot)
    assert chat.minimumWidth() >= chat.chat_bottom.minimumSizeHint().width() > 0
    chat.set_whiteboard_open(False)
    assert chat.minimumWidth() == 0


def test_drawing_through_the_transcript_space(chat, qtbot) -> None:
    _open(chat, qtbot)
    canvas = chat.whiteboard.canvas
    viewport = chat.transcript.viewport()
    point = next(
        QPointF(x, y).toPoint()
        for y in range(2, viewport.height(), 4)
        for x in range(viewport.width() - 4, 0, -8)
        if chat.transcript.passes_through(QPointF(x, y).toPoint())
    )
    before = len(canvas.board().strokes)
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseMove(viewport, point - QPointF(30, 0).toPoint())
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=point - QPointF(30, 0).toPoint())
    assert len(canvas.board().strokes) == before + 1


def test_overlay_style_drops_the_bubble(chat) -> None:
    transcript = chat.transcript
    transcript.set_items_for_test([UserText(id="u1", session_id="t", text="hello")])
    row = transcript.model_.row_for_id("u1")
    renderer = transcript.renderer
    lay = renderer.layout(row, 600)

    def bubble_alpha(overlay: bool) -> int:
        renderer.overlay = overlay
        image = QImage(600, lay.height, QImage.Format.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        renderer.paint(painter, image.rect().toRectF(), lay, hovered=False, hover_pos=None)
        painter.end()
        point = (lay.bubble.left() + 3, lay.bubble.center().y())
        return image.pixelColor(int(point[0]), int(point[1])).alpha()

    assert bubble_alpha(False) > 0
    assert bubble_alpha(True) == 0
    renderer.overlay = False
