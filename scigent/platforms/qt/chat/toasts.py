"""``ToastOverlay``: transient, non-modal notifications stacked in the top-right of a host widget.

Fed by ``hub.notification`` (child finished, review escalation, …) and by local errors
(:meth:`ToastOverlay.show_message`). Clicking a toast for another session switches to it via
``hub.set_active_session``. When the window is not active the app also requests attention
(``QApplication.alert``) so a finished background job is noticed. Never written into the transcript.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QMouseEvent, QPainter, QPaintEvent, QPalette
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QStyle, QToolButton, QVBoxLayout, QWidget

from scigent.platforms.qt.chrome import paint_rounded_card, set_glyph, set_variant
from scigent.platforms.qt.contracts import Notification
from scigent.platforms.qt.rendering.theme import SHAPE, palette

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.events import EventHub

TOAST_MS = 6000
MAX_TOASTS = 4
TOAST_WIDTH = 340
_CLOSE_GLYPH = SHAPE.glyph - SHAPE.space_xs  # a quiet dismiss glyph, smaller than toolbar glyphs


class Toast(QFrame):
    clicked = Signal()
    dismissed = Signal()

    def __init__(self, title: str, body: str, level: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("toast")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAutoFillBackground(False)  # painted: a radius_popup card with a hairline (paintEvent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.level = level
        icon_kind = {
            "error": QStyle.StandardPixmap.SP_MessageBoxCritical,
            "warning": QStyle.StandardPixmap.SP_MessageBoxWarning,
        }.get(level, QStyle.StandardPixmap.SP_MessageBoxInformation)
        icon = QLabel(self)
        icon.setPixmap(self.style().standardIcon(icon_kind).pixmap(18, 18))
        self.title = QLabel(title, self)
        f = self.title.font()
        f.setBold(True)
        self.title.setFont(f)
        self.body = QLabel(body, self)
        self.body.setWordWrap(True)
        close = QToolButton(self)
        self.close_button = close
        set_glyph(close, "close", size=_CLOSE_GLYPH)
        set_variant(close, "icon")
        close.setToolTip("Dismiss")
        close.setAccessibleName("Dismiss")
        close.clicked.connect(self.dismissed.emit)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(self.title)
        text.addWidget(self.body)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 8, 6, 8)
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(text, 1)
        row.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(TOAST_MS)
        self.timer.timeout.connect(self.dismissed.emit)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        try:
            paint_rounded_card(
                p,
                QRectF(self.rect()),
                fill=self.palette().color(QPalette.ColorRole.Window),
                border=palette().hover_border(),
                width=SHAPE.border_rest,
                radius=SHAPE.radius_popup,
            )
        finally:
            p.end()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def enterEvent(self, event: QEvent) -> None:  # noqa: N802
        self.timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self.timer.start()
        super().leaveEvent(event)


_KIND_TITLES = {
    "child_finished": "Delegation finished",
    "review_escalation": "Review needs attention",
    "job_finished": "Background job finished",
}


class ToastOverlay(QObject):
    """Manages toasts as children of ``host`` (repositioned on resize)."""

    activated = Signal(object)  # Notification | None

    def __init__(self, hub: EventHub, host: QWidget) -> None:
        super().__init__(host)
        self.hub = hub
        self.host = host
        self.toasts: list[Toast] = []
        host.installEventFilter(self)
        hub.notification.connect(self.show_notification)

    def show_notification(self, note: Notification) -> Toast:
        title = _KIND_TITLES.get(note.kind, note.kind.replace("_", " ").capitalize())
        level = "warning" if (note.severity or "").lower() in ("high", "warning", "critical") else "info"
        if note.kind == "review_escalation":
            level = "warning"
        toast = self._add(title, note.summary, level)
        toast.clicked.connect(lambda n=note, t=toast: self._activate(n, t))
        window = self.host.window()
        if window is not None and not window.isActiveWindow():
            QApplication.alert(window, 0)
        return toast

    def show_message(self, title: str, body: str, level: str = "error") -> Toast:
        toast = self._add(title, body, level)
        toast.clicked.connect(lambda t=toast: self._remove(t))
        return toast

    def _add(self, title: str, body: str, level: str) -> Toast:
        toast = Toast(title, body, level, self.host)
        toast.dismissed.connect(lambda t=toast: self._remove(t))
        self.toasts.append(toast)
        while len(self.toasts) > MAX_TOASTS:
            self._remove(self.toasts[0])
        toast.setFixedWidth(min(TOAST_WIDTH, max(200, self.host.width() - 24)))
        toast.adjustSize()
        toast.show()
        toast.raise_()
        toast.timer.start()
        self._relayout()
        return toast

    def _activate(self, note: Notification, toast: Toast) -> None:
        if note.session_id and note.session_id != self.hub.active_session_id:
            self.hub.set_active_session(note.session_id)
        self.activated.emit(note)
        self._remove(toast)

    def _remove(self, toast: Toast) -> None:
        if toast in self.toasts:
            self.toasts.remove(toast)
            toast.hide()
            toast.deleteLater()
            self._relayout()

    def _relayout(self) -> None:
        y = 10
        for toast in reversed(self.toasts):
            toast.move(self.host.width() - toast.width() - 12, y)
            toast.raise_()
            y += toast.height() + 6

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if obj is self.host and event.type() == QEvent.Type.Resize:
            self._relayout()
        return False
