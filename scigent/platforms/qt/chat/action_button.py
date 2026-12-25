"""``ActionButton``: the composer's ONE primary button (UI_POLISH §5a.4-6, UI_PHASE_B §3 WS3.3).

* idle: the glyph is the session's throttle-mode glyph (``chrome.throttle_glyph_name(mode)``); a click
  emits ``sendClicked``.
* busy (a turn runs): the glyph is ``stop``; a click emits ``stopClicked``.
* idle with nothing to send: DIMMED with ``chrome.set_dimmed`` (QSS paints ``accent_disabled()``) and a
  click is a no-op. The button stays ENABLED: a disabled ``QToolButton`` gets no mouse events, so it
  could not be long-pressed to pick a mode (UI_PHASE_B §1 #12).

A long left press (``LONG_PRESS_MS``) opens the :class:`~.throttle_picker.ThrottlePicker` and swallows the
release-click; while the press is held a thin accent progress stroke traces the body's own rounded
rectangle (``SHAPE.radius_primary``), counter-clockwise from the top centre, over a hairline track of the
full outline and separated from the body by a clear 1 px gap, so the trace reads as distinct from the
accent body in both schemes (not drawn when ``flash.animations_enabled()`` is False). Press-drag-release over a picker row selects it. Right-click
and the Menu key open the same picker. The chosen mode is emitted as ``modeChosen(int)``; the owner
(the composer) stores it and calls :meth:`set_mode`.

A mouse click acts on the state latched at PRESS: if a turn starts or ends while the button is held,
the release does nothing (a press meant as Stop never sends the draft, and vice versa). A press whose
pointer leaves the button (beyond ``_SLOP`` px) is abandoned: the hold is cancelled and the release
is swallowed even if the pointer comes back. Hiding or disabling the button, or deactivating its
window, also cancels a pending hold.
"""

from __future__ import annotations

