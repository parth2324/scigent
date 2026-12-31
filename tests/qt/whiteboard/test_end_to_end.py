"""The whiteboard end to end in ChatView against FakeCore: draw, move, the timed push, the save and a reload."""

from __future__ import annotations

from qt.whiteboard.input_support import drag
from scigent.platforms.qt.chat.view import ChatView
from scigent.platforms.qt.workers import wait_for_pool
from scigent.whiteboard import render
from scigent.whiteboard.model_view import View, format_view

SID = "sess_blank"
WAIT_MS = 5000


def _chat(fake_core, hub, qtbot) -> ChatView:
    view = ChatView(fake_core, hub)
    qtbot.addWidget(view)
    view.resize(1000, 700)
    view.show()
    qtbot.waitExposed(view)
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: view.whiteboard.canvas.board() is not None, timeout=WAIT_MS)
    return view


def test_draw_move_push_and_reload(fake_core, hub, qtbot) -> None:
    chat = _chat(fake_core, hub, qtbot)
    pane = chat.whiteboard
    pane.save_timer.setInterval(10)
    chat.composer.whiteboard_button.click()
    canvas = pane.canvas
    qtbot.waitExposed(canvas)
    canvas.set_view((0.0, 0.0), 1.0)
    drag(canvas, [(40 + i * 5, 60) for i in range(25)])
    board = canvas.board()
    assert [s.id for s in board.strokes] == ["s1"]
    canvas.set_tool("select")
    drag(canvas, [(80, 60), (80, 40), (80, 20)])
    assert [e.kind for e in board.events] == ["add", "move"]
    assert (board.strokes[0].dx, board.strokes[0].dy) == (0.0, -40.0)

    pane.push_timer.setInterval(20)
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 1, timeout=WAIT_MS)
    pane.push_timer.stop()
    sid, pushed = fake_core.whiteboard_pushes[0]
    assert sid == SID and pushed.pushed_seq == 0 and not board.changed()
    snap = render.snapshot(pushed, since_seq=pushed.pushed_seq)
    text = format_view(View(snap, snap.events))
    assert snap.png and " add s1 black medium " in text and "move s1 dx=0 dy=-40" in text

    def saved_matches() -> bool:
        saved = fake_core._whiteboards.get(SID)
        return saved is not None and saved.to_dict() == board.to_dict()

    qtbot.waitUntil(saved_matches, timeout=WAIT_MS)
    wait_for_pool(WAIT_MS)

    reopened = _chat(fake_core, hub, qtbot)
    loaded = reopened.whiteboard.canvas.board()
    reopened.whiteboard.push_timer.stop()
    assert loaded is not board and loaded.to_dict() == board.to_dict() and not loaded.changed()
    wait_for_pool(WAIT_MS)
