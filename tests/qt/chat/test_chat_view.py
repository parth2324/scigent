"""ChatView end-to-end against FakeCore (offscreen): transcript, streaming, composer, controls."""

from __future__ import annotations

import dataclasses

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QGuiApplication, QTextFormat
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.model import ROW_ROLE
from scigent.platforms.qt.chat.transcript import TranscriptView
from scigent.platforms.qt.contracts import (
    AssistantText,
    ImageItem,
    Notification,
    SystemNotice,
    Thinking,
    ToolCall,
    UserText,
)
from scigent.platforms.qt.fake_core import REPLY_MARKDOWN


def _row_point(view: TranscriptView, item_id: str, rect_attr: str) -> QPoint:
    idx = view.model_.index_for_id(item_id)
    assert idx.isValid(), item_id
    view.scrollTo(idx)
    QApplication.processEvents()
    lay = view.renderer.layout(idx.data(ROW_ROLE), view.delegate_.content_width())
    target = getattr(lay, rect_attr)
    if isinstance(target, list):
        target = target[0][0] if isinstance(target[0], tuple) else target[0].rect()
    return view.visualRect(idx).topLeft() + target.center().toPoint()


def _ids_of(view: TranscriptView, cls: type) -> list[str]:
    return [r.key for r in view.model_.rows() if isinstance(r.item, cls)]


