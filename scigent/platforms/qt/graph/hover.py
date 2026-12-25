"""Hover card shared by the graph views (docs/SUBAGENTS_GRAPH.md §2.6).

:class:`GraphHoverCard` is the frameless tool-tip window (the ledger's former hover card minus its
content): it stays open while the pointer is over the node or the card itself. It never scrolls: the
card sizes itself to its content (:meth:`GraphHoverCard.fit_width`, between ``MIN_W`` and ``MAX_W``) and
long text is hard-wrapped and cut to a height budget by :func:`wrap_to_height`, its last line ending
in an ellipsis (the card then hints that a click on the node opens the full view). :class:`HoverController` wires a :class:`~scigent.platforms.qt.graph.view.GraphView` to a
card: show after a delay, a short grace period when the pointer leaves, hide on click / context menu /
when the view hides. Placement follows the orientation: TOP_DOWN below the node (flipped above when
there is no room), LEFT_RIGHT right of the node (flipped left), always clamped to the screen.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QFont, QFontMetricsF, QGuiApplication, QTextDocument, QTextLayout, QTextOption
from PySide6.QtWidgets import QFrame, QLabel, QWidget

from scigent.platforms.qt.graph.layout import Orientation
from scigent.platforms.qt.rendering.theme import SHAPE

__all__ = [
    "ELLIPSIS",
    "HOVER_DELAY_MS",
    "HOVER_HIDE_GRACE_MS",
    "GraphHoverCard",
    "HoverController",
    "label_natural_width",
    "wrap_to_height",
]

HOVER_DELAY_MS = 300
HOVER_HIDE_GRACE_MS = 250
ELLIPSIS = "\u2026"
#: px kept free between the wrap width and the label width, so the label never re-wraps a line
_WRAP_SLACK = 4


def wrap_to_height(text: str, font: QFont, width: float, max_h: float) -> tuple[str, bool]:
    """Hard-wrap plain ``text`` to ``width`` px in ``font`` (breaking long tokens anywhere) and keep
    the lines that fit in ``max_h`` px. Returns ``(wrapped, truncated)``; when cut, the last kept line
    ends in an ellipsis. The result needs no further wrapping, so a label can never overflow."""
    fm = QFontMetricsF(font)
    width = max(20.0, width - _WRAP_SLACK)
    max_lines = max(1, int(max_h // max(1.0, fm.lineSpacing())))
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    lines: list[str] = []
    for para in text.split("\n"):
        if not para:
            lines.append("")
        else:
            layout = QTextLayout(para, font)
            layout.setTextOption(option)
            layout.beginLayout()
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(width)
                lines.append(para[line.textStart() : line.textStart() + line.textLength()].rstrip())
            layout.endLayout()
        if len(lines) > max_lines:
            break
    if len(lines) <= max_lines:
        return "\n".join(lines), False
    kept = lines[:max_lines]
    last = kept[-1].rstrip()
    while last and fm.horizontalAdvance(last + ELLIPSIS) > width:
        last = last[:-1].rstrip()
    kept[-1] = last + ELLIPSIS
    return "\n".join(kept), True


def label_natural_width(label: QLabel) -> float:
    """The width ``label``'s text wants unwrapped (rich or plain), in px."""
    text = label.text()
    if not text:
        return 0.0
    if label.textFormat() == Qt.TextFormat.PlainText:
        fm = QFontMetricsF(label.font())
        return max(fm.horizontalAdvance(line) for line in text.split("\n"))
    doc = QTextDocument()
    doc.setDefaultFont(label.font())
    doc.setDocumentMargin(0)
    doc.setHtml(text)
    return doc.idealWidth()


