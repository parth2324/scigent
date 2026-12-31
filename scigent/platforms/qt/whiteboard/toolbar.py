"""``WhiteboardToolbar``: the whiteboard's tool, undo, colour and width buttons, plus Fit and Clear."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLayout,
    QLayoutItem,
    QMessageBox,
    QToolButton,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.rendering.theme import SHAPE, palette
from scigent.platforms.qt.whiteboard.canvas import BoardCanvas
from scigent.platforms.qt.whiteboard.glyphs import UNIT, draw_eraser, line_pen
from scigent.whiteboard.model import COLOURS, WIDTHS

SWATCH_PX = 14
ICON_PX = SHAPE.glyph
BUTTON_PX = SHAPE.icon_button
DPRS = (1.0, 2.0, 3.0)
WIDTH_DOTS = {"thin": 3, "medium": 5, "thick": 8}
CLEAR_QUESTION = "Clear the whiteboard? Undo brings it back."


def _painted_icon(draw: Callable[[QPainter, QColor], None], normal: QColor, disabled: QColor) -> QIcon:
    """An ``ICON_PX`` icon painted by ``draw`` in a ``UNIT`` box at every ratio in ``DPRS``, normal and disabled."""
    icon = QIcon()
    for dpr in DPRS:
        for colour, mode in ((normal, QIcon.Mode.Normal), (disabled, QIcon.Mode.Disabled)):
            px = round(ICON_PX * dpr)
            pixmap = QPixmap(px, px)
            pixmap.fill(Qt.GlobalColor.transparent)
            p = QPainter(pixmap)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.scale(px / UNIT, px / UNIT)
            draw(p, colour)
            p.end()
            pixmap.setDevicePixelRatio(dpr)
            icon.addPixmap(pixmap, mode)
    return icon


def _draw_pen(p: QPainter, colour: QColor) -> None:
    """A pencil pointing down-left."""
    line_pen(p, colour)
    p.translate(13, 11)
    p.rotate(-45)
    p.drawRect(QRectF(-5, -3, 14, 6))
    p.drawPolyline(QPolygonF([QPointF(-5, -3), QPointF(-11, 0), QPointF(-5, 3)]))
    p.drawLine(QPointF(5, -3), QPointF(5, 3))


def _draw_select(p: QPainter, colour: QColor) -> None:
    """An arrow cursor."""
    line_pen(p, colour)
    p.setBrush(colour)
    points = [(6, 3), (6, 19), (10.2, 15.2), (13, 21), (15.6, 19.8), (12.8, 14), (18.5, 13.6)]
    p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))


def _draw_undo(p: QPainter, colour: QColor) -> None:
    """An arrow pointing left that curves back round to the right."""
    line_pen(p, colour)
    path = QPainterPath(QPointF(5, 9))
    path.lineTo(14, 9)
    path.arcTo(QRectF(9, 9, 10, 10), 90, -180)
    path.lineTo(8, 19)
    p.drawPath(path)
    p.drawPolyline(QPolygonF([QPointF(9, 5), QPointF(5, 9), QPointF(9, 13)]))


def _draw_redo(p: QPainter, colour: QColor) -> None:
    """The undo arrow mirrored."""
    p.translate(UNIT, 0)
    p.scale(-1, 1)
    _draw_undo(p, colour)


def _draw_trash(p: QPainter, colour: QColor) -> None:
    """A lidded trash can."""
    line_pen(p, colour)
    p.drawLine(QPointF(4, 6.5), QPointF(20, 6.5))
    p.drawPolyline(QPolygonF([QPointF(9.5, 6.5), QPointF(9.5, 3.5), QPointF(14.5, 3.5), QPointF(14.5, 6.5)]))
    p.drawPolyline(QPolygonF([QPointF(6, 6.5), QPointF(7, 20.5), QPointF(17, 20.5), QPointF(18, 6.5)]))
    p.drawLine(QPointF(10.3, 10.5), QPointF(10.3, 16.5))
    p.drawLine(QPointF(13.7, 10.5), QPointF(13.7, 16.5))


def _dot_icon(colour: QColor, diameter: float) -> QIcon:
    """An ``ICON_PX`` icon holding one filled circle of ``diameter`` pixels."""

    def draw(p: QPainter, ink: QColor) -> None:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ink)
        r = diameter / 2 * UNIT / ICON_PX
        p.drawEllipse(QPointF(UNIT / 2, UNIT / 2), r, r)

    return _painted_icon(draw, colour, colour)


class _FlowLayout(QLayout):
    """Lays its items left to right, wrapping onto new rows when the width runs out."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(SHAPE.space_xs)

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        """Append ``item``."""
        self._items.append(item)

    def count(self) -> int:
        """The number of items."""
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        """The item at ``index``, or None."""
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        """Remove and return the item at ``index``, or None."""
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        """Never expands."""
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        """Height depends on how many rows the width allows."""
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        """The height of the rows at ``width``."""
        return self._place(QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        """Place the items inside ``rect``."""
        super().setGeometry(rect)
        self._place(rect, move=True)

    def sizeHint(self) -> QSize:  # noqa: N802
        """Everything on one row."""
        hints = [item.sizeHint() for item in self._items]
        width = sum(h.width() for h in hints) + self.spacing() * max(0, len(hints) - 1)
        return QSize(width, max((h.height() for h in hints), default=0))

    def minimumSize(self) -> QSize:  # noqa: N802
        """The widest item, one per row."""
        hints = [item.sizeHint() for item in self._items]
        return QSize(max((h.width() for h in hints), default=0), max((h.height() for h in hints), default=0))

    def _place(self, rect: QRect, *, move: bool) -> int:
        """Lay the items out row by row inside ``rect``, moving them only when ``move``; return the height used."""
        x, y, row_h, gap = rect.x(), rect.y(), 0, self.spacing()
        for item in self._items:
            hint = item.sizeHint()
            if x > rect.x() and x + hint.width() > rect.right() + 1:
                x, y, row_h = rect.x(), y + row_h + gap, 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + gap
            row_h = max(row_h, hint.height())
        return y + row_h - rect.y()


class WhiteboardToolbar(QWidget):
    """One row of controls driving a :class:`BoardCanvas` and mirroring its board's pen."""

    def __init__(self, canvas: BoardCanvas, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("whiteboardToolbar")
        self.canvas = canvas
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(SHAPE.space_xs)
        row = _FlowLayout()
        outer.addLayout(row, 1)

        self.tools = QButtonGroup(self)
        self.colours = QButtonGroup(self)
        self.widths = QButtonGroup(self)
        self.pen_button = self._button("whiteboardPen", "Pen", group=self.tools)
        self.select_button = self._button("whiteboardSelect", "Select", group=self.tools)
        self.erase_button = self._button("whiteboardErase", "Eraser", group=self.tools)
        self.tool_buttons = {"pen": self.pen_button, "select": self.select_button, "erase": self.erase_button}
        for name, b in self.tool_buttons.items():
            b.clicked.connect(lambda _=False, n=name: canvas.set_tool(n))
            row.addWidget(b)
        row.addWidget(self._separator())

        self.undo_button = self._button("whiteboardUndo", "Undo (Ctrl+Z)")
        self.redo_button = self._button("whiteboardRedo", "Redo (Ctrl+Y)")
        self.undo_button.clicked.connect(canvas.undo)
        self.redo_button.clicked.connect(canvas.redo)
        row.addWidget(self.undo_button)
        row.addWidget(self.redo_button)
        row.addWidget(self._separator())

        self.colour_buttons: dict[str, QToolButton] = {}
        for name, ink in COLOURS.items():
            b = self._button(
                f"whiteboardColour_{name}", name, icon=_dot_icon(QColor(ink), SWATCH_PX), group=self.colours
            )
            b.clicked.connect(lambda _=False, n=name: canvas.set_pen(colour=n))
            self.colour_buttons[name] = b
            row.addWidget(b)
        row.addWidget(self._separator())

        self.width_buttons: dict[str, QToolButton] = {}
        for name in WIDTHS:
            b = self._button(f"whiteboardWidth_{name}", name.capitalize(), group=self.widths)
            b.clicked.connect(lambda _=False, n=name: canvas.set_pen(width=n))
            self.width_buttons[name] = b
            row.addWidget(b)

        self.fit_button = self._button("whiteboardFit", "Fit (Home)")
        self.clear_button = self._button("whiteboardClear", "Clear board")
        self.fit_button.clicked.connect(canvas.fit)
        self.clear_button.clicked.connect(self.confirm_clear)
        for b in (self.fit_button, self.clear_button):
            outer.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)

        canvas.toolChanged.connect(lambda _tool: self.sync())
        canvas.boardChanged.connect(self.sync)
        self.refresh_icons()
        self.sync()

    def refresh_icons(self) -> None:
        """Paint every text-coloured icon in the current palette's text colour."""
        t = palette()
        text, disabled = QColor(t.text), QColor(t.disabled)
        self.pen_button.setIcon(_painted_icon(_draw_pen, text, disabled))
        self.select_button.setIcon(_painted_icon(_draw_select, text, disabled))
        self.erase_button.setIcon(_painted_icon(draw_eraser, text, disabled))
        self.undo_button.setIcon(_painted_icon(_draw_undo, text, disabled))
        self.redo_button.setIcon(_painted_icon(_draw_redo, text, disabled))
        self.clear_button.setIcon(_painted_icon(_draw_trash, text, disabled))
        self.fit_button.setIcon(chrome.glyph_icon("fit", role="text", size=ICON_PX))
        for name, b in self.width_buttons.items():
            b.setIcon(_dot_icon(text, WIDTH_DOTS[name]))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        """Repaint the icons when the palette changes."""
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            self.refresh_icons()

    def _button(
        self, name: str, tip: str, *, icon: QIcon | None = None, group: QButtonGroup | None = None
    ) -> QToolButton:
        b = QToolButton(self)
        b.setObjectName(name)
        chrome.set_variant(b, "icon")
        b.setToolTip(tip)
        b.setAccessibleName(tip)
        b.setFixedSize(BUTTON_PX, BUTTON_PX)
        b.setIconSize(QSize(ICON_PX, ICON_PX))
        if icon is not None:
            b.setIcon(icon)
        if group is not None:
            b.setCheckable(True)
            group.addButton(b)
        return b

    def _separator(self) -> QFrame:
        line = QFrame(self)
        line.setFrameShape(QFrame.Shape.VLine)
        line.setFrameShadow(QFrame.Shadow.Plain)
        line.setFixedHeight(BUTTON_PX)
        return line

    def sync(self) -> None:
        """Mirror the canvas's tool, undo state and pen, enabling the board controls only while a board is shown and Clear only while it has strokes."""
        board = self.canvas.board()
        has_board = board is not None
        for b in (*self.tools.buttons(), *self.colours.buttons(), *self.widths.buttons()):
            b.setEnabled(has_board)
        self.fit_button.setEnabled(has_board)
        self.clear_button.setEnabled(has_board and bool(board.strokes))
        self.undo_button.setEnabled(self.canvas.can_undo())
        self.redo_button.setEnabled(self.canvas.can_redo())
        self.tool_buttons[self.canvas.tool()].setChecked(True)
        if board is not None:
            self.colour_buttons[board.pen_colour].setChecked(True)
            self.width_buttons[board.pen_width].setChecked(True)

    def confirm_clear(self) -> None:
        """Clear the board after the user confirms."""
        if self.canvas.board() is None:
            return
        answer = QMessageBox.question(self, "Clear whiteboard", CLEAR_QUESTION)
        if answer == QMessageBox.StandardButton.Yes:
            self.canvas.clear_board()
