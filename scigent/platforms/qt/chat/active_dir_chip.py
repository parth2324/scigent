"""``ActiveDirChip``: a code session's directory and edit buffer, docked in the composer's action row.

Code-dev plan I8 (owner decisions Q1/Q2). Shown only for a code session
(``CoreFacade.get_code_dev_status`` is not None); hidden otherwise. It reads as a flat, muted label:
a small dot and the directory's last component (``CodeDevStatus.label``). The dot is calm by design:
no animation, one colour per :attr:`~scigent.platforms.qt.contracts.CodeDevStatus.state`:

* ``flushed`` muted grey (everything is on disk),
* ``pending`` the accent (edits are being written; every edit flushes as soon as it can),
* ``failed`` the failed colour (a write could not land; it stays until resolved),
* ``missing`` amber (the folder no longer exists).

The tooltip carries the full path, the write root and the buffer line.

Clicking it opens a small menu: **Change folder...** and **Change write root...**, each a folder
chooser (:func:`pick_directory`). These are USER-ONLY actions: the chip is the only caller of
``set_active_dir`` / ``set_write_root`` in the UI, and no tool reaches them. A refusal (a turn is running,
an unusable folder) is reported through ``failed`` (the chat view shows a toast).

It follows ``hub.codeDevStatusChanged`` for its session (the runtime's coalesced buffer updates), and
re-reads when the session's turn settles (a ``cd`` by the model moves the directory) or its rail row
changes. :func:`new_code_session` is the "New code session..." flow: pick a folder, then
``create_session(persona=CODE_PERSONA, active_dir=...)``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPaintEvent
from PySide6.QtWidgets import QFileDialog, QMenu, QStyle, QStyleOptionToolButton, QStylePainter, QToolButton, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import CODE_PERSONA, CodeDevStatus, SessionSummary, TurnStatus
from scigent.platforms.qt.rendering.theme import SHAPE, palette, status_color, warn_color
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

#: ``pick(parent, title, start_dir) -> absolute folder | None`` (None = cancelled)
DirPicker = Callable[[QWidget | None, str, str], "str | None"]

#: The dot's diameter (px).
DOT = 7

#: UI text, one home: the chip's menu and the folder chooser titles.
CHANGE_FOLDER = "Change folder..."
CHANGE_WRITE_ROOT = "Change write root..."
PICK_FOLDER_TITLE = "Choose the folder for this code session"
PICK_WRITE_ROOT_TITLE = "Choose where this session may write without asking"
NEW_CODE_SESSION_TITLE = "Choose a folder for the new code session"

_STATE_TEXT: dict[str, str] = {
    "flushed": "All edits are on disk",
    "pending": "Writing edits to disk",
    "failed": "Some edits could not be written",
    "missing": "This folder no longer exists",
}


def pick_directory(parent: QWidget | None, title: str, start_dir: str = "") -> str | None:
    """The folder chooser (a native dialog where the platform has one). None when cancelled."""
    picked = QFileDialog.getExistingDirectory(parent, title, start_dir, QFileDialog.Option.ShowDirsOnly)
    return picked or None


def dot_color(state: str) -> QColor:
    """The chip dot's colour for a :class:`CodeDevStatus` state."""
    if state == "pending":
        return QColor(palette().accent)
    if state == "failed":
        return status_color("failed")
    if state == "missing":
        return warn_color()
    return palette().color("muted")


def describe(status: CodeDevStatus) -> str:
    """The chip tooltip: full path, write root, buffer line."""
    lines = [status.active_dir]
    if status.write_root and status.write_root != status.active_dir:
        lines.append(f"Writes allowed in: {status.write_root}")
    buffer = _STATE_TEXT.get(status.state, "")
    if status.state == "pending":
        buffer += f" ({status.pending_regions} pending)"
    elif status.state == "failed":
        buffer += f" ({status.failed_regions} failed)"
    lines.append(buffer)
    lines.append("Click to change the folder or the write root")
    return "\n".join(line for line in lines if line)


