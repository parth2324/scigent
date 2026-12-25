"""The Subagents tab's "running" breath: one slow opacity cycle shared by the graph and the list (user,
2026-12-23: started / running children are the accent, gently pulsating). The composer's status line
does not breathe: it is a steady green dot with one-shot flashes (``status_line``).

:func:`pulse_opacity` is the opacity at a moment (a cosine breath between :data:`PULSE_MIN` and 1 over
:data:`PULSE_PERIOD_S`). :class:`PulseClock` drives the repaints: each owner asks it to run while it has
a running item ON SCREEN (``clock.want(True)``) and repaints only the dot rects on :attr:`PulseClock.tick`.
Under reduced motion (``flash.animations_enabled()`` false) the clock never starts and
:meth:`PulseClock.opacity` is a static 1.
"""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QObject, QTimer, Signal

from scigent.platforms.qt.flash import animations_enabled

__all__ = ["PULSE_MIN", "PULSE_PERIOD_S", "PULSE_TICK_MS", "PulseClock", "pulse_opacity"]

#: One breath (s): slow enough to read as "alive", not as an alert.
PULSE_PERIOD_S = 1.6
#: The faintest point of the breath (never invisible).
PULSE_MIN = 0.35
#: Repaint cadence while breathing (only the few px of each running dot).
PULSE_TICK_MS = 50


def pulse_opacity(now: float | None = None) -> float:
    """Opacity of a running dot at ``now`` (monotonic s)."""
    phase = ((time.monotonic() if now is None else now) % PULSE_PERIOD_S) / PULSE_PERIOD_S
    return PULSE_MIN + (1.0 - PULSE_MIN) * (0.5 - 0.5 * math.cos(2 * math.pi * phase))


class PulseClock(QObject):
    """A timer that runs only while an owner wants it and motion is allowed (see the module doc)."""

    tick = Signal()

    def __init__(self, parent: QObject | None = None, *, animate: bool | None = None) -> None:
        super().__init__(parent)
        self.animate = animations_enabled() if animate is None else animate
        self._timer = QTimer(self)
        self._timer.setInterval(PULSE_TICK_MS)
        self._timer.timeout.connect(self.tick.emit)

    @property
    def running(self) -> bool:
        return self._timer.isActive()

    def want(self, on: bool) -> None:
        """Run while ``on`` (a running dot is visible) and motion is allowed; stop otherwise."""
        if on and self.animate:
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def opacity(self) -> float:
        """The breath now, or a static 1 under reduced motion."""
        return pulse_opacity() if self.animate else 1.0
