"""The composer's context ring: a small circular gauge of how full the session's context budget is.

Its own accessory in the composer's action row (:meth:`~.composer.Composer.add_accessory`), right of the
profile label, and independent of it: the label only shows when runtime controls are editable (the api
worker backend), while the ring shows for every session, so it is visible on the default claude_code
backend too. Fed a :class:`~scigent.platforms.qt.contracts.ContextFill` (``CoreFacade.context_fill``,
read off the GUI thread). The arc fills against the effective context budget (``ContextFill.limit``:
the user's budget capped by the model's window), not the raw window; the tooltip names both. Given a ``core`` it fetches the fill itself on :meth:`ContextRing.set_session`,
on :meth:`ContextRing.refresh` (the chat view calls it after a runtime-controls change, which can change
the window) and whenever the session's turn goes non-running (``hub.turnStateChanged``).

Drawn as a RING gauge: a thin, faint circular track with a progress arc stroked along it (round caps),
clockwise from 12 o'clock, its length proportional to the fill. Not a spinner: static (no animation),
and the always-present track shows the arc as "part of a whole". Calm at rest: in the ok range the arc
is the neutral ``muted`` colour; it turns amber (:func:`~scigent.platforms.qt.rendering.theme.warn_color`)
at :data:`PLAN_USAGE_SOFT` and red at :data:`PLAN_USAGE_HARD`. Unknown fill (None) = the track only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QWidget

from scigent.platforms.qt.contracts import PLAN_USAGE_HARD, PLAN_USAGE_SOFT, ContextFill, TurnStatus
from scigent.platforms.qt.rendering.theme import SHAPE, muted_color, palette, status_color, warn_color
from scigent.platforms.qt.rendering.tokens import format_tokens
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade

UNKNOWN_TOOLTIP = "Context: unknown"
#: Track and arc stroke width (px): thin, but heavier than a hairline so the arc reads at glyph size.
RING_STROKE = 2.0


def fill_level(fill: ContextFill | None) -> str:
    """``"unknown"`` | ``"ok"`` | ``"warn"`` (>= soft) | ``"full"`` (>= hard)."""
    if fill is None or fill.window <= 0:
        return "unknown"
    f = fill.fraction
    if f >= PLAN_USAGE_HARD:
        return "full"
    if f >= PLAN_USAGE_SOFT:
        return "warn"
    return "ok"


def tooltip_text(fill: ContextFill | None) -> str:
    """``used / limit`` with the percentage; with a reported budget, also the model's real window."""
    if fill is None or fill.window <= 0:
        return UNKNOWN_TOOLTIP
    limit = fill.limit
    pct = int(100 * fill.used / limit + 0.5)  # half up: 20.5% reads 21%
    if fill.budget <= 0:  # the core reports no budget: the window is the limit
        return f"Context: {format_tokens(fill.used)} / {format_tokens(limit)} tokens ({pct}%)"
    return (
        f"Context: {format_tokens(fill.used)} / {format_tokens(limit)} budget ({pct}%)"
        f" · model window {format_tokens(fill.window)}"
    )


class ContextRing(QWidget):
    """A ``SHAPE.glyph``-sized ring gauge (faint track + progress arc); :meth:`set_fill` updates it.

    ``fillChanged(str)`` carries the new tooltip text (the chat view mirrors it on the profile label's
    accessible description, so keyboard users reach the value there).
    """

    fillChanged = Signal(str)

    def __init__(self, parent: QWidget | None = None, *, core: CoreFacade | None = None, hub: object = None) -> None:
        super().__init__(parent)
        self.setObjectName("contextRing")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAccessibleName("Context window usage")
        self.core = core
        self.session_id = ""
        self._gen = 0
        self.fill: ContextFill | None = None
        self.setFixedSize(self.sizeHint())
        self.set_fill(None)
        signal = getattr(hub, "turnStateChanged", None)
        if signal is not None:
            signal.connect(self._on_turn_state)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(SHAPE.glyph + 2 * SHAPE.space_xs, SHAPE.button_h)

    @property
    def level(self) -> str:
        return fill_level(self.fill)

    # ------------------------------------------------------------------------------------ data
    def set_session(self, session_id: str | None) -> None:
        """Follow ``session_id`` (hidden with no session) and fetch its fill."""
        self.session_id = session_id or ""
        self.setVisible(bool(self.session_id))
        self.refresh()

    def refresh(self) -> None:
        """Re-read ``core.context_fill`` for the session (off the GUI thread); unknown = the bare track."""
        self._gen += 1
        method = getattr(self.core, "context_fill", None)
        if not self.session_id or not callable(method):
            self.set_fill(None)
            return
        gen = self._gen
        run_async(
            method,
            self.session_id,
            on_result=lambda fill: self._apply_fill(gen, fill),
            on_error=lambda _exc: self._apply_fill(gen, None),
            context=self,
        )

    def _apply_fill(self, gen: int, fill: object) -> None:
        if gen == self._gen:
            self.set_fill(fill if isinstance(fill, ContextFill) else None)

    def _on_turn_state(self, status: TurnStatus) -> None:
        if (
            self.session_id
            and getattr(status, "session_id", None) == self.session_id
            and getattr(status, "state", "") != "running"
        ):
            self.refresh()

    def set_fill(self, fill: ContextFill | None) -> None:
        self.fill = fill
        tip = tooltip_text(fill)
        self.setToolTip(tip)
        self.setAccessibleDescription(tip)
        self.update()
        self.fillChanged.emit(tip)

    # ------------------------------------------------------------------------------------ paint
    def arc_color(self) -> QColor:
        level = self.level
        if level == "full":
            return status_color("failed")
        if level == "warn":
            return warn_color()
        return muted_color()  # calm at rest: no accent mark when nothing needs attention

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        t = palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        d = SHAPE.glyph - RING_STROKE  # the stroke straddles the path: keep it inside the glyph box
        rect = QRectF((self.width() - d) / 2, (self.height() - d) / 2, d, d)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(t.hover_border(), RING_STROKE))
        p.drawEllipse(rect)  # the faint track: the "whole"
        if self.fill is not None and self.fill.window > 0 and self.fill.used > 0:
            pen = QPen(self.arc_color(), RING_STROKE)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            if self.fill.fraction >= 1.0:
                p.drawEllipse(rect)
            else:
                span = max(16, round(self.fill.fraction * 360 * 16))  # at least 1 degree (a round-cap dot)
                p.drawArc(rect, 90 * 16, -span)  # clockwise from 12 o'clock
        p.end()
