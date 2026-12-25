"""``ThrottlePicker``: the 4-mode autonomy picker opened from the composer's action button.

A ``Qt.Popup`` opened above the composer pane, right-aligned to the button (clamped to the screen;
falls back to just above the button when there is no room), one row per
:class:`~scigent.platforms.qt.contracts.ThrottleMode`: the mode's glyph (the same one the action button
shows, so the mapping is learned where it is chosen), its label and its one-line description. The
current mode is checked.

Keys: Up/Down move, 1-4 choose directly, Enter/Return/Space choose the highlighted row, Esc closes.
Mouse: click a row; or, when opened by a long press (``armed``), release over a row.
Labels and descriptions are UI text (``ThrottleMode.label`` / ``.description``), never model-facing.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics, QHideEvent, QKeyEvent, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import QFrame, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import ThrottleMode
from scigent.platforms.qt.rendering.theme import SHAPE, palette, with_alpha

_ROW_PAD = SHAPE.space_sm
_GLYPH = SHAPE.glyph


class ThrottlePicker(QFrame):
    modeChosen = Signal(int)
    closed = Signal()  # hidden (chosen, Esc, or a click outside)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("throttlePicker")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName("Throttle mode")
        self.modes: tuple[ThrottleMode, ...] = tuple(ThrottleMode)
        self.current: int = int(ThrottleMode.AUTONOMOUS)
        self.highlighted: int = self.current
        self.armed = False  # opened by a held press: a release over a row selects it
        self._pressed = False

    # ------------------------------------------------------------------------------------ API
    def labels(self) -> list[str]:
        return [m.label for m in self.modes]

    def set_current(self, mode: int) -> None:
        self.current = int(mode)
        self._highlight(self.current)

    def popup_above(self, anchor: QWidget, *, armed: bool = False, frame: QWidget | None = None) -> None:
        """Show right-aligned to ``anchor``, clamped to its screen.

        With ``frame`` (the composer pane) the picker sits ABOVE the whole frame, so it never covers the
        text being typed: bottom edge ``SHAPE.space_xs`` above the frame's top edge, right edge on the
        anchor's right edge. Without a frame, or when the screen has no room above it, the picker falls
        back to sitting just above the anchor (or below it when even that does not fit).
        """
        self.armed = armed
        self._pressed = False
        size = self.sizeHint()
        self.resize(size)
        gap = SHAPE.space_xs
        pos = anchor.mapToGlobal(QPoint(anchor.width() - size.width(), -size.height() - gap))
        screen = anchor.screen()
        area = screen.availableGeometry() if screen is not None else None
        above_frame = False
        if frame is not None:
            frame_top = frame.mapToGlobal(QPoint(0, 0)).y()
            y = frame_top - gap - size.height()
            if area is None or y >= area.top():
                pos.setY(y)
                above_frame = True
        if area is not None:
            if not above_frame and pos.y() < area.top():  # no room above: open below
                pos.setY(anchor.mapToGlobal(QPoint(0, anchor.height() + gap)).y())
            pos.setX(max(area.left(), min(pos.x(), area.right() - size.width() + 1)))
            pos.setY(max(area.top(), min(pos.y(), area.bottom() - size.height() + 1)))
        self.move(pos)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def choose(self, mode: int) -> None:
        self.hide()
        self.modeChosen.emit(int(mode))

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt override
        super().hideEvent(event)
        self.closed.emit()

    # ------------------------------------------------------------------------------------ geometry
    def _fonts(self) -> tuple[QFont, QFont]:
        title = QFont(self.font())
        title.setWeight(QFont.Weight.DemiBold)
        small = QFont(self.font())
        small.setPointSizeF(max(7.0, self.font().pointSizeF() * 0.9))
        return title, small

    def _row_height(self) -> int:
        title, small = self._fonts()
        return QFontMetrics(title).height() + QFontMetrics(small).height() + 2 * _ROW_PAD

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        title, small = self._fonts()
        fm_t, fm_s = QFontMetrics(title), QFontMetrics(small)
        text_w = max(
            max(fm_t.horizontalAdvance(m.label) for m in self.modes),
            max(fm_s.horizontalAdvance(m.description) for m in self.modes),
        )
        pad = SHAPE.space_xs
        w = pad * 2 + _ROW_PAD * 3 + _GLYPH + text_w + _ROW_PAD
        h = pad * 2 + self._row_height() * len(self.modes)
        return QSize(w, h)

    def row_rect(self, index: int) -> QRect:
        pad = SHAPE.space_xs
        rh = self._row_height()
        return QRect(pad, pad + index * rh, self.width() - 2 * pad, rh)

    def row_at(self, pos: QPoint) -> int | None:
        for i in range(len(self.modes)):
            if self.row_rect(i).contains(pos):
                return i
        return None

    # ------------------------------------------------------------------------------------ input
    def _highlight(self, index: int) -> None:
        index = max(0, min(len(self.modes) - 1, index))
        if index != self.highlighted:
            self.highlighted = index
            self.update()
        mode = self.modes[index]
        # The name carries the highlighted row so a screen reader announces each move (setAccessibleName
        # posts NameChanged); the description is the row's one-line explanation.
        self.setAccessibleName(f"Throttle mode: {mode.label}, {index + 1} of {len(self.modes)}")
        self.setAccessibleDescription(mode.description)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        key = event.key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            step = -1 if key == Qt.Key.Key_Up else 1
            self._highlight((self.highlighted + step) % len(self.modes))
            return
        if Qt.Key.Key_1 <= key <= Qt.Key.Key_4:
            self.choose(int(key) - int(Qt.Key.Key_1))
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.choose(self.highlighted)
            return
        if key == Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        row = self.row_at(event.position().toPoint())
        if row is not None:
            self._highlight(row)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if not self.rect().contains(event.position().toPoint()):
            super().mousePressEvent(event)  # a press outside a Qt.Popup closes it
            return
        self._pressed = True
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        row = self.row_at(event.position().toPoint())
        selecting = self._pressed or self.armed
        self._pressed = False
        self.armed = False
        if selecting and row is not None:
            self.choose(row)
        event.accept()

    # ------------------------------------------------------------------------------------ paint
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        t = palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        chrome.paint_rounded_card(
            p,
            QRectF(self.rect()),
            fill=t.color("window_base"),
            border=t.hairline(),
            width=SHAPE.border_rest,
            radius=SHAPE.radius_popup,
        )
        title, small = self._fonts()
        fm_t = QFontMetrics(title)
        for i, mode in enumerate(self.modes):
            r = self.row_rect(i)
            if i == self.highlighted:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(t.hover_fill())
                p.drawRoundedRect(QRectF(r), SHAPE.radius_button, SHAPE.radius_button)
            if i == self.current:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(with_alpha(t.accent, 0.14))
                p.drawRoundedRect(QRectF(r), SHAPE.radius_button, SHAPE.radius_button)
            role = "accent" if i == self.current else "text"
            icon = chrome.glyph_icon(chrome.throttle_glyph_name(int(mode)), role=role, size=_GLYPH)
            gy = r.top() + (r.height() - _GLYPH) // 2
            icon.paint(p, QRect(r.left() + _ROW_PAD, gy, _GLYPH, _GLYPH))
            x = r.left() + _ROW_PAD * 2 + _GLYPH
            p.setFont(title)
            p.setPen(t.color("accent") if i == self.current else t.color("text"))
            p.drawText(x, r.top() + _ROW_PAD + fm_t.ascent(), mode.label)
            p.setFont(small)
            p.setPen(t.color("muted"))
            p.drawText(x, r.top() + _ROW_PAD + fm_t.height() + QFontMetrics(small).ascent(), mode.description)
        p.end()
