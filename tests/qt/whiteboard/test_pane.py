"""WhiteboardPane against FakeCore: loading, the push timer, the save debounce and session switches."""

from __future__ import annotations

import threading

import pytest

from scigent.platforms.qt.whiteboard.pane import PUSH_INTERVAL_MS, WhiteboardPane
from scigent.platforms.qt.workers import wait_for_pool
from scigent.whiteboard.model import Board

SID = "sess_blank"
OTHER = "sess_lactate"
WAIT_MS = 5000


@pytest.fixture
def pane(fake_core, qtbot):
    widget = WhiteboardPane(fake_core)
    qtbot.addWidget(widget)
    widget.resize(500, 400)
    widget.show()
    widget.save_timer.setInterval(10)
    yield widget
    widget.push_timer.stop()
    widget.save_timer.stop()
    wait_for_pool(WAIT_MS)


def _open(pane, qtbot, sid: str = SID) -> Board:
    pane.set_session(sid)
    qtbot.waitUntil(lambda: pane.canvas.board() is not None, timeout=WAIT_MS)
    return pane.canvas.board()


def _draw(pane, points=((10, 10), (60, 40))) -> None:
    pane.canvas.board().add_stroke(list(points), 1.0)
    pane.canvas.boardChanged.emit()


def _calls(core, name: str) -> list[tuple]:
    return [args for n, args in core.calls if n == name]


def test_set_session_loads_and_starts_the_push_timer(pane, fake_core, qtbot) -> None:
    board = _open(pane, qtbot)
    assert _calls(fake_core, "load_whiteboard") == [(SID,)]
    assert pane.canvas.isEnabled() and not board.strokes
    assert pane.push_timer.isActive() and pane.push_timer.interval() == PUSH_INTERVAL_MS
    pane.set_session("")
    assert pane.canvas.board() is None and not pane.canvas.isEnabled() and not pane.push_timer.isActive()


def test_push_only_when_changed(pane, fake_core, qtbot) -> None:
    board = _open(pane, qtbot)
    pane.push_now()
    wait_for_pool(WAIT_MS)
    assert fake_core.whiteboard_pushes == []
    _draw(pane)
    pane.push_now()
    assert board.pushed_seq == board.seq == 1
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 1, timeout=WAIT_MS)
    sid, pushed = fake_core.whiteboard_pushes[0]
    assert sid == SID and pushed.seq == 1 and pushed.pushed_seq == 0
    pane.push_now()
    wait_for_pool(WAIT_MS)
    assert len(fake_core.whiteboard_pushes) == 1


def test_the_timer_pushes_only_changed_snapshots(pane, fake_core, qtbot) -> None:
    pane.push_timer.setInterval(20)
    _open(pane, qtbot)
    _draw(pane)
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 1, timeout=WAIT_MS)
    qtbot.wait(150)
    assert len(fake_core.whiteboard_pushes) == 1
    _draw(pane, ((100, 100), (120, 140)))
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 2, timeout=WAIT_MS)
    assert [b.seq for _s, b in fake_core.whiteboard_pushes] == [1, 2]
    assert fake_core.whiteboard_pushes[1][1].pushed_seq == 1


def test_failed_push_restores_pushed_seq(pane, fake_core, qtbot, monkeypatch) -> None:
    board = _open(pane, qtbot)

    def fail(_sid, _board):
        raise RuntimeError("down")

    monkeypatch.setattr(fake_core, "push_whiteboard", fail)
    _draw(pane)
    pane.push_now()
    qtbot.waitUntil(lambda: board.pushed_seq == 0, timeout=WAIT_MS)
    assert board.changed()


def test_save_is_debounced_and_saves_a_copy(pane, fake_core, qtbot) -> None:
    board = _open(pane, qtbot)
    pane.save_timer.setInterval(100)
    _draw(pane)
    _draw(pane, ((100, 100), (120, 140)))
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "save_whiteboard")), timeout=WAIT_MS)
    wait_for_pool(WAIT_MS)
    assert _calls(fake_core, "save_whiteboard") == [(SID, 2)]
    saved = fake_core.load_whiteboard(SID)
    assert saved is not board and [s.id for s in saved.strokes] == ["s1", "s2"]


def test_one_save_in_flight_then_a_resave(pane, fake_core, qtbot, monkeypatch) -> None:
    _open(pane, qtbot)
    gate = threading.Event()
    seqs: list[int] = []
    real = fake_core.save_whiteboard

    def slow(sid, board):
        seqs.append(board.seq)
        gate.wait(WAIT_MS / 1000)
        real(sid, board)

    monkeypatch.setattr(fake_core, "save_whiteboard", slow)
    _draw(pane)
    qtbot.waitUntil(lambda: seqs == [1], timeout=WAIT_MS)
    _draw(pane, ((100, 100), (120, 140)))
    qtbot.wait(100)
    assert seqs == [1]
    gate.set()
    qtbot.waitUntil(lambda: seqs == [1, 2], timeout=WAIT_MS)
    qtbot.waitUntil(lambda: len(fake_core.load_whiteboard(SID).strokes) == 2, timeout=WAIT_MS)


def test_failed_save_shows_an_inline_error_and_stays_dirty(pane, fake_core, qtbot, monkeypatch) -> None:
    _open(pane, qtbot)

    def fail(_sid, _board):
        raise OSError("disk full")

    monkeypatch.setattr(fake_core, "save_whiteboard", fail)
    _draw(pane)
    qtbot.waitUntil(lambda: pane.error_label.isVisible(), timeout=WAIT_MS)
    assert pane.error_label.text() == "Could not save the whiteboard: disk full"
    assert SID in pane._dirty


