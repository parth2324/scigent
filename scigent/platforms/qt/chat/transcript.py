"""``TranscriptView``: the virtualised, live transcript of one session (host or delegated child).

* Rows live in a :class:`~.model.TranscriptModel`; painting is done by
  :class:`~.delegate.TranscriptDelegate` from cached :class:`~.render.RowLayout` objects, so a streamed
  delta re-renders exactly one row.
* Paging: the newest ``page_size`` items load first; scrolling to the top loads the next older page
  (``load_transcript(before=oldest_id)``) and keeps the reading position anchored.
* Auto-scroll: the view sticks to the bottom while the user is at the bottom; scrolling up releases it
  (a "Jump to latest" button appears) and the top visible row is kept anchored across relayouts.
* Live events from :class:`~scigent.platforms.qt.events.EventHub` for this session that arrive while a
  page is loading are buffered and replayed after it (appends dedupe by id; deltas are dropped there
  because the page already contains the streamed text and the final ``transcriptItemUpdated`` heals).
* Mouse: click a header to expand/collapse, the hover copy icon on code blocks, click a figure for the lightbox,
  click links (workspace paths open in the viewer via ``hub.request_open_file``), press-drag on text
  to select it (a transient read-only overlay), right-click for copy actions.
* Keyboard: on the current row, Tab / Shift+Tab step through its code blocks' copy icons (then leave
  the view as usual), Enter / Space copies the focused block, Ctrl+Shift+C copies the row's first block.
* Column: :meth:`TranscriptView.set_column_max` caps the rows' width; the extra width becomes viewport
  margins centred in the whole view (the scroll bar stays at the view's right edge, and wheel/mouse
  input over the side padding still scrolls the transcript).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QModelIndex, QPoint, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QListView,
    QMenu,
    QPushButton,
    QTextBrowser,
    QToolTip,
    QWidget,
)

from scigent.platforms.qt import chrome, rendering
from scigent.platforms.qt.chat.delegate import TranscriptDelegate
from scigent.platforms.qt.chat.images import ImageStore
from scigent.platforms.qt.chat.model import ROW_ROLE, Row, TranscriptModel, plain_summary
from scigent.platforms.qt.chat.render import COPIED_LABEL, COPY_LABEL, ItemDocument, RowLayout, RowRenderer
from scigent.platforms.qt.contracts import (
    AssistantText,
    ImageItem,
    ToolCall,
    ToolResult,
    TranscriptItem,
    TranscriptPage,
    UserText,
)
from scigent.platforms.qt.flash import animations_enabled
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

logger = logging.getLogger(__name__)

STICK_THRESHOLD_PX = 24
LOAD_OLDER_THRESHOLD_PX = 48
PRIME_ROWS = 30
#: Repaint cadence of the breathing "running" status dots (only their few px, only while visible).
PULSE_TICK_MS = 50
#: A persisted transcript item id: ``msg_<messages.id>`` (+ ``_call_<n>`` for split tool calls).
#: Leading zeros are tolerated (the FakeCore mints ``msg_00012``).
_MESSAGE_ID_RE = re.compile(r"^msg_0*(\d+)(?:_|$)")


class _SelectionOverlay(QTextBrowser):
    """A borderless read-only browser placed exactly over one rendered document for text selection."""

    closed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("transcriptSelection")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setOpenLinks(False)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        self.viewport().setAutoFillBackground(False)
        self.setStyleSheet("QTextBrowser#transcriptSelection { background: transparent; }")
        self.row_key: str | None = None

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        menu_open = QApplication.activePopupWidget() is not None
        if not menu_open:
            self.closed.emit()

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.closed.emit()
            return
        super().keyPressEvent(event)


class TranscriptView(QListView):
    """Shows one transcript. ``set_session(id)`` switches; ``child=True`` loads via ``load_child_transcript``."""

    pageLoaded = Signal(str, int)  # session_id, rows added (initial load or older page)
    loadFailed = Signal(str, str)  # session_id, message
    imageActivated = Signal(str, str, str)  # session_id, workspace path ("" for inline data), item id
    stickToBottomChanged = Signal(bool)
    jumpFinished = Signal(str, bool)  # session_id, found — the outcome of :meth:`jump_to_message`

    #: "Jump to turn" pages back at most this many older pages looking for the target message.
    MAX_JUMP_PAGES = 40
    #: How long the jumped-to row stays outlined.
    JUMP_FLASH_MS = 1800

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        parent: QWidget | None = None,
        *,
        store: ImageStore | None = None,
        child: bool = False,
        page_size: int = 50,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("transcriptView")
        self.setAccessibleName("Conversation")
        self.core, self.hub = core, hub
        self.child = child
        self.page_size = page_size
        self.session_id = ""
        self.store = store if store is not None else ImageStore(core, self)
        self.renderer = RowRenderer(self.store)
        self.renderer.set_font(self.font())
        self.model_ = TranscriptModel(self)
        self.setModel(self.model_)
        self.delegate_ = TranscriptDelegate(self.renderer, self)
        self.setItemDelegate(self.delegate_)

        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setLayoutMode(QListView.LayoutMode.SinglePass)
        self.setUniformItemSizes(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setWordWrap(True)
        self.verticalScrollBar().setSingleStep(24)
        # No fill of its own: the rounded pane behind it (``panes.PaneFrame``) shows through. The native
        # windows11 theme gives item views a class palette (a lighter Base) that does not inherit the
        # pane's fill, so an opaque viewport painted a square-cornered lighter block inside the
        # rounded pane (user, 2026-12-23: "why is that rectangle not rounded").
        self.viewport().setAutoFillBackground(False)

        self._gen = 0
        self._reconcile_gen = 0
        self._loading = False
        self._loading_older = False
        self._has_more_older = False
        self._older_cursor: str | None = None
        self._buffer: list[tuple[str, tuple[Any, ...]]] = []
        self._stick = True
        self._programmatic = 0
        self._anchor: tuple[str, int] | None = None
        self._error: str | None = None
        self._overlay: _SelectionOverlay | None = None
        self._forwarding = False
        self._in_forward = False  # re-entrancy guard: ignored overlay events bubble back to our viewport
        self._press_pos: QPoint | None = None
        self.lightbox_enabled = True
        self._lightbox: QWidget | None = None
        self._pending_jump: tuple[int, int] | None = None  # (message_id, older pages left)
        self._flash_key: str | None = None
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.setInterval(self.JUMP_FLASH_MS)
        self._flash_timer.timeout.connect(self._clear_flash)
        self._column_max: int | None = None
        self._column_pad = 0  # the left viewport margin (the column's offset from the view's left edge)
        self.setAutoFillBackground(False)  # the side padding outside the viewport: the pane's fill too

        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(PULSE_TICK_MS)
        self._pulse_timer.timeout.connect(self._pulse_tick)

        self._copied_timer = QTimer(self)
        self._copied_timer.setSingleShot(True)
        self._copied_timer.setInterval(1400)
        self._copied_timer.timeout.connect(self._clear_copied)

        self._jump = QPushButton(self.viewport())
        self._jump.setObjectName("jumpToLatest")
        self._jump.setToolTip("Jump to latest")
        self._jump.setAccessibleName("Jump to latest")
        chrome.set_variant(self._jump, "icon")
        chrome.set_glyph(self._jump, "arrow_down")
        self._jump.setFixedSize(SHAPE.icon_button, SHAPE.icon_button)
        self._jump.setCursor(Qt.CursorShape.PointingHandCursor)
        self._jump.hide()
        self._jump.clicked.connect(self.scroll_to_latest)

        sb = self.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll)
        sb.rangeChanged.connect(self._on_range)

        hub.transcriptItemAppended.connect(self._on_appended)
        hub.transcriptItemUpdated.connect(self._on_updated)
        hub.transcriptDelta.connect(self._on_delta)
        hub.transcriptReset.connect(self._on_reset)
        self.store.imageReady.connect(self._on_image)
        self.store.imageFailed.connect(lambda sid, path, _msg: self._on_image(sid, path))
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_scheme)
        self._ready = True

    # ================================================================================== public API
    def set_session(self, session_id: str | None) -> None:
        session_id = session_id or ""
        self._close_overlay()
        self._gen += 1
        self.session_id = session_id
        self._pending_jump = None
        self._flash_key = None
        self._buffer.clear()
        self._error = None
        self._has_more_older = False
        self._older_cursor = None
        self._loading_older = False
        self._anchor = None
        self.model_.clear()
        self.renderer.clear()
        self._set_stick(True)
        if not session_id:
            self._loading = False
            self.viewport().update()
            return
        self._loading = True
        gen = self._gen
        loader = self.core.load_child_transcript if self.child else self.core.load_transcript
        run_async(
            loader,
            session_id,
            limit=self.page_size,
            on_result=lambda page: self._on_page(gen, page),
            on_error=lambda exc: self._on_page_error(gen, exc),
            context=self,
        )
        self.viewport().update()

    def reload(self) -> None:
        self.set_session(self.session_id)

    @property
    def loading(self) -> bool:
        return self._loading

    @property
    def has_more_older(self) -> bool:
        return self._has_more_older

    @property
    def stuck_to_bottom(self) -> bool:
        return self._stick

    def load_older(self) -> bool:
        """Fetch the next older page (no-op while loading or when there is none)."""
        if self._loading or self._loading_older or not self._has_more_older or not self.session_id:
            return False
        before = self._older_cursor or self.model_.oldest_id()
        if before is None:
            return False
        self._loading_older = True
        self._capture_anchor()
        gen = self._gen
        loader = self.core.load_child_transcript if self.child else self.core.load_transcript
        run_async(
            loader,
            self.session_id,
            before=before,
            limit=self.page_size,
            on_result=lambda page: self._on_older(gen, page),
            on_error=lambda exc: self._on_page_error(gen, exc, older=True),
            context=self,
        )
        return True

    def scroll_to_latest(self) -> None:
        self._set_stick(True)
        self._scroll_bottom()

    # ---------------------------------------------------------------- jump to a message (ledger anchors)
    def item_key_for_message(self, message_id: int) -> str | None:
        """The loaded row of persisted message ``message_id`` (``msg_<id>`` / ``msg_<id>_call_<n>``), if any."""
        for row in self.model_.rows():
            m = _MESSAGE_ID_RE.match(row.key)
            if m is not None and int(m.group(1)) == message_id:
                return row.key
        return None

    def jump_to_message(self, message_id: int) -> bool:
        """Scroll to (and briefly outline) persisted message ``message_id``, paging older until found.

        Returns True when the row was already loaded; otherwise the search continues as pages arrive
        and :attr:`jumpFinished` reports the outcome (also emitted on an immediate hit).
        """
        if not self.session_id or message_id < 0:
            self.jumpFinished.emit(self.session_id, False)
            return False
        self._pending_jump = (int(message_id), self.MAX_JUMP_PAGES)
        return self._try_jump()

    def _try_jump(self) -> bool:
        pending = self._pending_jump
        if pending is None or self._loading:
            return False  # _on_page retries
        message_id, pages_left = pending
        key = self.item_key_for_message(message_id)
        if key is not None:
            self._pending_jump = None
            self._scroll_to_key(key)
            self.jumpFinished.emit(self.session_id, True)
            return True
        if self._has_more_older and pages_left > 0:
            self._pending_jump = (message_id, pages_left - 1)
            if not self._loading_older:
                self.load_older()
            return False
        self._pending_jump = None
        self.jumpFinished.emit(self.session_id, False)
        return False

    def _scroll_to_key(self, key: str) -> None:
        idx = self.model_.index_for_id(key)
        if not idx.isValid():
            return
        self._set_stick(False)
        self._programmatic += 1
        try:
            self.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtTop)
        finally:
            self._programmatic -= 1
        self._anchor = None
        self._capture_anchor()
        self._update_jump()
        self._flash_key = key
        self._flash_timer.start()
        self.viewport().update()

    def _clear_flash(self) -> None:
        self._flash_key = None
        self.viewport().update()

    @property
    def flashed_key(self) -> str | None:
        """The row currently outlined by a jump (tests / accessibility)."""
        return self._flash_key

    def set_items_for_test(self, items: list[TranscriptItem], *, session_id: str = "test") -> None:
        """Populate directly (benchmarks/tests): same path as a loaded page."""
        self._gen += 1
        self.session_id = session_id
        self._loading = False
        self.model_.reset(items)
        self._prime_bottom()
        self._scroll_bottom()

    # ================================================================================== loading
    def _on_page(self, gen: int, page: TranscriptPage) -> None:
        if gen != self._gen:
            return
        self._loading = False
        self._has_more_older = page.has_more_older
        self._older_cursor = page.older_cursor
        self.model_.reset(page.items)
        buffered, self._buffer = self._buffer, []
        self._replay(buffered)
        self._prime_bottom()
        self._set_stick(True)
        self._scroll_bottom()
        self.viewport().update()
        self.pageLoaded.emit(self.session_id, len(page.items))
        if self._pending_jump is not None:
            self._try_jump()

    def _replay(self, buffered: list[tuple[str, tuple[Any, ...]]]) -> None:
        """Re-apply live events that arrived while a page was loading, in their original order.

        A page may already contain a live item's text up to the moment the core took its snapshot
        (``RealCore`` appends the open segments; ``FakeCore`` stores them), while the deltas that
        arrived during the load cover a window that straddles that moment. For an item the page
        carried, the buffered deltas are joined and only the part NOT already at the end of the
        snapshot text is appended (longest suffix/prefix overlap). An append/update of the item in
        the buffer replaces its text wholesale, so deltas after it are applied verbatim.
        """
        pending: dict[str, tuple[str, list[str]]] = {}
        fresh: set[str] = set()

        def flush(item_id: str) -> None:
            entry = pending.pop(item_id, None)
            if entry is None:
                return
            kind, parts = entry
            joined = "".join(parts)
            row = self.model_.row_for_id(item_id)
            have = getattr(row.item, "text", "") if row is not None else ""
            k = min(len(joined), len(have))
            while k > 0 and not have.endswith(joined[:k]):
                k -= 1
            if joined[k:]:
                self.model_.apply_delta(item_id, kind, joined[k:])

        for name, args in buffered:
            if name in ("append", "update"):
                item = args[0]
                pending.pop(item.id, None)  # superseded by the full item
                fresh.add(item.id)
                if name == "append":
                    self.model_.append(item)  # dedupes by id (becomes an update)
                else:
                    self.model_.update(item)
            elif name == "delta":
                item_id, kind, delta = args
                if item_id in fresh:
                    self.model_.apply_delta(item_id, kind, delta)
                else:
                    pending.setdefault(item_id, (kind, []))[1].append(delta)
        for item_id in list(pending):
            flush(item_id)

    def _on_older(self, gen: int, page: TranscriptPage) -> None:
        if gen != self._gen:
            return
        self._loading_older = False
        self._has_more_older = page.has_more_older
        self._older_cursor = page.older_cursor
        self._capture_anchor()
        added = self.model_.prepend(page.items)
        self.pageLoaded.emit(self.session_id, added)
        if self._pending_jump is not None:
            QTimer.singleShot(0, self._try_jump)  # after the prepend's relayout settled

    def _on_page_error(self, gen: int, exc: BaseException, *, older: bool = False) -> None:
        if gen != self._gen:
            return
        self._loading = False
        self._loading_older = False
        if self._pending_jump is not None:
            self._pending_jump = None
            self.jumpFinished.emit(self.session_id, False)
        if not older:
            self._error = str(exc) or type(exc).__name__
        self.loadFailed.emit(self.session_id, str(exc) or type(exc).__name__)
        self.viewport().update()

    def _prime_bottom(self) -> None:
        """Compute exact layouts for the rows most likely visible first (the newest ones)."""
        width = self.delegate_.content_width()
        if width < 200:
            return
        rows = self.model_.rows()
        budget = self.viewport().height() * 2 or 1200
        used = 0
        for row in reversed(rows[-PRIME_ROWS:]):
            used += self.renderer.exact_height(row, width)
            if used > budget:
                break

    # ================================================================================== live events
    def _on_appended(self, session_id: str, item: TranscriptItem) -> None:
        if session_id != self.session_id or not session_id:
            return
        if self._loading:
            self._buffer.append(("append", (item,)))
            return
        self.model_.append(item)

    def _on_updated(self, session_id: str, item: TranscriptItem) -> None:
        if session_id != self.session_id or not session_id:
            return
        if self._loading:
            self._buffer.append(("update", (item,)))
            return
        if self._overlay is not None and self._overlay.row_key == item.id:
            self._close_overlay()
        self.model_.update(item)

    def _on_delta(self, session_id: str, item_id: str, kind: str, delta: str) -> None:
        if session_id != self.session_id or not session_id:
            return
        if self._loading:
            self._buffer.append(("delta", (item_id, kind, delta)))
            return
        if self._overlay is not None and self._overlay.row_key == item_id:
            self._close_overlay()
        self.model_.apply_delta(item_id, kind, delta)

    def _on_reset(self, session_id: str) -> None:
        """Re-read the newest page and merge it in place (no flash, no scroll jump).

        A core posts ``transcriptReset`` when a turn ends so the live-id rows give way to their
        persisted twins. A full :meth:`reload` would drop older pages, force stick-to-bottom and
        re-render everything; :meth:`TranscriptModel.reconcile` keeps all of that.
        """
        if session_id != self.session_id or not session_id:
            return
        if self._loading or self.model_.rowCount() == 0:
            self.reload()
            return
        self._reconcile_gen += 1
        gen, rgen = self._gen, self._reconcile_gen
        loader = self.core.load_child_transcript if self.child else self.core.load_transcript
        run_async(
            loader,
            session_id,
            limit=self.page_size,
            on_result=lambda page: self._on_reconcile(gen, rgen, page),
            on_error=lambda exc: self._on_page_error(gen, exc) if rgen == self._reconcile_gen else None,
            context=self,
        )

    def _on_reconcile(self, gen: int, rgen: int, page: TranscriptPage) -> None:
        if gen != self._gen or rgen != self._reconcile_gen or self._loading:
            return
        stick = self._stick
        if not stick:
            self._capture_anchor()
        anchor = self._anchor
        self._programmatic += 1
        try:
            overlapped, key_map = self.model_.reconcile(page.items)
        finally:
            self._programmatic -= 1
        if not overlapped:
            self.reload()
            return
        if self._overlay is not None and self._overlay.row_key in key_map:
            self._close_overlay()
        if self.model_.oldest_id() in {it.id for it in page.items}:
            # Nothing older than the page is loaded: the page's own cursor is the right one.
            self._has_more_older = page.has_more_older
            self._older_cursor = page.older_cursor
        if anchor is not None and anchor[0] in key_map:
            self._anchor = (key_map[anchor[0]], anchor[1])
        self._prime_bottom()
        if stick:
            self._scroll_bottom()
        else:
            self._restore_position()
        self.viewport().update()

    def _on_image(self, session_id: str, path: str) -> None:
        keys = self.renderer.image_refs.get((session_id, path))
        if not keys:
            return
        self._capture_anchor()
        for key in list(keys):
            self.model_.touch(key)

    # ================================================================================== scrolling
    def _set_stick(self, stick: bool) -> None:
        if stick != self._stick:
            self._stick = stick
            self.stickToBottomChanged.emit(stick)
        self._update_jump()

    def _scroll_bottom(self) -> None:
        self._programmatic += 1
        try:
            self.scrollToBottom()
            sb = self.verticalScrollBar()
            sb.setValue(sb.maximum())
        finally:
            self._programmatic -= 1

    def _on_scroll(self, value: int) -> None:
        sb = self.verticalScrollBar()
        if not self._programmatic:
            self._set_stick(value >= sb.maximum() - STICK_THRESHOLD_PX)
            self._capture_anchor()
            if self._overlay is not None:
                self._close_overlay()
        if value <= sb.minimum() + LOAD_OLDER_THRESHOLD_PX and self._has_more_older and sb.maximum() > 0:
            QTimer.singleShot(0, self.load_older)

    def _on_range(self, _min: int, _max: int) -> None:
        self._apply_column()
        self._restore_position()

    # ================================================================================== column
    def set_overlay_mode(self, on: bool) -> None:
        """Paint as a quiet see-through transcript with muted text and no scroll bar, or as usual."""
        self.renderer.overlay = bool(on)
        policy = Qt.ScrollBarPolicy.ScrollBarAlwaysOff if on else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        self.setVerticalScrollBarPolicy(policy)
        self.viewport().update()

    @property
    def overlay_mode(self) -> bool:
        """Whether the transcript is painted as a see-through overlay."""
        return self.renderer.overlay

    def content_height(self) -> int:
        """The laid-out height of all rows, in pixels."""
        rows = self.model_.rowCount()
        if not rows:
            return 0
        return self.visualRect(self.model_.index(rows - 1, 0)).bottom() + 1 + self.verticalScrollBar().value()

    def passes_through(self, pos: QPoint) -> bool:
        """Whether a press at the viewport point ``pos`` misses every row's text, links and controls."""
        _idx, row, hit, local = self._row_hit(pos)
        if row is None or hit is None or hit.kind == "none":
            return True
        if hit.kind != "text":
            return False
        part = self.renderer.layout(row, self.delegate_.content_width()).docs[hit.doc_index]
        return part.doc.documentLayout().hitTest(local - part.origin, Qt.HitTestAccuracy.ExactHit) < 0

    def set_column_max(self, width: int | None) -> None:
        """Cap the transcript's readable width at ``width`` px (None: the full view width)."""
        self._column_max = width if width and width > 0 else None
        self._apply_column()

    @property
    def column_pad(self) -> int:
        """The side padding left of the transcript column (0 when the view is narrower than the cap)."""
        return self._column_pad

    def _apply_column(self) -> None:
        """Centre a ``_column_max``-wide viewport in the WHOLE view (scroll bar included).

        Left and right padding are equal around the column measured from the view's edges; when the
        scroll bar shows it eats the right padding first, so the column's width and position do not
        change as the scroll bar comes and goes (no relayout ping-pong).
        """
        if not hasattr(self, "_column_max"):  # a resize during construction
            return
        cap = self._column_max
        frame = self.frameWidth()
        inner = self.width() - 2 * frame
        pad = max(0, (inner - cap) // 2) if cap is not None else 0
        sb = self.verticalScrollBar()
        sb_w = sb.sizeHint().width() if sb.maximum() > sb.minimum() else 0
        right = max(0, pad - sb_w)
        self._column_pad = pad
        margins = self.viewportMargins()
        if (margins.left(), margins.right()) != (pad, right):
            self.setViewportMargins(pad, 0, right, 0)

    def event(self, event: QEvent) -> bool:  # Qt override
        # wheel input over the side padding (outside the viewport) scrolls the transcript too; Qt
        # would otherwise drop it (QAbstractScrollArea ignores wheel events that miss the viewport)
        if (
            event.type() == QEvent.Type.Wheel
            and getattr(self, "_column_pad", 0) > 0
            and not self.viewport().geometry().contains(event.position().toPoint())  # type: ignore[attr-defined]
        ):
            return QApplication.sendEvent(self.verticalScrollBar(), event)
        return super().event(event)

    def updateGeometries(self) -> None:  # noqa: N802 - Qt override: runs after every relayout
        if not getattr(self, "_ready", False):
            super().updateGeometries()
            return
        self._programmatic += 1
        try:
            super().updateGeometries()
        finally:
            self._programmatic -= 1
        self._restore_position()
        self._place_jump()

    def _capture_anchor(self) -> None:
        if self._stick or self.model_.rowCount() == 0:
            return
        idx = self.indexAt(QPoint(4, 1))
        if not idx.isValid():
            return
        row: Row = idx.data(ROW_ROLE)
        self._anchor = (row.key, self.visualRect(idx).top())

    def _restore_position(self) -> None:
        if self.model_.rowCount() == 0:
            return
        if self._stick:
            sb = self.verticalScrollBar()
            if sb.value() != sb.maximum():
                self._scroll_bottom()
            return
        if self._anchor is None:
            return
        key, top = self._anchor
        idx = self.model_.index_for_id(key)
        if not idx.isValid():
            return
        delta = self.visualRect(idx).top() - top
        if delta:
            self._programmatic += 1
            try:
                sb = self.verticalScrollBar()
                sb.setValue(sb.value() + delta)
            finally:
                self._programmatic -= 1
        self._update_jump()

    def _update_jump(self) -> None:
        sb = self.verticalScrollBar()
        show = not self._stick and sb.maximum() > 0 and sb.value() < sb.maximum() - STICK_THRESHOLD_PX
        self._jump.setVisible(show)
        if show:
            self._place_jump()

    def _place_jump(self) -> None:
        self._jump.adjustSize()
        vp = self.viewport()
        self._jump.move((vp.width() - self._jump.width()) // 2, vp.height() - self._jump.height() - 10)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        self._capture_anchor()
        self._close_overlay()
        self._apply_column()
        super().resizeEvent(event)
        self._place_jump()

    # ================================================================================== painting
    def paintEvent(self, event: Any) -> None:  # noqa: N802
        animate = animations_enabled()
        self.renderer.pulse_fixed = None if animate else 1.0  # reduced motion: a static gray dot
        self.renderer.painted_running = False
        super().paintEvent(event)
        if self.renderer.painted_running and animate and not self._pulse_timer.isActive():
            self._pulse_timer.start()
        if self.model_.rowCount():
            if self._flash_key is not None:
                self._paint_flash()
            return
        if self._loading:
            text = "Loading conversation…"
        elif self._error:
            text = f"Could not load this conversation:\n{self._error}"
        elif not self.session_id:
            text = "Select a session or start a new one."
        else:
            text = "No messages yet. Ask Scigent anything to get started."
        painter = QPainter(self.viewport())
        painter.setPen(self.renderer.theme.muted)
        painter.drawText(
            QRectF(self.viewport().rect()).adjusted(24, 24, -24, -24),
            int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
            text,
        )
        painter.end()

    def running_dot_rects(self) -> list[QRectF]:
        """Viewport rects of the status dots of visible running tool rows."""
        rows = self.model_.rowCount()
        if not rows:
            return []
        vp = self.viewport().rect()
        first = self.indexAt(QPoint(vp.left() + 1, vp.top()))
        start = first.row() if first.isValid() else 0
        width = self.delegate_.content_width()
        out: list[QRectF] = []
        for r in range(start, rows):
            idx = self.model_.index(r, 0)
            vr = self.visualRect(idx)
            if vr.top() > vp.bottom():
                break
            row = idx.data(ROW_ROLE)
            if row is None or not isinstance(row.item, ToolCall) or row.item.status != "in_progress":
                continue
            if vr.bottom() < vp.top():
                continue
            pos = self.renderer.layout(row, width).status_pos
            if pos is not None:
                out.append(self.renderer.status_dot_rect(pos).translated(QPointF(vr.topLeft())))
        return out

    def _pulse_tick(self) -> None:
        rects = self.running_dot_rects() if animations_enabled() and self.isVisible() else []
        if not rects:
            self._pulse_timer.stop()  # resumes when a running dot is painted again
            self.viewport().update()  # settle any half-faded dot (static under reduced motion)
            return
        for rect in rects:
            self.viewport().update(rect.toAlignedRect())

    def _paint_flash(self) -> None:
        idx = self.model_.index_for_id(self._flash_key or "")
        if not idx.isValid():
            return
        rect = QRectF(self.visualRect(idx)).adjusted(6, 2, -6, -2)
        if not rect.intersects(QRectF(self.viewport().rect())):
            return
        from scigent.platforms.qt.rendering.theme import palette as theme_palette

        color = QColor(theme_palette(self.renderer.theme.dark).accent)
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(color)
        pen.setWidthF(SHAPE.focus_ring)
        painter.setPen(pen)
        fill = QColor(color)
        fill.setAlpha(28)
        painter.setBrush(fill)
        radius = SHAPE.radius_button
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.FontChange, QEvent.Type.StyleChange):
            QTimer.singleShot(0, self, self._refresh_theme)  # context: dropped if the view dies first
        super().changeEvent(event)

    def _on_scheme(self, *_args: Any) -> None:
        QTimer.singleShot(0, self, self._refresh_theme)  # context: dropped if the view dies first

    def _refresh_theme(self) -> None:
        self.renderer.set_font(self.font())
        self._capture_anchor()
        self.model_.touch_all()
        self.scheduleDelayedItemsLayout()
        self.viewport().update()

    # ================================================================================== mouse
    def _row_hit(self, pos: QPoint) -> tuple[QModelIndex, Row | None, Any, QPointF]:
        idx = self.indexAt(pos)
        if not idx.isValid():
            return idx, None, None, QPointF()
        row: Row = idx.data(ROW_ROLE)
        rect = self.visualRect(idx)
        local = QPointF(pos - rect.topLeft())
        lay = self.renderer.layout(row, self.delegate_.content_width())
        return idx, row, self.renderer.hit_test(lay, local), local

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._in_forward:
            event.ignore()
            return
        if self._forwarding and self._overlay is not None:
            self._forward(event)
            return
        pos = event.position().toPoint()
        idx, row, hit, local = self._row_hit(pos)
        old = self.renderer.hover
        self.renderer.hover = (row.key, local) if row is not None else None
        if old is not None and (row is None or old[0] != row.key):
            old_idx = self.model_.index_for_id(old[0])
            if old_idx.isValid():
                self.viewport().update(self.visualRect(old_idx))
        if idx.isValid():
            self.viewport().update(self.visualRect(idx))
        cursor = Qt.CursorShape.ArrowCursor
        if hit is not None:
            if hit.kind in ("toggle", "copy", "link", "image"):
                cursor = Qt.CursorShape.PointingHandCursor
            elif hit.kind == "text":
                cursor = Qt.CursorShape.IBeamCursor
        self.viewport().setCursor(cursor)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        old = self.renderer.hover
        self.renderer.hover = None
        if old is not None:
            idx = self.model_.index_for_id(old[0])
            if idx.isValid():
                self.viewport().update(self.visualRect(idx))
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._in_forward:
            event.ignore()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position().toPoint()
        idx, row, hit, _local = self._row_hit(pos)
        if row is None or hit is None:
            self._close_overlay()
            return
        self.setCurrentIndex(idx)
        if hit.kind == "toggle":
            self._capture_anchor()
            self.model_.toggle_expanded(row.key)
        elif hit.kind == "copy":
            self.copy_code(row, hit.payload or "")
        elif hit.kind == "link":
            self.open_link(row.item.session_id, hit.payload)
        elif hit.kind == "image":
            sid, path = hit.payload
            self.open_image(row, path)
        elif hit.kind == "text":
            self._start_selection(idx, row, hit.doc_index, event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._in_forward:
            event.ignore()
            return
        if self._forwarding and self._overlay is not None:
            self._forward(event)
            self._forwarding = False
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._in_forward:
            event.ignore()
            return
        if self._overlay is not None and self._overlay.isVisible():
            self._forwarding = True
            self._forward(event)
            return
        super().mouseDoubleClickEvent(event)

    def open_image(self, row: Row, path: str) -> None:
        """Emit ``imageActivated`` and (when ``lightbox_enabled``) open the figure lightbox."""
        sid = row.item.session_id
        self.imageActivated.emit(sid, path, row.key)
        if not self.lightbox_enabled:
            return
        from scigent.platforms.qt.chat.lightbox import ImageLightbox

        item = row.item
        inline = item.data if isinstance(item, ImageItem) and not path else None
        mime = item.mime if isinstance(item, ImageItem) else None
        caption = item.caption if isinstance(item, ImageItem) else None
        box = ImageLightbox(self.store, self.hub, sid, path, inline=inline, mime=mime, caption=caption, parent=self)
        self._lightbox = box
        box.open()

    def copy_code(self, row: Row, code: str) -> None:
        """Put ``code`` on the clipboard and flip its copy icon to the "copied" check for a moment."""
        QGuiApplication.clipboard().setText(code)
        self.renderer.copied = (row.key, code)
        self._copied_timer.start()
        idx = self.model_.index_for_id(row.key)
        if idx.isValid():
            self.viewport().update(self.visualRect(idx))
        if QToolTip.isVisible():  # the pointer is on the icon: its tooltip confirms too
            QToolTip.showText(QCursor.pos(), COPIED_LABEL, self.viewport())

    def _clear_copied(self) -> None:
        self.renderer.copied = None
        self.viewport().update()

    # ------------------------------------------------------------------------- copy icon (keyboard)
    def _current_layout(self) -> tuple[Row | None, RowLayout | None]:
        idx = self.currentIndex()
        if not idx.isValid():
            return None, None
        row: Row = idx.data(ROW_ROLE)
        return row, self.renderer.layout(row, self.delegate_.content_width())

    def _set_focus_copy(self, value: tuple[str, int] | None) -> None:
        old, self.renderer.focus_copy = self.renderer.focus_copy, value
        if old == value:
            return
        for key in {v[0] for v in (old, value) if v is not None}:
            idx = self.model_.index_for_id(key)
            if idx.isValid():
                self.viewport().update(self.visualRect(idx))
        self.setAccessibleDescription(COPY_LABEL if value is not None else "")

    def focusNextPrevChild(self, next: bool) -> bool:  # noqa: N802, A002 - Qt override
        """Tab / Shift+Tab visit the current row's copy icons before leaving the view."""
        row, lay = self._current_layout()
        if self.hasFocus() and row is not None and lay is not None and lay.code_buttons:
            n = len(lay.code_buttons)
            cur = self.renderer.focus_copy
            pos = cur[1] if cur is not None and cur[0] == row.key else (-1 if next else n)
            pos += 1 if next else -1
            if 0 <= pos < n:
                self._set_focus_copy((row.key, pos))
                self.scrollTo(self.currentIndex())
                return True
        self._set_focus_copy(None)
        return super().focusNextPrevChild(next)

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:  # noqa: N802 - Qt override
        super().currentChanged(current, previous)
        if self.renderer.focus_copy is not None:
            self._set_focus_copy(None)

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self._set_focus_copy(None)
        super().focusOutEvent(event)

    def viewportEvent(self, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.ToolTip:
            _idx, row, hit, _local = self._row_hit(event.pos())
            if row is not None and hit is not None and hit.kind == "copy":
                copied = self.renderer.copied == (row.key, hit.payload)
                QToolTip.showText(event.globalPos(), COPIED_LABEL if copied else COPY_LABEL, self.viewport())
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().viewportEvent(event)

    def open_link(self, session_id: str, href: str) -> None:
        """Follow a clicked href under the rendering module's link policy (unsafe hrefs do nothing)."""
        resolve = getattr(rendering, "resolve_link", None)
        if resolve is None:  # pragma: no cover - older rendering module
            url = QUrl(href)
            if url.scheme() in ("http", "https", "mailto"):
                QDesktopServices.openUrl(url)
            return
        target = resolve(href)
        if target is None or target.kind == "anchor":
            return
        if target.kind == "external":
            QDesktopServices.openUrl(target.url)
        else:
            self.hub.request_open_file(session_id, target.path)

    # ---------------------------------------------------------------------------- text selection
    def _start_selection(self, idx: QModelIndex, row: Row, doc_index: int, event: QMouseEvent) -> None:
        lay = self.renderer.layout(row, self.delegate_.content_width())
        if not 0 <= doc_index < len(lay.docs):
            return
        part = lay.docs[doc_index]
        self._close_overlay()
        overlay = _SelectionOverlay(self.viewport())
        overlay.row_key = row.key
        clone = part.doc.clone(overlay)
        if isinstance(part.doc, ItemDocument):
            for path in part.doc.image_paths:
                image = self.store.get(row.item.session_id, path)
                if image is not None:
                    clone.addResource(2, QUrl(path), image)  # 2 = QTextDocument.ImageResource
        overlay.setDocument(clone)
        pal = overlay.palette()
        pal.setColor(QPalette.ColorRole.Text, part.color)
        pal.setColor(QPalette.ColorRole.Base, Qt.GlobalColor.transparent)
        overlay.setPalette(pal)
        rect = self.visualRect(idx)
        geo = part.rect().translated(QPointF(rect.topLeft())).toAlignedRect()
        overlay.setGeometry(geo)
        overlay.anchorClicked.connect(lambda url, sid=row.item.session_id: self.open_link(sid, url.toString()))
        overlay.closed.connect(self._close_overlay)
        overlay.show()
        overlay.setFocus(Qt.FocusReason.MouseFocusReason)
        self._overlay = overlay
        self._forwarding = True
        self._forward(event)

    def _forward(self, event: QMouseEvent) -> None:
        overlay = self._overlay
        if overlay is None:
            return
        vp = overlay.viewport()
        local = QPointF(vp.mapFrom(self.viewport(), event.position().toPoint()))
        mapped = QMouseEvent(
            event.type(), local, event.globalPosition(), event.button(), event.buttons(), event.modifiers()
        )
        if self._in_forward:
            return
        self._in_forward = True
        try:
            QApplication.sendEvent(vp, mapped)
        finally:
            self._in_forward = False

    def _close_overlay(self) -> None:
        overlay, self._overlay = self._overlay, None
        self._forwarding = False
        if overlay is not None:
            overlay.hide()
            overlay.deleteLater()

    @property
    def selection_overlay(self) -> QTextBrowser | None:
        return self._overlay

    # ---------------------------------------------------------------------------- keyboard / menu
    def keyPressEvent(self, event: Any) -> None:  # noqa: N802
        row, lay = self._current_layout()
        focus = self.renderer.focus_copy
        if row is not None and lay is not None and lay.code_buttons:
            if (
                focus is not None
                and focus[0] == row.key
                and 0 <= focus[1] < len(lay.code_buttons)
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Space, Qt.Key.Key_Enter)
            ):
                self.copy_code(row, lay.code_buttons[focus[1]][1])
                return
            mods = event.modifiers()
            if event.key() == Qt.Key.Key_C and mods == (
                Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
            ):
                i = focus[1] if focus is not None and focus[0] == row.key else 0
                self.copy_code(row, lay.code_buttons[min(i, len(lay.code_buttons) - 1)][1])
                return
        if event.matches(QKeySequence.StandardKey.Copy):
            idx = self.currentIndex()
            if idx.isValid():
                QGuiApplication.clipboard().setText(self.copy_text(idx.data(ROW_ROLE)))
                return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Space, Qt.Key.Key_Enter):
            idx = self.currentIndex()
            if idx.isValid():
                self.model_.toggle_expanded(idx.data(ROW_ROLE).key)
                return
        if event.key() == Qt.Key.Key_End:
            self.scroll_to_latest()
            return
        super().keyPressEvent(event)

    @staticmethod
    def copy_text(row: Row) -> str:
        item = row.item
        if isinstance(item, AssistantText | UserText):
            return item.text
        if isinstance(item, ToolCall):
            out = row.result.output if row.result is not None else ""
            return f"{item.arguments}\n\n{out}".strip()
        if isinstance(item, ToolResult):
            return item.output
        return plain_summary(row)

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802
        idx, row, hit, _local = self._row_hit(event.pos())
        if row is None:
            return
        menu = self.build_context_menu(row, hit)
        menu.exec(event.globalPos())
        menu.deleteLater()

    def build_context_menu(self, row: Row, hit: Any) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Copy message", lambda: QGuiApplication.clipboard().setText(self.copy_text(row)))
        if self._overlay is not None and self._overlay.textCursor().hasSelection():
            selected = self._overlay.textCursor().selectedText().replace("\u2029", "\n")
            menu.addAction("Copy selection", lambda: QGuiApplication.clipboard().setText(selected))
        if hit is not None and hit.kind == "copy":
            menu.addAction("Copy code", lambda: QGuiApplication.clipboard().setText(hit.payload or ""))
        if hit is not None and hit.kind == "link":
            menu.addAction("Copy link", lambda: QGuiApplication.clipboard().setText(hit.payload))
        item = row.item
        image_ref: tuple[str, str] | None = None
        if hit is not None and hit.kind == "image":
            image_ref = hit.payload
        elif isinstance(item, ImageItem):
            image_ref = (item.session_id, item.path or "") if item.path else (f"data:{item.id}", "")
        if image_ref is not None:
            sid, path = image_ref
            menu.addAction("View figure", lambda: self.open_image(row, path))
            if path and not sid.startswith("data:"):
                menu.addAction("Show in workspace", lambda: self.hub.request_open_file(sid, path))
        if isinstance(item, ToolCall | ToolResult) or row.expanded:
            menu.addAction("Collapse" if row.expanded else "Expand", lambda: self.model_.toggle_expanded(row.key))
        return menu
