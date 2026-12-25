"""The profile label + runtime-controls popover + magnetic effort slider (UI_POLISH §5a.2-3,
UI_PHASE_B WS3.5-6). Also carries the deleted shell test's behaviour: the label is docked in the
composer row and the combos are not visible there."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtWidgets import QApplication, QComboBox, QWidget

from scigent.platforms.qt.chat.controls import CUSTOM_LABEL, RuntimeControlsBar
from scigent.platforms.qt.chat.effort_slider import SNAP_FRACTION, EffortSlider
from scigent.platforms.qt.contracts import EFFORTS, RUNTIME_PROFILES, RuntimeControls
from scigent.platforms.qt.rendering.theme import SHAPE

SID = "sess_lactate"


def _bar(make_chat, core, qtbot, sid: str = SID):
    chat = make_chat(core, sid)
    controls = chat.controls
    qtbot.waitUntil(lambda: controls.isVisible() and controls.controls is not None, timeout=3000)
    return chat, controls


def _mouse(widget, kind: QEvent.Type, x: float) -> None:
    pos = QPointF(x, widget.track_y())
    buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
    ev = QMouseEvent(
        kind, pos, widget.mapToGlobal(pos), Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier
    )
    QApplication.sendEvent(widget, ev)


def test_label_reads_the_profile_then_custom(fake_core, make_chat, qtbot) -> None:
    chat, controls = _bar(make_chat, fake_core, qtbot)
    assert controls.button.objectName() == "profileButton"
    assert controls.button.text() == "Balanced"  # FakeCore's seed controls == the Balanced profile
    assert controls.button.accessibleName() == "Model profile: Balanced"
    assert [p.name for p in controls.profiles] == ["Balanced", "Deep", "Fast"]
    assert not hasattr(controls, "summary_text")
    controls.model_combo.setCurrentText("claude-sonnet-5")
    controls.model_combo.activated.emit(controls.model_combo.currentIndex())
    qtbot.waitUntil(lambda: controls.button.text() == CUSTOM_LABEL, timeout=3000)
    assert ("set_runtime_controls", (SID, {"host_model": "claude-sonnet-5"})) in fake_core.calls
    assert controls.button.accessibleName() == "Model profile: Custom"


def test_label_text_is_static_and_pure() -> None:
    balanced = RUNTIME_PROFILES[0]
    rc = RuntimeControls(
        host_model=balanced.host_model,
        specialist_model=balanced.specialist_model or "",
        host_effort=balanced.host_effort,
        specialist_effort=balanced.specialist_effort or "",
    )
    assert RuntimeControlsBar.label_text(rc, RUNTIME_PROFILES) == "Balanced"
    assert RuntimeControlsBar.label_text(rc, ()) == CUSTOM_LABEL


def test_choosing_fast_sends_its_patch(fake_core, make_chat, qtbot) -> None:
    chat, controls = _bar(make_chat, fake_core, qtbot)
    controls.button.click()
    popover = controls.popover
    qtbot.waitUntil(popover.isVisible, timeout=2000)
    assert set(popover.profile_buttons) == {"Balanced", "Deep", "Fast"}
    assert popover.profile_buttons["Balanced"].isChecked()
    fast = next(p for p in RUNTIME_PROFILES if p.name == "Fast")
    popover.profile_buttons["Fast"].click()
    qtbot.waitUntil(lambda: ("set_runtime_controls", (SID, fast.changes())) in fake_core.calls, timeout=3000)
    qtbot.waitUntil(lambda: controls.button.text() == "Fast", timeout=3000)
    assert popover.profile_buttons["Fast"].isChecked() and not popover.profile_buttons["Balanced"].isChecked()
    assert controls.effort_slider.value() == "low" and controls.model_combo.currentText() == "claude-sonnet-5"
    popover.hide()


def test_popover_holds_model_and_effort_without_specialists(fake_core, make_chat, qtbot) -> None:
    """UI_SHELL_D §3.7: the Specialists expander is gone; only the profile row, host model and effort."""
    chat, controls = _bar(make_chat, fake_core, qtbot)
    controls.open_popover()
    popover = controls.popover
    qtbot.waitUntil(popover.isVisible, timeout=2000)
    assert controls.model_combo.objectName() == "hostModel" and controls.model_combo.isVisible()
    assert controls.effort_slider.isVisible() and controls.effort_slider.levels == EFFORTS
    for attr in ("specialists", "specialists_toggle", "specialist_model_combo", "specialist_effort_slider"):
        assert not hasattr(popover, attr) and not hasattr(controls, attr)
    assert not hasattr(popover, "set_specialist_title") and not hasattr(popover, "_toggle_specialists")
    for name in ("specialistsToggle", "specialistsSection", "specialistModel", "specialistEffort"):
        assert popover.findChild(QWidget, name) is None
    assert popover.findChildren(QComboBox) == [controls.model_combo]
    assert popover.findChildren(EffortSlider) == [controls.effort_slider]
    popover.hide()


def test_tooltips_do_not_mention_specialists(fake_core, make_chat, qtbot) -> None:
    chat, controls = _bar(make_chat, fake_core, qtbot)
    assert controls.button.toolTip() and "specialist" not in controls.button.toolTip().lower()
    buttons = controls.popover.profile_buttons
    assert set(buttons) == {"Balanced", "Deep", "Fast"}
    for btn in buttons.values():
        assert btn.toolTip() and "specialist" not in btn.toolTip().lower()


def test_profile_apply_still_sends_specialist_keys(fake_core, make_chat, qtbot) -> None:
    chat, controls = _bar(make_chat, fake_core, qtbot)
    deep = next(p for p in RUNTIME_PROFILES if p.name == "Deep")
    patch = deep.changes()
    assert {"specialist_model", "specialist_effort"} <= set(patch)
    controls.open_popover()
    qtbot.waitUntil(controls.popover.isVisible, timeout=2000)
    controls.popover.profile_buttons["Deep"].click()
    qtbot.waitUntil(lambda: ("set_runtime_controls", (SID, patch)) in fake_core.calls, timeout=3000)
    controls.popover.hide()


def test_popover_closes_on_escape_and_refocuses_the_edit(fake_core, make_chat, qtbot) -> None:
    chat, controls = _bar(make_chat, fake_core, qtbot)
    controls.open_popover()
    qtbot.waitUntil(controls.popover.isVisible, timeout=2000)
    with qtbot.waitSignal(controls.popoverClosed, timeout=2000):
        qtbot.keyClick(controls.popover, Qt.Key.Key_Escape)
    assert not controls.popover.isVisible()
    chat.activateWindow()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is chat.composer.edit, timeout=2000)


def test_label_is_docked_in_the_composer_row_and_combos_are_hidden(fake_core, make_chat, qtbot) -> None:
    """The behaviour of the deleted ``test_compact_runtime_control_in_the_composer_row`` (UI_PHASE_B §1 #11)."""
    chat, controls = _bar(make_chat, fake_core, qtbot)
    composer = chat.composer
    assert composer.isAncestorOf(controls)
    label_pos = controls.button.mapTo(composer, QPoint(0, 0))
    action_pos = composer.action_button.mapTo(composer, QPoint(0, 0))
    assert label_pos.x() < action_pos.x()
    assert (
        abs((label_pos.y() + controls.button.height() / 2) - (action_pos.y() + composer.action_button.height() / 2))
        <= 8
    )
    assert not controls.model_combo.isVisible() and not controls.effort_slider.isVisible()
    assert not [c for c in composer.findChildren(QComboBox) if c.isVisible()]
    assert controls.button.text() in {"Balanced", "Deep", "Fast", CUSTOM_LABEL}


def test_not_editable_hides_the_label(fake_core, make_chat, qtbot, hub, monkeypatch) -> None:
    import dataclasses

    chat, controls = _bar(make_chat, fake_core, qtbot)
    original = fake_core.get_runtime_controls
    monkeypatch.setattr(
        fake_core, "get_runtime_controls", lambda sid: dataclasses.replace(original(sid), editable=False)
    )
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: controls.controls is not None and not controls.controls.editable, timeout=3000)
    assert not controls.isVisible()


