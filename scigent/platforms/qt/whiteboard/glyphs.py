"""Line-art glyphs shared by the whiteboard toolbar and canvas, drawn in a ``UNIT`` box."""

from __future__ import annotations

from functools import cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QCursor, QPainter, QPen, QPixmap

from scigent.platforms.qt.rendering.theme import palette
from scigent.whiteboard.model import COLOURS

UNIT = 24.0
CURSOR_PX = 32
ERASER_TIP = (5.0, 18.5)


def line_pen(p: QPainter, colour: QColor) -> None:
    """Set a round-capped 2-unit outline pen in ``colour`` and no fill."""
    pen = QPen(colour, 2.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)


def draw_eraser(p: QPainter, colour: QColor) -> None:
    """A tilted eraser block with a filled tip, resting on a line."""
    line_pen(p, colour)
    p.drawLine(QPointF(11, 20.5), QPointF(20.5, 20.5))
    p.translate(11.5, 12)
    p.rotate(-45)
    p.drawRect(QRectF(-9, -4.5, 18, 9))
    p.setBrush(colour)
    p.drawRect(QRectF(-9, -4.5, 7, 9))


@cache
def eraser_cursor() -> QCursor:
    """An eraser cursor whose hotspot is the eraser's tip, haloed in the paper colour so it shows on any ink."""
    dpr = 2.0
    px = round(CURSOR_PX * dpr)
    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.GlobalColor.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(px / UNIT, px / UNIT)
    paper = QColor(palette().paper)
    halo = QPen(paper, 4.0)
    halo.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.save()
    p.translate(11.5, 12)
    p.rotate(-45)
    p.setPen(halo)
    p.setBrush(paper)
    p.drawRect(QRectF(-9, -4.5, 18, 9))
    p.restore()
    draw_eraser(p, QColor(COLOURS["black"]))
    p.end()
    pixmap.setDevicePixelRatio(dpr)
    scale = CURSOR_PX / UNIT
    return QCursor(pixmap, round(ERASER_TIP[0] * scale), round(ERASER_TIP[1] * scale))
