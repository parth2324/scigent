"""The composer redesign (UI_POLISH §5/§5a, UI_PHASE_B §2.4 / WS3): one action button, the throttle
picker (long press / right-click / Menu / Ctrl+Shift+M), dimmed-but-enabled, upward auto-grow."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFileDialog, QListView, QToolButton

from scigent.platforms.qt.chat.action_button import LONG_PRESS_MS, ActionButton, outline_path, progress_path
from scigent.platforms.qt.chat.composer import (
    MAX_HEIGHT_FRACTION,
    MIN_LINES,
    Composer,
    PathDialog,
    parse_dir_args,
)
from scigent.platforms.qt.contracts import DEFAULT_THROTTLE_MODE, CoreError, ThrottleMode
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering.theme import SHAPE

SID = "sess_blank"


def _sends(core) -> list:
    return [c for c in core.calls if c[0] in ("send_message", "run_slash_command")]


def _ready(make_chat, core, sid: str = SID, **kw):
    chat = make_chat(core, sid, **kw)
    composer = chat.composer
    # the session's throttle mode has been fetched (the default here)
    QApplication.processEvents()
    return chat, composer, composer.action_button


def test_one_action_button_with_aliases_and_no_mention_button(fake_core, make_chat) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    assert isinstance(composer, PaneFrame) and composer.radius == SHAPE.radius_input + 2
    assert composer.fill_role == "window_base"
    assert not hasattr(composer, "mention_button")
    assert composer.send_button is button and composer.stop_button is button
    assert isinstance(button, ActionButton) and isinstance(button, QToolButton)
    assert button.property("variant") == "primary"
    assert button.width() == button.height() == SHAPE.primary_widget
    assert composer.edit.objectName() == "composerEdit" and composer.edit.property("variant") == "bare"
    assert button.mode == int(DEFAULT_THROTTLE_MODE) and button.glyph_name == "throttle_auto"
    assert button.accessibleName() == "Send (Autonomous)"
    # no @ / Send / Stop / model / mode buttons: only the action button (its long press is the ONE
    # autonomy-mode control), the + attach button, the whiteboard button and the docked profile label
    shown = {b.objectName() for b in composer.findChildren(QToolButton) if b.isVisible()}
    assert shown <= {"actionButton", "attachButton", "whiteboardButton", "profileButton"}
    assert {"actionButton", "attachButton", "whiteboardButton"} <= shown


def test_plus_and_whiteboard_buttons_are_icons_sized_like_their_neighbours(fake_core, make_chat) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    for b in (composer.attach_button, composer.whiteboard_button):
        assert b.size() == QSize(SHAPE.button_h, SHAPE.button_h)
        assert b.height() == chat.context_ring.height()
        assert b.text() == "" and not b.icon().isNull() and b.iconSize().width() == SHAPE.primary_glyph
        assert b.menu() is None
    assert chat.controls.height() == SHAPE.button_h


def test_plus_button_grants_a_read_contract_and_attaches_the_path(fake_core, make_chat, qtbot, tmp_path) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    picked = tmp_path / "data.csv"
    picked.write_text("a,b", encoding="utf-8")
    composer.pick_paths = lambda _parent: [str(picked)]
    composer.attach_button.click()
    qtbot.waitUntil(lambda: composer.chips.paths() == [str(picked)], timeout=3000)
    (contract,) = fake_core.list_access_contracts(SID)
    assert (contract.path, contract.write, contract.scope) == (str(picked), False, "session")
    composer.edit.setPlainText("summarise it")
    composer.submit()
    qtbot.waitUntil(lambda: bool(_sends(fake_core)), timeout=3000)
    assert _sends(fake_core)[-1][1] == (SID, "summarise it", (str(picked),))
    composer.pick_paths = lambda _parent: ["relative/dir"]  # refused: nothing is attached
    composer.attach_button.click()
    qtbot.waitUntil(composer.error_label.isVisible, timeout=3000)
    assert composer.chips.paths() == []


def test_path_dialog_accepts_a_selected_folder_or_files(qtbot, tmp_path) -> None:
    folder = tmp_path / "runs"
    folder.mkdir()
    (tmp_path / "a.csv").write_text("x", encoding="utf-8")
    for name in ("runs", "a.csv"):
        dialog = PathDialog()
        qtbot.addWidget(dialog)
        assert dialog.testOption(QFileDialog.Option.DontUseNativeDialog)
        assert dialog.fileMode() == QFileDialog.FileMode.ExistingFiles
        dialog.setDirectory(str(tmp_path))
        dialog.show()
        view = dialog.findChild(QListView, "listView")
        qtbot.waitUntil(lambda v=view: v.model().rowCount(v.rootIndex()) == 2, timeout=3000)
        row = next(
            view.model().index(r, 0, view.rootIndex())
            for r in range(2)
            if view.model().index(r, 0, view.rootIndex()).data() == name
        )
        qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(row).center())
        attach = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Open)
        assert attach.isEnabled() and attach.text() == "Attach"
        attach.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert [Path(p) for p in dialog.selectedFiles()] == [tmp_path / name]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("C:/data", ("C:/data", True)),
        ('"C:/My Data" read only', ("C:/My Data", False)),
        ("C:/My Data RO", ("C:/My Data", False)),
        ("C:/micro readonly", ("C:/micro", False)),
        ("C:/x --read-only", ("C:/x", False)),
        ("--ro 'C:/a b'", ("C:/a b", False)),
        ('"C:/x ro"', ("C:/x ro", True)),
        ("C:/micro", ("C:/micro", True)),
        ("  ", ("", True)),
        ("C:/x rw", ("C:/x", True)),
        ("C:/x read-write", ("C:/x", True)),
        ("C:/x write read", ("C:/x", True)),
        ("C:/x Read_Only", ("C:/x", False)),
        ("ro C:/x", ("C:/x", False)),
        ("read only C:/x", ("C:/x", False)),
        ("-rw C:/x", ("C:/x", True)),
    ],
)
def test_parse_dir_args(args, expected) -> None:
    assert parse_dir_args(args) == expected


@pytest.mark.parametrize("args", ["C:/x wo", "C:/x write-only", "C:/x write only", "--wo C:/x"])
def test_parse_dir_args_refuses_write_only(args) -> None:
    with pytest.raises(ValueError, match="Write-only"):
        parse_dir_args(args)


def test_parse_dir_args_resolves_relative_paths_and_variables(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SCIGENT_TEST_DIR", str(tmp_path))
    assert parse_dir_args("data ro", str(tmp_path)) == (str(tmp_path / "data"), False)
    assert parse_dir_args(".", str(tmp_path)) == (str(tmp_path), True)
    assert parse_dir_args("$SCIGENT_TEST_DIR/x")[0] == f"{tmp_path}/x"


def test_dir_command_restores_the_previous_dir_when_the_grant_fails(fake_core, make_chat, qtbot, tmp_path, monkeypatch) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    fake_core.set_active_dir(SID, str(first))

    def refuse(*_a, **_k):
        raise CoreError("refused")

    monkeypatch.setattr(fake_core, "grant_access_contract", refuse)
    composer.edit.setPlainText("/dir second")
    composer.submit()
    qtbot.waitUntil(composer.error_label.isVisible, timeout=3000)
    assert fake_core.get_code_dev_status(SID).active_dir == str(first)


def test_dir_command_posts_a_notice(fake_core, make_chat, qtbot, tmp_path) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    notices = []
    composer.noticePosted.connect(lambda title, body: notices.append((title, body)))
    composer.edit.setPlainText(f"/dir {tmp_path} read only")
    composer.submit()
    qtbot.waitUntil(lambda: bool(notices), timeout=3000)
    assert notices == [("Active directory", f"{tmp_path} (read only)")]


def test_dir_command_sets_the_active_dir_and_grants_it(fake_core, make_chat, qtbot, tmp_path) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    folder = tmp_path / "my data"
    folder.mkdir()
    composer.edit.setPlainText(f'/dir "{folder}"')
    composer.submit()
    qtbot.waitUntil(lambda: bool(fake_core.list_access_contracts(SID)), timeout=3000)
    assert fake_core.get_code_dev_status(SID).active_dir == str(folder)
    (contract,) = fake_core.list_access_contracts(SID)
    assert (contract.path, contract.write) == (str(folder), True)
    assert _sends(fake_core) == [] and composer.edit.toPlainText() == ""
    composer.edit.setPlainText(f"/dir {folder} read only")
    composer.submit()
    qtbot.waitUntil(lambda: not fake_core.list_access_contracts(SID)[0].write, timeout=3000)
    assert not composer.error_label.isVisible()


def test_dir_command_errors_go_back_into_the_draft(fake_core, make_chat, qtbot, tmp_path) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    composer.edit.setPlainText(f"/dir {tmp_path / 'missing'}")
    composer.submit()
    qtbot.waitUntil(composer.error_label.isVisible, timeout=3000)
    assert "does not exist" in composer.error_label.text()
    assert composer.edit.toPlainText().startswith("/dir ")
    composer.pick_folder = lambda _parent, _start: ""
    composer.edit.setPlainText("/dir")
    composer.submit()
    assert composer.edit.toPlainText() == "/dir" and fake_core.list_access_contracts(SID) == []


@pytest.mark.parametrize(("args", "write"), [("", True), (" ro", False), (" read only", False)])
def test_dir_without_a_path_opens_the_folder_browser(fake_core, make_chat, qtbot, tmp_path, args, write) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    folder = tmp_path / "picked dir"
    folder.mkdir()
    starts: list[str] = []
    composer.pick_folder = lambda _parent, start: starts.append(start) or str(folder)
    composer.edit.setPlainText(f"/dir{args}")
    composer.submit()
    qtbot.waitUntil(lambda: bool(fake_core.list_access_contracts(SID)), timeout=3000)
    contract = fake_core.list_access_contracts(SID)[0]
    assert (contract.path, contract.write) == (str(folder), write) and len(starts) == 1


def test_empty_composer_is_dimmed_but_enabled_and_click_is_a_noop(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    assert composer.edit.toPlainText() == ""
    assert button.dimmed and button.isEnabled()  # a disabled button could not be long-pressed
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    qtbot.wait(50)
    assert _sends(fake_core) == []
    composer.edit.setPlainText("hello")
    assert not button.dimmed and button.isEnabled()
    composer.edit.clear()
    assert button.dimmed


def test_short_click_sends(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    composer.edit.setPlainText("Compare lactate please")
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: ("send_message", (SID, "Compare lactate please", ())) in fake_core.calls, timeout=3000)


def test_long_press_opens_the_picker_and_does_not_send(fake_core, make_chat, qtbot, monkeypatch) -> None:
    monkeypatch.setenv("SCIGENT_QT_REDUCE_MOTION", "0")  # animations on: the progress ring runs
    chat, composer, button = _ready(make_chat, fake_core)
    composer.edit.setPlainText("do not send me")
    QTest.mousePress(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, button.rect().center())
    qtbot.wait(LONG_PRESS_MS // 2)
    assert button._ring.state() == button._ring.State.Running  # noqa: SLF001 - the progress feedback
    qtbot.wait(LONG_PRESS_MS // 2 + 50)  # 500 ms in total
    picker = button.picker
    assert picker is not None and picker.isVisible()
    assert picker.labels() == ["Step-by-step", "Plan first", "Checkpoints", "Autonomous"]
    assert picker.current == button.mode
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, button.rect().center())
    qtbot.wait(50)
    assert _sends(fake_core) == [] and composer.edit.toPlainText() == "do not send me"
    picker.hide()


def test_long_press_progress_follows_the_rounded_body_counter_clockwise_from_top_centre() -> None:
    """The hold feedback traces the button's own rounded rectangle (not a circle), counter-clockwise from 12 o'clock."""
    rect = QRectF(0, 0, 40, 30)
    r = SHAPE.radius_primary
    outline = outline_path(rect, r)
    assert outline.pointAtPercent(0.0) == QPointF(20, 0)  # starts at the top centre
    # the full outline is the rounded rect: corners are cut, edge midpoints are on the rect
    assert outline.contains(QPointF(20, 15)) and not outline.contains(QPointF(0.5, 0.5))
    assert outline.contains(QPointF(1, 15)) and outline.contains(QPointF(39, 15))
    # a quarter of the way along (by length) the stroke is on the LEFT side: counter-clockwise
    quarter = progress_path(rect, r, 0.25)
    end = quarter.currentPosition()
    assert end.x() < 10 and end.y() > 0
    # partial strokes grow monotonically and stay on the outline
    assert progress_path(rect, r, 0.1).length() < quarter.length() < progress_path(rect, r, 0.6).length()
    assert abs(progress_path(rect, r, 1.0).length() - outline.length()) < 1e-6
    for t in (0.1, 0.3, 0.55, 0.8, 0.95):
        pt = progress_path(rect, r, t).currentPosition()
        on_edge = min(abs(pt.x() - 0), abs(pt.x() - 40), abs(pt.y() - 0), abs(pt.y() - 30))
        assert on_edge < 0.5 or (r > 0 and not rect.adjusted(r, r, -r, -r).contains(pt))


def test_progress_stroke_paints_without_error_mid_hold(fake_core, make_chat, qtbot, monkeypatch) -> None:
    monkeypatch.setenv("SCIGENT_QT_REDUCE_MOTION", "0")
    chat, composer, button = _ready(make_chat, fake_core)
    for value in (0.5, 0.99, 1.0):
        button._progress = value  # noqa: SLF001 - a hold in progress, painted
        assert not button.grab().isNull()
    button._progress = 0.0  # noqa: SLF001


def test_no_progress_ring_with_reduced_motion(fake_core, make_chat, qtbot, monkeypatch) -> None:
    monkeypatch.setenv("SCIGENT_QT_REDUCE_MOTION", "1")
    chat, composer, button = _ready(make_chat, fake_core)
    QTest.mousePress(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, button.rect().center())
    qtbot.wait(LONG_PRESS_MS // 2)
    assert button._ring.state() != button._ring.State.Running  # noqa: SLF001
    qtbot.waitUntil(lambda: button.picker is not None and button.picker.isVisible(), timeout=2000)
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, button.rect().center())
    button.picker.hide()


def test_press_drag_release_over_a_row_selects_it(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    QTest.mousePress(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, button.rect().center())
    qtbot.waitUntil(lambda: button.picker is not None and button.picker.isVisible(), timeout=2000)
    picker = button.picker
    assert picker.armed
    QTest.mouseRelease(picker, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, picker.row_rect(0).center())
    qtbot.waitUntil(lambda: ("set_throttle_mode", (SID, 0)) in fake_core.calls, timeout=3000)
    assert not picker.isVisible()
    assert button.mode == 0 and button.glyph_name == "throttle_step"
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, button.rect().center())
    assert _sends(fake_core) == []


def test_right_click_menu_key_and_shortcut_open_the_picker(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)

    def opened_by(action) -> None:  # noqa: ANN001
        if button.picker is not None:
            button.picker.hide()
        action()
        qtbot.waitUntil(lambda: button.picker is not None and button.picker.isVisible(), timeout=2000)

    center = button.rect().center()
    opened_by(
        lambda: QApplication.sendEvent(
            button, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, center, button.mapToGlobal(center))
        )
    )
    opened_by(lambda: qtbot.keyClick(button, Qt.Key.Key_Menu))
    chat.activateWindow()
    composer.edit.setFocus()
    qtbot.waitUntil(composer.edit.hasFocus, timeout=2000)
    opened_by(
        lambda: qtbot.keyClick(
            composer.edit, Qt.Key.Key_M, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        )
    )
    assert composer.mode_shortcut.key().toString() == "Ctrl+Shift+M"
    opened_by(composer.open_mode_picker)
    button.picker.hide()


def test_choosing_a_mode_stores_it_and_changes_the_glyph(fake_core, make_chat, qtbot, hub) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    picker = button.open_picker()
    qtbot.keyClick(picker, Qt.Key.Key_Up)  # keyboard: Up/Down move, Enter chooses
    assert picker.highlighted == int(ThrottleMode.CHECKPOINTS)
    qtbot.keyClick(picker, Qt.Key.Key_2)  # 1-4 choose directly
    assert not picker.isVisible()
    assert button.mode == 1 and button.glyph_name == "throttle_plan"  # optimistic
    assert button.accessibleName() == "Send (Plan first)"
    qtbot.waitUntil(lambda: ("set_throttle_mode", (SID, 1)) in fake_core.calls, timeout=3000)
    assert fake_core.get_throttle_mode(SID) is ThrottleMode.PLAN_FIRST
    # four distinct glyphs, one per mode
    names = set()
    for mode in ThrottleMode:
        button.set_mode(int(mode))
        names.add(button.glyph_name)
    assert names == {"throttle_step", "throttle_plan", "throttle_checkpoint", "throttle_auto"}
    # the mode is per session and fetched on switch
    hub.set_active_session("sess_lactate")
    qtbot.waitUntil(lambda: composer.session_id == "sess_lactate", timeout=2000)
    qtbot.waitUntil(lambda: button.mode == int(DEFAULT_THROTTLE_MODE), timeout=2000)
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: button.mode == 1 and button.glyph_name == "throttle_plan", timeout=3000)


def test_a_failed_mode_change_reverts(fake_core, make_chat, qtbot, monkeypatch) -> None:
    chat, composer, button = _ready(make_chat, fake_core)

    def refuse(_sid, _mode):  # noqa: ANN001, ANN202
        raise CoreError("mode store offline")

    monkeypatch.setattr(fake_core, "set_throttle_mode", refuse)
    picker = button.open_picker()
    picker.choose(0)
    assert button.glyph_name == "throttle_step"  # optimistic
    qtbot.waitUntil(lambda: button.glyph_name == "throttle_auto", timeout=3000)
    assert composer.error_label.isVisible() and "mode store offline" in composer.error_label.text()


def test_busy_shows_stop_and_click_or_escape_interrupts(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    composer.set_busy(True)
    assert button.state == "busy" and button.glyph_name == "stop" and not button.dimmed
    assert button.accessibleName() == "Stop (Autonomous)"
    with qtbot.waitSignal(composer.interruptRequested, timeout=2000):
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    composer.edit.setFocus()
    with qtbot.waitSignal(composer.interruptRequested, timeout=2000):
        qtbot.keyClick(composer.edit, Qt.Key.Key_Escape)
    composer.set_busy(False)
    assert button.state == "idle" and button.glyph_name == "throttle_auto"
    assert _sends(fake_core) == []


def test_grow_cap_holds_at_40_percent_of_a_short_reference(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core, size=(700, 450))
    small = composer.edit.height()
    composer.edit.setPlainText("\n".join(f"line {i}" for i in range(30)))
    qtbot.waitUntil(
        lambda: composer.height() > composer.minimumHeight() and composer.edit.height() > small, timeout=2000
    )
    qtbot.wait(20)
    capped = composer.edit.height()
    assert composer.height() <= MAX_HEIGHT_FRACTION * chat.height() + 1
    assert capped < composer.edit._height_for(10)  # noqa: SLF001 - the 40 % cap binds before 10 lines
    assert composer.edit.verticalScrollBar().maximum() > 0  # above the cap the edit scrolls
    # a taller reference lifts the cap up to the 10-line limit
    chat.resize(700, 1100)
    qtbot.waitUntil(lambda: composer.edit.height() > capped, timeout=2000)
    qtbot.wait(20)
    assert composer.edit.height() == composer.edit.max_height() == composer.edit._height_for(10)  # noqa: SLF001
    assert composer.height() <= MAX_HEIGHT_FRACTION * chat.height() + 1
    # never under one line, even on a tiny reference
    chat.resize(700, 120)
    qtbot.wait(20)
    assert composer.edit.height() >= composer.edit._height_for(MIN_LINES)  # noqa: SLF001


def test_empty_composer_is_one_line_and_grows_upward_line_by_line(fake_core, make_chat, qtbot) -> None:
    """Throttling plan §7: 1 line when empty, then one line per line typed (Shift+Enter), up to the cap."""
    chat, composer, button = _ready(make_chat, fake_core, size=(700, 1100))
    edit = composer.edit
    assert MIN_LINES == 1
    assert edit.height() == edit._height_for(1)  # noqa: SLF001
    edit.setFocus()
    qtbot.keyClicks(edit, "first")
    top_before = composer.mapTo(chat, QPoint(0, 0)).y()
    qtbot.keyClick(edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)  # newline, not send
    qtbot.keyClicks(edit, "second")
    qtbot.waitUntil(lambda: edit.height() == edit._height_for(2), timeout=2000)  # noqa: SLF001
    assert edit.toPlainText() == "first\nsecond" and _sends(fake_core) == []
    qtbot.waitUntil(lambda: composer.mapTo(chat, QPoint(0, 0)).y() < top_before, timeout=2000)  # grew upward
    assert edit.verticalScrollBar().maximum() == 0  # under the cap: no scrolling
    qtbot.keyClick(edit, Qt.Key.Key_Return)  # Enter sends
    qtbot.waitUntil(lambda: _sends(fake_core) != [], timeout=3000)
    assert _sends(fake_core)[0][0] == "send_message" and _sends(fake_core)[0][1][1] == "first\nsecond"
    qtbot.waitUntil(lambda: edit.height() == edit._height_for(1), timeout=2000)  # noqa: SLF001 - back to 1 line


def test_transcript_stays_bottom_anchored_while_the_composer_grows(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_lactate", size=(700, 600))
    view = chat.transcript
    sb = view.verticalScrollBar()
    qtbot.waitUntil(lambda: sb.maximum() > 0 and sb.value() == sb.maximum(), timeout=3000)
    before = chat.composer.height()
    chat.composer.edit.setPlainText("\n".join(f"line {i}" for i in range(8)))
    qtbot.waitUntil(lambda: chat.composer.height() > before, timeout=2000)
    qtbot.waitUntil(lambda: sb.value() == sb.maximum(), timeout=2000)
    assert view.stuck_to_bottom


def test_typing_at_still_opens_mentions_including_ledger_refs(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core, "sess_lactate")
    composer.edit.setFocus()
    qtbot.keyClicks(composer.edit, "see @")
    qtbot.waitUntil(lambda: composer.popup.isVisible() and composer.popup.kind == "mention", timeout=3000)
    composer.hide_popup()
    token = composer.insert_ledger_ref("abc123")
    assert token == "@ledger:abc123" and "@ledger:abc123" in composer.edit.toPlainText()


def test_composer_accessory_docks_left_of_the_action_button(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core, "sess_lactate")
    qtbot.waitUntil(chat.controls.isVisible, timeout=3000)
    label = chat.controls.button
    left = label.mapTo(composer, QPoint(0, 0))
    right = button.mapTo(composer, QPoint(0, 0))
    assert left.x() < right.x()
    assert abs((left.y() + label.height() / 2) - (right.y() + button.height() / 2)) <= SHAPE.space_sm
    assert left.y() > composer.edit.mapTo(composer, QPoint(0, 0)).y()  # the row is under the edit


def test_composer_type_is_still_importable_from_the_view(fake_core, make_chat) -> None:
    chat = make_chat(fake_core, SID)
    assert isinstance(chat.composer, Composer) and chat.controls is not None and chat.transcript is not None


def test_progress_trace_has_a_track_and_a_clear_gap_from_the_body(fake_core, make_chat, qtbot, monkeypatch) -> None:
    """Review G: the trace must not read as the accent body's blurred edge: the drawn part is accent, the
    rest of the outline is a faint hairline track, and a clear pixel separates the stroke from the body."""
    from scigent.platforms.qt.rendering.theme import accent_color

    monkeypatch.setenv("SCIGENT_QT_REDUCE_MOTION", "0")
    chat, composer, button = _ready(make_chat, fake_core)
    accent = accent_color()

    def near(c, ref, tol: int = 60) -> bool:
        return abs(c.red() - ref.red()) + abs(c.green() - ref.green()) + abs(c.blue() - ref.blue()) <= tol

    button.clearFocus()  # no keyboard focus ring in the margin: only the trace is measured
    rest = button.grab().toImage()  # no hold: the baseline
    button._progress = 0.6  # noqa: SLF001 - half the outline drawn: top centre -> left -> bottom centre
    img = button.grab().toImage()
    button._progress = 0.0  # noqa: SLF001
    dpr = img.devicePixelRatio()
    margin = (button.width() - SHAPE.primary_size) / 2
    y = int(button.height() / 2 * dpr)

    def px(image, x: float):
        return image.pixelColor(int(x * dpr), y)

    assert near(px(img, 1), accent)  # the traced half (counter-clockwise: left side first)
    right = button.width() - 1.5
    assert px(img, right) != px(rest, right)  # the not-yet-traced half shows the track ...
    assert not near(px(img, right), accent) or px(img, right).alphaF() < 0.5  # ... which is faint, not accent
    gap = margin - 0.6
    assert px(img, gap) == px(rest, gap)  # a clear pixel between the stroke and the accent body


# ------------------------------------------------------------------------------- review fixes
def _gate_first_send(core, monkeypatch, *, fail: bool = False):
    """Hold the FIRST send_message on a worker thread until the returned event is set (then answer, or raise)."""
    import threading

    gate = threading.Event()
    original = core.send_message
    calls: list[str] = []

    def send(session_id, text, **kw):
        calls.append(text)
        if len(calls) == 1:
            assert gate.wait(10)
            if fail:
                raise CoreError("the core went away")
        return original(session_id, text, **kw)

    monkeypatch.setattr(core, "send_message", send)
    return gate, calls


def test_mouse_send_returns_focus_to_the_edit(fake_core, make_chat, qtbot) -> None:
    chat, composer, button = _ready(make_chat, fake_core)
    chat.activateWindow()
    composer.edit.setPlainText("hello")
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(_sends(fake_core)) == 1, timeout=3000)
    assert QApplication.focusWidget() is composer.edit  # the next message can be typed at once


def test_enter_while_a_send_is_in_flight_is_held_and_sent_in_order(fake_core, make_chat, qtbot, monkeypatch) -> None:
    """Never silently dropped: the held message leaves the edit, is listed as queued, and is sent next."""
    chat, composer, button = _ready(make_chat, fake_core)
    gate, calls = _gate_first_send(fake_core, monkeypatch)
    composer.edit.setPlainText("first")
    composer.submit()
    qtbot.waitUntil(lambda: calls == ["first"], timeout=3000)
    assert composer._sending  # noqa: SLF001 - the in-flight window the old code dropped input in
    composer.edit.setPlainText("second")
    assert not button.dimmed  # there is something to send: the button does not look refused
    qtbot.keyClick(composer.edit, Qt.Key.Key_Return)
    assert composer.edit.toPlainText() == ""
    assert composer.queued_label.isVisible() and "second" in composer.queued_label.text()
    assert calls == ["first"]  # held until the first call returns
    gate.set()
    qtbot.waitUntil(lambda: calls == ["first", "second"], timeout=5000)
    qtbot.waitUntil(lambda: not composer._sending, timeout=5000)  # noqa: SLF001


def test_a_failed_send_restores_the_messages_held_behind_it(fake_core, make_chat, qtbot, monkeypatch) -> None:
    chat, composer, _button = _ready(make_chat, fake_core)
    gate, calls = _gate_first_send(fake_core, monkeypatch, fail=True)
    composer.edit.setPlainText("first")
    composer.submit()
    qtbot.waitUntil(lambda: calls == ["first"], timeout=3000)
    composer.edit.setPlainText("second")
    composer.submit()
    composer.edit.setPlainText("typing a third")
    gate.set()
    qtbot.waitUntil(composer.error_label.isVisible, timeout=5000)
    assert calls == ["first"]  # nothing held is sent after a failure (order would break)
    # back in the draft in the order they were sent, before what was typed meanwhile (nothing lost)
    assert composer.edit.toPlainText() == "first\n\nsecond\n\ntyping a third"
    assert not composer.queued_label.isVisible()