# ---------------------------------------------------------------------------------------- slider


def _slider(qtbot, monkeypatch, *, animate: bool = False) -> EffortSlider:
    monkeypatch.setenv("SCIGENT_QT_REDUCE_MOTION", "0" if animate else "1")
    slider = EffortSlider(levels=EFFORTS)
    slider.resize(400, slider.sizeHint().height())
    slider.show()
    qtbot.addWidget(slider)
    qtbot.waitExposed(slider)
    return slider


def test_slider_is_magnetic_and_settles_on_the_nearest_dot(qtbot, monkeypatch) -> None:
    slider = _slider(qtbot, monkeypatch, animate=True)
    assert slider.value() == "low"
    emitted: list[str] = []
    slider.valueChanged.connect(emitted.append)
    x0, spacing = slider.dot_center(0).x(), slider.spacing()
    _mouse(slider, QEvent.Type.MouseButtonPress, x0)
    _mouse(slider, QEvent.Type.MouseMove, x0 + 0.6 * spacing)
    assert abs(slider.handle_position() - 0.6) < 0.02  # outside the snap radius: follows the pointer
    _mouse(slider, QEvent.Type.MouseMove, x0 + (1 - SNAP_FRACTION / 2) * spacing)
    assert slider.handle_position() == 1.0  # within the snap radius: pulled onto the dot
    _mouse(slider, QEvent.Type.MouseMove, x0 + 0.6 * spacing)
    assert emitted == []  # never while dragging
    _mouse(slider, QEvent.Type.MouseButtonRelease, x0 + 0.6 * spacing)
    assert slider.value() == "medium" and emitted == ["medium"]
    qtbot.waitUntil(lambda: slider.handle_position() == 1.0, timeout=1000)  # settles, never between dots
    assert emitted == ["medium"]  # exactly once