class GraphHoverCard(QFrame):
    """A frameless tool-tip window that a :class:`HoverController` places next to a node.

    Content-sized, never scrolling: subclasses fill their labels, call :meth:`fit_width` with the
    labels whose unwrapped width should drive the card's width, then cut long text to a height budget
    with :func:`wrap_to_height` (``MAX_BODY_H`` for the main body) so the card stays within ``MAX_H``."""

    MIN_W = 220
    MAX_W = 440
    MAX_BODY_H = 260
    MAX_H = 480

    def __init__(self, parent: QWidget | None = None, *, orientation: Orientation = Orientation.TOP_DOWN) -> None:
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.orientation = orientation
        self.key = ""
        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.setInterval(HOVER_HIDE_GRACE_MS)
        self.hide_timer.timeout.connect(self.hide)

    def fit_width(self, *labels: QLabel) -> int:
        """Size the card to the widest of ``labels`` (unwrapped), clamped to ``[MIN_W, MAX_W]``; return
        the text width a label gets inside the card at that size."""
        lay = self.layout()
        m = lay.contentsMargins() if lay is not None else None
        pad = (m.left() + m.right()) if m is not None else 0
        natural = max((label_natural_width(lb) for lb in labels), default=0.0)
        width = max(self.MIN_W, min(self.MAX_W, int(math.ceil(natural)) + pad + _WRAP_SLACK))
        self.setFixedWidth(width)
        return width - pad

    def show_at(self, global_pos: QPoint, *, node_rect: QRect | None = None) -> None:
        """Show at ``global_pos`` (TOP_DOWN: just below the node; LEFT_RIGHT: just right of it). With no
        room, flip to the other side of ``node_rect`` (the node's on-screen rect, zoom applied); clamp
        to the screen."""
        self.hide_timer.stop()
        self.adjustSize()
        screen = QGuiApplication.screenAt(global_pos) or QGuiApplication.primaryScreen()
        x, y = global_pos.x(), global_pos.y()
        gap = SHAPE.space_sm
        if screen is not None:
            avail = screen.availableGeometry()
            if self.orientation is Orientation.LEFT_RIGHT:
                if x + self.width() > avail.right() and node_rect is not None:
                    x = node_rect.left() - self.width() - gap
                x = max(avail.left(), min(x, avail.right() - self.width()))
                y = max(avail.top(), min(y, avail.bottom() - self.height()))
            else:
                x = max(avail.left(), min(x, avail.right() - self.width()))
                if y + self.height() > avail.bottom():
                    top = node_rect.top() if node_rect is not None else y
                    y = max(avail.top(), top - self.height() - gap)
        self.move(x, y)
        self.show()

    def enterEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self.hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self.hide_timer.start()
        super().leaveEvent(event)


class HoverController(QObject):
    """Delay / grace wiring between a graph view and its hover card.

    ``fill(key) -> bool`` fills the card for ``key`` and says whether it is ready to show."""

    def __init__(
        self,
        view: Any,
        card: GraphHoverCard,
        fill: Callable[[str], bool],
        *,
        delay_ms: int = HOVER_DELAY_MS,
    ) -> None:
        super().__init__(view)
        self.view = view
        self.card = card
        self.fill = fill
        self.pending = ""
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(delay_ms)
        self.timer.timeout.connect(self._show_pending)
        view.nodeHovered.connect(self._on_hovered)
        view.nodeActivated.connect(lambda _k: self.hide())
        view.nodeContextRequested.connect(lambda _k, _p: self.hide())
        view.installEventFilter(self)

    def _on_hovered(self, key: str) -> None:
        self.pending = key
        if key:
            self.card.hide_timer.stop()
            self.timer.start()
        else:
            self.timer.stop()
            if self.card.isVisible():
                self.card.hide_timer.start()

    def _show_pending(self) -> None:
        if self.pending:
            self.show_now(self.pending)

    def show_now(self, key: str) -> bool:
        """Fill and place the card for ``key`` at once (also the test entry point)."""
        rect = self.view.node_view_rect(key)
        if rect is None or not self.fill(key):
            return False
        vp = self.view.viewport()
        top_left = vp.mapToGlobal(rect.topLeft().toPoint())
        node_rect = QRect(top_left, rect.size().toSize())
        gap = SHAPE.space_xs + 2
        if self.view.params.orientation is Orientation.LEFT_RIGHT:
            anchor = QPoint(node_rect.right() + gap, node_rect.top())
        else:
            anchor = QPoint(node_rect.left(), node_rect.bottom() + gap)
        self.card.key = key
        self.card.show_at(anchor, node_rect=node_rect)
        return True

    def hide(self) -> None:
        self.timer.stop()
        self.pending = ""
        self.card.hide()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if obj is self.view and event.type() == QEvent.Type.Hide:
            self.hide()
        return False
