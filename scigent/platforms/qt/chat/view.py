"""``ChatView``: the central chat surface for the active host session.

Composition (top → bottom): :class:`~.transcript.TranscriptView`, :class:`~.status.TurnStatusLine`,
:class:`~.composer.Composer` (a rounded pane with the
:class:`~.active_dir_chip.ActiveDirChip` (code sessions only), the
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

It follows ``hub.activeSessionChanged`` (the shell sets it from the session rail) and needs nothing
else from its host: ``ChatView(core, hub)`` is the widget the shell puts in the main window's centre.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget

from scigent.platforms.qt.chat.active_dir_chip import ActiveDirChip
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
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub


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
        #: a code session's folder + edit-buffer dot (hidden for other sessions); user-only folder chooser
        self.active_dir_chip = ActiveDirChip(core, hub, self)
        self.controls = RuntimeControlsBar(core, self)
        #: the context-window gauge: its own accessory, so it shows even when the profile label is hidden
        self.context_ring = ContextRing(self, core=core, hub=hub)
        #: statuses docked right of the ring by the shell (:meth:`add_status_widget`)
        self.status_widgets: list[QWidget] = []
        self.toasts = ToastOverlay(hub, self)
        #: soft 80 % / hard 95 % / parked: one calm line above the status line (hidden otherwise)
        self.usage_banner = UsageBanner(core, hub, self)

        bottom = QFrame(self)
        bottom.setObjectName("chatBottom")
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
        self.composer.add_accessory(self.active_dir_chip)
        self.composer.add_accessory(self.controls)
        self.composer.add_accessory(self.context_ring)
        self.composer.set_height_reference(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.transcript, 1)
        layout.addWidget(bottom)

        self.status_line.busyChanged.connect(self.composer.set_busy)
        self.composer.interruptRequested.connect(self.interrupt)
        self.controls.failed.connect(lambda msg: self.toasts.show_message("Could not change settings", msg))
        self.active_dir_chip.failed.connect(self.toasts.show_message)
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

    def set_session(self, session_id: str | None) -> None:
        session_id = session_id or ""
        if session_id == self.session_id and session_id:
            return
        self.session_id = session_id
        self.transcript.set_session(session_id)
        self.status_line.set_session(session_id)
        self.composer.set_session(session_id)
        self.composer.set_busy(False)
        self.active_dir_chip.set_session(session_id)
        self.controls.set_session(session_id)
        self.context_ring.set_session(session_id)
        self.usage_banner.set_session(session_id)
        if session_id:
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
        super().keyPressEvent(event)
