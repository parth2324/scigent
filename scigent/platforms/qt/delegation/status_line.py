"""``DelegationStatusLine``: the minimal agent status docked in the composer's action row.

Delegation is a drawer tab, not inline cards (TODO.md layout spec). A session can stay active with
running children after the host turn ended, so the chat shows only this status, inline right of the
context ring (``ChatView.add_status_widget``): a dot and "N active", the number of ACTIVE (launching /
running) subagents with the word kept next to it, no arrow (user, 2026-12-23). It always shows,
"0 active" included, so the slot never jumps. Clicking it (or Space / Enter with keyboard focus)
emits :attr:`activated`, and the shell opens the Subagents tab. The tooltip and the accessible name
carry the full whole-tree breakdown (:func:`summary_text`: "3 running · 6 done · 1 failed · 1 stopped"),
because the line is fed the ``ActivitySummary`` of the Subagents panel's model.

Colour (the Subagents roles, ``theme.subagent_color``): steady green (``subagent_done``) while anything
is active, calm grey (``subagent_other``) otherwise; no breathing. Edges flash ONCE (one ~600 ms
rise-and-fall of the dot and the count toward a hue, then the steady state): the accent when a child
starts, red when one fails, ochre (``subagent_interrupted``) when one is interrupted / stopped. Under
reduced motion (``flash.animations_enabled()`` false) there is no flash, only the steady state.
"""

from __future__ import annotations

import math
from typing import Any

from PySide6.QtCore import QEasingCurve, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPaintEvent
from PySide6.QtWidgets import QSizePolicy, QToolButton, QWidget

from scigent.platforms.qt.chrome import paint_rounded_card
from scigent.platforms.qt.delegation.model import ActivitySummary, format_cost
from scigent.platforms.qt.flash import PULSE_MS, animations_enabled
from scigent.platforms.qt.rendering.theme import SHAPE, palette, subagent_color, subagent_text_color

#: flash kind -> the status word whose Subagents colour it flashes toward
FLASH_STATUS: dict[str, str] = {"started": "running", "failed": "failed", "interrupted": "interrupted"}


def summary_text(summary: ActivitySummary) -> str:
    """The full whole-tree breakdown (tooltip / accessible name); ``""`` when there are no children."""
    if not summary.total:
        return ""
    # A child waiting on the user is the most actionable fact, so it leads.
    parts = [f"{summary.needs_you} need{'s' if summary.needs_you == 1 else ''} you"] if summary.needs_you else []
    for count, word in (
        (summary.running, "running"),
        (summary.done, "done"),
        (summary.failed, "failed"),
        (summary.stopped, "stopped"),
    ):
        if count:
            parts.append(f"{count} {word}")
    return " · ".join(parts)


def flash_kind_for(previous: ActivitySummary, summary: ActivitySummary) -> str | None:
    """The one flash an update earns (failed > interrupted > started), or None.

    From an empty baseline (a fresh line, a session switch: the model resets to empty first) only live
    work flashes, so opening a session with old failures does not flash red."""
    if not previous.total:
        return "started" if summary.running else None
    if summary.failed > previous.failed:
        return "failed"
    if summary.stopped > previous.stopped:
        return "interrupted"
    if summary.running > previous.running:
        return "started"
    return None


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
    )


