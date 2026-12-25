"""Where the throttle mode picker opens (FakeCore, offscreen, no model calls).

* With room on screen it opens ABOVE the composer pane, right-aligned to the action button, and never
  covers the composer's text edit.
* On a short screen (no room above the pane) it falls back to the old placement: just above the button.
* Each mode description is one short line (UI text, ``scigent_throttling_plan.md`` section C).
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.throttle_picker import ThrottlePicker
from scigent.platforms.qt.contracts import ThrottleMode
from scigent.platforms.qt.rendering.theme import SHAPE

SID = "sess_blank"


def _ready(make_chat, core, **kw):
    chat = make_chat(core, SID, **kw)
    QApplication.processEvents()
    return chat, chat.composer, chat.composer.action_button


def _global_rect(widget) -> QRect:
    return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())


def test_the_picker_opens_above_the_composer_and_never_covers_the_edit(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core, size=(640, 560))
    chat.move(0, 0)
    qtbot.wait(50)
    composer.edit.setPlainText("text being typed")
    picker = button.open_picker()
    qtbot.waitUntil(picker.isVisible, timeout=2000)
    geo = picker.geometry()
    frame_top = composer.mapToGlobal(QPoint(0, 0)).y()
    assert frame_top - geo.height() - SHAPE.space_xs >= button.screen().availableGeometry().top()  # room
    assert not geo.intersects(_global_rect(composer.edit))
    assert geo.bottom() + 1 + SHAPE.space_xs == frame_top  # a small gap above the pane
    assert geo.right() + 1 == button.mapToGlobal(QPoint(button.width(), 0)).x()  # right-aligned
    picker.hide()


def test_on_a_short_screen_the_picker_falls_back_to_just_above_the_button(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core, size=(640, 560))
    picker = button.open_picker()
    qtbot.waitUntil(picker.isVisible, timeout=2000)
    height = picker.height()
    picker.hide()
    area = button.screen().availableGeometry()
    # Put the pane's top edge just under the screen top: no room above the pane, but room above the button.
    chat.move(0, 0)
    QApplication.processEvents()
    shift = area.top() + height // 2 - composer.mapToGlobal(QPoint(0, 0)).y()
    chat.move(0, shift)
    qtbot.wait(50)
    frame_top = composer.mapToGlobal(QPoint(0, 0)).y()
    assert frame_top - height - SHAPE.space_xs < area.top()  # the above-the-pane spot does not fit
    picker = button.open_picker()
    qtbot.waitUntil(picker.isVisible, timeout=2000)
    got = picker.geometry()
    picker.hide()
    legacy = ThrottlePicker(button)
    legacy.popup_above(button)  # the pre-frame placement
    try:
        assert got == legacy.geometry()
        assert got.right() + 1 == button.mapToGlobal(QPoint(button.width(), 0)).x()
    finally:
        legacy.hide()
        legacy.deleteLater()


def test_mode_descriptions_are_one_short_line() -> None:
    for mode in ThrottleMode:
        assert mode.description and "\n" not in mode.description
        assert len(mode.description) <= 58, mode.description
    assert "milestone" not in ThrottleMode.CHECKPOINTS.description  # the user's wording: real decision points
