"""``UsageBanner``: a calm one-line banner above the composer for the usage limits (throttling plan B, T3).

Fed by ``CoreFacade.usage_state(session_id)`` (read off the GUI thread) → a
:class:`~scigent.platforms.qt.contracts.UsageLimitState`, whose :attr:`~.UsageLimitState.banner` picks
one of four looks:

* ``none``   — hidden (below the soft limit, nothing parked);
* ``soft``   — 80 %: AMBER (:func:`~scigent.platforms.qt.rendering.theme.warn_color`): new subagents
  wait, running work is asked to wrap up;
* ``hard``   — 95 %: RED (the ``failed`` status role): running work is being paused and saved;
* ``parked`` — THIS session is ``paused_quota`` / ``paused_memory`` / ``paused_budget``: the neutral ``stopped`` role
  (nothing is wrong any more; the session simply waits). Nothing resumes on its own; the user's next
  message does, so the banner says so.

Calm by design: a faint tint of the role colour, a hairline-weight border in it, a small dot, the text
in the normal text colour, no icon flashing and no animation. A dismiss button hides the banner until
its kind (or the session's parked status) changes. Colours come only from theme tokens.

Refreshes on :meth:`UsageBanner.set_session`, on ``hub.turnStateChanged`` / ``hub.sessionUpserted`` (a
turn ending or a park changes the picture) and every :data:`POLL_MS` (a window resets without events).
All banner text is UI text, never model-facing.
"""

from __future__ import annotations

import dataclasses
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPaintEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import UsageBanner as BannerKind
from scigent.platforms.qt.contracts import UsageLimitState
from scigent.platforms.qt.rendering.theme import SHAPE, status_color, warn_color, with_alpha
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade

#: Re-read cadence while a session is shown (windows reset without any event).
POLL_MS = 15_000
_DOT = 8
_CLOSE_GLYPH = SHAPE.glyph - SHAPE.space_xs
_WINDOW_NAMES = {"five_hour": "5-hour", "seven_day": "weekly"}


def _when(epoch: float | None, *, now: float | None = None) -> str | None:
    """``"14:30"`` within a day, else ``"Mon 14:30"``; None for an unknown or past time."""
    if epoch is None:
        return None
    now = time.time() if now is None else now
    if epoch <= now:
        return None
    lt = time.localtime(epoch)
    return time.strftime("%H:%M" if epoch - now < 86_400 else "%a %H:%M", lt)


def banner_text(state: UsageLimitState, *, now: float | None = None) -> str:
    """The banner's sentence for ``state`` (empty for ``none``)."""
    kind = state.banner
    if kind == "none":
        return ""
    when = _when(state.resets_at, now=now)
    if kind == "parked":
        if state.parked == "paused_memory":
            return "This session was paused to free memory. Its progress is saved; send a message to continue."
        if state.parked == "paused_budget":
            return "Paused: turn budget reached"
        tail = f" (the limit resets at {when})" if when else ""
        return (
            "This session is paused at the usage limit. Its progress is saved and nothing resumes on its "
            f"own; send a message to continue{tail}."
        )
    window = _WINDOW_NAMES.get(state.window or "", "plan")
    if state.utilization is not None:
        pct = int(round(max(0.0, min(1.0, state.utilization)) * 100))
        head = f"Usage is at {pct}% of your {window} limit."
    else:
        head = "You are near your usage limit." if kind == "soft" else "Your usage limit is reached."
    if kind == "soft":
        body = " New subagents wait, and running work is asked to wrap up."
    else:
        body = " Running work is being paused and saved; nothing is lost."
    reset = f" Resets at {when}." if when else ""
    return head + body + reset


def banner_color(kind: BannerKind) -> QColor:
    """The role colour of a banner kind: amber (soft), red (hard), neutral (parked)."""
    if kind == "soft":
        return warn_color()
    if kind == "hard":
        return status_color("failed")
    return status_color("stopped")