from typing import Literal

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import (
    QContextMenuEvent,
    QFocusEvent,
    QHideEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QApplication, QToolButton, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.chat.throttle_picker import ThrottlePicker
from scigent.platforms.qt.contracts import DEFAULT_THROTTLE_MODE, ThrottleMode
from scigent.platforms.qt.flash import animations_enabled
from scigent.platforms.qt.rendering.theme import SHAPE, accent_color, palette

LONG_PRESS_MS = 450
#: The progress stroke is not drawn for the first part of the press, so a normal click never flashes it.
_RING_DELAY = 0.2
#: Pointer jitter (px) past the button's edge that does not yet abandon a press.
_SLOP = 4

ButtonState = Literal["idle", "busy"]


def outline_path(rect: QRectF, radius: float) -> QPainterPath:
    """The rounded-rect outline of ``rect`` as ONE counter-clockwise subpath (on screen) starting and
    ending at its top centre: the same sense as the logo's orbit (user, 2026-12-23)."""
    r = max(0.0, min(radius, rect.width() / 2, rect.height() / 2))
    left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
    d = 2 * r
    path = QPainterPath(QPointF(rect.center().x(), top))
    path.lineTo(left + r, top)
    path.arcTo(QRectF(left, top, d, d), 90, 90)
    path.lineTo(left, bottom - r)
    path.arcTo(QRectF(left, bottom - d, d, d), 180, 90)
    path.lineTo(right - r, bottom)
    path.arcTo(QRectF(right - d, bottom - d, d, d), 270, 90)
    path.lineTo(right, top + r)
    path.arcTo(QRectF(right - d, top, d, d), 0, 90)
    path.closeSubpath()
    return path


def progress_path(rect: QRectF, radius: float, fraction: float) -> QPainterPath:
    """The first ``fraction`` (0..1, by length) of :func:`outline_path`: an open polyline, counter-clockwise from the top centre."""
    outline = outline_path(rect, radius)
    fraction = max(0.0, min(1.0, fraction))
    if fraction >= 1.0:
        return outline
    steps = max(2, int(outline.length() * fraction / 2))  # a point every ~2 px is smooth at any size
    part = QPainterPath(outline.pointAtPercent(0.0))
    for i in range(1, steps + 1):
        part.lineTo(outline.pointAtPercent(fraction * i / steps))
    return part


def mode_label(mode: int) -> str:
    try:
        return ThrottleMode(mode).label
    except ValueError:
        return ""


class ActionButton(QToolButton):
    sendClicked = Signal()
    stopClicked = Signal()
    modeChosen = Signal(int)
    pickerOpened = Signal()
    pickerClosed = Signal()  # after focus went back to where it was (if that widget still can take it)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("actionButton")
        self.mode: int = int(DEFAULT_THROTTLE_MODE)
        self.state: ButtonState = "idle"
        self.glyph_name: str = ""
        self._empty = True
        self._swallow_release = False
        #: the state at the left press of the click in progress (None: no mouse press / keyboard click)
        self._press_state: ButtonState | None = None
        self._progress = 0.0
        self.picker: ThrottlePicker | None = None
        #: The pane the picker opens above (the owning composer), so it never covers the text being typed.
        self.picker_frame: QWidget | None = None
        self._focus_before: QWidget | None = None

        chrome.set_variant(self, "primary")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setFixedSize(SHAPE.primary_widget, SHAPE.primary_widget)
        self.setIconSize(QSize(SHAPE.action_glyph, SHAPE.action_glyph))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.DefaultContextMenu)

        self._hold = QTimer(self)
        self._hold.setSingleShot(True)
        self._hold.setInterval(LONG_PRESS_MS)
        self._hold.timeout.connect(self._on_long_press)
        self._ring = QVariantAnimation(self)
        self._ring.setStartValue(0.0)
        self._ring.setEndValue(1.0)
        self._ring.setDuration(LONG_PRESS_MS)
        self._ring.valueChanged.connect(self._on_ring)

        self.clicked.connect(self._on_clicked)
        self._refresh()

    # ------------------------------------------------------------------------------------ state
    def set_mode(self, mode: int) -> None:
        mode = int(mode)
        chrome.throttle_glyph_name(mode)  # ValueError outside 0..3, before anything changes
        if mode != self.mode:
            self.mode = mode
            self._refresh()

    def set_state(self, state: ButtonState) -> None:
        if state != self.state:
            self.state = state
            self._refresh()

    def set_empty(self, empty: bool) -> None:
        """Nothing to send: dimmed (never disabled) while idle."""
        if empty != self._empty:
            self._empty = empty
            self._refresh()

    @property
    def dimmed(self) -> bool:
        return bool(self.property("dimmed"))

    def _refresh(self) -> None:
        busy = self.state == "busy"
        name = "stop" if busy else chrome.throttle_glyph_name(self.mode)
        if name != self.glyph_name:
            self.glyph_name = name
            # Mode glyphs fill the 24 px box (arrow + mark, as approved); the stop outline stays at
            # 20 px, centred in the same icon size (QIcon does not upscale a smaller pixmap).
            size = SHAPE.primary_glyph if busy else SHAPE.action_glyph
            self.setIcon(chrome.glyph_icon(name, role="on_accent", size=size))
        chrome.set_dimmed(self, self._empty and not busy)
        label = mode_label(self.mode)
        if busy:
            self.setAccessibleName(f"Stop ({label})")  # Qt posts QAccessibleEvent(NameChanged)
            self.setToolTip("Stop the running turn (Esc) · Enter queues a message")
        else:
            self.setAccessibleName(f"Send ({label})")
            self.setToolTip(f"Send (Enter) · {label} · hold for modes")

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        kind = event.type()
        if kind == QEvent.Type.ApplicationPaletteChange:
            self.glyph_name = ""  # rebuild the icon in the new scheme's colours
            self._refresh()
        elif kind == QEvent.Type.EnabledChange and not self.isEnabled():
            self.cancel_press()
        elif kind == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self.cancel_press()
        super().changeEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt override
        self.cancel_press()
        super().hideEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt override
        # A popup (the picker itself) taking focus is not an abandoned press.
        if event.reason() != Qt.FocusReason.PopupFocusReason:
            self.cancel_press()
        super().focusOutEvent(event)

    # ------------------------------------------------------------------------------------ clicks
    def _on_clicked(self) -> None:
        latched = self._press_state
        if latched is not None and latched != self.state:
            return  # the turn started / ended while the button was held: the press meant the other action
        if self.state == "busy":
            self.stopClicked.emit()
        elif not self._empty:
            self.sendClicked.emit()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self._swallow_release = False
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_state = self.state
            self._hold.start()
            self._progress = 0.0
            if animations_enabled():
                self._ring.start()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        outside = not self.rect().adjusted(-_SLOP, -_SLOP, _SLOP, _SLOP).contains(event.position().toPoint())
        if self._hold.isActive() and outside:
            self._cancel_hold()
            self._swallow_release = True  # an abandoned press: no click even if the pointer comes back
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self._cancel_hold()
        if self._swallow_release:  # long press opened the picker, or the press was abandoned: no click
            self._swallow_release = False
            self._press_state = None
            self.setDown(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_state = None

    def cancel_press(self) -> None:
        """Public (the composer calls it on a session switch). A held press that can no longer complete: no long press, and its release is not a click."""
        if self._hold.isActive() or self._press_state is not None:
            self._cancel_hold()
            if self._press_state is not None:
                self._swallow_release = True
            self._press_state = None
            self.setDown(False)

    def _cancel_hold(self) -> None:
        self._hold.stop()
        self._ring.stop()
        if self._progress:
            self._progress = 0.0
            self.update()

    def _on_ring(self, value: object) -> None:
        self._progress = float(value)  # type: ignore[arg-type]
        self.update()

    def _on_long_press(self) -> None:
        if not (self.isVisible() and self.isEnabled() and self._press_state is not None):
            self._cancel_hold()  # the press was abandoned (hidden, disabled, session switch)
            return
        self._press_state = None  # the release is swallowed; a later keyboard click uses the live state
        self._ring.stop()
        self._progress = 0.0
        self._swallow_release = True
        self.setDown(False)
        self.update()
        self.open_picker(armed=True)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - right-click / Menu key
        self.open_picker()
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Menu:
            self.open_picker()
            return
        if not self.isDown():
            self._press_state = None  # a keyboard click acts on the live state
        super().keyPressEvent(event)

    # ------------------------------------------------------------------------------------ picker
    def open_picker(self, *, armed: bool = False) -> ThrottlePicker:
        """Show the 4-mode picker above ``picker_frame`` (else the button). ``armed``: a held press may select on release."""
        if self.picker is None:
            self.picker = ThrottlePicker(self)
            self.picker.modeChosen.connect(self.modeChosen.emit)
            self.picker.closed.connect(self._on_picker_closed)
        if not self.picker.isVisible():
            focused = QApplication.focusWidget()
            self._focus_before = focused if focused is not None and focused is not self.picker else None
            self.picker.set_current(self.mode)
            self.picker.popup_above(self, armed=armed, frame=self.picker_frame)
            self.pickerOpened.emit()
        return self.picker

    def _on_picker_closed(self) -> None:
        """Give focus back to the widget that had it when the picker opened (else the owner decides)."""
        target, self._focus_before = self._focus_before, None
        try:
            usable = target is not None and target.isVisible() and target.isEnabled()
        except RuntimeError:  # deleted meanwhile
            usable = False
        if usable and target is not None:
            target.setFocus(Qt.FocusReason.PopupFocusReason)
        self.pickerClosed.emit()

    # ------------------------------------------------------------------------------------ paint
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if self._progress <= _RING_DELAY or not animations_enabled():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = SHAPE.focus_ring
        # concentric with the primary BODY (the widget adds a ring margin around it): the stroke sits
        # outside the body, a clear 1 px gap away (so it never reads as the accent body's edge), with the
        # body's radius grown by the same gap, so the roundness matches
        margin = (self.width() - SHAPE.primary_size) / 2
        gap = min(width / 2 + 1.0, margin - width / 2)
        body = QRectF(self.rect()).adjusted(margin, margin, -margin, -margin)
        rect = body.adjusted(-gap, -gap, gap, gap)
        radius = SHAPE.radius_primary + gap
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(palette().hover_border(), SHAPE.border_rest))  # the track: the whole outline, faint
        p.drawPath(outline_path(rect, radius))
        pen = QPen(accent_color(), width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        span = (self._progress - _RING_DELAY) / (1 - _RING_DELAY)
        p.drawPath(progress_path(rect, radius, span))  # the body's shape, counter-clockwise
        p.end()