def test_seeded_session_renders_every_item_kind(fake_core, make_chat, shot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    model = chat.transcript.model_
    kinds = [type(r.item).__name__ for r in model.rows()]
    # 7 seeded items; the ToolResult is folded into its ToolCall row
    assert kinds == ["UserText", "Thinking", "ToolCall", "AssistantText", "ImageItem", "SystemNotice"]
    assert model.rows()[2].result is not None
    assert chat.transcript.stuck_to_bottom
    sb = chat.transcript.verticalScrollBar()
    assert sb.value() == sb.maximum()
    shot(chat, "chat_seeded_bottom")
    sb.setValue(0)
    QApplication.processEvents()
    shot(chat, "chat_seeded_top")


def test_code_blocks_are_highlighted_and_copyable(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    (aid,) = _ids_of(view, AssistantText)
    row = view.model_.row_for_id(aid)
    lay = view.renderer.layout(row, view.delegate_.content_width())
    assert len(lay.code_buttons) == 1
    rect, code = lay.code_buttons[0]
    assert code.startswith("def logistic(") and "capacity /" in code
    # Pygments colours are present in the code block (rendering-module code box, or an md4c fence
    # coloured in place by the chat renderer)
    doc = lay.docs[0].doc
    cb = lay.docs[0].code_blocks[0]
    if cb.table is not None:
        cell = cb.table.cellAt(0, 0)
        block, last = cell.firstCursorPosition().block(), cell.lastCursorPosition().block()
    else:
        block, last = doc.findBlockByNumber(cb.first), doc.findBlockByNumber(cb.last)
    coloured = False
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            coloured |= it.fragment().charFormat().hasProperty(QTextFormat.Property.ForegroundBrush)
            it += 1
        if block == last:
            break
        block = block.next()
    assert coloured
    pos = _row_point(view, aid, "code_buttons")
    qtbot.mouseMove(view.viewport(), pos)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert QGuiApplication.clipboard().text() == code
    assert view.renderer.copied == (aid, code)


def _copy_state(view: TranscriptView, item_id: str, hover: QPointF | None) -> str:
    lay = view.renderer.layout(view.model_.row_for_id(item_id), view.delegate_.content_width())
    return view.renderer.copy_icon_state(lay, 0, hover)


def _diff(a, b, rect) -> int:
    r = rect.toAlignedRect()
    return sum(
        1
        for x in range(r.left(), r.right())
        for y in range(r.top(), r.bottom())
        if a.pixelColor(x, y) != b.pixelColor(x, y)
    )


def test_copy_icon_is_borderless_and_appears_only_over_its_block(fake_core, make_chat, qtbot, shot) -> None:
    from scigent.platforms.qt.chat import render

    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    (aid,) = _ids_of(view, AssistantText)
    lay = view.renderer.layout(view.model_.row_for_id(aid), view.delegate_.content_width())
    (box, _code), area = lay.code_buttons[0], lay.code_areas[0]
    assert (box.width(), box.height()) == (render.COPY_W, render.COPY_H)
    assert area.contains(box) and abs(box.right() - (area.right() - render.COPY_INSET)) < 0.01  # top-right corner
    outside = QPointF(area.left() + 4, area.top() - 6)
    assert not area.contains(outside)
    assert _copy_state(view, aid, None) == "hidden"
    assert _copy_state(view, aid, outside) == "hidden"  # elsewhere in the row: still calm
    assert _copy_state(view, aid, area.center()) == "shown"
    assert _copy_state(view, aid, box.center()) == "hot"

    idx = view.model_.index_for_id(aid)
    view.scrollTo(idx)
    QApplication.processEvents()
    top = view.visualRect(idx).topLeft()
    vp_box = box.translated(QPointF(top))
    view.renderer.hover = None
    rest = view.viewport().grab().toImage()
    qtbot.mouseMove(view.viewport(), (area.center() + QPointF(top)).toPoint())
    shown = view.viewport().grab().toImage()
    assert _diff(rest, shown, vp_box) > 0  # the glyph appears over the block
    # borderless: nothing changes on the icon box's edges (no frame, no fill) unless the pointer is on it
    ring = [vp_box.adjusted(0, 0, -(vp_box.width() - 1), 0), vp_box.adjusted(0, 0, 0, -(vp_box.height() - 1))]
    assert all(_diff(rest, shown, r) == 0 for r in ring)
    # the icon sits inside the painted box: the block background continues just right of it
    cy = int(vp_box.center().y())
    assert rest.pixelColor(int(vp_box.right()) + 1, cy) == rest.pixelColor(int(vp_box.left()) - 2, cy)
    assert _diff(rest, shown, area.translated(QPointF(top)).adjusted(0, vp_box.height() + 8, 0, 0)) == 0
    shot(chat, "chat_copy_icon_hover")
    pos = vp_box.center().toPoint()
    qtbot.mouseMove(view.viewport(), pos)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert _copy_state(view, aid, None) == "copied"  # the check stays even after the pointer leaves
    shot(chat, "chat_copy_icon_copied")
    view._clear_copied()  # noqa: SLF001 - the 1.4 s timer's slot
    assert _copy_state(view, aid, None) == "hidden"


def test_copy_icon_is_keyboard_reachable(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    (aid,) = _ids_of(view, AssistantText)
    code = view.renderer.layout(view.model_.row_for_id(aid), view.delegate_.content_width()).code_buttons[0][1]
    view.setFocus()
    view.setCurrentIndex(view.model_.index_for_id(aid))
    QGuiApplication.clipboard().setText("")
    qtbot.keyClick(view, Qt.Key.Key_Tab)
    assert view.renderer.focus_copy == (aid, 0)
    assert _copy_state(view, aid, None) == "focused"
    assert view.accessibleDescription() == "Copy code"
    qtbot.keyClick(view, Qt.Key.Key_Return)
    assert QGuiApplication.clipboard().text() == code
    assert view.renderer.copied == (aid, code)
    qtbot.keyClick(view, Qt.Key.Key_Tab)  # past the last icon: focus leaves the view as usual
    assert view.renderer.focus_copy is None
    view.setFocus()
    view.setCurrentIndex(view.model_.index_for_id(aid))
    QGuiApplication.clipboard().setText("")
    qtbot.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert QGuiApplication.clipboard().text() == code


def test_tool_input_and_output_blocks_carry_copy_icons(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    (call_id,) = _ids_of(view, ToolCall)
    view.model_.toggle_expanded(call_id)
    lay = view.renderer.layout(view.model_.row_for_id(call_id), view.delegate_.content_width())
    assert len(lay.code_buttons) == len(lay.code_areas) == 2
    for (box, _code), area in zip(lay.code_buttons, lay.code_areas, strict=True):
        assert area.contains(box)


def test_empty_transcript_has_no_watermark(fake_core, hub, qtbot) -> None:
    view = TranscriptView(fake_core, hub)
    qtbot.addWidget(view)
    view.resize(700, 500)
    view.show()
    qtbot.waitExposed(view)
    QApplication.processEvents()
    assert not hasattr(view, "watermark_paints") and not hasattr(view, "_paint_watermark")
    img = view.viewport().grab().toImage()
    bg = img.pixelColor(2, 2)
    c = img.rect().center()
    # only the hint text paints: the centre band above it stays plain background
    assert all(img.pixelColor(x, c.y() - 60) == bg for x in range(c.x() - 80, c.x() + 80))


def test_transcript_shows_its_rounded_pane_fill_not_a_square_base_block(fake_core, hub, qtbot) -> None:
    """The windows11 theme gives item views a class palette whose Base does not follow the pane; an
    opaque transcript then painted a lighter, square-cornered block inside the rounded chat pane."""
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QVBoxLayout

    from scigent.platforms.qt.panes import PaneFrame

    pane = PaneFrame(rings=False)
    qtbot.addWidget(pane)
    view = TranscriptView(fake_core, hub, pane)
    QVBoxLayout(pane).addWidget(view)
    pal = QPalette(view.palette())  # stand-in for the native item-view class palette
    pal.setColor(QPalette.ColorRole.Base, QColor("#ff00ff"))
    view.setPalette(pal)
    pane.resize(700, 500)
    pane.show()
    qtbot.waitExposed(pane)
    QApplication.processEvents()
    assert not view.autoFillBackground() and not view.viewport().autoFillBackground()
    img = pane.grab().toImage()
    corner = view.viewport().mapTo(pane, view.viewport().rect().bottomRight())
    assert img.pixelColor(corner.x() - 2, corner.y() - 2).name() == pane.fill_color().name()


def test_tool_and_thinking_rows_toggle_on_header_click(fake_core, make_chat, qtbot, shot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    (call_id,) = _ids_of(view, ToolCall)
    (think_id,) = _ids_of(view, Thinking)
    before = view.renderer.exact_height(view.model_.row_for_id(call_id), view.delegate_.content_width())
    for item_id in (call_id, think_id):
        pos = _row_point(view, item_id, "header")
        qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        assert view.model_.row_for_id(item_id).expanded
    after = view.renderer.exact_height(view.model_.row_for_id(call_id), view.delegate_.content_width())
    assert after > before + 40
    lay = view.renderer.layout(view.model_.row_for_id(call_id), view.delegate_.content_width())
    assert any("condition,o2_pct" in p.doc.toPlainText() for p in lay.docs)
    qtbot.waitUntil(lambda: view.visualRect(view.model_.index_for_id(call_id)).height() == after, timeout=3000)
    view.scrollTo(view.model_.index_for_id(think_id), TranscriptView.ScrollHint.PositionAtTop)
    QApplication.processEvents()
    shot(chat, "chat_expanded_tool_and_thinking")


def test_streamed_reply_updates_incrementally_and_sticks_to_bottom(
    fake_core_factory, make_chat, qtbot, recorder
) -> None:
    core = fake_core_factory(delay_scale=0.15)
    chat = make_chat(core, "sess_blank")
    view = chat.transcript
    builds_before = view.renderer.builds
    chat.composer.edit.setPlainText("Compare lactate please")
    qtbot.keyClick(chat.composer.edit, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: chat.status_line.isVisible() and "Working" in chat.status_line.text(), timeout=3000)
    button = chat.composer.action_button
    assert button.state == "busy" and button.glyph_name == "stop" and chat.composer.busy
    qtbot.waitUntil(
        lambda: any(isinstance(r.item, AssistantText) and r.item.text for r in view.model_.rows()), timeout=8000
    )
    qtbot.waitUntil(lambda: recorder.turn_states("sess_blank")[-1:] == ["idle"], timeout=15000)
    qtbot.waitUntil(lambda: not chat.status_line.isVisible(), timeout=3000)
    kinds = [type(r.item).__name__ for r in view.model_.rows()]
    assert kinds == ["UserText", "Thinking", "ToolCall", "AssistantText", "ImageItem"]
    (aid,) = _ids_of(view, AssistantText)
    final = view.model_.row_for_id(aid).item
    assert final.text == REPLY_MARKDOWN and not final.streaming
    deltas = [a for a in recorder.named("transcriptDelta") if a[1] == aid]
    assert len(deltas) > 3, "reply should have streamed in several batches"
    # incremental: the number of documents built is bounded by rows x renders, never the whole transcript per delta
    assert view.renderer.builds - builds_before < 5 * (len(deltas) + 10)
    sb = view.verticalScrollBar()
    qtbot.waitUntil(lambda: sb.value() == sb.maximum(), timeout=3000)
    assert view.stuck_to_bottom and not chat.composer.busy
    # the figure item resolves through the ImageStore
    (img_id,) = _ids_of(view, ImageItem)
    qtbot.waitUntil(
        lambda: view.renderer.layout(view.model_.row_for_id(img_id), view.delegate_.content_width()).image is not None,
        timeout=5000,
    )


def test_scrolled_up_user_is_not_yanked_to_bottom(fake_core, make_chat, qtbot, hub) -> None:
    chat = make_chat(fake_core, "sess_lactate", size=(700, 420))
    view = chat.transcript
    sb = view.verticalScrollBar()
    assert sb.maximum() > 200
    sb.setValue(sb.maximum() // 3)  # a "user" scroll (not programmatic)
    QApplication.processEvents()
    assert not view.stuck_to_bottom
    qtbot.waitUntil(lambda: view._jump.isVisible(), timeout=2000)  # noqa: SLF001
    anchor_idx = view.indexAt(QPoint(4, 1))
    anchor_top = view.visualRect(anchor_idx).top()
    value = sb.value()
    for i in range(5):
        hub.post(
            "transcriptItemAppended",
            "sess_lactate",
            SystemNotice(id=f"n{i}", session_id="sess_lactate", text=f"notice {i}"),
        )
    qtbot.waitUntil(lambda: view.model_.rowCount() == 11, timeout=2000)
    QApplication.processEvents()
    assert sb.value() == value
    assert view.visualRect(anchor_idx).top() == anchor_top
    view._jump.click()  # noqa: SLF001
    QApplication.processEvents()
    assert view.stuck_to_bottom and sb.value() == sb.maximum()


def test_stop_interrupts_running_turn(fake_core_factory, make_chat, qtbot, recorder) -> None:
    core = fake_core_factory(delay_scale=1.0)
    chat = make_chat(core, "sess_blank")
    chat.composer.edit.setPlainText("Compare lactate please")
    chat.composer.submit()
    button = chat.composer.action_button
    assert chat.composer.stop_button is button  # one button: busy => stop (UI_POLISH §5a.4)
    qtbot.waitUntil(lambda: button.state == "busy", timeout=3000)
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: recorder.turn_states("sess_blank")[-1:] == ["idle"], timeout=8000)
    assert "interrupting" in recorder.turn_states("sess_blank")
    notices = [r.item for r in chat.transcript.model_.rows() if isinstance(r.item, SystemNotice)]
    qtbot.waitUntil(
        lambda: any(
            r.item.kind == "interrupted" for r in chat.transcript.model_.rows() if isinstance(r.item, SystemNotice)
        ),
        timeout=3000,
    )
    assert notices is not None
    qtbot.waitUntil(lambda: button.state == "idle" and button.glyph_name.startswith("throttle_"), timeout=3000)


def test_escape_interrupts_and_message_while_running_is_queued(fake_core_factory, make_chat, qtbot, recorder) -> None:
    core = fake_core_factory(delay_scale=0.6)
    chat = make_chat(core, "sess_blank")
    chat.composer.edit.setPlainText("first message")
    chat.composer.submit()
    qtbot.waitUntil(lambda: chat.composer.busy, timeout=3000)
    chat.composer.edit.setPlainText("second message")
    # Enter while the first send_message may still be in flight: held and listed as queued, never dropped
    qtbot.keyClick(chat.composer.edit, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: chat.composer.queued_label.isVisible(), timeout=3000)
    assert "second message" in chat.composer.queued_label.text()
    assert chat.composer.edit.toPlainText() == ""
    # the core consumes the queued message once the first turn ends (here: by Esc → interrupt)
    qtbot.keyClick(chat.composer.edit, Qt.Key.Key_Escape)
    qtbot.waitUntil(
        lambda: any(
            isinstance(r.item, UserText) and r.item.text == "second message" for r in chat.transcript.model_.rows()
        ),
        timeout=10000,
    )
    qtbot.waitUntil(lambda: not chat.composer.queued_label.isVisible(), timeout=3000)
    assert ("interrupt", ("sess_blank",)) in core.calls


def test_failed_turn_shows_status(fake_core, make_chat, qtbot, shot) -> None:
    chat = make_chat(fake_core, "sess_blank")
    chat.composer.edit.setPlainText("please fail")
    chat.composer.submit()
    qtbot.waitUntil(lambda: "failed" in chat.status_line.text(), timeout=5000)
    assert any(isinstance(r.item, SystemNotice) and r.item.level == "error" for r in chat.transcript.model_.rows())
    shot(chat, "chat_failed_turn")


def test_a_question_in_plain_chat_is_answered_by_typing(fake_core, make_chat, qtbot) -> None:
    """No ask_user card any more (LEDGER_ONLY.md D2): the model asks in its reply, the user types."""
    chat = make_chat(fake_core, "sess_question")
    assert not hasattr(chat, "ask_card")
    qtbot.waitUntil(lambda: chat.transcript.model_.rowCount() >= 2, timeout=3000)
    last = chat.transcript.model_.rows()[-1].item
    assert isinstance(last, AssistantText) and "Which normalisation" in last.text
    assert chat.composer.edit.isEnabled() and "Waiting for your answer" not in chat.status_line.text()
    chat.composer.edit.setPlainText("2")
    chat.composer.submit()
    qtbot.waitUntil(lambda: any(c[0] == "send_message" and c[1][1] == "2" for c in fake_core.calls), timeout=3000)


def test_slash_menu_filters_and_runs_command(fake_core, make_chat, qtbot, shot) -> None:
    chat = make_chat(fake_core, "sess_blank")
    edit = chat.composer.edit
    qtbot.waitUntil(lambda: len(chat.composer._commands) == 3, timeout=3000)  # noqa: SLF001
    edit.setFocus()
    qtbot.keyClicks(edit, "/")
    popup = chat.composer.popup
    qtbot.waitUntil(popup.isVisible, timeout=2000)
    assert popup.labels() == ["/brainstorm", "/literature", "/plot", "/dir"]
    shot(chat, "chat_slash_menu")
    qtbot.keyClicks(edit, "pl")
    assert popup.labels() == ["/plot"]
    qtbot.keyClick(edit, Qt.Key.Key_Return)  # accept completion
    assert edit.toPlainText() == "/plot "
    assert not popup.isVisible()
    qtbot.keyClicks(edit, "results.csv")
    qtbot.keyClick(edit, Qt.Key.Key_Return)  # send
    qtbot.waitUntil(
        lambda: ("run_slash_command", ("sess_blank", "plot", "results.csv")) in fake_core.calls, timeout=3000
    )


def test_unknown_slash_is_sent_as_text(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_blank")
    qtbot.waitUntil(lambda: len(chat.composer._commands) == 3, timeout=3000)  # noqa: SLF001
    chat.composer.edit.setPlainText("/nonsense here")
    chat.composer.submit()
    qtbot.waitUntil(lambda: any(c[0] == "send_message" for c in fake_core.calls), timeout=3000)
    assert ("send_message", ("sess_blank", "/nonsense here", ())) in fake_core.calls


def test_mention_attaches_files_and_drills_into_folders(fake_core, make_chat, qtbot, shot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    edit = chat.composer.edit
    edit.setFocus()
    qtbot.keyClicks(edit, "Plot @")
    popup = chat.composer.popup
    qtbot.waitUntil(lambda: popup.isVisible() and popup.kind == "mention", timeout=3000)
    assert popup.labels()[:3] == ["analysis/", "figures/", "reports/"]
    qtbot.keyClick(edit, Qt.Key.Key_Down)  # figures/
    qtbot.keyClick(edit, Qt.Key.Key_Return)  # drill in
    assert edit.toPlainText().endswith("@figures/")
    qtbot.waitUntil(lambda: popup.isVisible() and popup.labels() == ["growth_curve.png", "pathway.svg"], timeout=3000)
    shot(chat, "chat_mention_menu")
    qtbot.keyClick(edit, Qt.Key.Key_Tab)
    assert chat.composer.chips.paths() == ["figures/growth_curve.png"]
    assert edit.toPlainText() == "Plot "
    # search mode + attach a whole folder with Tab
    qtbot.keyClicks(edit, "@analy")
    qtbot.waitUntil(lambda: popup.isVisible() and "analysis/" not in popup.labels(), timeout=3000)
    assert "fit_model.py" in popup.labels()
    qtbot.keyClick(edit, Qt.Key.Key_Return)
    assert chat.composer.chips.paths() == ["figures/growth_curve.png", "analysis/fit_model.py"]
    chat.composer.submit()
    qtbot.waitUntil(
        lambda: (
            ("send_message", ("sess_lactate", "Plot", ("figures/growth_curve.png", "analysis/fit_model.py")))
            in fake_core.calls
        ),
        timeout=3000,
    )
    assert chat.composer.chips.paths() == []


def test_rejected_send_restores_draft(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_blank")
    fake_core.send_message = lambda *_a, **_k: __import__(  # type: ignore[method-assign]
        "scigent.platforms.qt.contracts", fromlist=["SendResult"]
    ).SendResult(False, reason="This session is machine-driven.")
    chat.composer.edit.setPlainText("hello")
    chat.composer.chips.add("figures/pathway.svg")
    chat.composer.submit()
    qtbot.waitUntil(chat.composer.error_label.isVisible, timeout=3000)
    assert "machine-driven" in chat.composer.error_label.text()
    assert chat.composer.edit.toPlainText() == "hello"
    assert chat.composer.chips.paths() == ["figures/pathway.svg"]


def test_shift_enter_newline_history_and_drafts(fake_core, make_chat, qtbot, hub) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    edit = chat.composer.edit
    edit.setFocus()
    qtbot.keyClicks(edit, "line one")
    qtbot.keyClick(edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    qtbot.keyClicks(edit, "line two")
    assert edit.toPlainText() == "line one\nline two"
    tall = edit.height()
    hub.set_active_session("sess_blank")  # draft is kept per session
    qtbot.waitUntil(lambda: edit.toPlainText() == "", timeout=2000)
    hub.set_active_session("sess_lactate")
    qtbot.waitUntil(lambda: edit.toPlainText() == "line one\nline two", timeout=2000)
    assert tall > 0
    chat.composer.submit()
    qtbot.waitUntil(lambda: edit.toPlainText() == "", timeout=2000)
    qtbot.keyClick(edit, Qt.Key.Key_Up)
    assert edit.toPlainText() == "line one\nline two"


def test_runtime_controls_visible_editable_and_hidden_when_not(fake_core, make_chat, qtbot, hub, monkeypatch) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    controls = chat.controls
    qtbot.waitUntil(controls.isVisible, timeout=3000)
    assert controls.model_combo.currentText() == controls.controls.host_model
    assert controls.effort_slider.value() == controls.controls.host_effort
    target = "xhigh" if controls.effort_slider.value() != "xhigh" else "low"
    qtbot.keyClick(controls.effort_slider, Qt.Key.Key_End if target == "xhigh" else Qt.Key.Key_Home)
    qtbot.waitUntil(
        lambda: ("set_runtime_controls", ("sess_lactate", {"host_effort": target})) in fake_core.calls, timeout=3000
    )
    assert not hasattr(controls, "auto_check")  # auto mode is gone (LEDGER_ONLY.md D3)
    assert "auto" not in controls.button.text()

    original = fake_core.get_runtime_controls
    monkeypatch.setattr(
        fake_core, "get_runtime_controls", lambda sid: dataclasses.replace(original(sid), editable=False)
    )
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: controls.controls is not None and not controls.controls.editable, timeout=3000)
    assert not controls.isVisible()


def test_delegation_status_docks_right_of_the_ring_not_above_the_composer(
    fake_core, make_chat, qtbot, hub, monkeypatch
) -> None:
    from scigent.platforms.qt.delegation.model import ActivitySummary
    from scigent.platforms.qt.delegation.status_line import DelegationStatusLine

    original = fake_core.get_runtime_controls
    monkeypatch.setattr(  # the claude_code backend: no profile label, the ring (and the status) still show
        fake_core, "get_runtime_controls", lambda sid: dataclasses.replace(original(sid), editable=False)
    )
    chat = make_chat(fake_core, "sess_lactate")
    composer_y = chat.composer.y()
    line = DelegationStatusLine(animate=False)
    chat.add_status_widget(line)
    assert chat.status_widgets == [line]
    row = chat.composer._accessories
    assert row.indexOf(line) == row.indexOf(chat.context_ring) + 1  # immediately right of the ring
    assert line.text() == "0 active"  # no subagents yet: the calm grey 0, always docked
    line.set_summary(ActivitySummary(done=6, failed=1, stopped=1, worst="failed"))
    qtbot.waitUntil(lambda: line.isVisible() and chat.context_ring.isVisible(), timeout=3000)
    qtbot.waitUntil(lambda: chat.controls.controls is not None, timeout=3000)
    assert not chat.controls.isVisible()
    QApplication.processEvents()
    ring = chat.context_ring.geometry()
    assert line.parentWidget() is chat.context_ring.parentWidget()
    assert ring.right() < line.x() and abs(line.geometry().center().y() - ring.center().y()) <= 1
    assert chat.composer.y() == composer_y  # no band above the composer
    assert line.accessibleName() == "Subagents: 6 done · 1 failed · 1 stopped" and line.text() == "0 active"
    clicked: list[bool] = []
    line.activated.connect(lambda: clicked.append(True))
    line.click()
    assert clicked == [True]
    line.set_summary(ActivitySummary())
    assert line.isVisible() and line.text() == "0 active"


def test_notification_toast_switches_session(fake_core, make_chat, qtbot, hub, shot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    hub.post("notification", Notification("sess_fanout", "child_finished", "Fan-out finished — 4 ok, 1 failed"))
    qtbot.waitUntil(lambda: len(chat.toasts.toasts) == 1, timeout=2000)
    toast = chat.toasts.toasts[0]
    assert toast.isVisible() and "Fan-out finished" in toast.body.text()
    shot(chat, "chat_toast")
    qtbot.mouseClick(toast, Qt.MouseButton.LeftButton)
    assert hub.active_session_id == "sess_fanout"
    qtbot.waitUntil(lambda: chat.session_id == "sess_fanout" and not chat.toasts.toasts, timeout=2000)


def test_paging_loads_older_and_keeps_position(fake_core, make_chat, qtbot) -> None:
    sid = "sess_blank"
    items = [
        UserText(id=f"msg_p{i:03d}", session_id=sid, text=f"Older message number {i}")
        if i % 2 == 0
        else AssistantText(id=f"msg_p{i:03d}", session_id=sid, text=f"Reply **{i}** with some text to wrap. " * 3)
        for i in range(130)
    ]
    with fake_core._lock:  # noqa: SLF001 - seeding a long transcript
        fake_core._items[sid] = list(items)  # noqa: SLF001
    chat = make_chat(fake_core, sid, size=(800, 500))
    view = chat.transcript
    assert view.model_.rowCount() == 50 and view.has_more_older
    sb = view.verticalScrollBar()
    sb.setValue(sb.maximum() // 2)
    QApplication.processEvents()
    # The top pixel may fall in the spacing between two rows: probe down to the first row-covered pixel.
    y = next(y for y in range(1, 60) if view.indexAt(QPoint(4, y)).isValid())
    anchor = view.indexAt(QPoint(4, y)).data(ROW_ROLE).key
    assert view.load_older()
    qtbot.waitUntil(lambda: view.model_.rowCount() == 100, timeout=3000)
    QApplication.processEvents()
    assert view.indexAt(QPoint(4, y)).data(ROW_ROLE).key == anchor
    # scrolling to the very top pages the rest in automatically
    for _ in range(20):
        sb.setValue(0)
        QApplication.processEvents()
        if view.model_.rowCount() == 130:
            break
        qtbot.wait(50)
    assert view.model_.rowCount() == 130 and not view.has_more_older
    assert view.model_.row_at(0).key == "msg_p000"


def test_transcript_reset_and_unknown_session(fake_core, make_chat, qtbot, hub) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    hub.post("transcriptReset", "sess_lactate")
    qtbot.waitUntil(lambda: chat.transcript.loading is False and chat.transcript.model_.rowCount() == 6, timeout=3000)
    hub.set_active_session("sess_does_not_exist")
    qtbot.waitUntil(lambda: chat.transcript._error is not None, timeout=3000)  # noqa: SLF001
    assert chat.toasts.toasts  # load failure surfaced
    hub.set_active_session("")
    assert not chat.composer.isEnabled()


def test_figure_click_opens_lightbox(fake_core, make_chat, qtbot, shot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    view.lightbox_enabled = True
    (img_id,) = _ids_of(view, ImageItem)
    qtbot.waitUntil(
        lambda: view.renderer.layout(view.model_.row_for_id(img_id), view.delegate_.content_width()).image is not None,
        timeout=5000,
    )
    QApplication.processEvents()
    with qtbot.waitSignal(view.imageActivated, timeout=2000) as blocker:
        qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=_row_point(view, img_id, "image_rect"))
    assert blocker.args[:2] == ["sess_lactate", "figures/pathway.svg"]
    box = view._lightbox  # noqa: SLF001
    assert box is not None
    qtbot.waitUntil(lambda: not box.image.isNull(), timeout=5000)
    shot(box, "chat_lightbox")
    box.close()


def test_markdown_link_to_workspace_requests_open_file(fake_core, make_chat, qtbot, hub) -> None:
    chat = make_chat(fake_core, "sess_blank")
    hub.post(
        "transcriptItemAppended",
        "sess_blank",
        AssistantText(id="link1", session_id="sess_blank", text="See [the script](analysis/fit_model.py) for details."),
    )
    qtbot.waitUntil(lambda: chat.transcript.model_.rowCount() == 1, timeout=2000)
    view = chat.transcript
    row = view.model_.row_for_id("link1")
    lay = view.renderer.layout(row, view.delegate_.content_width())
    part = lay.docs[0]
    dl = part.doc.documentLayout()
    size = part.doc.size()
    target = next(
        (
            QPointF(x, y)
            for y in range(2, int(size.height()), 3)
            for x in range(0, int(size.width()), 3)
            if dl.anchorAt(QPointF(x, y))
        ),
        None,
    )
    assert target is not None
    pos = view.visualRect(view.model_.index_for_id("link1")).topLeft() + (part.origin + target).toPoint()
    with qtbot.waitSignal(hub.openFileRequested, timeout=2000) as blocker:
        qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert blocker.args == ["sess_blank", "analysis/fit_model.py"]


def test_press_on_text_opens_selectable_overlay(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, "sess_lactate")
    view = chat.transcript
    (uid,) = [r.key for r in view.model_.rows() if isinstance(r.item, UserText)]
    view.scrollToTop()
    QApplication.processEvents()
    pos = _row_point(view, uid, "docs")
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    overlay = view.selection_overlay
    assert overlay is not None and overlay.isVisible()
    assert overlay.toPlainText().startswith("Compare lactate")
    overlay.selectAll()
    assert overlay.textCursor().selectedText().startswith("Compare lactate")
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    qtbot.keyClick(overlay, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: view.selection_overlay is None, timeout=2000)


def test_child_transcript_view_is_reusable(fake_core, qtbot, hub) -> None:
    child_id = fake_core.list_children("sess_fanout")[0].id
    view = TranscriptView(fake_core, hub, child=True)
    view.resize(600, 400)
    view.show()
    view.set_session(child_id)
    qtbot.waitUntil(lambda: not view.loading and view.model_.rowCount() > 0, timeout=3000)
    assert all(r.item.session_id == child_id for r in view.model_.rows())
    view.close()


def test_dark_scheme_rerenders(fake_core, make_chat, qtbot, shot) -> None:
    # The offscreen platform ignores styleHints().setColorScheme (it stays Unknown), so the scheme is
    # passed explicitly: apply_color_scheme then installs the dark palette -> PaletteChange -> re-render.
    from scigent.platforms.qt import app as qt_app

    chat = make_chat(fake_core, "sess_lactate")
    serial = chat.transcript.renderer.theme.serial
    try:
        qt_app.apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Dark)
        qtbot.waitUntil(lambda: chat.transcript.renderer.theme.serial > serial, timeout=3000)
        assert chat.transcript.renderer.theme.dark
        QApplication.processEvents()
        shot(chat, "chat_dark")
    finally:
        qt_app.apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)
        QApplication.processEvents()


def test_wide_chat_is_a_centred_capped_column_with_the_composer_aligned(fake_core, make_chat, qtbot) -> None:
    """User item 3: a very wide chat caps its readable width at SHAPE.chat_column; the extra width is equal
    side padding, the composer sits in the same column, and the wheel over the padding still scrolls."""
    from PySide6.QtCore import QPointF as _P
    from PySide6.QtGui import QWheelEvent

    from scigent.platforms.qt.rendering.theme import SHAPE

    chat = make_chat(fake_core, "sess_lactate", size=(2000, 360))  # short: the transcript scrolls
    QApplication.processEvents()
    view = chat.transcript
    sb = view.verticalScrollBar()
    assert sb.maximum() > sb.minimum()
    pad = (2000 - SHAPE.chat_column) // 2
    assert view.column_pad == pad
    assert view.viewportMargins().left() == pad
    vp = view.viewport().geometry()
    assert vp.left() == pad
    assert vp.width() == SHAPE.chat_column  # the scroll bar eats the right padding: the column does not move
    composer_left = chat.composer.mapTo(chat, QPoint(0, 0)).x()
    assert composer_left == pad + chat._side  # noqa: SLF001 - the same inset as at normal widths
    assert abs((composer_left + chat.composer.width() / 2) - 1000) <= 1  # centred in the view
    assert chat.composer.width() == SHAPE.chat_column - 2 * chat._side  # noqa: SLF001
    # the composer's edges line up with the transcript rows (their MARGIN_X inset inside the column)
    from scigent.platforms.qt.chat.render import MARGIN_X

    assert composer_left == vp.left() + MARGIN_X
    assert composer_left + chat.composer.width() == vp.left() + vp.width() - MARGIN_X

    sb.setValue(sb.maximum())
    before = sb.value()
    pos = _P(10, 40)  # in the left padding, outside the viewport
    wheel = QWheelEvent(
        pos,
        view.mapToGlobal(pos),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(view, wheel)
    assert sb.value() < before

    chat.resize(SHAPE.chat_column - 20, 360)  # narrow again: no padding
    QApplication.processEvents()
    assert view.column_pad == 0 and view.viewportMargins().left() == 0
    assert chat.composer.mapTo(chat, QPoint(0, 0)).x() == chat._side  # noqa: SLF001


def test_composer_and_transcript_have_accessible_names(fake_core, make_chat) -> None:
    chat = make_chat(fake_core)
    assert chat.composer.edit.accessibleName() == "Message"
    assert chat.transcript.accessibleName() == "Conversation"