class UsageBanner(QFrame):
    """One calm line; hidden unless a limit or a park needs saying."""

    def __init__(self, core: CoreFacade | None = None, hub: object = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("usageBanner")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Usage limit")
        self.core = core
        self.session_id = ""
        self.state = UsageLimitState()
        self._gen = 0
        #: what the user dismissed (:meth:`_dismiss_key`); the banner stays hidden while it still applies
        self._dismissed: tuple[str, str] | None = None

        self.label = QLabel(self)
        self.label.setObjectName("usageBannerText")
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.close_button = QToolButton(self)
        chrome.set_glyph(self.close_button, "close", size=_CLOSE_GLYPH)
        chrome.set_variant(self.close_button, "icon")
        self.close_button.setToolTip("Dismiss")
        self.close_button.setAccessibleName("Dismiss usage banner")
        self.close_button.clicked.connect(self.dismiss)
        row = QHBoxLayout(self)
        row.setContentsMargins(SHAPE.space_md + _DOT + SHAPE.space_sm, SHAPE.space_xs, SHAPE.space_xs, SHAPE.space_xs)
        row.setSpacing(SHAPE.space_sm)
        row.addWidget(self.label, 1)
        row.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)

        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.refresh)
        turn_signal = getattr(hub, "turnStateChanged", None)
        if turn_signal is not None:
            turn_signal.connect(self._on_turn_state)
        session_signal = getattr(hub, "sessionUpserted", None)
        if session_signal is not None:
            session_signal.connect(self._on_session_upserted)
        self.hide()

    @property
    def kind(self) -> BannerKind:
        return self.state.banner

    # ------------------------------------------------------------------------------------ data
    def set_session(self, session_id: str | None) -> None:
        self.session_id = session_id or ""
        self.set_state(dataclasses.replace(self.state, parked=None))  # the level is global; parked is not
        if self.session_id:
            self.timer.start()
        else:
            self.timer.stop()
        self.refresh()

    def refresh(self) -> None:
        """Re-read ``core.usage_state`` for the session (off the GUI thread)."""
        self._gen += 1
        method = getattr(self.core, "usage_state", None)
        if not self.session_id or not callable(method):
            self.set_state(UsageLimitState())
            return
        gen, sid = self._gen, self.session_id
        run_async(
            method,
            sid,
            on_result=lambda st: self._apply(gen, sid, st),
            on_error=lambda _exc: None,  # advisory: keep what is shown
            context=self,
        )

    def _apply(self, gen: int, session_id: str, state: object) -> None:
        if gen == self._gen and session_id == self.session_id and isinstance(state, UsageLimitState):
            self.set_state(state)

    def _on_turn_state(self, status: object) -> None:
        """Any turn leaving ``running`` (a park interrupts it; the level is global) re-reads the state."""
        if self.session_id and getattr(status, "state", "") != "running":
            self.refresh()

    def _on_session_upserted(self, summary: object) -> None:
        """This session's row changed (a park or an unpark rewrites its status)."""
        if self.session_id and getattr(summary, "id", None) == self.session_id:
            self.refresh()

    def set_state(self, state: UsageLimitState) -> None:
        """Show ``state`` (hidden for ``none`` or while dismissed)."""
        self.state = state
        kind = state.banner
        if self._dismissed is not None and self._dismissed != self._dismiss_key():
            self._dismissed = None  # the picture changed: a new banner may show again
        text = banner_text(state)
        self.label.setText(text)
        self.setAccessibleDescription(text)
        self.setVisible(kind != "none" and self._dismissed is None and bool(self.session_id))
        self.update()

    def _dismiss_key(self) -> tuple[str, str]:
        """A soft / hard banner is global (one subscription): dismissed once, for every session. A
        parked banner belongs to its session."""
        kind = self.kind
        return (kind, self.session_id if kind == "parked" else "")

    def dismiss(self) -> None:
        self._dismissed = self._dismiss_key()
        self.hide()

    # ------------------------------------------------------------------------------------ paint
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        color = banner_color(self.kind)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        chrome.paint_rounded_card(
            p,
            QRectF(self.rect()),
            fill=with_alpha(color, 0.08),
            border=with_alpha(color, 0.45),
            width=SHAPE.border_rest,
            radius=SHAPE.radius_button,
        )
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        cy = self.label.geometry().top() + self.label.fontMetrics().height() / 2
        p.drawEllipse(QRectF(SHAPE.space_md, cy - _DOT / 2, _DOT, _DOT))
        p.end()  # the label keeps the palette's text colour: calm, and readable in both schemes
