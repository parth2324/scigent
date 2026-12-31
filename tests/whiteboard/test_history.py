"""Undo and redo: each step reversed and reapplied through ordinary board events."""

from __future__ import annotations

from scigent.whiteboard.history import HISTORY_KEEP, History
from scigent.whiteboard.model import Board

LINE = [(0.0, 0.0), (50.0, 0.0), (100.0, 0.0)]


def _history(n: int = 0) -> History:
    h = History(Board.new(now=0.0))
    for i in range(n):
        h.add_stroke([(x, y + 20 * i) for x, y in LINE], 4)
    return h


def _ids(h: History) -> list[str]:
    return [s.id for s in h.board.strokes]


def _kinds(h: History) -> list[str]:
    return [e.kind for e in h.board.events]


def test_undo_add_records_a_delete_and_redo_restores_the_same_stroke() -> None:
    h = _history(1)
    stroke = h.board.strokes[0]
    assert h.undo() and _ids(h) == [] and h.board.events[-1].ids == ("s1",)
    assert h.redo() and h.board.strokes == [stroke] and h.board.strokes[0] is stroke
    assert _kinds(h) == ["add", "delete", "restore"]
    assert h.board.events[-1].box == stroke.bounds()


def test_undo_and_redo_a_move() -> None:
    h = _history(1)
    assert h.move(["s1"], 10, -5) and not h.move(["s1"], 0, 0)
    assert h.undo() and (h.board.strokes[0].dx, h.board.strokes[0].dy) == (0, 0)
    assert (h.board.events[-1].kind, h.board.events[-1].dx, h.board.events[-1].dy) == ("move", -10, 5)
    assert h.redo() and (h.board.strokes[0].dx, h.board.strokes[0].dy) == (10, -5)


def test_undo_delete_puts_strokes_back_in_z_order_with_their_ids() -> None:
    h = _history(4)
    assert h.delete(["s1", "s3"]) and _ids(h) == ["s2", "s4"]
    assert h.undo() and _ids(h) == ["s1", "s2", "s3", "s4"]
    assert h.board.events[-1].kind == "restore" and h.board.events[-1].ids == ("s1", "s3")
    assert h.redo() and _ids(h) == ["s2", "s4"] and h.board.events[-1].kind == "delete"


def test_undo_and_redo_a_clear() -> None:
    h = _history(3)
    assert h.clear() and not h.clear()
    assert h.undo() and _ids(h) == ["s1", "s2", "s3"] and h.board.events[-1].ids == ("s1", "s2", "s3")
    assert h.redo() and _ids(h) == [] and _kinds(h)[-1] == "clear"
    assert h.board.next_id == 4


def test_a_new_action_drops_the_redo_stack() -> None:
    h = _history(2)
    h.undo()
    assert h.can_redo()
    h.add_stroke(LINE, 4)
    assert not h.can_redo() and not h.redo()
    assert _ids(h) == ["s1", "s3"]


def test_nothing_to_undo_or_redo() -> None:
    h = _history()
    assert not h.can_undo() and not h.undo() and not h.redo() and not h.delete(["s9"])
    assert h.board.events == []


def test_history_is_bounded() -> None:
    h = _history(HISTORY_KEEP + 5)
    while h.undo():
        pass
    assert len(h.board.strokes) == 5