def test_switch_flushes_the_old_board_and_shows_the_new_one(pane, fake_core, qtbot) -> None:
    first = _open(pane, qtbot)
    _draw(pane)
    second = _open(pane, qtbot, OTHER)
    assert second is not first
    qtbot.waitUntil(lambda: (SID, 1) in _calls(fake_core, "push_whiteboard"), timeout=WAIT_MS)
    qtbot.waitUntil(lambda: (SID, 1) in _calls(fake_core, "save_whiteboard"), timeout=WAIT_MS)
    pane.set_session(SID)
    assert pane.canvas.board() is first
    assert _calls(fake_core, "load_whiteboard") == [(SID,), (OTHER,)]


def test_reload_round_trip_through_fake_core(fake_core, qtbot) -> None:
    pane = WhiteboardPane(fake_core)
    qtbot.addWidget(pane)
    board = _open(pane, qtbot)
    _draw(pane)
    board.move(["s1"], 5, 7)
    pane.flush()
    wait_for_pool(WAIT_MS)
    qtbot.waitUntil(lambda: (SID, 2) in _calls(fake_core, "save_whiteboard"), timeout=WAIT_MS)
    fresh = WhiteboardPane(fake_core)
    qtbot.addWidget(fresh)
    loaded = _open(fresh, qtbot)
    assert loaded.to_dict() == board.to_dict()
    assert loaded.pushed_seq == 2 and not loaded.changed()
    pane.push_timer.stop()
    fresh.push_timer.stop()


def test_a_stale_load_is_ignored(pane, fake_core, qtbot, monkeypatch) -> None:
    gate = threading.Event()
    real = fake_core.load_whiteboard

    def slow(sid):
        if sid == SID:
            gate.wait(WAIT_MS / 1000)
            stale = Board.new()
            stale.add_stroke([(0, 0), (9, 9)], 1.0)
            return stale
        return real(sid)

    monkeypatch.setattr(fake_core, "load_whiteboard", slow)
    pane.set_session(SID)
    assert pane.canvas.board() is None and not pane.canvas.isEnabled()
    other = _open(pane, qtbot, OTHER)
    gate.set()
    wait_for_pool(WAIT_MS)
    qtbot.wait(50)
    assert pane.canvas.board() is other and SID not in pane._boards


def test_push_job(pane, fake_core, qtbot) -> None:
    board = _open(pane, qtbot)
    assert pane.push_job(SID) is None
    assert pane.push_job("unknown") is None
    _draw(pane)
    job = pane.push_job(SID)
    assert callable(job) and board.pushed_seq == board.seq
    assert pane.push_job(SID) is None
    job()
    assert [(s, b.seq) for s, b in fake_core.whiteboard_pushes] == [(SID, 1)]


def test_a_pen_change_alone_is_not_pushed(pane, fake_core, qtbot) -> None:
    board = _open(pane, qtbot)
    _draw(pane)
    pane.push_now()
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 1, timeout=WAIT_MS)
    board.set_pen(colour="red", width="thick")
    pane.push_now()
    assert pane.push_job(SID) is None
    wait_for_pool(WAIT_MS)
    assert len(fake_core.whiteboard_pushes) == 1


def test_save_now_writes_on_the_spot_and_a_slower_older_save_cannot_overwrite_it(
    pane, fake_core, qtbot, monkeypatch
) -> None:
    board = _open(pane, qtbot)
    gate = threading.Event()
    started = threading.Event()
    real = fake_core.save_whiteboard
    gui = threading.get_ident()

    def slow(sid, saved):
        if threading.get_ident() != gui:
            started.set()
            gate.wait(WAIT_MS / 1000)
        real(sid, saved)

    monkeypatch.setattr(fake_core, "save_whiteboard", slow)
    _draw(pane)
    qtbot.waitUntil(started.is_set, timeout=WAIT_MS)
    _draw(pane, ((100, 100), (120, 140)))
    gate.set()
    pane.save_now()
    assert not pane.push_timer.isActive() and not pane._dirty
    assert len(fake_core.load_whiteboard(SID).strokes) == 2
    wait_for_pool(WAIT_MS)
    pane._write(SID, Board.new(), 1)
    assert len(fake_core.load_whiteboard(SID).strokes) == 2
    assert fake_core.whiteboard_pushes == [] and board.changed()


def test_undo_history_follows_each_session_and_undo_is_saved_and_pushed(pane, fake_core, qtbot) -> None:
    first = _open(pane, qtbot)
    pane.canvas._history.add_stroke([(10, 10), (60, 40)], 1.0)
    _open(pane, qtbot, OTHER)
    assert not pane.canvas.can_undo()
    pane.set_session(SID)
    assert pane.canvas.board() is first and pane.canvas.can_undo()
    pane.push_now()
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 1, timeout=WAIT_MS)
    pane.canvas.undo()
    assert not first.strokes and first.changed()
    qtbot.waitUntil(lambda: (SID, first.seq) in _calls(fake_core, "save_whiteboard"), timeout=WAIT_MS)
    pane.push_now()
    qtbot.waitUntil(lambda: len(fake_core.whiteboard_pushes) == 2, timeout=WAIT_MS)
    assert fake_core.whiteboard_pushes[-1][1].events[-1].kind == "delete"
