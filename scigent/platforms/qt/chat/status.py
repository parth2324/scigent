"""``TurnStatusLine``: "Working · <phase> · 0:42" while a turn runs; stop/answer/failure states.

Fed by ``hub.turnStateChanged`` (filtered to the shown session) and seeded with
``CoreFacade.turn_status`` when the session changes. The elapsed clock starts when the line first
sees the turn running (a turn already running at session switch counts from the switch).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QWidget

from scigent.platforms.qt.contracts import TurnStatus
from scigent.platforms.qt.rendering.theme import SHAPE, status_text_color
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub


def format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


class TurnStatusLine(QWidget):
    busyChanged = Signal(bool)  # True while running / interrupting
    stateChanged = Signal(object)  # TurnStatus

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("turnStatus")
        self.core = core
        self.session_id = ""
        self.status: TurnStatus | None = None
        self._started: float | None = None
        self._gen = 0
        self._busy = False

        self.spinner = QProgressBar(self)
        self.spinner.setRange(0, 0)  # indeterminate
        self.spinner.setTextVisible(False)
        self.spinner.setFixedSize(60, 6)
        self.label = QLabel(self)
        self.label.setObjectName("turnStatusLabel")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(SHAPE.space_xs, 0, SHAPE.space_xs, 0)
        layout.setSpacing(SHAPE.space_sm)
        layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.label, 1)

        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._render)
        hub.turnStateChanged.connect(self._on_state)
        self.hide()

    @property
    def busy(self) -> bool:
        return self._busy

    def set_session(self, session_id: str | None) -> None:
        self.session_id = session_id or ""
        self._gen += 1
        self._apply(TurnStatus(self.session_id, "idle"), fresh=True)
        if not self.session_id:
            return
        gen, sid = self._gen, self.session_id
        run_async(
            self.core.turn_status,
            sid,
            on_result=lambda st: self._apply(st, fresh=True) if gen == self._gen else None,
            on_error=lambda _exc: None,
            context=self,
        )

    def _on_state(self, status: TurnStatus) -> None:
        if status.session_id == self.session_id and self.session_id:
            self._apply(status)

    def _apply(self, status: TurnStatus, *, fresh: bool = False) -> None:  # noqa: ARG002 - call-site clarity
        running = status.state in ("running", "interrupting")
        if running and self._started is None:
            self._started = time.monotonic()
        if not running:
            self._started = None
        self.status = status
        if running != self._busy:
            self._busy = running
            self.busyChanged.emit(running)
        self._render()
        if running:
            self._tick.start()
        else:
            self._tick.stop()
        self.stateChanged.emit(status)

    def text(self) -> str:
        return self.label.text()

    def _render(self) -> None:
        st = self.status
        if st is None or st.state == "idle" or not self.session_id:
            self.hide()
            return
        elapsed = format_elapsed(time.monotonic() - self._started) if self._started is not None else ""
        color: QColor | None = None
        if st.state == "running":
            parts = ["Working"]
            if st.phase:
                parts.append(st.phase)
            if elapsed:
                parts.append(elapsed)
            text = " · ".join(parts)
        elif st.state == "interrupting":
            text = "Stopping…" + (f" · {elapsed}" if elapsed else "")
        else:  # failed
            text = "The last turn failed" + (f": {st.error}" if st.error else ". You can try again.")
            color = status_text_color("failed")
        self.label.setText(text)
        pal = self.label.palette()
        if color is not None:
            pal.setColor(QPalette.ColorRole.WindowText, color)
        else:
            pal.setColor(QPalette.ColorRole.WindowText, self.palette().color(QPalette.ColorRole.PlaceholderText))
        self.label.setPalette(pal)
        self.spinner.setVisible(st.state in ("running", "interrupting"))
        self.show()
