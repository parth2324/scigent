"""Child transcripts: :class:`ChildTranscriptTab`, one opened subagent.

Opened through the UI intent ``hub.openChildRequested(child_id)`` (emitted by the subagents graph / list,
or by the chat view when a delegation card is clicked) as a TAB of the chat pane (``shell/center_tabs``,
item kind ``subagent`` registered by ``delegation.panels``). Each tab shows a header (title, persona,
live status, stop) above a READ-ONLY transcript of the child session and a relay box (the user's message
goes to the child through its parent, ``core.relay_to_child``), and follows the child's hub events itself.

The transcript widget is the chat workstream's when it exposes a fixed-session view (see
:data:`CHAT_TRANSCRIPT_CANDIDATES` and :func:`make_transcript_view`); otherwise
:class:`FallbackTranscriptView`, a small self-contained renderer over the same contracts.
"""

from __future__ import annotations

import dataclasses
import importlib
import logging
from collections.abc import Callable

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import panes, rendering
from scigent.platforms.qt.chrome import set_glyph, set_variant
from scigent.platforms.qt.contracts import (
    AssistantText,
    ChildProgress,
    ChildSummary,
    CoreFacade,
    FileContent,
    ImageItem,
    SystemNotice,
    Thinking,
    ToolCall,
    ToolResult,
    TranscriptItem,
    TranscriptPage,
    UserText,
)
from scigent.platforms.qt.delegation.delegates import status_colour, status_icon
from scigent.platforms.qt.delegation.model import STATUS_LABELS, child_detail, format_cost, merge_progress
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

PAGE_SIZE = 50
_TOOL_RESULT_PREVIEW = 600
_THINKING_PREVIEW = 400

#: ``module:attribute`` candidates for the chat workstream's transcript widget. The public contract
#: (``chat/__init__.py``): ``TranscriptView(core, hub, parent, child=True)`` then
#: ``set_session(child_id)`` loads through ``load_child_transcript`` and follows the hub's transcript
#: signals for that id. Anything else (missing module, other signature) falls back to
#: :class:`FallbackTranscriptView`.
CHAT_TRANSCRIPT_CANDIDATES: tuple[str, ...] = ("scigent.platforms.qt.chat:TranscriptView",)


def _resolve_chat_transcript(candidates: tuple[str, ...]) -> Callable[..., QWidget] | None:
    for target in candidates:
        module_name, _, attr = target.partition(":")
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name and module_name.startswith(exc.name):
                continue
            raise
        try:
            factory = getattr(module, attr, None)
        except ModuleNotFoundError:  # lazy package __getattr__ whose submodule is absent
            factory = None
        if factory is not None:
            return factory
    return None


