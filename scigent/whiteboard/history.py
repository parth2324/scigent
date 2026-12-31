"""Undo and redo for one board, each step applied as ordinary board events so the log stays truthful."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from scigent.whiteboard.model import Board, Point, Stroke

HISTORY_KEEP = 200


@dataclass(frozen=True, slots=True)
class Step:
    """One undoable action: its kind, the ids it touched, a move offset and the strokes it took away by z position."""

    kind: str
    ids: tuple[str, ...]
    dx: float = 0.0
    dy: float = 0.0
    taken: tuple[tuple[int, Stroke], ...] = ()


class History:
    """The bounded in-memory undo and redo stacks of one board, which perform the user's actions on it."""

    def __init__(self, board: Board) -> None:
        self.board = board
        self._undo: list[Step] = []
        self._redo: list[Step] = []

    def can_undo(self) -> bool:
        """Whether there is a step to undo."""
        return bool(self._undo)

    def can_redo(self) -> bool:
        """Whether there is an undone step to redo."""
        return bool(self._redo)

    def _push(self, step: Step) -> None:
        """Record a new action, dropping the redo stack and the oldest step past ``HISTORY_KEEP``."""
        self._undo.append(step)
        del self._undo[:-HISTORY_KEEP]
        self._redo.clear()

    def _taken(self, ids: Sequence[str]) -> tuple[tuple[int, Stroke], ...]:
        """The named strokes on the board with their z positions."""
        wanted = set(ids)
        return tuple((i, s) for i, s in enumerate(self.board.strokes) if s.id in wanted)

    def add_stroke(self, points: Sequence[Point], tol: float) -> Stroke | None:
        """Add a stroke with the current pen as one step."""
        stroke = self.board.add_stroke(points, tol)
        if stroke is not None:
            self._push(Step("add", (stroke.id,), taken=self._taken([stroke.id])))
        return stroke

    def move(self, ids: Sequence[str], dx: float, dy: float) -> bool:
        """Move the named strokes as one step, returning whether anything moved."""
        before = self.board.seq
        self.board.move(ids, dx, dy)
        if self.board.seq == before:
            return False
        self._push(Step("move", self.board.events[-1].ids, dx, dy))
        return True

    def delete(self, ids: Sequence[str]) -> bool:
        """Delete the named strokes as one step, returning whether anything was deleted."""
        taken = self._taken(ids)
        if not taken:
            return False
        self.board.delete([s.id for _, s in taken])
        self._push(Step("delete", tuple(s.id for _, s in taken), taken=taken))
        return True

    def clear(self) -> bool:
        """Remove every stroke as one step, returning whether there was any."""
        taken = tuple(enumerate(self.board.strokes))
        if not taken:
            return False
        self.board.clear()
        self._push(Step("clear", tuple(s.id for _, s in taken), taken=taken))
        return True

    def undo(self) -> bool:
        """Reverse the newest step with new board events, returning whether there was one."""
        if not self._undo:
            return False
        step = self._undo.pop()
        if step.kind == "add":
            self.board.delete(step.ids)
        elif step.kind == "move":
            self.board.move(step.ids, -step.dx, -step.dy)
        else:
            self.board.restore(step.taken)
        self._redo.append(step)
        return True

    def redo(self) -> bool:
        """Apply the newest undone step again with new board events, returning whether there was one."""
        if not self._redo:
            return False
        step = self._redo.pop()
        if step.kind == "add":
            self.board.restore(step.taken)
        elif step.kind == "move":
            self.board.move(step.ids, step.dx, step.dy)
        elif step.kind == "delete":
            self.board.delete(step.ids)
        else:
            self.board.clear()
        self._undo.append(step)
        return True
