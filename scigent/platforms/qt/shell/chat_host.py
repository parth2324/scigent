"""The central area: hosts the chat workstream's view, or a minimal placeholder until it lands.

The chat view is looked up by name (see :data:`CHAT_VIEW_CANDIDATES`) and constructed as
``ChatView(core, hub, parent)``. It follows ``hub.activeSessionChanged`` itself, like every panel.
Optional duck-typed hooks the shell uses when present: ``focus_composer()``.

:class:`ChatHost` IS the chat pane (UI_POLISH §3.1): a ringed :class:`~scigent.platforms.qt.panes.PaneFrame`
on ``window_base`` around the hosted view, so the composer (itself a pane) nests inside it and focus in
the composer rings only the composer. The view is the first tab of :attr:`ChatHost.tabs`
(:class:`~.center_tabs.CenterTabs`): files, subagent transcripts and ledger nodes open as further tabs.
"""

from __future__ import annotations

import dataclasses
import importlib
import logging
from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QTextBrowser, QVBoxLayout, QWidget

from scigent.platforms.qt.contracts import (
    AssistantText,
    CoreFacade,
    ImageItem,
    SystemNotice,
    Thinking,
    ToolCall,
    ToolResult,
    TranscriptItem,
    TranscriptPage,
    UserText,
)
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.shell.center_tabs import CenterTabs
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

#: ``module:attribute`` names tried in order for the chat workstream's central widget.
CHAT_VIEW_CANDIDATES: tuple[str, ...] = (
    "scigent.platforms.qt.chat.chat_view:ChatView",
    "scigent.platforms.qt.chat.view:ChatView",
    "scigent.platforms.qt.chat:ChatView",
)

ChatFactory = Callable[[CoreFacade, EventHub, QWidget | None], QWidget]


def resolve_chat_view(candidates: tuple[str, ...] = CHAT_VIEW_CANDIDATES) -> ChatFactory | None:
    for target in candidates:
        module_name, _, attr = target.partition(":")
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name and module_name.startswith(exc.name):
                continue  # this candidate module does not exist (yet)
            raise  # a real missing dependency inside the chat package
        factory = getattr(module, attr, None)
        if factory is not None:
            return factory
    return None


def _item_line(item: TranscriptItem) -> str:
    if isinstance(item, UserText):
        return f"You: {item.text}"
    if isinstance(item, AssistantText):
        return item.text
    if isinstance(item, Thinking):
        return "(thinking…)"
    if isinstance(item, ToolCall):
        return f"[tool] {item.title or item.name} — {item.status}"
    if isinstance(item, ToolResult):
        return ""
    if isinstance(item, ImageItem):
        return f"[figure] {item.caption or item.path or ''}"
    if isinstance(item, SystemNotice):
        return f"[{item.level}] {item.text}"
    return ""