class ChatTranscriptAdapter(QWidget):
    """Hosts the chat workstream's ``TranscriptView`` fixed to one child session (read-only).

    Exposes the same small API as :class:`FallbackTranscriptView` (``session_id``, ``item_ids``,
    ``item``, ``reload``) so the tab does not care which renderer is in use.
    """

    def __init__(self, view: QWidget, hub: EventHub, child_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChildTranscriptView")
        self.view = view
        self._sid = child_id
        view.setParent(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(view)
        image_activated = getattr(view, "imageActivated", None)
        if image_activated is not None:
            # a figure in a child transcript opens in the workspace viewer like one in the host chat
            image_activated.connect(lambda sid, path, _item: hub.request_open_file(sid, path) if path else None)
        view.set_session(child_id)  # type: ignore[attr-defined]

    @property
    def session_id(self) -> str:
        return self._sid

    def _model(self):
        return getattr(self.view, "model_", None)

    def item_ids(self) -> list[str]:
        model = self._model()
        if model is None:
            return []
        ids: list[str] = []
        for row in model.rows():
            ids.append(row.item.id)
            if getattr(row, "result", None) is not None:
                ids.append(row.result.id)  # folded ToolResult
        return ids

    def item(self, item_id: str) -> TranscriptItem | None:
        model = self._model()
        row = model.row_for_id(item_id) if model is not None else None
        if row is None:
            return None
        if row.item.id == item_id:
            return row.item
        result = getattr(row, "result", None)
        return result if result is not None and result.id == item_id else None

    def reload(self) -> None:
        self.view.reload()  # type: ignore[attr-defined]


def make_transcript_view(
    core: CoreFacade,
    hub: EventHub,
    child_id: str,
    parent: QWidget | None = None,
    *,
    candidates: tuple[str, ...] = CHAT_TRANSCRIPT_CANDIDATES,
) -> QWidget:
    """The chat workstream's transcript (child mode) if available, else the fallback renderer."""
    factory = _resolve_chat_transcript(candidates)
    if factory is not None:
        try:
            view = factory(core, hub, None, child=True)
        except TypeError as exc:  # a different constructor: not the documented child-mode view
            logger.info("chat transcript view not usable for child transcripts (%s); using fallback", exc)
        else:
            if callable(getattr(view, "set_session", None)):
                return ChatTranscriptAdapter(view, hub, child_id, parent)
            view.deleteLater()
    return FallbackTranscriptView(core, hub, child_id, parent)


# ------------------------------------------------------------------------------------ fallback view
class _Card(QFrame):
    """One transcript item: a small role caption over a rich-text body."""

    def __init__(self, role: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.role = QLabel(role, self)
        font = QFont(self.font())
        font.setBold(True)
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 0.9)
        self.role.setFont(font)
        self.role.setEnabled(False)  # muted, palette-native
        self.body = QLabel(self)
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        self.body.setOpenExternalLinks(False)
        self.body.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.extra = QLabel(self)  # tool result preview / image
        self.extra.setWordWrap(True)
        self.extra.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.extra.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.extra.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 4, 2, 4)
        layout.setSpacing(2)
        layout.addWidget(self.role)
        layout.addWidget(self.body)
        layout.addWidget(self.extra)


def _plain_html(text: str, *, mono: bool = False, muted_italic: bool = False) -> str:
    esc = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
    if mono:
        return f"<span style='font-family: monospace'>{esc}</span>"
    if muted_italic:
        return f"<i>{esc}</i>"
    return esc


def _markdown_html(text: str) -> str:
    doc = rendering.markdown_to_document(text or "")
    try:
        return doc.toHtml()
    finally:
        doc.deleteLater()


class FallbackTranscriptView(QWidget):
    """Read-only transcript of one session (child), paged backwards, live via hub transcript signals."""

    itemsChanged = Signal()

    def __init__(self, core: CoreFacade, hub: EventHub, session_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChildTranscriptView")
        self._core, self._hub, self._sid = core, hub, session_id
        self._items: dict[str, TranscriptItem] = {}
        self._cards: dict[str, _Card] = {}
        self._call_cards: dict[str, _Card] = {}  # ToolCall.call_id -> card (results fold into it)
        self._order: list[str] = []
        self._older_cursor: str | None = None
        self._loaded = False
        self._pending_live: list[tuple[str, TranscriptItem | tuple[str, str, str]]] = []

        self.older = QPushButton("Load earlier messages", self)
        self.older.setFlat(True)  # the look when the app stylesheet is off
        set_variant(self.older, "flat")
        self.older.hide()
        self.older.clicked.connect(self.load_older)
        self.status = QLabel("Loading transcript…", self)
        self.status.setEnabled(False)
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._content = QWidget()
        self._list = QVBoxLayout(self._content)
        self._list.setContentsMargins(6, 6, 6, 6)
        self._list.setSpacing(6)
        self._list.addWidget(self.older, 0, Qt.AlignmentFlag.AlignHCenter)
        self._list.addWidget(self.status)
        self._list.addStretch(1)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self._content)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.scroll)

        hub.transcriptItemAppended.connect(self._on_item)
        hub.transcriptItemUpdated.connect(self._on_item)
        hub.transcriptDelta.connect(self._on_delta)
        hub.transcriptReset.connect(self._on_reset)
        self.reload()

    # ---------------------------------------------------------------------------------- loading
    @property
    def session_id(self) -> str:
        return self._sid

    def item_ids(self) -> list[str]:
        return list(self._order)

    def item(self, item_id: str) -> TranscriptItem | None:
        return self._items.get(item_id)

    def reload(self) -> None:
        self._clear()
        self._loaded = False
        self.status.setText("Loading transcript…")
        self.status.show()
        run_async(
            self._core.load_child_transcript,
            self._sid,
            limit=PAGE_SIZE,
            on_result=self._on_page,
            on_error=self._on_error,
            context=self,
        )

    def load_older(self) -> None:
        if not self._older_cursor:
            return
        self.older.setEnabled(False)
        run_async(
            self._core.load_child_transcript,
            self._sid,
            before=self._older_cursor,
            limit=PAGE_SIZE,
            on_result=lambda page: self._on_page(page, older=True),
            on_error=self._on_error,
            context=self,
        )

    def _on_page(self, page: TranscriptPage, *, older: bool = False) -> None:
        self._older_cursor = page.older_cursor if page.has_more_older else None
        self.older.setVisible(bool(self._older_cursor))
        self.older.setEnabled(True)
        if older:
            for pos, item in enumerate(i for i in page.items if i.id not in self._items):
                self._add(item, position=pos)
        else:
            for item in page.items:
                self._upsert(item)
            self._loaded = True
            pending, self._pending_live = self._pending_live, []
            for kind, payload in pending:
                if kind == "item":
                    self._upsert(payload)  # type: ignore[arg-type]
                else:
                    self._apply_delta(*payload)  # type: ignore[misc]
        self.status.setVisible(not self._order)
        self.status.setText("No messages yet.")
        if not older:
            self._scroll_to_bottom()
        self.itemsChanged.emit()

    def _on_error(self, exc: BaseException) -> None:
        self.older.setEnabled(True)
        self.status.setText(f"Could not load transcript: {exc}")
        self.status.show()

    def _on_reset(self, session_id: str) -> None:
        if session_id == self._sid:
            self.reload()

    # ------------------------------------------------------------------------------------- live
    def _on_item(self, session_id: str, item: TranscriptItem) -> None:
        if session_id != self._sid:
            return
        if not self._loaded:
            self._pending_live.append(("item", item))
            return
        at_bottom = self._at_bottom()
        self._upsert(item)
        if at_bottom:
            self._scroll_to_bottom()
        self.itemsChanged.emit()

    def _on_delta(self, session_id: str, item_id: str, kind: str, delta: str) -> None:
        if session_id != self._sid:
            return
        if not self._loaded:
            self._pending_live.append(("delta", (item_id, kind, delta)))
            return
        at_bottom = self._at_bottom()
        self._apply_delta(item_id, kind, delta)
        if at_bottom:
            self._scroll_to_bottom()

    def _apply_delta(self, item_id: str, kind: str, delta: str) -> None:
        item = self._items.get(item_id)
        if isinstance(item, AssistantText | Thinking):
            self._upsert(dataclasses.replace(item, text=item.text + delta))

    # ------------------------------------------------------------------------------- rendering
    def _clear(self) -> None:
        for card in list(self._cards.values()):
            self._list.removeWidget(card)
            card.deleteLater()
        self._items.clear()
        self._cards.clear()
        self._call_cards.clear()
        self._order.clear()
        self._pending_live.clear()

    def _upsert(self, item: TranscriptItem) -> None:
        if item.id in self._items:
            self._items[item.id] = item
            card = self._cards.get(item.id)
            if card is not None:
                self._render(card, item)
            return
        self._add(item)

    def _add(self, item: TranscriptItem, *, position: int | None = None) -> None:
        self._items[item.id] = item
        if isinstance(item, ToolResult) and item.call_id in self._call_cards:
            self._render_result(self._call_cards[item.call_id], item)
            if position is None:
                self._order.append(item.id)
            else:
                self._order.insert(position, item.id)
            return
        card = _Card("", self._content)
        self._cards[item.id] = card
        # layout: [older button, status, cards..., stretch]
        if position is None:
            self._order.append(item.id)
            self._list.insertWidget(self._list.count() - 1, card)
        else:
            self._order.insert(position, item.id)
            self._list.insertWidget(2 + position, card)
        if isinstance(item, ToolCall) and item.call_id:
            self._call_cards[item.call_id] = card
        self._render(card, item)
        self.status.hide()

    def _render(self, card: _Card, item: TranscriptItem) -> None:
        body = card.body
        if isinstance(item, UserText):
            card.role.setText("Task" if self._order and self._order[0] == item.id else "Parent")
            body.setText(_plain_html(item.text))
        elif isinstance(item, AssistantText):
            card.role.setText(item.persona or "Subagent")
            body.setTextFormat(Qt.TextFormat.RichText)
            body.setText(_markdown_html(item.text) + (" …" if item.streaming else ""))
        elif isinstance(item, Thinking):
            card.role.setText("Thinking" + (f" · {item.duration_s:.0f}s" if item.duration_s else ""))
            text = item.text if len(item.text) <= _THINKING_PREVIEW else item.text[:_THINKING_PREVIEW] + "…"
            body.setText(_plain_html(text, muted_italic=True))
            body.setEnabled(False)
        elif isinstance(item, ToolCall):
            marks = {"in_progress": "running", "completed": "done", "failed": "failed"}
            card.role.setText(f"Tool · {marks.get(item.status, item.status)}")
            label = item.title or item.name
            detail = f"{item.name}" if item.title and item.title != item.name else ""
            body.setText(
                f"<b>{_plain_html(label)}</b>" + (f" <small>({_plain_html(detail)})</small>" if detail else "")
            )
        elif isinstance(item, ToolResult):
            card.role.setText("Tool result" + (" · error" if item.is_error else ""))
            self._render_result(card, item, standalone=True)
        elif isinstance(item, ImageItem):
            card.role.setText("Figure")
            body.setText(_plain_html(item.caption or item.path or ""))
            self._render_image(card, item)
        elif isinstance(item, SystemNotice):
            card.role.setText({"error": "Error", "warning": "Notice"}.get(item.level, "Info"))
            colour = None
            if item.level in ("error", "warning"):
                colour = status_colour("failed" if item.level == "error" else "idle").name()
            text = _plain_html(item.text)
            body.setText(f"<span style='color:{colour}'>{text}</span>" if colour else text)

    def _render_result(self, card: _Card, result: ToolResult, *, standalone: bool = False) -> None:
        out = result.output or ""
        if len(out) > _TOOL_RESULT_PREVIEW:
            out = out[:_TOOL_RESULT_PREVIEW] + "…"
        target = card.body if standalone else card.extra
        target.setText(_plain_html(out, mono=True) if out else "<i>(no output)</i>")
        if not standalone:
            card.extra.show()
            if result.is_error:
                card.role.setText(card.role.text() + " · error")

    def _render_image(self, card: _Card, item: ImageItem) -> None:
        if item.data:
            self._set_image(card, rendering.image_from_bytes(item.data, item.mime))
        elif item.path:
            run_async(
                self._core.read_file,
                self._sid,
                item.path,
                on_result=lambda fc: self._on_image_file(card, fc),
                on_error=lambda _exc: None,  # caption stays; the file may live in the host workspace
                context=card,
            )

    def _on_image_file(self, card: _Card, content: FileContent) -> None:
        if content.data:
            if content.kind == "svg":
                self._set_image(card, rendering.render_svg(content.data))
            else:
                self._set_image(card, rendering.image_from_bytes(content.data, content.mime))

    @staticmethod
    def _set_image(card: _Card, image) -> None:
        if image.isNull():
            return
        pm = QPixmap.fromImage(image)
        if pm.width() > 420:
            pm = pm.scaledToWidth(420, Qt.TransformationMode.SmoothTransformation)
        card.extra.setPixmap(pm)
        card.extra.show()

    # ----------------------------------------------------------------------------------- scroll
    def _at_bottom(self) -> bool:
        bar = self.scroll.verticalScrollBar()
        return bar.value() >= bar.maximum() - 24

    def _scroll_to_bottom(self) -> None:
        QTimer.singleShot(
            0, lambda: self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().maximum())
        )


