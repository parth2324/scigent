"""``BoardCanvas``: the infinite whiteboard canvas with its pen, select and eraser tools and undo."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import QWidget

from scigent.platforms.qt.rendering.theme import SHAPE, palette
from scigent.platforms.qt.whiteboard.glyphs import eraser_cursor
from scigent.whiteboard.history import History
from scigent.whiteboard.hit import HIT_PX, SIMPLIFY_PX, hit_test, hits_along
from scigent.whiteboard.model import COLOURS, WIDTHS, Board, Point, Stroke

MIN_ZOOM = 0.1
MAX_ZOOM = 8.0
FIT_MARGIN_PX = 24
MIN_STEP_PX = 0.5
WHEEL_STEP_PX = 60.0
ZOOM_BASE = 1.0015
GLOW_PX = 6.0
GLOW_ALPHA = 0.45
TOOLS = ("pen", "select", "erase")
_HANDLED_KEYS = frozenset(
    {
        Qt.Key.Key_Delete,
        Qt.Key.Key_Backspace,
        Qt.Key.Key_Escape,
        Qt.Key.Key_Home,
        Qt.Key.Key_P,
        Qt.Key.Key_V,
        Qt.Key.Key_E,
        Qt.Key.Key_0,
        Qt.Key.Key_Space,
    }
)


class BoardCanvas(QWidget):
    """An infinite, pannable and zoomable view of one board, where the user draws, selects, moves and erases strokes."""

    boardChanged = Signal()
    selectionChanged = Signal()
    toolChanged = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("whiteboardCanvas")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._board: Board | None = None
        self._history: History | None = None
        self._tool = "pen"
        self._selection: list[str] = []
        self._origin = QPointF(0.0, 0.0)
        self._zoom = 1.0
        self._paths: dict[str, tuple[tuple[float, float], QPainterPath]] = {}
        self._draft: list[Point] = []
        self._drag_from: QPointF | None = None
        self._drag_offset = QPointF(0.0, 0.0)
        self._erase_last: Point | None = None
        self._erasing: list[str] = []
        self._pan_from: QPointF | None = None
        self._space = False
        self._fit_pending = False
        self.setEnabled(False)
        self._update_cursor(None)

    def set_board(self, board: Board | None, history: History | None = None) -> None:
        """Show ``board`` (None: blank and disabled) with ``history`` or a fresh one, an empty selection, fitted."""
        self._board = board
        self._history = history if history is not None or board is None else History(board)
        self._paths.clear()
        self._draft = []
        self._drag_from = None
        self._erase_last = None
        self._erasing = []
        self._pan_from = None
        had = bool(self._selection)
        self._selection = []
        self.setEnabled(board is not None)
        self.fit()
        self._fit_pending = not self.isVisible()
        if had:
            self.selectionChanged.emit()

    def board(self) -> Board | None:
        """The board on show, or None."""
        return self._board

    def set_tool(self, tool: str) -> None:
        """Switch to the ``"pen"``, ``"select"`` or ``"erase"`` tool."""
        if tool not in TOOLS:
            raise ValueError(f"unknown tool {tool!r}")
        if tool == self._tool:
            return
        self._tool = tool
        self._draft = []
        self._erase_last = None
        self._erasing = []
        self._update_cursor(None)
        self.update()
        self.toolChanged.emit(tool)

    def tool(self) -> str:
        """The active tool."""
        return self._tool

    def selection(self) -> tuple[str, ...]:
        """The selected stroke ids."""
        return tuple(self._selection)

    def zoom(self) -> float:
        """The current zoom (screen pixels per board unit)."""
        return self._zoom

    def origin(self) -> Point:
        """The board point at the widget's top-left corner."""
        return (self._origin.x(), self._origin.y())

    def set_view(self, origin: Point, zoom: float) -> None:
        """Show the board point ``origin`` at the top-left corner at ``zoom``, clamped to the zoom range."""
        self._origin = QPointF(*origin)
        self._zoom = min(MAX_ZOOM, max(MIN_ZOOM, zoom))
        self.update()

    def set_pen(self, colour: str | None = None, width: str | None = None) -> None:
        """Change the board's pen colour or width."""
        board = self._board
        if board is None:
            return
        before = board.seq
        board.set_pen(colour, width)
        if board.seq != before:
            self.boardChanged.emit()

    def fit(self) -> None:
        """Zoom to the whole board with a margin, never above zoom 1; an empty board shows the origin at zoom 1."""
        box = self._board.bounds() if self._board is not None else None
        if box is None:
            self._origin = QPointF(0.0, 0.0)
            self._zoom = 1.0
            self.update()
            return
        x0, y0, x1, y1 = box
        room_w = max(1.0, self.width() - 2 * FIT_MARGIN_PX)
        room_h = max(1.0, self.height() - 2 * FIT_MARGIN_PX)
        zoom = min(1.0, room_w / max(x1 - x0, 1e-6), room_h / max(y1 - y0, 1e-6))
        self._zoom = max(MIN_ZOOM, zoom)
        centre = QPointF((x0 + x1) / 2, (y0 + y1) / 2)
        self._origin = centre - QPointF(self.width(), self.height()) / (2 * self._zoom)
        self.update()

    def clear_board(self) -> None:
        """Remove every stroke from the board as one undoable step."""
        if self._history is not None:
            self._commit(self._history.clear())

    def can_undo(self) -> bool:
        """Whether there is a step to undo."""
        return self._history is not None and self._history.can_undo()

    def can_redo(self) -> bool:
        """Whether there is an undone step to redo."""
        return self._history is not None and self._history.can_redo()

    def undo(self) -> None:
        """Undo the newest step on the board, unless a drawing, erasing or moving gesture is under way."""
        if self._history is not None and not self._in_gesture():
            self._commit(self._history.undo())

    def redo(self) -> None:
        """Redo the newest undone step on the board, unless a drawing, erasing or moving gesture is under way."""
        if self._history is not None and not self._in_gesture():
            self._commit(self._history.redo())

    def _in_gesture(self) -> bool:
        return bool(self._draft) or self._erase_last is not None or self._drag_from is not None

    def to_board(self, p: QPointF) -> Point:
        """The board point under the widget point ``p``."""
        return (p.x() / self._zoom + self._origin.x(), p.y() / self._zoom + self._origin.y())

    def to_screen(self, p: Point) -> QPointF:
        """The widget point showing the board point ``p``."""
        return QPointF((p[0] - self._origin.x()) * self._zoom, (p[1] - self._origin.y()) * self._zoom)

    def _set_selection(self, ids: list[str]) -> None:
        if ids != self._selection:
            self._selection = ids
            self.update()
            self.selectionChanged.emit()

    def _set_zoom(self, zoom: float, anchor: QPointF) -> None:
        under = self.to_board(anchor)
        self._zoom = min(MAX_ZOOM, max(MIN_ZOOM, zoom))
        self._origin = QPointF(under[0] - anchor.x() / self._zoom, under[1] - anchor.y() / self._zoom)
        self.update()

    def _path(self, stroke: Stroke) -> QPainterPath:
        key = (stroke.dx, stroke.dy)
        cached = self._paths.get(stroke.id)
        if cached is not None and cached[0] == key:
            return cached[1]
        path = _polyline(stroke.placed_points())
        self._paths[stroke.id] = (key, path)
        return path

    def _commit(self, changed: bool) -> None:
        board = self._board
        present = {s.id for s in board.strokes} if board is not None else set()
        for sid in self._paths.keys() - present:
            del self._paths[sid]
        self._set_selection([i for i in self._selection if i in present])
        self.update()
        if changed:
            self.boardChanged.emit()

    def _delete_selection(self) -> None:
        if self._history is not None and self._selection:
            self._commit(self._history.delete(self._selection))

    def _erase_to(self, point: Point) -> None:
        board = self._board
        if board is None or self._erase_last is None:
            return
        hits = hits_along(board, self._erase_last, point, HIT_PX / self._zoom)
        self._erase_last = point
        fresh = [i for i in hits if i not in self._erasing]
        if fresh:
            self._erasing.extend(fresh)
            self.update()

    def _cancel_erase(self) -> None:
        if self._erasing or self._erase_last is not None:
            self._erasing, self._erase_last = [], None
            self.update()

    def _over_selection(self, pos: QPointF) -> bool:
        board = self._board
        if board is None or not self._selection:
            return False
        hit = hit_test(board, self.to_board(pos), HIT_PX / self._zoom)
        return hit in self._selection

    def _update_cursor(self, pos: QPointF | None) -> None:
        if self._pan_from is None and self._tool == "erase":
            self.setCursor(eraser_cursor())
            return
        if self._pan_from is not None:
            shape = Qt.CursorShape.ClosedHandCursor
        elif self._tool == "pen":
            shape = Qt.CursorShape.CrossCursor
        elif self._drag_from is not None or (pos is not None and self._over_selection(pos)):
            shape = Qt.CursorShape.SizeAllCursor
        else:
            shape = Qt.CursorShape.ArrowCursor
        self.setCursor(shape)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._fit_pending:
            QTimer.singleShot(0, self._fit_if_pending)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if self._fit_pending:
            QTimer.singleShot(0, self._fit_if_pending)

    def _fit_if_pending(self) -> None:
        if self._fit_pending and self.isVisible():
            self._fit_pending = False
            self.fit()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        t = palette()
        p = QPainter(self)
        p.fillRect(self.rect(), self.palette().window())
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        sheet = QPainterPath()
        sheet.addRoundedRect(QRectF(self.rect()), SHAPE.radius_pane, SHAPE.radius_pane)
        p.setClipPath(sheet)
        p.fillPath(sheet, QColor(t.paper))
        board = self._board
        if board is None:
            p.end()
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(self._zoom, self._zoom)
        p.translate(-self._origin)
        selected = set(self._selection)
        erasing = set(self._erasing)
        offset = self._drag_offset if self._drag_from is not None else QPointF(0.0, 0.0)
        shown = [s for s in board.strokes if s.id not in erasing]
        for stroke in shown:
            self._draw_stroke(p, stroke, QColor(COLOURS[stroke.colour]), WIDTHS[stroke.width], offset, selected)
        if self._draft:
            ink = QColor(COLOURS[board.pen_colour])
            _draw_path(p, _polyline(self._draft), ink, WIDTHS[board.pen_width], len(self._draft) == 1)
        glow = QColor(t.accent)
        glow.setAlphaF(GLOW_ALPHA)
        for stroke in shown:
            if stroke.id in selected:
                self._draw_stroke(p, stroke, glow, WIDTHS[stroke.width] + GLOW_PX / self._zoom, offset, selected)
        p.end()

    def _draw_stroke(
        self, p: QPainter, stroke: Stroke, colour: QColor, width: float, offset: QPointF, selected: set[str]
    ) -> None:
        moved = stroke.id in selected and not offset.isNull()
        if moved:
            p.save()
            p.translate(offset)
        _draw_path(p, self._path(stroke), colour, width, len(stroke.points) == 1)
        if moved:
            p.restore()

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.ShortcutOverride and isinstance(e, QKeyEvent) and self._handles(e):
            e.accept()
            return True
        return super().event(e)

    def _handles(self, e: QKeyEvent) -> bool:
        key, mods = e.key(), e.modifiers()
        if key == Qt.Key.Key_0:
            return bool(mods & Qt.KeyboardModifier.ControlModifier)
        if key in (Qt.Key.Key_Z, Qt.Key.Key_Y):
            return bool(mods & Qt.KeyboardModifier.ControlModifier) and not mods & Qt.KeyboardModifier.AltModifier
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier):
            return False
        return key in _HANDLED_KEYS

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        if not self._handles(event):
            super().keyPressEvent(event)
            return
        event.accept()
        if key == Qt.Key.Key_Space:
            if not event.isAutoRepeat():
                self._space = True
        elif key == Qt.Key.Key_Escape:
            self._cancel_erase()
            self._set_selection([])
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self._delete_selection()
        elif key == Qt.Key.Key_Home:
            self.fit()
        elif key == Qt.Key.Key_0:
            self._set_zoom(1.0, QPointF(self.width() / 2, self.height() / 2))
        elif key == Qt.Key.Key_P:
            self.set_tool("pen")
        elif key == Qt.Key.Key_V:
            self.set_tool("select")
        elif key == Qt.Key.Key_E:
            self.set_tool("erase")
        elif key == Qt.Key.Key_Y or event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.redo()
        else:
            self.undo()

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space = False
            event.accept()
            return
        super().keyReleaseEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        board = self._board
        pos = event.position()
        button = event.button()
        if board is None:
            return
        if button == Qt.MouseButton.MiddleButton or (button == Qt.MouseButton.LeftButton and self._space):
            self._pan_from = pos
            self._update_cursor(pos)
            return
        if button != Qt.MouseButton.LeftButton:
            return
        if self._tool == "pen":
            self._draft = [self.to_board(pos)]
            self.update()
            return
        if self._tool == "erase":
            self._erase_last = self.to_board(pos)
            self._erase_to(self._erase_last)
            return
        hit = hit_test(board, self.to_board(pos), HIT_PX / self._zoom)
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if hit is None:
            if not shift:
                self._set_selection([])
            return
        if shift:
            ids = [i for i in self._selection if i != hit] if hit in self._selection else [*self._selection, hit]
            self._set_selection(ids)
        elif hit not in self._selection:
            self._set_selection([hit])
        if hit in self._selection:
            self._drag_from = pos
            self._drag_offset = QPointF(0.0, 0.0)
            self._update_cursor(pos)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        if self._pan_from is not None:
            self._origin -= (pos - self._pan_from) / self._zoom
            self._pan_from = pos
            self.update()
            return
        if self._draft:
            last = self.to_screen(self._draft[-1])
            if (pos - last).manhattanLength() >= MIN_STEP_PX:
                self._draft.append(self.to_board(pos))
                self.update()
            return
        if self._drag_from is not None:
            self._drag_offset = (pos - self._drag_from) / self._zoom
            self.update()
            return
        if self._erase_last is not None:
            self._erase_to(self.to_board(pos))
            return
        self._update_cursor(pos)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        board = self._board
        if self._pan_from is not None and event.button() in (Qt.MouseButton.MiddleButton, Qt.MouseButton.LeftButton):
            self._pan_from = None
            self._update_cursor(pos)
            return
        history = self._history
        if event.button() != Qt.MouseButton.LeftButton or board is None or history is None:
            return
        if self._draft:
            points, self._draft = self._draft, []
            history.add_stroke(points, SIMPLIFY_PX / self._zoom)
            self._commit(True)
            return
        if self._erase_last is not None:
            self._erase_to(self.to_board(pos))
            ids, self._erasing, self._erase_last = self._erasing, [], None
            self._commit(history.delete(ids))
            return
        if self._drag_from is not None:
            offset = (pos - self._drag_from) / self._zoom
            self._drag_from = None
            self._drag_offset = QPointF(0.0, 0.0)
            self._commit(history.move(self._selection, offset.x(), offset.y()))
            self._update_cursor(pos)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if self._board is None:
            return
        delta = event.angleDelta()
        mods = event.modifiers()
        event.accept()
        if mods & Qt.KeyboardModifier.ControlModifier:
            self._set_zoom(self._zoom * ZOOM_BASE ** delta.y(), event.position())
            return
        if mods & Qt.KeyboardModifier.ShiftModifier:
            step = QPointF(delta.y() or delta.x(), 0.0)
        else:
            step = QPointF(delta.x(), delta.y())
        self._origin -= step * (WHEEL_STEP_PX / 120.0) / self._zoom
        self.update()


def _polyline(points: list[Point]) -> QPainterPath:
    path = QPainterPath(QPointF(*points[0]))
    for x, y in points[1:]:
        path.lineTo(x, y)
    return path


def _draw_path(p: QPainter, path: QPainterPath, ink: QColor, w: float, dot: bool) -> None:
    if dot:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ink)
        p.drawEllipse(QRectF(path.currentPosition().x() - w / 2, path.currentPosition().y() - w / 2, w, w))
        return
    pen = QPen(ink, w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(path)
