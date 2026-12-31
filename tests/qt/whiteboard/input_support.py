"""Synthetic mouse, wheel and key input for the whiteboard Qt tests."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

NO_MODS = Qt.KeyboardModifier.NoModifier


def mouse(
    widget: QWidget,
    kind: QEvent.Type,
    pos: Sequence[float],
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    mods: Qt.KeyboardModifier = NO_MODS,
) -> None:
    """Send one mouse event of ``kind`` at widget point ``pos``."""
    local = QPointF(*pos)
    held = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else button
    if kind == QEvent.Type.MouseMove:
        button = Qt.MouseButton.NoButton
    event = QMouseEvent(kind, local, widget.mapToGlobal(local), button, held, mods)
    QApplication.sendEvent(widget, event)


def drag(
    widget: QWidget,
    points: Sequence[Sequence[float]],
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    mods: Qt.KeyboardModifier = NO_MODS,
) -> None:
    """Press at the first point, move through the rest and release at the last."""
    mouse(widget, QEvent.Type.MouseButtonPress, points[0], button, mods)
    for p in points[1:]:
        mouse(widget, QEvent.Type.MouseMove, p, button, mods)
    mouse(widget, QEvent.Type.MouseButtonRelease, points[-1], button, mods)


def click(widget: QWidget, pos: Sequence[float], mods: Qt.KeyboardModifier = NO_MODS) -> None:
    """A left click at ``pos``."""
    drag(widget, [pos], mods=mods)


def wheel(widget: QWidget, pos: Sequence[float], dy: int, mods: Qt.KeyboardModifier = NO_MODS) -> None:
    """A vertical wheel turn of ``dy`` eighths of a degree at ``pos``."""
    local = QPointF(*pos)
    event = QWheelEvent(
        local,
        widget.mapToGlobal(local),
        QPoint(0, 0),
        QPoint(0, dy),
        Qt.MouseButton.NoButton,
        mods,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, event)


def key(widget: QWidget, k: Qt.Key, mods: Qt.KeyboardModifier = NO_MODS) -> QKeyEvent:
    """Send a key press to ``widget`` and return the event, to check whether it was accepted."""
    event = QKeyEvent(QEvent.Type.KeyPress, k, mods)
    QApplication.sendEvent(widget, event)
    return event