# ------------------------------------------------------------------------------------- header + tab
class ChildTranscriptTab(QWidget):
    """Header (title, persona, live status, stop) + transcript + relay box for one child.

    Without a ``summary`` it looks the child up in ``session_id``'s tree (default: the active session);
    ``itemMissing`` fires when that lookup cannot find it, ``titleChanged`` when the title changes.
    """

    titleChanged = Signal(str)
    itemMissing = Signal()

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        child_id: str,
        summary: ChildSummary | None = None,
        parent: QWidget | None = None,
        *,
        session_id: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ChildTranscriptTab")
        self._core, self._hub = core, hub
        self.child_id = child_id
        self.summary: ChildSummary | None = summary
        self._pending: str | None = None
        self._owner = session_id or hub.active_session_id

        self.icon = QLabel(self)
        self.title = QLabel(self)
        font = QFont(self.title.font())
        font.setBold(True)
        self.title.setFont(font)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail = QLabel(self)
        self.detail.setEnabled(False)
        self.detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.stop_btn = QToolButton(self)
        self.stop_btn.setText("Stop")
        self.stop_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        set_variant(self.stop_btn, "danger")  # stops this agent and its subtree
        self.stop_btn.clicked.connect(self.stop)
        set_glyph(self.stop_btn, "stop", role="danger", size=SHAPE.glyph - SHAPE.space_xs)
        self.relay_input = QLineEdit(self)
        self.relay_input.setObjectName("childRelayInput")
        self.relay_input.setPlaceholderText("Message this subagent (passed on by its parent)")
        self.relay_input.returnPressed.connect(self.relay)
        self.relay_btn = QPushButton("Send", self)
        self.relay_btn.setObjectName("childRelaySend")
        self.relay_btn.clicked.connect(self.relay)
        self.relay_note = QLabel(self)
        self.relay_note.setEnabled(False)
        self.relay_note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._relaying = False

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        top.addWidget(self.icon)
        top.addWidget(self.title, 1)
        top.addWidget(self.stop_btn)
        header = QVBoxLayout()
        header.setContentsMargins(6, 4, 6, 2)
        header.setSpacing(0)
        header.addLayout(top)
        header.addWidget(self.detail)
        line = QFrame(self)
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)

        self.view = make_transcript_view(core, hub, child_id, self)
        panes.flatten_scroll_areas(self.view)  # a lazily created view inside the chat pane
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addLayout(header)
        layout.addWidget(line)
        layout.addWidget(self.view, 1)
        relay = QHBoxLayout()
        relay.setContentsMargins(6, 2, 6, 4)
        relay.setSpacing(6)
        relay.addWidget(self.relay_input, 1)
        relay.addWidget(self.relay_btn)
        layout.addLayout(relay)
        layout.addWidget(self.relay_note)
        self._render_header()
        hub.childUpserted.connect(self._on_child)
        hub.childFinished.connect(self._on_child)
        hub.childProgress.connect(self._on_progress)
        if summary is None:
            self._lookup_summary()

    def update_summary(self, summary: ChildSummary) -> None:
        if summary.id != self.child_id:
            return
        if self._pending == "stopping" and summary.terminal:
            self._pending = None
        old_title = self.tab_title()
        self.summary = summary
        self._render_header()
        if self.tab_title() != old_title:
            self.titleChanged.emit(self.tab_title())

    def _on_child(self, _parent_id: str, child: ChildSummary) -> None:
        if child.id == self.child_id:
            self.update_summary(child)

    def _on_progress(self, _parent_id: str, progress: ChildProgress) -> None:
        self.apply_progress(progress)

    def _lookup_summary(self) -> None:
        if not self._owner:
            return

        def found(children: list[ChildSummary]) -> None:
            match = next((c for c in children if c.id == self.child_id), None)
            if match is not None:
                if self.summary is None:
                    self.update_summary(match)
            elif self.summary is None:
                self.itemMissing.emit()

        run_async(
            self._core.list_children,
            self._owner,
            on_result=found,
            on_error=lambda _e: self.itemMissing.emit() if self.summary is None else None,
            context=self,
        )

    def apply_progress(self, progress: ChildProgress) -> None:
        if self.summary is not None and progress.child_id == self.child_id:
            self.update_summary(merge_progress(self.summary, progress))

    def tab_title(self) -> str:
        return self.summary.title if self.summary else self.child_id

    def status_label(self) -> str:
        if self._pending == "stopping":
            return "Stopping…"
        return STATUS_LABELS.get(self.summary.status, self.summary.status) if self.summary else ""

    def _render_header(self) -> None:
        s = self.summary
        self.title.setText(self.tab_title())
        self.title.setToolTip(self.tab_title())
        if s is None:
            self.detail.setText(self.child_id)
            self.icon.clear()
            self.stop_btn.setEnabled(False)
            self._render_relay()
            return
        self.icon.setPixmap(status_icon(s.status, ring=s.status == "launching" or bool(self._pending)).pixmap(12, 12))
        bits = [self.status_label()]
        detail = child_detail(s)
        if detail:
            bits.append(detail)
        if s.cost_usd:
            bits.append(format_cost(s.cost_usd))
        self.detail.setText(" · ".join(bits))
        self.stop_btn.setEnabled(s.can_stop and not s.terminal and self._pending is None)
        self.stop_btn.setVisible(not s.terminal)
        self._render_relay()

    def _render_relay(self) -> None:
        live = self.summary is not None and not self.summary.terminal and self._pending is None
        self.relay_input.setEnabled(live and not self._relaying)
        self.relay_btn.setEnabled(live and not self._relaying)

    def stop(self) -> None:
        self._pending = "stopping"
        self._render_header()
        run_async(self._core.stop_child, self.child_id, on_result=self._after, on_error=self._failed, context=self)

    def relay(self) -> None:
        """Send the relay box's text to the child through its parent."""
        text = self.relay_input.text().strip()
        if not text or not self.relay_btn.isEnabled():
            return
        self._relaying = True
        self._render_relay()
        run_async(
            self._core.relay_to_child,
            self.child_id,
            text,
            on_result=self._relayed,
            on_error=self._relay_failed,
            context=self,
        )

    def _relayed(self, ok: bool) -> None:
        self._relaying = False
        if ok:
            self.relay_input.clear()
        self.relay_note.setText("Message passed on." if ok else "Not sent: this subagent is not running.")
        self._render_relay()

    def _relay_failed(self, exc: BaseException) -> None:
        self._relaying = False
        self.relay_note.setText(f"Not sent: {exc}")
        self._render_relay()

    def _after(self, ok: bool) -> None:
        if not ok:
            self._pending = None
            self._render_header()

    def _failed(self, exc: BaseException) -> None:
        self._pending = None
        self._render_header()
        self.detail.setText(f"{self.detail.text()} — {exc}")

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange) and hasattr(
            self, "detail"
        ):
            self._render_header()  # the status icon follows the scheme
        super().changeEvent(event)


# ------------------------------------------------------------------ chat-pane tab kind ("subagent")
def build_child_tab(core: CoreFacade, hub: EventHub, owner_session_id: str, child_id: str) -> ChildTranscriptTab:
    """The ``subagent`` item kind's viewer (key = child session id; summary looked up in the owner's tree)."""
    return ChildTranscriptTab(core, hub, child_id, session_id=owner_session_id)