class DelegationStatusLine(QToolButton):
    """Flat, clickable dot + active count; see the module docstring."""

    activated = Signal()

    def __init__(self, parent: QWidget | None = None, *, animate: bool | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("delegationStatusLine")
        self.setAutoRaise(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.summary = ActivitySummary()
        self.animate = animations_enabled() if animate is None else animate
        #: the flash in flight ("started" / "failed" / "interrupted") or None
        self.flash_kind: str | None = None
        self._flash = QVariantAnimation(self)
        self._flash.setStartValue(0.0)
        self._flash.setEndValue(1.0)
        self._flash.setDuration(PULSE_MS)
        self._flash.setEasingCurve(QEasingCurve.Type.Linear)
        self._flash.valueChanged.connect(lambda _v: self.update())
        self._flash.finished.connect(self._end_flash)
        self._phase: float | None = None  # a pinned flash phase (previews), else the animation's
        self.clicked.connect(self.activated)
        self.setAccessibleDescription("Opens the Subagents tab")
        self._keyboard_focus = False
        self._apply_text()

    def focusInEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        reason = event.reason()
        if reason in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
            Qt.FocusReason.ShortcutFocusReason,
        ):
            self._keyboard_focus = True
        elif reason != Qt.FocusReason.ActiveWindowFocusReason:  # window re-activation keeps the cue
            self._keyboard_focus = False
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        if event.reason() != Qt.FocusReason.ActiveWindowFocusReason:
            self._keyboard_focus = False
        super().focusOutEvent(event)
        self.update()

    @property
    def shows_focus(self) -> bool:
        return self.hasFocus() and self._keyboard_focus

    # ------------------------------------------------------------------------------------- API
    def set_summary(self, summary: ActivitySummary) -> None:
        previous, self.summary = self.summary, summary
        kind = flash_kind_for(previous, summary)
        if kind is not None:
            self.flash(kind)
        self._apply_text()
        self.updateGeometry()
        self.update()

    @property
    def active(self) -> int:
        """The number shown: launching / running children anywhere in the tree."""
        return self.summary.running

    def flash(self, kind: str) -> None:
        """One rise-and-fall toward the ``kind`` hue (:data:`FLASH_STATUS`); nothing under reduced motion."""
        if kind not in FLASH_STATUS or not self.animate:
            return
        self.flash_kind = kind
        self._flash.stop()
        self._flash.start()
        self.update()

    def set_flash_phase(self, kind: str | None, phase: float | None) -> None:
        """Pin a flash frame (``phase`` 0..1 of the rise-and-fall; previews and tests)."""
        self._flash.stop()
        self.flash_kind = kind if kind in FLASH_STATUS else None
        self._phase = phase if self.flash_kind else None
        self.update()

    def flash_level(self) -> float:
        """How far the colours are pulled toward the flash hue now (0..1)."""
        if self.flash_kind is None:
            return 0.0
        phase = self._phase if self._phase is not None else float(self._flash.currentValue() or 0.0)
        return math.sin(math.pi * max(0.0, min(1.0, phase)))

    def _end_flash(self) -> None:
        self.flash_kind = None
        self._phase = None
        self.update()

    def _apply_text(self) -> None:
        words = summary_text(self.summary) or "No subagents"
        self.setText(f"{self.active} active")
        cost = f" — {format_cost(self.summary.cost_usd)}" if self.summary.cost_usd else ""
        self.setToolTip(f"{words}{cost}. Show subagents")
        self.setAccessibleName(f"Subagents: {words}")

    # --------------------------------------------------------------------------------- colours
    @property
    def dot_status(self) -> str:
        """The steady state's status word: ``done`` (green) while anything is active, else ``other``."""
        return "done" if self.active else "other"

    def dot_color(self) -> QColor:
        steady = subagent_color(self.dot_status)
        if self.flash_kind is None:
            return steady
        return _mix(steady, subagent_color(FLASH_STATUS[self.flash_kind]), self.flash_level())

    def text_color(self) -> QColor:
        if self.underMouse() or self.shows_focus:
            steady = palette().color("accent")
        elif self.active:
            steady = subagent_text_color("done")
        else:
            steady = palette().color("muted")
        if self.flash_kind is None:
            return steady
        return _mix(steady, subagent_text_color(FLASH_STATUS[self.flash_kind]), self.flash_level())

    # --------------------------------------------------------------------------------- painting
    _DOT = 8
    _PAD = SHAPE.space_sm

    def dot_rect(self) -> QRectF:
        return QRectF(self._PAD, (self.height() - self._DOT) / 2, self._DOT, self._DOT)

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        height = max(SHAPE.button_h, fm.height() + 10)
        label = max(fm.horizontalAdvance(self.text()), fm.horizontalAdvance("0 active"))
        return QSize(self._DOT + 3 * self._PAD + label, height)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        focused = self.shows_focus
        if self.underMouse() or self.isDown() or focused:
            paint_rounded_card(
                painter,
                rect,
                fill=palette().color("accent_fill"),
                border=palette().color("accent") if focused else None,  # the accent is the focus ring
                width=SHAPE.border_rest,
                radius=SHAPE.radius_button,
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.dot_color())
        painter.drawEllipse(self.dot_rect())
        painter.setPen(self.text_color())
        painter.setFont(self.font())
        text_rect = rect.adjusted(self._PAD * 2 + self._DOT, 0, -self._PAD, 0)
        painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), self.text())
        painter.end()
