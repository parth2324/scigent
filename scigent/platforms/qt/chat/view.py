"""``ChatView``: the central chat surface for the active host session.

Composition (top → bottom): :class:`~.transcript.TranscriptView`, :class:`~.status.TurnStatusLine`,
:class:`~.composer.Composer` (a rounded pane with the
:class:`~.controls.RuntimeControlsBar` profile label, the :class:`~.context_ring.ContextRing` and any
status the shell adds (:meth:`ChatView.add_status_widget` — the delegation status) docked in that order
at the left of its action row, and its height capped at 40 % of this view:
:meth:`~.composer.Composer.set_height_reference`);
:class:`~.toasts.ToastOverlay` floats over the whole view. A :class:`~.usage_banner.UsageBanner` (usage
soft / hard limit, or this session parked) sits above the status line and hides when there is nothing
to say. The composer grows upward: the transcript above it stays bottom-anchored (``TranscriptView``
re-sticks on resize).

On a very wide view (e.g. both side panes collapsed) the transcript and the composer form ONE centred
column at most ``SHAPE.chat_column`` wide; the extra width becomes equal side padding, and the bottom
area (status line, composer) sits in a column capped to the same width, centred, so it stays aligned
with the transcript (a cap, not padding: a wide view never raises this view's minimum width). The
bottom area's side inset is the transcript rows' own inset (``render.MARGIN_X``), so the composer's
edges line up with the transcript text and bubbles.

The session's :class:`~scigent.platforms.qt.whiteboard.pane.WhiteboardPane`, opened and closed with the
composer's whiteboard button, takes the whole view: the transcript then floats as a see-through overlay
right below the board's toolbar and the bottom column floats over the board's foot, the composer folded
to its action row until it is hovered, focused or holds a draft.

It follows ``hub.activeSessionChanged`` (the shell sets it from the session rail) and needs nothing
else from its host: ``ChatView(core, hub)`` is the widget the shell puts in the main window's centre.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QKeyEvent, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QVBoxLayout, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.chat.composer import Composer
from scigent.platforms.qt.chat.context_ring import ContextRing
from scigent.platforms.qt.chat.controls import RuntimeControlsBar
from scigent.platforms.qt.chat.images import ImageStore
from scigent.platforms.qt.chat.render import MARGIN_X
from scigent.platforms.qt.chat.status import TurnStatusLine
from scigent.platforms.qt.chat.toasts import ToastOverlay
from scigent.platforms.qt.chat.transcript import TranscriptView
from scigent.platforms.qt.chat.usage_banner import UsageBanner
from scigent.platforms.qt.contracts import TranscriptItem, UserText
from scigent.platforms.qt.rendering.theme import SHAPE, muted_color, with_alpha
from scigent.platforms.qt.whiteboard.pane import WhiteboardPane
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

WHITEBOARD_OPEN_KEY = "whiteboard/open"


class OverlayFrame(QWidget):
    """A thin light gray rounded border drawn around the floating transcript."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        p = QPainter(self)
        border = with_alpha(muted_color(dark=False), 0.4)
        chrome.paint_rounded_card(p, QRectF(self.rect()), fill=None, border=border, width=1, radius=SHAPE.radius_pane)
        p.end()


def whiteboard_open_key(session_id: str) -> str:
    """The setting that remembers whether ``session_id`` has its whiteboard open."""
    return f"{WHITEBOARD_OPEN_KEY}/{session_id}"
OVERLAY_TRANSCRIPT_FRACTION = 0.38