class ActiveDirChip(QToolButton):
    """See the module docstring."""

    changed = Signal(object)  # SessionSummary, after a successful user change
    failed = Signal(str, str)  # (title, message)

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        parent: QWidget | None = None,
        *,
        pick_dir: DirPicker | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("activeDirChip")
        chrome.set_variant(self, "flat")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.core, self.hub = core, hub
        self.pick_dir: DirPicker = pick_dir or pick_directory
        self.session_id = ""
        self.status: CodeDevStatus | None = None
        self._gen = 0

        self.menu = QMenu(self)
        self.menu.setObjectName("activeDirMenu")
        self.folder_action = self.menu.addAction(CHANGE_FOLDER, self.choose_active_dir)
        self.write_root_action = self.menu.addAction(CHANGE_WRITE_ROOT, self.choose_write_root)
        self.clicked.connect(self.open_menu)

        hub.codeDevStatusChanged.connect(self._on_status)
        hub.turnStateChanged.connect(self._on_turn)
        hub.sessionUpserted.connect(self._on_session_upserted)
        self.hide()

    # ------------------------------------------------------------------------------------ session
    def set_session(self, session_id: str | None) -> None:
        self.session_id = session_id or ""
        self.status = None
        self.menu.hide()
        self.hide()
        self.refresh()

    def refresh(self) -> None:
        """Re-read the session's code-dev status (off the GUI thread)."""
        self._gen += 1
        if not self.session_id:
            return
        gen, sid = self._gen, self.session_id
        run_async(
            self.core.get_code_dev_status,
            sid,
            on_result=lambda st: self._apply(gen, st),
            on_error=lambda _exc: self._apply(gen, None),
            context=self,
        )

    def _apply(self, gen: int, status: CodeDevStatus | None) -> None:
        if gen != self._gen:
            return
        self._show_status(status)

    def _show_status(self, status: CodeDevStatus | None) -> None:
        self.status = status
        if status is None:
            self.menu.hide()
            self.hide()
            return
        self.setText(status.label)
        self.setToolTip(describe(status))
        self.setAccessibleName(f"Code session folder: {status.label}")
        self.setAccessibleDescription(_STATE_TEXT.get(status.state, ""))
        self.updateGeometry()
        self.show()
        self.update()

    @property
    def state(self) -> str | None:
        return None if self.status is None else self.status.state

    # ------------------------------------------------------------------------------------ hub
    def _on_status(self, status: object) -> None:
        if isinstance(status, CodeDevStatus) and status.session_id == self.session_id and self.session_id:
            self._gen += 1  # a live update supersedes any read still in flight
            self._show_status(status)

    def _on_turn(self, status: object) -> None:
        if (
            isinstance(status, TurnStatus)
            and status.session_id == self.session_id
            and status.state in ("idle", "failed")
            and self.status is not None
        ):
            self.refresh()

    def _on_session_upserted(self, summary: object) -> None:
        if not isinstance(summary, SessionSummary) or summary.id != self.session_id or not self.session_id:
            return
        known = None if self.status is None else self.status.active_dir
        if summary.active_dir != known:
            self.refresh()

    # ------------------------------------------------------------------------------------ actions
    def open_menu(self) -> None:
        if self.status is None:
            return
        self.menu.popup(self.mapToGlobal(QPoint(0, -self.menu.sizeHint().height() - SHAPE.space_xs)))

    def choose_active_dir(self) -> None:
        """USER-ONLY: pick a folder and move the session there."""
        if self.status is None:
            return
        picked = self.pick_dir(self.window(), PICK_FOLDER_TITLE, self.status.active_dir)
        if picked:
            self._call(self.core.set_active_dir, picked, "Could not change the folder")

    def choose_write_root(self) -> None:
        """USER-ONLY: pick where the session may write without asking."""
        if self.status is None:
            return
        picked = self.pick_dir(self.window(), PICK_WRITE_ROOT_TITLE, self.status.write_root or self.status.active_dir)
        if picked:
            self._call(self.core.set_write_root, picked, "Could not change the write root")

    def _call(self, method: Callable[[str, str], Any], path: str, title: str) -> None:
        sid = self.session_id
        run_async(
            method,
            sid,
            path,
            on_result=lambda summary: self._on_changed(sid, summary),
            on_error=lambda exc: self.failed.emit(title, str(exc) or type(exc).__name__),
            context=self,
        )

    def _on_changed(self, sid: str, summary: SessionSummary) -> None:
        if sid == self.session_id:
            self.refresh()
        self.changed.emit(summary)

    # ------------------------------------------------------------------------------------ paint
    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        fm = QFontMetrics(self.font())
        margin = int(SHAPE.focus_gap) + 1
        text_w = min(fm.horizontalAdvance(self.text()), 18 * fm.averageCharWidth())
        w = DOT + SHAPE.space_xs + text_w + 2 * SHAPE.space_sm + 2 * margin
        return QSize(w, max(SHAPE.button_h, fm.height() + 2 * margin + SHAPE.space_xs))

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        sp = QStylePainter(self)
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.text = ""
        sp.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
        t = palette()
        margin = int(SHAPE.focus_gap) + 1
        r = self.rect().adjusted(margin + SHAPE.space_sm, 0, -(margin + SHAPE.space_sm), 0)
        sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        sp.setPen(Qt.PenStyle.NoPen)
        sp.setBrush(dot_color(self.state or "flushed"))
        sp.drawEllipse(QRectF(r.left(), r.center().y() - DOT / 2 + 0.5, DOT, DOT))
        text_r = r.adjusted(DOT + SHAPE.space_xs, 0, 0, 0)
        sp.setPen(t.color("muted") if self.isEnabled() else t.color("disabled"))
        text = QFontMetrics(self.font()).elidedText(self.text(), Qt.TextElideMode.ElideMiddle, text_r.width())
        sp.drawText(text_r, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        sp.end()


def new_code_session(
    core: CoreFacade,
    parent: QWidget | None,
    *,
    pick_dir: DirPicker | None = None,
    on_created: Callable[[SessionSummary], None] | None = None,
    on_error: Callable[[BaseException], None] | None = None,
) -> bool:
    """The "New code session..." flow: the user picks a folder, then the core creates a code session there (off
    the GUI thread). False when the user cancelled the chooser."""
    picked = (pick_dir or pick_directory)(parent, NEW_CODE_SESSION_TITLE, "")
    if not picked:
        return False
    run_async(
        lambda: core.create_session(persona=CODE_PERSONA, active_dir=picked),
        on_result=on_created or (lambda _s: None),
        on_error=on_error or (lambda _e: None),
        context=parent,
    )
    return True
