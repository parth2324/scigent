"""``WhiteboardPane``: the session's whiteboard, loaded, saved and pushed to the core as the session changes."""

from __future__ import annotations

import itertools
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering.theme import SHAPE, status_text_color
from scigent.platforms.qt.whiteboard.canvas import BoardCanvas
from scigent.platforms.qt.whiteboard.toolbar import WhiteboardToolbar
from scigent.platforms.qt.workers import run_async
from scigent.whiteboard.history import History

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.whiteboard.model import Board

logger = logging.getLogger(__name__)

PUSH_INTERVAL_MS = 10_000
SAVE_DEBOUNCE_MS = 1_000


class WhiteboardPane(PaneFrame):
    """The whiteboard of the active session: a toolbar over the canvas, kept saved and pushed to the core."""

    def __init__(self, core: CoreFacade, parent: QWidget | None = None) -> None:
        super().__init__(parent, fill_role="window_base", rings=True)
        self.setObjectName("whiteboardPane")
        self.core = core
        self.session_id = ""
        self._boards: dict[str, Board] = {}
        self._histories: dict[str, History] = {}
        self._dirty: set[str] = set()
        self._saving: set[str] = set()
        self._pushing: set[str] = set()
        self._save_order = itertools.count(1)
        self._save_lock = threading.Lock()
        self._written: dict[str, int] = {}
        self._active = True

        body = QWidget(self)
        self.canvas = BoardCanvas(body)
        self.toolbar = WhiteboardToolbar(self.canvas, body)
        self.error_label = QLabel(body)
        self.error_label.setObjectName("whiteboardError")
        self.error_label.setWordWrap(True)
        pal = self.error_label.palette()
        pal.setColor(QPalette.ColorRole.WindowText, status_text_color("failed"))
        self.error_label.setPalette(pal)
        self.error_label.hide()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(SHAPE.space_xs)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(self.error_label)
        self.set_content(body)

        self.push_timer = QTimer(self)
        self.push_timer.setInterval(PUSH_INTERVAL_MS)
        self.push_timer.timeout.connect(self.push_now)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(SAVE_DEBOUNCE_MS)
        self.save_timer.timeout.connect(self._save_dirty)

        self.canvas.boardChanged.connect(self._on_board_changed)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.save_now)

    def set_session(self, session_id: str) -> None:
        """Flush the outgoing session's board and show ``session_id``'s, loading it when it is not cached."""
        session_id = session_id or ""
        if session_id == self.session_id:
            return
        self.flush()
        self.session_id = session_id
        self.error_label.hide()
        board = self._boards.get(session_id)
        self.canvas.set_board(board, self._histories.get(session_id))
        self.toolbar.sync()
        if not session_id:
            self.push_timer.stop()
            return
        if self._active:
            self.push_timer.start()
        if board is None:
            run_async(
                self.core.load_whiteboard,
                session_id,
                on_result=lambda loaded: self._on_loaded(session_id, loaded),
                on_error=lambda exc: self._show_error(session_id, f"Could not load the whiteboard: {exc}"),
                context=self,
            )

    def set_active(self, on: bool) -> None:
        """Push the board every interval while ``on``; turning off pushes any change once and stops."""
        self._active = bool(on)
        if self._active and self.session_id:
            self.push_timer.start()
            return
        self.push_now()
        self.push_timer.stop()

    def push_now(self) -> None:
        """Push the current session's board to the core when it changed and no push is in flight."""
        sid = self.session_id
        if not sid or sid in self._pushing:
            return
        snap = self._take_snapshot(sid)
        if snap is None:
            return
        self._pushing.add(sid)
        run_async(
            self.core.push_whiteboard,
            sid,
            snap,
            on_result=lambda _r: self._pushing.discard(sid),
            on_error=lambda exc: self._on_push_failed(sid, snap, exc),
            context=self,
        )

    def push_job(self, session_id: str) -> Callable[[], None] | None:
        """A job that pushes ``session_id``'s changed board (the bookkeeping is done now), or None when unchanged."""
        snap = self._take_snapshot(session_id)
        if snap is None:
            return None
        core = self.core
        return lambda: core.push_whiteboard(session_id, snap)

    def flush(self) -> None:
        """Push the current board if it changed and save every dirty board, both asynchronously."""
        self.push_now()
        self.save_timer.stop()
        self._save_dirty()

    def save_now(self) -> None:
        """Stop the timers and save every unsaved board on this thread, for when the event loop is ending."""
        self.push_timer.stop()
        self.save_timer.stop()
        for sid in sorted(self._dirty | self._saving):
            self._dirty.discard(sid)
            board = self._boards.get(sid)
            if board is None:
                continue
            try:
                self._write(sid, board.copy(), next(self._save_order))
            except Exception as exc:
                logger.warning("whiteboard save for %s at quit failed: %s", sid, exc)

    def _take_snapshot(self, session_id: str) -> Board | None:
        board = self._boards.get(session_id) if session_id else None
        if board is None or not board.changed():
            return None
        snap = board.copy()
        board.pushed_seq = board.seq
        self._schedule_save(session_id)
        return snap

    def _on_push_failed(self, session_id: str, snap: Board, exc: BaseException) -> None:
        self._pushing.discard(session_id)
        logger.warning("whiteboard push for %s failed: %s", session_id, exc)
        board = self._boards.get(session_id)
        if board is not None and board.pushed_seq == snap.seq:
            board.pushed_seq = snap.pushed_seq
            self._schedule_save(session_id)

    def _on_loaded(self, session_id: str, board: Board) -> None:
        if session_id != self.session_id or session_id in self._boards:
            return
        self._boards[session_id] = board
        self._histories[session_id] = History(board)
        self.canvas.set_board(board, self._histories[session_id])
        self.toolbar.sync()

    def _on_board_changed(self) -> None:
        if self.session_id and self.canvas.board() is self._boards.get(self.session_id):
            self._schedule_save(self.session_id)

    def _schedule_save(self, session_id: str) -> None:
        self._dirty.add(session_id)
        self.save_timer.start()

    def _save_dirty(self) -> None:
        for sid in sorted(self._dirty - self._saving):
            self._save(sid)

    def _save(self, session_id: str) -> None:
        board = self._boards.get(session_id)
        self._dirty.discard(session_id)
        if board is None:
            return
        self._saving.add(session_id)
        run_async(
            self._write,
            session_id,
            board.copy(),
            next(self._save_order),
            on_result=lambda _r: self._on_saved(session_id),
            on_error=lambda exc: self._on_save_failed(session_id, exc),
            context=self,
        )

    def _write(self, session_id: str, board: Board, order: int) -> None:
        with self._save_lock:
            if order < self._written.get(session_id, 0):
                return
            self.core.save_whiteboard(session_id, board)
            self._written[session_id] = order

    def _on_saved(self, session_id: str) -> None:
        self._saving.discard(session_id)
        if session_id == self.session_id:
            self.error_label.hide()
        if session_id in self._dirty:
            self._save(session_id)

    def _on_save_failed(self, session_id: str, exc: BaseException) -> None:
        self._saving.discard(session_id)
        self._dirty.add(session_id)
        self._show_error(session_id, f"Could not save the whiteboard: {exc}")

    def _show_error(self, session_id: str, message: str) -> None:
        if session_id == self.session_id:
            self.error_label.setText(message)
            self.error_label.show()