class ChatView(QWidget):
    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("chatView")
        self.core, self.hub = core, hub
        self.session_id = ""

        self.images = ImageStore(core, self)
        self.transcript = TranscriptView(core, hub, self, store=self.images)
        self.status_line = TurnStatusLine(core, hub, self)
        self.composer = Composer(core, self, popup_host=self)
        self.controls = RuntimeControlsBar(core, self)
        #: the context-window gauge: its own accessory, so it shows even when the profile label is hidden
        self.context_ring = ContextRing(self, core=core, hub=hub)
        #: statuses docked right of the ring by the shell (:meth:`add_status_widget`)
        self.status_widgets: list[QWidget] = []
        self.toasts = ToastOverlay(hub, self)
        #: soft 80 % / hard 95 % / parked: one calm line above the status line (hidden otherwise)
        self.usage_banner = UsageBanner(core, hub, self)

        self.chat_body = QWidget(self)
        bottom = QFrame(self.chat_body)
        bottom.setObjectName("chatBottom")
        self.chat_bottom = bottom
        outer = QHBoxLayout(bottom)
        side = MARGIN_X  # the transcript rows' inset: composer edges align with the text and bubbles
        self._side = side
        outer.setContentsMargins(side, SHAPE.space_xs, side, SHAPE.space_md)
        # the column: capped (not padded) so a wide view never raises this view's minimum width
        column = QWidget(bottom)
        column.setObjectName("chatColumn")
        column.setMaximumWidth(SHAPE.chat_column - 2 * side)
        # the column takes all the width up to its cap; only past it do the two equal stretches share the rest
        outer.addStretch(0)
        outer.addWidget(column, 1)
        outer.addStretch(0)
        bottom_layout = QVBoxLayout(column)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(SHAPE.space_sm)
        self._bottom_layout = bottom_layout
        bottom_layout.addWidget(self.usage_banner)
        bottom_layout.addWidget(self.status_line)
        bottom_layout.addWidget(self.composer)
        self.composer.add_accessory(self.controls)
        self.composer.add_accessory(self.context_ring)
        self.composer.set_height_reference(self)

        body_layout = QVBoxLayout(self.chat_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        body_layout.addWidget(self.transcript, 1)
        body_layout.addWidget(bottom)
        self._body_layout = body_layout

        self.whiteboard = WhiteboardPane(core, self)
        self.whiteboard.hide()
        self.whiteboard.set_active(False)
        self.transcript_frame = OverlayFrame(self)
        self.transcript_frame.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.chat_body)
        layout.addWidget(self.whiteboard)

        self._overlay_timer = QTimer(self)
        self._overlay_timer.setSingleShot(True)
        self._overlay_timer.setInterval(0)
        self._overlay_timer.timeout.connect(self._place_overlays)
        relayout = self._overlay_timer.start
        model = self.transcript.model_
        for signal in (model.rowsInserted, model.rowsRemoved, model.modelReset, model.dataChanged, model.layoutChanged):
            signal.connect(lambda *_: relayout())
        self.transcript.delegate_.sizeHintChanged.connect(lambda *_: relayout())
        self.transcript.verticalScrollBar().rangeChanged.connect(lambda *_: relayout())
        bottom.installEventFilter(self)
        self.whiteboard.canvas.installEventFilter(self)
        self._canvas_grab = False
        self.transcript.viewport().installEventFilter(self)

        self.status_line.busyChanged.connect(self.composer.set_busy)
        self.composer.interruptRequested.connect(self.interrupt)
        self.composer.whiteboardToggled.connect(self.set_whiteboard_open)
        self.composer.before_send = self._board_push_job
        self.composer.noticePosted.connect(lambda title, body: self.toasts.show_message(title, body, "info"))
        self.controls.failed.connect(lambda msg: self.toasts.show_message("Could not change settings", msg))
        self.controls.popoverClosed.connect(self.composer.focus_input)
        self.controls.changed.connect(lambda _rc: self.context_ring.refresh())  # a model switch can change the window
        self.context_ring.fillChanged.connect(self.controls.button.setAccessibleDescription)
        self.transcript.loadFailed.connect(self._on_load_failed)
        hub.transcriptItemAppended.connect(self._on_item_appended)
        hub.activeSessionChanged.connect(self.set_session)
        hub.ledgerAskRequested.connect(self._on_ledger_ask)
        hub.jumpToTurnRequested.connect(self._on_jump_to_turn)
        self.transcript.jumpFinished.connect(self._on_jump_finished)
        self.setFocusProxy(self.composer.edit)
        self.transcript.set_column_max(SHAPE.chat_column)
        self.set_session(hub.active_session_id)

    # ------------------------------------------------------------------------------------ API
    def add_status_widget(self, widget: QWidget) -> None:
        """Dock a compact status (the delegation status) in the composer's action row, right of the
        context ring. Like the ring it is outside the runtime-controls bar, so it shows even when that
        bar hides (the claude_code backend); the widget shows / hides itself. No band above the composer."""
        self.composer.add_accessory(widget)
        self.status_widgets.append(widget)

    def add_banner_widget(self, widget: QWidget) -> None:
        """Dock a widget in the bottom column right above the status line and the composer, in the chat
        column's width (the permission cards). The widget shows / hides itself."""
        self._bottom_layout.insertWidget(max(0, self._bottom_layout.indexOf(self.status_line)), widget)

    @property
    def whiteboard_open(self) -> bool:
        """Whether the whiteboard fills the view with the conversation floating over it."""
        return not self.whiteboard.isHidden()

    def focus_composer(self) -> None:
        """Unfold the composer and put the keyboard focus in its message field."""
        self.composer.focus_input()

    def _board_push_job(self, session_id: str) -> Callable[[], None] | None:
        """The whiteboard's pre-send push while the board is open, else None."""
        return self.whiteboard.push_job(session_id) if self.whiteboard_open else None

    def set_whiteboard_open(self, open_: bool) -> None:
        """Open or close this session's whiteboard and remember the choice for the session."""
        open_ = bool(open_) and bool(self.session_id)
        if self.session_id:
            QSettings().setValue(whiteboard_open_key(self.session_id), open_)
        self._show_whiteboard(open_)

    def _show_whiteboard(self, open_: bool) -> None:
        """Switch between the whiteboard layout and the plain chat, syncing the composer's button."""
        self.composer.set_whiteboard_checked(open_)
        if open_ == self.whiteboard_open:
            return
        focus = QApplication.focusWidget()
        refocus = focus is not None and self.composer.isAncestorOf(focus)
        self.transcript.set_overlay_mode(open_)
        if not open_:
            self.transcript_frame.hide()
        if open_:
            for widget in (self.transcript, self.chat_bottom):
                self._body_layout.removeWidget(widget)
                widget.setParent(self)
            self.chat_body.hide()
            self.whiteboard.show()
            for widget in (self.transcript, self.chat_bottom):
                widget.show()
                widget.raise_()
            for toast in self.toasts.toasts:
                toast.raise_()
            self.whiteboard.set_active(True)
            self._place_overlays()
        else:
            self.whiteboard.set_active(False)
            self.whiteboard.hide()
            self.setMinimumWidth(0)
            self._body_layout.insertWidget(0, self.transcript, 1)
            self._body_layout.addWidget(self.chat_bottom)
            self.chat_body.show()
            self.transcript.show()
            self.chat_bottom.show()
        self.composer.set_collapsible(open_)
        if refocus:
            self.composer.focus_input()

    def _place_overlays(self) -> None:
        """Float the transcript under the board's toolbar and the bottom column over the board's foot."""
        if not self.whiteboard_open:
            return
        canvas = self.whiteboard.canvas
        board = QRect(canvas.mapTo(self, QPoint(0, 0)), canvas.size())
        bottom = self.chat_bottom
        floor = bottom.minimumSizeHint().width()
        if self.minimumWidth() != floor:
            self.setMinimumWidth(floor)
        width = max(floor, min(board.width(), SHAPE.chat_column))
        left = max(0, board.left() + (board.width() - width) // 2)
        layout = bottom.layout()
        height = layout.heightForWidth(width) if layout.hasHeightForWidth() else bottom.sizeHint().height()
        bottom.setGeometry(left, board.bottom() + 1 - height, width, height)
        top = board.top() + SHAPE.space_xs
        cap = min(int(OVERLAY_TRANSCRIPT_FRACTION * board.height()), bottom.y() - top)
        self.transcript.setGeometry(left, top, width, max(0, min(self.transcript.content_height(), cap)))
        self.transcript_frame.setGeometry(self.transcript.geometry())
        self.transcript_frame.setVisible(self.transcript.height() > 0)
        self.transcript_frame.raise_()
        for toast in self.toasts.toasts:
            toast.raise_()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.Resize, QEvent.Type.Move):
            self._overlay_timer.start()
        if obj is self.transcript.viewport() and isinstance(event, QMouseEvent) and self._pass_to_canvas(event):
            return True
        if obj is self.whiteboard.canvas and event.type() == QEvent.Type.KeyPress and self._board_key(event):
            return True
        return super().eventFilter(obj, event)

    def _pass_to_canvas(self, event: QMouseEvent) -> bool:
        """Send a press on the floating transcript's empty space, and the drag it starts, to the canvas."""
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            point = event.position().toPoint()
            self._canvas_grab = self.whiteboard_open and self.transcript.passes_through(point)
        elif kind not in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease):
            return False
        if not self._canvas_grab:
            return False
        canvas = self.whiteboard.canvas
        pos = canvas.mapFrom(self.transcript.viewport(), event.position())
        forwarded = QMouseEvent(kind, pos, event.globalPosition(), event.button(), event.buttons(), event.modifiers())
        QApplication.sendEvent(canvas, forwarded)
        if kind == QEvent.Type.MouseButtonRelease:
            self._canvas_grab = False
        return True

    def _board_key(self, event: QKeyEvent) -> bool:
        """Route a key the focused canvas would take: typing goes to the composer, Esc with nothing selected interrupts."""
        if self._type_into_composer(event):
            return True
        idle_esc = event.key() == Qt.Key.Key_Escape and not self.whiteboard.canvas.selection()
        if idle_esc and self.composer.busy:
            self.interrupt()
            return True
        return False

    def _type_into_composer(self, event: QKeyEvent) -> bool:
        """Send a plain printable key to the composer while the board is open, or return False."""
        text = event.text()
        plain = not event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        if not (self.whiteboard_open and plain and text.isprintable() and text.strip() and self.composer.isEnabled()):
            return False
        self.composer.focus_input()
        QApplication.sendEvent(self.composer.edit, event)
        return True

    def resizeEvent(self, event) -> None:  # noqa: N802, ANN001 - Qt override
        super().resizeEvent(event)
        self._overlay_timer.start()

    def set_session(self, session_id: str | None) -> None:
        session_id = session_id or ""
        if session_id == self.session_id and session_id:
            return
        self.session_id = session_id
        self.transcript.set_session(session_id)
        self.status_line.set_session(session_id)
        self.composer.set_session(session_id)
        self.composer.set_busy(False)
        self.controls.set_session(session_id)
        self.context_ring.set_session(session_id)
        self.usage_banner.set_session(session_id)
        self.whiteboard.set_session(session_id)
        self._show_whiteboard(bool(session_id) and QSettings().value(whiteboard_open_key(session_id), False, bool))
        if session_id and self.whiteboard_open:
            self.whiteboard.canvas.setFocus(Qt.FocusReason.OtherFocusReason)
        elif session_id:
            self.composer.focus_input()

    def interrupt(self) -> None:
        sid = self.session_id
        if not sid:
            return
        run_async(
            self.core.interrupt,
            sid,
            on_result=lambda _ok: None,
            on_error=lambda exc: self.toasts.show_message("Could not stop the turn", str(exc)),
            context=self,
        )

    # ------------------------------------------------------------------------------------ slots
    def _on_item_appended(self, session_id: str, item: TranscriptItem) -> None:
        if session_id == self.session_id and isinstance(item, UserText):
            self.composer.note_consumed(item.text)

    def _show_session(self, session_id: str) -> None:
        """Make ``session_id`` the active chat (a ledger window may outlive a session switch)."""
        if session_id and session_id != self.session_id:
            self.hub.set_active_session(session_id)
            if session_id != self.session_id:  # nobody routed the intent to us (tests, bare views)
                self.set_session(session_id)

    def _on_ledger_ask(self, session_id: str, node_id: str) -> None:
        """'Ask about this': the composer of the node's session gets ``@ledger:<node_id>``."""
        if not session_id or not node_id:
            return
        self._show_session(session_id)
        self.composer.insert_ledger_ref(node_id)
        self.window().activateWindow()

    def _on_jump_to_turn(self, session_id: str, turn_id: int, message_id: int) -> None:
        """'Jump to turn': show the node's session scrolled to its anchor message."""
        if not session_id:
            return
        self._show_session(session_id)
        self.window().activateWindow()
        if message_id < 0:
            where = f"turn {turn_id}" if turn_id >= 0 else "its turn"
            self.toasts.show_message(
                "Can't jump there", f"This ledger node does not point at a message in {where}.", "warning"
            )
            return
        self.transcript.jump_to_message(message_id)

    def _on_jump_finished(self, session_id: str, found: bool) -> None:
        if not found and session_id == self.session_id:
            self.toasts.show_message("Can't jump there", "That message is no longer in this conversation.", "warning")

    def _on_load_failed(self, session_id: str, message: str) -> None:
        if session_id == self.session_id:
            self.toasts.show_message("Could not load messages", message)

    def keyPressEvent(self, event) -> None:  # noqa: N802, ANN001
        if event.key() == Qt.Key.Key_Escape and self.composer.busy:
            self.interrupt()
            return
        if self._type_into_composer(event):
            return
        super().keyPressEvent(event)
