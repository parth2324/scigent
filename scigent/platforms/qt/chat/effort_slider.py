"""``EffortSlider``: the magnetic, dotted reasoning-effort slider (UI_POLISH §5a.3, UI_PHASE_B WS3.5).

Discrete levels (``RuntimeControls.efforts``: low / medium / high / xhigh) on a thick, fully rounded
track (``SHAPE.slider_track``, ``hairline()`` fill) with one faded dot per level (``muted`` at α 0.35;
``on_accent`` at α 0.45 where the accent fill covers it, so every level stays visible).
The segment up to the handle is filled with the accent; the handle is a ``window_base`` disc with an
accent border. Small muted level names sit under the dots.

Magnetic: while dragging, the handle snaps onto a dot once it is within ``SNAP_FRACTION`` × the dot
spacing; on release it settles on the nearest dot (a ``SETTLE_MS`` animation when animations are on).
It never rests between dots. Keys: Left/Right step one dot, Home/End go to the ends. Only a left
release ends a drag. The focus ring is drawn for keyboard focus only (Tab / Backtab / Shortcut
reasons), like ``chrome.FocusRing``; a mouse press hides it.

``valueChanged(str)`` fires only on a release or a key press that changed the level — never while
dragging and never from :meth:`set_value`. The accessible description (and a
``QAccessibleValueChangeEvent``) carries the level name.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleValueChangeEvent,
    QFocusEvent,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from scigent.platforms.qt.flash import animations_enabled
from scigent.platforms.qt.rendering.theme import SHAPE, palette, with_alpha

SNAP_FRACTION = 0.35
SETTLE_MS = 120
DOT_ALPHA = 0.35
#: Level dots on the accent-filled segment (``on_accent``).
FILLED_DOT_ALPHA = 0.45
_KEYBOARD_REASONS = (
    Qt.FocusReason.TabFocusReason,
    Qt.FocusReason.BacktabFocusReason,
    Qt.FocusReason.ShortcutFocusReason,
)


class EffortSlider(QWidget):
    valueChanged = Signal(str)

    def __init__(self, parent: QWidget | None = None, levels: Sequence[str] = ()) -> None:
        super().__init__(parent)
        self.setObjectName("effortSlider")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Reasoning effort")
        self.levels: tuple[str, ...] = ()
        self._index = 0
        self._pos = 0.0  # visual handle position in dot units (0 .. n-1)
        self._dragging = False
        self._press_index = 0
        self._keyboard_focus = False
        self._settle = QVariantAnimation(self)
        self._settle.setDuration(SETTLE_MS)
        self._settle.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._settle.valueChanged.connect(self._on_settle)
        self.set_levels(levels)

    # ------------------------------------------------------------------------------------ API
    def set_levels(self, levels: Sequence[str]) -> None:
        current = self.value()
        self.levels = tuple(levels)
        self._index = self.levels.index(current) if current in self.levels else 0
        self._pos = float(self._index)
        self._announce()
        self.updateGeometry()
        self.update()

    def value(self) -> str:
        return self.levels[self._index] if self.levels else ""

    def index(self) -> int:
        return self._index

    def handle_position(self) -> float:
        """The handle's visual position in dot units (a whole number whenever it is at rest)."""
        return self._pos

    def set_value(self, value: str) -> None:
        """Select ``value`` silently (no ``valueChanged``); unknown values are ignored."""
        if value in self.levels:
            self._settle.stop()
            self._index = self.levels.index(value)
            self._pos = float(self._index)
            self._announce()
            self.update()

    # ------------------------------------------------------------------------------------ geometry
    def _label_font(self) -> QFont:
        f = QFont(self.font())
        f.setPointSizeF(max(7.0, self.font().pointSizeF() * 0.85))
        return f

    def _x_range(self) -> tuple[float, float]:
        fm = QFontMetrics(self._label_font())
        widest = max((fm.horizontalAdvance(lv) for lv in self.levels), default=0)
        half = max(SHAPE.slider_handle / 2 + SHAPE.focus_ring, widest / 2) + 1
        return half, max(half, self.width() - half)

    def spacing(self) -> float:
        x0, x1 = self._x_range()
        return (x1 - x0) / (len(self.levels) - 1) if len(self.levels) > 1 else 0.0

    def track_y(self) -> float:
        return SHAPE.focus_ring + SHAPE.slider_handle / 2

    def dot_center(self, index: int) -> QPointF:
        x0, _x1 = self._x_range()
        return QPointF(x0 + index * self.spacing(), self.track_y())

    def _x_for(self, pos: float) -> float:
        x0, _x1 = self._x_range()
        return x0 + pos * self.spacing()

    def _pos_for(self, x: float) -> float:
        if len(self.levels) < 2:
            return 0.0
        x0, _x1 = self._x_range()
        raw = (x - x0) / self.spacing()
        return max(0.0, min(float(len(self.levels) - 1), raw))

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        fm = QFontMetrics(self._label_font())
        h = int(2 * SHAPE.focus_ring + SHAPE.slider_handle + SHAPE.space_xs + fm.height())
        return QSize(max(160, len(self.levels) * 56), h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(len(self.levels) * 36, self.sizeHint().height())

    # ------------------------------------------------------------------------------------ input
    @staticmethod
    def magnet(raw: float) -> float:
        """Snap ``raw`` onto the nearest dot when within ``SNAP_FRACTION`` of it."""
        nearest = round(raw)
        return float(nearest) if abs(raw - nearest) <= SNAP_FRACTION else raw

    @property
    def shows_focus(self) -> bool:
        """Whether the focus ring is drawn (keyboard focus only)."""
        return self.hasFocus() and self._keyboard_focus

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt override
        reason = event.reason()
        if reason in _KEYBOARD_REASONS:
            self._keyboard_focus = True
        elif reason != Qt.FocusReason.ActiveWindowFocusReason:  # window re-activation keeps the cue
            self._keyboard_focus = False
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt override
        if event.reason() != Qt.FocusReason.ActiveWindowFocusReason:
            self._keyboard_focus = False
        super().focusOutEvent(event)
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._keyboard_focus:
            self._keyboard_focus = False
            self.update()
        if event.button() != Qt.MouseButton.LeftButton or not self.levels:
            super().mousePressEvent(event)
            return
        self._settle.stop()
        self._dragging = True
        self._press_index = self._index
        self._pos = self.magnet(self._pos_for(event.position().x()))
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._dragging:
            self._pos = self.magnet(self._pos_for(event.position().x()))
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if not self._dragging:
            super().mouseReleaseEvent(event)
            return
        if event.button() != Qt.MouseButton.LeftButton:  # another button's release does not end the drag
            event.accept()
            return
        self._dragging = False
        self._pos = self._pos_for(event.position().x())
        target = int(round(self._pos))
        self._settle_to(target)
        self._commit(target, self._press_index)
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if not self.levels:
            super().keyPressEvent(event)
            return
        key, last = event.key(), len(self.levels) - 1
        targets = {
            Qt.Key.Key_Left: self._index - 1,
            Qt.Key.Key_Down: self._index - 1,
            Qt.Key.Key_Right: self._index + 1,
            Qt.Key.Key_Up: self._index + 1,
            Qt.Key.Key_Home: 0,
            Qt.Key.Key_End: last,
        }
        if key not in targets:
            super().keyPressEvent(event)
            return
        target = max(0, min(last, targets[key]))
        before = self._index
        self._settle_to(target)
        self._commit(target, before)
        event.accept()

    def _settle_to(self, target: int) -> None:
        self._settle.stop()
        if animations_enabled() and abs(self._pos - target) > 1e-6:
            self._settle.setStartValue(float(self._pos))
            self._settle.setEndValue(float(target))
            self._settle.start()
        else:
            self._pos = float(target)
            self.update()

    def _on_settle(self, value: object) -> None:
        self._pos = float(value)  # type: ignore[arg-type]
        self.update()

    def _commit(self, target: int, before: int) -> None:
        self._index = target
        self._announce()
        if target != before:
            self.valueChanged.emit(self.levels[target])

    def _announce(self) -> None:
        value = self.value()
        self.setAccessibleDescription(value)
        self.setToolTip(f"Reasoning effort: {value}" if value else "Reasoning effort")
        if QAccessible.isActive():
            QAccessible.updateAccessibility(QAccessibleValueChangeEvent(self, value))

    # ------------------------------------------------------------------------------------ paint
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        if not self.levels:
            return
        t = palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        x0, x1 = self._x_range()
        y = self.track_y()
        th = SHAPE.slider_track
        track = QRectF(x0 - th / 2, y - th / 2, (x1 - x0) + th, th)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(t.hairline())
        p.drawRoundedRect(track, th / 2, th / 2)
        hx = self._x_for(self._pos)
        filled = QRectF(track.left(), track.top(), (hx - x0) + th, th)
        p.setBrush(t.color("accent"))
        p.drawRoundedRect(filled, th / 2, th / 2)
        dot = SHAPE.slider_dot
        empty_dot, filled_dot = with_alpha(t.muted, DOT_ALPHA), with_alpha(t.on_accent, FILLED_DOT_ALPHA)
        for i in range(len(self.levels)):
            c = self.dot_center(i)
            if abs(c.x() - hx) < SHAPE.slider_handle / 2:
                continue  # under the handle
            p.setBrush(filled_dot if c.x() < hx else empty_dot)
            p.drawEllipse(c, dot / 2, dot / 2)
        # handle
        r = SHAPE.slider_handle / 2
        pen = QPen(t.color("accent"), SHAPE.border_active)
        p.setPen(pen)
        p.setBrush(t.color("window_base"))
        p.drawEllipse(QPointF(hx, y), r - SHAPE.border_active / 2, r - SHAPE.border_active / 2)
        if self.shows_focus:
            ring = QPen(with_alpha(t.accent, 0.55), SHAPE.focus_ring)
            p.setPen(ring)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(hx, y), r + SHAPE.focus_ring / 2, r + SHAPE.focus_ring / 2)
        # level names
        p.setFont(self._label_font())
        fm = QFontMetrics(self._label_font())
        top = y + r + SHAPE.space_xs
        for i, level in enumerate(self.levels):
            c = self.dot_center(i)
            p.setPen(t.color("text") if i == self._index else t.color("muted"))
            w = fm.horizontalAdvance(level)
            p.drawText(QPointF(c.x() - w / 2, top + fm.ascent()), level)
        p.end()
