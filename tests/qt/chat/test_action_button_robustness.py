"""Phase B review fixes, composer level (UI_POLISH §5a; FakeCore, offscreen, no model calls).

* A mouse click acts on the state latched at PRESS (a press meant as Stop never sends the draft).
* A press that leaves the button is abandoned: no send on release, even if the pointer comes back.
* A pending long press dies with the button (hidden / session switch): the picker does not open.
* The picker opens right-aligned to the action button and gives focus back when it closes.
* A session switch shows that session's last known throttle mode at once (no default flash).
* The effort slider: only a LEFT release ends a drag; its focus ring is keyboard-only; every level dot
  is painted (on the accent fill too).
* The profile popover: opened from the keyboard, focus shows its ring; Enter activates a profile.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.action_button import LONG_PRESS_MS
from scigent.platforms.qt.chat.controls import RuntimeControlsBar
from scigent.platforms.qt.chat.effort_slider import EffortSlider
from scigent.platforms.qt.contracts import ThrottleMode
from scigent.platforms.qt.rendering import theme

SID = "sess_blank"
LEFT = Qt.MouseButton.LeftButton
NOMOD = Qt.KeyboardModifier.NoModifier


def _sends(core) -> list:
    return [c for c in core.calls if c[0] in ("send_message", "run_slash_command")]


def _ready(make_chat, core, **kw):
    chat = make_chat(core, SID, **kw)
    QApplication.processEvents()
    return chat, chat.composer, chat.composer.action_button


def _move(widget, pos: QPoint) -> None:
    ev = QMouseEvent(
        QEvent.Type.MouseMove, QPointF(pos), widget.mapToGlobal(QPointF(pos)), Qt.MouseButton.NoButton, LEFT, NOMOD
    )
    QApplication.sendEvent(widget, ev)


# ------------------------------------------------------------------------------- latched press
def test_a_press_meant_as_stop_never_sends_when_the_turn_ends_before_release(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    composer.edit.setPlainText("draft not ready")
    composer.set_busy(True)
    stops: list[int] = []
    composer.interruptRequested.connect(lambda: stops.append(1))
    QTest.mousePress(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(100)
    composer.set_busy(False)  # the turn finishes while the button is held
    QTest.mouseRelease(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(300)
    assert _sends(fake_core) == []
    assert stops == []
    assert composer.edit.toPlainText() == "draft not ready"


def test_a_press_meant_as_send_never_stops_a_turn_that_started_before_release(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    composer.edit.setPlainText("hello")
    stops: list[int] = []
    composer.interruptRequested.connect(lambda: stops.append(1))
    QTest.mousePress(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(100)
    composer.set_busy(True)
    QTest.mouseRelease(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(200)
    assert stops == []
    composer.set_busy(False)


def test_a_plain_click_still_sends_and_space_uses_the_live_state(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    composer.edit.setPlainText("one")
    QTest.mouseClick(button, LEFT, NOMOD, button.rect().center())
    qtbot.waitUntil(lambda: len(_sends(fake_core)) == 1, timeout=3000)
    # the first send's result is back (a send in flight makes submit a no-op) and its turn has ended
    qtbot.waitUntil(lambda: not composer._sending and not composer.busy and button.state == "idle", timeout=15000)
    composer.edit.setPlainText("two")
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.keyClick(button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: len(_sends(fake_core)) == 2, timeout=3000)


# ------------------------------------------------------------------------------- abandoned press
def test_a_press_dragged_off_and_back_is_abandoned(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    composer.edit.setPlainText("hello")
    c = button.rect().center()
    QTest.mousePress(button, LEFT, NOMOD, c)
    _move(button, QPoint(c.x() + 100, c.y()))
    _move(button, c)
    qtbot.wait(LONG_PRESS_MS + 150)
    assert button.picker is None or not button.picker.isVisible()
    QTest.mouseRelease(button, LEFT, NOMOD, c)
    qtbot.wait(300)
    assert _sends(fake_core) == []


def test_edge_jitter_within_the_slop_keeps_the_long_press(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    c = button.rect().center()
    QTest.mousePress(button, LEFT, NOMOD, c)
    _move(button, QPoint(button.width() + 2, c.y()))  # 2 px past the edge
    qtbot.waitUntil(lambda: button.picker is not None and button.picker.isVisible(), timeout=2000)
    QTest.mouseRelease(button, LEFT, NOMOD, c)
    button.picker.hide()


def test_a_pending_long_press_dies_with_a_session_switch(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    QTest.mousePress(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(100)
    composer.set_session("sess_lactate")
    qtbot.wait(LONG_PRESS_MS + 150)
    assert button.picker is None or not button.picker.isVisible()
    QTest.mouseRelease(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(200)
    assert _sends(fake_core) == []


def test_a_pending_long_press_dies_when_the_button_hides(fake_core, make_chat, qtbot) -> None:
    _chat, _composer, button = _ready(make_chat, fake_core)
    QTest.mousePress(button, LEFT, NOMOD, button.rect().center())
    qtbot.wait(100)
    button.hide()
    qtbot.wait(LONG_PRESS_MS + 150)
    assert button.picker is None or not button.picker.isVisible()
    button.show()


# ------------------------------------------------------------------------------- picker
def test_the_picker_opens_right_aligned_to_the_action_button(fake_core, make_chat, qtbot) -> None:
    # A window that fits the 800x800 offscreen screen, so nothing is clamped.
    _chat, _composer, button = _ready(make_chat, fake_core, size=(640, 560))
    _chat.move(0, 0)
    qtbot.wait(50)
    picker = button.open_picker()
    qtbot.waitUntil(picker.isVisible, timeout=2000)
    screen = button.screen().availableGeometry()
    right = button.mapToGlobal(QPoint(button.width(), 0)).x()
    assert right <= screen.right() + 1 and button.mapToGlobal(QPoint(0, 0)).y() > picker.height()  # room
    assert picker.geometry().right() + 1 == right
    assert picker.geometry().bottom() < button.mapToGlobal(QPoint(0, 0)).y()
    picker.hide()


def test_keyboard_picker_round_trip_gives_focus_back_to_the_edit(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    chat.activateWindow()
    composer.edit.setFocus()
    qtbot.waitUntil(composer.edit.hasFocus, timeout=2000)
    qtbot.keyClick(composer.edit, Qt.Key.Key_M, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    qtbot.waitUntil(lambda: button.picker is not None and button.picker.isVisible(), timeout=2000)
    picker = button.picker
    qtbot.keyClick(picker, Qt.Key.Key_Down)
    assert "of 4" in picker.accessibleName()  # the name follows the highlighted row
    qtbot.keyClick(picker, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: not picker.isVisible(), timeout=2000)
    qtbot.waitUntil(lambda: QApplication.focusWidget() is composer.edit, timeout=2000)


def test_a_session_switch_shows_the_cached_mode_at_once(fake_core, make_chat, qtbot) -> None:
    _chat, composer, button = _ready(make_chat, fake_core)
    composer._on_mode_chosen(int(ThrottleMode.PLAN_FIRST))
    qtbot.waitUntil(lambda: fake_core.get_throttle_mode(SID) == ThrottleMode.PLAN_FIRST, timeout=3000)
    seen: list[int] = []
    composer.throttleModeChanged.connect(seen.append)
    composer.set_session("sess_lactate")
    qtbot.waitUntil(lambda: button.mode == int(ThrottleMode.AUTONOMOUS), timeout=3000)
    seen.clear()
    composer.set_session(SID)
    # synchronously, before the get_throttle_mode fetch returns
    assert button.mode == int(ThrottleMode.PLAN_FIRST)
    assert seen == [int(ThrottleMode.PLAN_FIRST)]


# ------------------------------------------------------------------------------- effort slider
def _slider(qtbot) -> EffortSlider:
    s = EffortSlider(levels=("low", "medium", "high", "xhigh"))
    qtbot.addWidget(s)
    s.resize(300, s.sizeHint().height())
    s.show()
    qtbot.waitExposed(s)
    return s


def test_only_a_left_release_ends_a_slider_drag(qtbot) -> None:
    s = _slider(qtbot)
    changes: list[str] = []
    s.valueChanged.connect(changes.append)
    y = int(s.track_y())
    QTest.mousePress(s, LEFT, NOMOD, QPoint(int(s.dot_center(0).x()), y))
    QTest.mouseRelease(s, Qt.MouseButton.RightButton, NOMOD, QPoint(int(s.dot_center(2).x()), y))
    assert changes == [] and s.value() == "low"
    QTest.mouseRelease(s, LEFT, NOMOD, QPoint(int(s.dot_center(2).x()), y))
    assert changes == ["high"]


def test_slider_focus_ring_is_keyboard_only(qtbot) -> None:
    s = _slider(qtbot)
    s.setFocus(Qt.FocusReason.MouseFocusReason)
    assert not s.shows_focus
    s.clearFocus()
    s.setFocus(Qt.FocusReason.TabFocusReason)
    if s.hasFocus():
        assert s.shows_focus
        QTest.mousePress(s, LEFT, NOMOD, s.dot_center(1).toPoint())
        QTest.mouseRelease(s, LEFT, NOMOD, s.dot_center(1).toPoint())
        assert not s.shows_focus


def test_every_level_dot_is_painted_including_on_the_fill(qtbot) -> None:
    s = _slider(qtbot)
    s.set_value("xhigh")  # the whole track is filled; the handle sits on the last dot
    img = s.grab().toImage()
    dpr = img.devicePixelRatio()
    accent = QColor(theme.palette().accent)
    for i in range(3):
        c = s.dot_center(i)
        px = img.pixelColor(int(c.x() * dpr), int(c.y() * dpr))
        assert px != accent, (i, px.name())  # a dot (on_accent tint) shows on the accent fill


# ------------------------------------------------------------------------------- profile popover
def test_keyboard_opened_popover_shows_focus_and_enter_applies_a_profile(fake_core, make_chat, qtbot) -> None:
    chat, _composer, _button = _ready(make_chat, fake_core)
    bar = chat.findChild(RuntimeControlsBar)
    qtbot.waitUntil(bar.isVisible, timeout=3000)
    chat.activateWindow()
    bar.button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.keyClick(bar.button, Qt.Key.Key_Return)
    qtbot.waitUntil(bar.popover.isVisible, timeout=2000)
    focused = QApplication.focusWidget()
    assert focused is not None and focused in bar.popover.profile_buttons.values()
    ring = getattr(focused, "_scigent_focus_ring", None)
    assert ring is not None and ring.isVisible()
    target = next(b for b in bar.popover.profile_buttons.values() if not b.isChecked())
    target.setFocus(Qt.FocusReason.TabFocusReason)
    before = len([c for c in fake_core.calls if c[0] == "set_runtime_controls"])
    qtbot.keyClick(target, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: len([c for c in fake_core.calls if c[0] == "set_runtime_controls"]) > before, timeout=3000)
    bar.popover.hide()


def test_checked_profile_uses_the_accent_selection_look(fake_core, make_chat, qtbot) -> None:
    chat, _composer, _button = _ready(make_chat, fake_core)
    bar = chat.findChild(RuntimeControlsBar)
    qtbot.waitUntil(bar.isVisible, timeout=3000)
    for btn in bar.popover.profile_buttons.values():
        assert btn.property("selection") == "accent"
        assert btn.property("variant") == "flat"