class PlaceholderChat(QWidget):
    """Plain transcript + send box, used only while the chat workstream's view is not installed."""

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PlaceholderChat")
        self._core, self._hub = core, hub
        self._session = ""
        self._items: dict[str, TranscriptItem] = {}
        self._order: list[str] = []
        self.transcript = QTextBrowser(self)
        self.transcript.setObjectName("PlaceholderTranscript")
        self.transcript.setOpenLinks(False)
        self.composer = QLineEdit(self)
        self.composer.setObjectName("PlaceholderComposer")
        self.composer.setPlaceholderText("Message (chat view not installed — plain fallback)")
        self.composer.returnPressed.connect(self._send)
        send = QPushButton("Send", self)
        send.clicked.connect(self._send)
        row = QHBoxLayout()
        row.addWidget(self.composer, 1)
        row.addWidget(send)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self.header = QLabel("", self)
        self.header.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.header)
        layout.addWidget(self.transcript, 1)
        layout.addLayout(row)
        hub.activeSessionChanged.connect(self._on_session)
        hub.transcriptItemAppended.connect(self._on_item)
        hub.transcriptItemUpdated.connect(self._on_item)
        hub.transcriptDelta.connect(self._on_delta)
        hub.transcriptReset.connect(self._on_reset)
        if hub.active_session_id:
            self._on_session(hub.active_session_id)

    def focus_composer(self) -> None:
        self.composer.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _on_reset(self, session_id: str) -> None:
        if session_id == self._session:
            self._on_session(session_id)

    def _on_session(self, session_id: str) -> None:
        self._session = session_id
        self._items.clear()
        self._order.clear()
        self.header.setText(session_id or "No session selected")
        self._render()
        if session_id:
            run_async(self._core.load_transcript, session_id, on_result=self._on_page, context=self)

    def _on_page(self, page: TranscriptPage) -> None:
        if page.session_id != self._session:
            return
        for item in page.items:
            self._put(item)
        self._render()

    def _put(self, item: TranscriptItem) -> None:
        if item.id not in self._items:
            self._order.append(item.id)
        self._items[item.id] = item

    def _on_item(self, session_id: str, item: TranscriptItem) -> None:
        if session_id == self._session:
            self._put(item)
            self._render()

    def _on_delta(self, session_id: str, item_id: str, _kind: str, delta: str) -> None:
        item = self._items.get(item_id)
        if session_id == self._session and item is not None and hasattr(item, "text"):
            self._items[item_id] = dataclasses.replace(item, text=item.text + delta)  # type: ignore[call-arg]
            self._render()

    def _render(self) -> None:
        lines = [line for line in (_item_line(self._items[i]) for i in self._order) if line]
        self.transcript.setPlainText("\n\n".join(lines))
        bar = self.transcript.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _send(self) -> None:
        text = self.composer.text().strip()
        if text and self._session:
            self.composer.clear()
            run_async(self._core.send_message, self._session, text, context=self)


class ChatHost(PaneFrame):
    """The chat pane: owns the central chat widget; exposes ``focus_composer`` for the shell's shortcut."""

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        parent: QWidget | None = None,
        *,
        factory: ChatFactory | None = None,
    ) -> None:
        super().__init__(parent, fill_role="window_base", rings=True)
        self.setObjectName("ChatHost")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        factory = factory or resolve_chat_view()
        self.is_placeholder = factory is None
        if factory is None:
            logger.info("chat view not installed; using the placeholder transcript")
            self.view: QWidget = PlaceholderChat(core, hub, self)
        else:
            try:
                self.view = factory(core, hub, self)
            except Exception:  # noqa: BLE001 - a broken chat view must not take the whole window down
                logger.exception("chat view failed to construct; using the placeholder")
                self.is_placeholder = True
                self.view = PlaceholderChat(core, hub, self)
        # the chat is the first (pinned) tab of the session's tab set; opened items follow it
        self.tabs = CenterTabs(self.view, core, hub, self)
        layout.addWidget(self.tabs)
        self.setFocusProxy(self.view)

    def focus_composer(self) -> None:
        self.tabs.show_chat()  # the composer lives in the Chat tab
        hook = getattr(self.view, "focus_composer", None)
        if callable(hook):
            hook()
        else:
            self.view.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def show_message(self, title: str, body: str, level: str = "info") -> None:
        """A transient toast over the chat view (``view.toasts``); logged when the view has none."""
        toasts = getattr(self.view, "toasts", None)
        show = getattr(toasts, "show_message", None)
        if callable(show):
            show(title, body, level)
        else:
            logger.info("%s: %s", title, body)

    def set_status_widget(self, widget: QWidget) -> None:
        """Place a compact status (delegation): in the view if it offers
        ``add_status_widget(widget)``, else below the whole view."""
        hook = getattr(self.view, "add_status_widget", None)
        if callable(hook):
            hook(widget)
            return
        self.layout().addWidget(widget, 0, Qt.AlignmentFlag.AlignLeft)