def test_slider_keys_step_and_jump(qtbot, monkeypatch) -> None:
    slider = _slider(qtbot, monkeypatch)
    emitted: list[str] = []
    slider.valueChanged.connect(emitted.append)
    qtbot.keyClick(slider, Qt.Key.Key_Right)
    assert slider.value() == "medium" and slider.handle_position() == 1.0
    qtbot.keyClick(slider, Qt.Key.Key_End)
    assert slider.value() == "xhigh"
    qtbot.keyClick(slider, Qt.Key.Key_Right)  # clamped: no change, no signal
    qtbot.keyClick(slider, Qt.Key.Key_Left)
    qtbot.keyClick(slider, Qt.Key.Key_Home)
    assert emitted == ["medium", "xhigh", "high", "low"]
    assert slider.accessibleDescription() == "low" and slider.focusPolicy() == Qt.FocusPolicy.StrongFocus
    slider.set_value("high")  # programmatic: silent
    assert slider.value() == "high" and emitted[-1] == "low"


def test_slider_paints_faded_dots_on_a_thick_track(qtbot, monkeypatch) -> None:
    slider = _slider(qtbot, monkeypatch)
    img = slider.grab().toImage()
    dpr = img.devicePixelRatio()

    def px(pt: QPointF) -> QColor:
        return img.pixelColor(int(pt.x() * dpr), int(pt.y() * dpr))

    y = slider.track_y()
    dot = slider.dot_center(3)  # ahead of the handle (value "low"): a faded dot on the bare track
    between = QPointF((slider.dot_center(2).x() + dot.x()) / 2, y)
    track_c, dot_c = px(between), px(dot)
    assert dot_c != track_c and dot_c.lightness() < track_c.lightness()  # the dot shows (darker grey)
    # thick: the track colour holds 2 px above and below its centre line, and stops before 2x its width
    assert px(QPointF(between.x(), y - 2)) == track_c == px(QPointF(between.x(), y + 2))
    assert px(QPointF(between.x(), y - SHAPE.slider_track)) != track_c
    handle = slider.dot_center(0)
    assert px(handle) != track_c  # the handle sits on dot 0
