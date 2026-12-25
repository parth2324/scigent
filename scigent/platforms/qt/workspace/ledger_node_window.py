"""The ledger node view: what a LEFT-click on a ledger graph node opens.

In the main window it opens as a TAB of the chat pane (``shell/center_tabs``, item kind ``ledger_node``
registered by ``workspace.panels``; :func:`open_ledger_node` routes there through
``hub.request_open_item``). Without the main window's tabs (a panel used on its own) it is a non-modal
top-level window per node (several may be open; opening a node that already has a window raises it). It shows the FULL node — kind, status, title, the whole detail, where it came
from (provenance + source anchor), created / updated times — its ancestors as a breadcrumb, its
subtree, and the node actions. A fold ``group`` (LEDGER_ONLY.md 4.3) shows instead its **Folded steps**:
the members in seq order (kind, title, status, turn, relative time); double-click / Enter opens a
step's own window and each row has a Jump button (``hub.request_jump_to_turn``). A closed contract
``unit`` (ledger v2) shows its subgraph instead, in
:class:`~scigent.platforms.qt.workspace.ledger_unit_view.LedgerUnitView` (the ledger's own graph
widget). A ``criterion`` shows its verdict (met / unmet / unknown / pending) and reason, plus the
verdict history (its ``verdict`` children, newest first); a ``contract`` / ``unit`` shows its
aggregate verdict. An ``artifact`` node whose detail names an image inside the session workspace
previews it. The node actions:

* Fork from here / Ask about this / Jump to turn — ``workspace.ledger_actions`` (the one home of what
  a node can do; the right-click menu uses the same functions);
* Mark resolved / Reopen — ``core.set_ledger_node_status`` (superseding is the agent's: it needs a
  replacement node).

It stays live: on ``workspaceChanged(session, "ledger")`` it re-reads the ledger and redraws (or says
the node is gone). Colours come from ``theme.ledger_node_colors`` only.

Chrome (UI_POLISH §3.1): the window's content sits in a rounded :class:`~scigent.platforms.qt.panes.PaneFrame`
card (``window_base``) that carries the accent ring only while the window is the active window; "Ask
about this" is the ``primary`` button, the other actions are ``flat``.
"""

from __future__ import annotations

import html
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QGuiApplication, QImage, QImageReader, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt.contracts import Ledger, LedgerNode, ledger_ref_token
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workers import run_async
from scigent.platforms.qt.workspace import ledger_actions as actions
from scigent.platforms.qt.workspace._common import error_text, human_time

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

logger = logging.getLogger(__name__)

#: Open windows by (session_id, node_id): a second open of the same node raises the first.
_OPEN: dict[tuple[str, str], LedgerNodeWindow] = {}
#: New windows step down-right from their opener so several stay distinguishable.
_CASCADE_PX = 28
_SOURCE_LABELS = {
    "turn": "Agent (ledger tool)",
    "tool": "Tool call",
    "delegation": "Delegation",
    "user": "You",
    "file": "Workspace file",
    "fold": "Folded by the ledger (older steps)",
    "envelope": "Agent reply",
    "check": "Contract check",
}
#: Kinds whose view shows a verdict line (``LedgerNode.verdict``).
VERDICT_KINDS = ("criterion", "contract", "unit")
#: How a verdict state reads in the node view.
VERDICT_WORDS = {"met": "Met", "unmet": "Unmet", "unknown": "Unknown", "pending": "Pending check"}
#: The verdict pass (last segment of a verdict node's ``source_ref``) in words.
VERDICT_PASS_WORDS = {"det": "evidence check", "llm": "contract check", "skip": "skipped (usage limit)"}
#: Image files the artifact preview decodes (detail line 1, a path inside the session workspace).
PREVIEW_EXTS = (".png", ".jpg", ".jpeg", ".svg")
#: Columns of the "Folded steps" list.
FOLDED_COLUMNS = ("Kind", "Title", "Status", "Turn", "When", "")
JUMP_ROW_TEXT = "Jump"


def relative_time(ts: float, now: float | None = None) -> str:
    """``just now`` / ``5 min ago`` / ``3 h ago`` / ``2 d ago`` / a date."""
    if not ts:
        return ""
    delta = max(0.0, (now if now is not None else time.time()) - ts)
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)} min ago"
    if delta < 86_400:
        return f"{int(delta // 3600)} h ago"
    if delta < 86_400 * 7:
        return f"{int(delta // 86_400)} d ago"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def preview_path(node: LedgerNode) -> str | None:
    """The workspace path an ``artifact`` node previews (detail line 1 when it names an image)."""
    if node.kind != "artifact":
        return None
    lines = (node.detail or "").strip().splitlines()
    first = lines[0].strip() if lines else ""
    return first if first.lower().endswith(PREVIEW_EXTS) else None


def _alive(widget: QWidget | None) -> bool:
    if widget is None:
        return False
    try:
        widget.objectName()
    except RuntimeError:
        return False
    return True


def open_windows() -> list[LedgerNodeWindow]:
    """Every live ledger node window (tests, the shell's window list)."""
    return [w for w in _OPEN.values() if _alive(w)]


def open_ledger_node(
    core: CoreFacade, hub: EventHub, ledger: Ledger, node: LedgerNode, parent: QWidget | None = None
) -> QWidget | None:
    """Show ``node``: as a chat-pane tab when the main window's tabs are installed on the hub (owner =
    the active session, else the ledger's), else in its own window (:func:`open_ledger_node_window`)."""
    if hub.has_item_opener():
        owner = hub.active_session_id or ledger.session_id
        return hub.request_open_item(
            owner,
            "ledger_node",
            ledger_node_key(owner, ledger.session_id, node.node_id),
            node.title or node.node_id,
            lambda: LedgerNodeWindow(core, hub, ledger, node, embedded=True),
        )
    return open_ledger_node_window(core, hub, ledger, node, parent)


def ledger_node_key(owner_session_id: str, session_id: str, node_id: str) -> str:
    """The chat-pane tab key of a node: its id, or ``@<session>/<id>`` for another session's ledger."""
    return node_id if session_id == owner_session_id else f"@{session_id}/{node_id}"


def parse_ledger_node_key(owner_session_id: str, key: str) -> tuple[str, str]:
    if key.startswith("@") and "/" in key:
        sid, _, node_id = key[1:].partition("/")
        if sid and node_id:
            return sid, node_id
    return owner_session_id, key


class LedgerNodeLoader(QWidget):
    """A restored ``ledger_node`` tab: reads the ledger, then hosts the node's view (``itemMissing`` when
    the session or the node is gone)."""

    itemMissing = Signal()
    titleChanged = Signal(str)

    def __init__(self, core: CoreFacade, hub: EventHub, session_id: str, node_id: str) -> None:
        super().__init__()
        self.setObjectName("ledgerNodeLoader")
        self.core, self.hub, self.session_id, self.node_id = core, hub, session_id, node_id
        self.view: LedgerNodeWindow | None = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self.note = QLabel("Loading…", self)
        self.note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.note.setEnabled(False)
        self._layout.addWidget(self.note)
        run_async(core.get_ledger, session_id, on_result=self._loaded, on_error=self._failed, context=self)

    def _loaded(self, ledger: Ledger) -> None:
        node = ledger.node(self.node_id)
        if node is None:
            self._failed(None)
            return
        self.view = LedgerNodeWindow(self.core, self.hub, ledger, node, self, embedded=True)
        panes.flatten_scroll_areas(self.view)
        self.note.hide()
        self._layout.addWidget(self.view)
        self.titleChanged.emit(node.title or node.node_id)

    def _failed(self, _exc: BaseException | None) -> None:
        self.note.setText("This ledger node is no longer available.")
        self.itemMissing.emit()


def build_ledger_node_view(core: CoreFacade, hub: EventHub, owner_session_id: str, key: str) -> QWidget | None:
    """The ``ledger_node`` item kind's viewer for a tab opened by key (restored): a :class:`LedgerNodeLoader`."""
    session_id, node_id = parse_ledger_node_key(owner_session_id, key)
    if not session_id or not node_id:
        return None
    return LedgerNodeLoader(core, hub, session_id, node_id)


def open_ledger_node_window(
    core: CoreFacade, hub: EventHub, ledger: Ledger, node: LedgerNode, parent: QWidget | None = None
) -> QWidget:
    """Show ``node`` of ``ledger`` in its own window (raising an existing one) and return it."""
    key = (ledger.session_id, node.node_id)
    window = _OPEN.get(key)
    if _alive(window):
        assert window is not None
        window.set_ledger(ledger)
    else:
        window = LedgerNodeWindow(core, hub, ledger, node, parent)
        _OPEN[key] = window
        window.destroyed.connect(lambda *_a, k=key: _OPEN.pop(k, None))
        _place(window, parent)
        window.show()
    window.raise_()
    window.activateWindow()
    return window


def _place(window: QWidget, opener: QWidget | None) -> None:
    window.resize(560, 640)
    others = len(open_windows()) - 1
    anchor = opener.window() if _alive(opener) else None
    if anchor is not None and anchor is not window:
        geo = anchor.frameGeometry()
        step = _CASCADE_PX * (others % 8)
        window.move(QPoint(geo.left() + 60 + step, geo.top() + 60 + step))


class _NodeCard(PaneFrame):
    """The node window's content card: ringed only while its top-level window is the active window."""

    def ring_active(self) -> bool:
        return super().ring_active() and self.window().isActiveWindow()


class LedgerNodeWindow(QWidget):
    """One ledger node, in full, with its actions. Built by :func:`open_ledger_node` (``embedded``: a
    chat-pane tab — no window flags, no own card ring, no Escape-to-close) or :func:`open_ledger_node_window`."""

    titleChanged = Signal(str)

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        ledger: Ledger,
        node: LedgerNode,
        parent: QWidget | None = None,
        *,
        embedded: bool = False,
    ) -> None:
        if embedded:
            super().__init__(parent)
        else:
            super().__init__(parent, Qt.WindowType.Window)
            self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.embedded = embedded
        self.setObjectName("ledgerNodeWindow")
        self.core, self.hub = core, hub
        self.session_id = ledger.session_id
        self.node_id = node.node_id
        self.ledger = ledger
        self.node: LedgerNode | None = ledger.node(node.node_id) or node
        self._reload_seq = 0

        # header ----------------------------------------------------------------------------------
        self.kind_badge = QLabel()
        self.kind_badge.setObjectName("ledgerKindBadge")
        self.status_label = QLabel()
        self.status_label.setObjectName("ledgerNodeStatus")
        self.id_label = QLabel()
        self.id_label.setObjectName("ledgerNodeId")
        self.id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.id_label.setFont(QFont(theme.mono_family()))
        self.copy_ref = QPushButton(actions.COPY_REF_TEXT)
        self.copy_ref.setObjectName("ledgerCopyRef")
        self.copy_ref.setAutoDefault(False)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self.kind_badge)
        head.addWidget(self.status_label)
        head.addStretch(1)
        head.addWidget(self.id_label)
        head.addWidget(self.copy_ref)

        self.breadcrumb = QLabel()
        self.breadcrumb.setObjectName("ledgerBreadcrumb")
        self.breadcrumb.setTextFormat(Qt.TextFormat.RichText)
        self.breadcrumb.setWordWrap(True)
        self.breadcrumb.linkActivated.connect(self._open_link)

        self.title_label = QLabel()
        self.title_label.setObjectName("ledgerNodeTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        f = self.title_label.font()
        f.setPointSizeF(f.pointSizeF() * 1.25)
        f.setBold(True)
        self.title_label.setFont(f)

        self.superseded_note = QLabel()
        self.superseded_note.setObjectName("ledgerSupersededNote")
        self.superseded_note.setTextFormat(Qt.TextFormat.RichText)
        self.superseded_note.setWordWrap(True)
        self.superseded_note.linkActivated.connect(self._open_link)

        # verdict (criterion / contract / unit) and the criterion's verdict history
        self.verdict_label = QLabel()
        self.verdict_label.setObjectName("ledgerNodeVerdict")
        self.verdict_label.setTextFormat(Qt.TextFormat.RichText)
        self.verdict_label.setWordWrap(True)
        self.verdict_label.hide()
        self.verdict_history = QLabel()
        self.verdict_history.setObjectName("ledgerVerdictHistory")
        self.verdict_history.setTextFormat(Qt.TextFormat.PlainText)
        self.verdict_history.setWordWrap(True)
        self.verdict_history.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.verdict_history.hide()

        # body: [figure] detail | provenance + subtree / folded steps --------------------------------
        # An ``artifact`` node whose detail line 1 is an image inside the session workspace (the
        # turn-end scan records new files that way) is previewed; ``core.file_path`` resolves it.
        self.preview = QLabel()
        self.preview.setObjectName("ledgerNodePreview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(120)
        self.preview.hide()
        self.detail = QPlainTextEdit()
        self.detail.setObjectName("ledgerNodeDetail")
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("No detail recorded for this node.")
        self.detail.setFrameShape(QFrame.Shape.StyledPanel)

        prov = QWidget()
        self.prov_form = QFormLayout(prov)
        self.prov_form.setContentsMargins(0, 0, 0, 0)
        self.prov_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.prov_fields: dict[str, QLabel] = {}
        for key, label in (
            ("source", "Source"),
            ("ref", "Reference"),
            ("session", "Session"),
            ("turn", "Turn"),
            ("message", "Message"),
            ("cli", "CLI transcript"),
            ("created", "Created"),
            ("updated", "Updated"),
        ):
            value = QLabel()
            value.setObjectName(f"ledgerProv_{key}")
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            value.setWordWrap(True)
            self.prov_fields[key] = value
            self.prov_form.addRow(f"{label}:", value)

        self.subtree_label = QLabel()
        self.subtree_label.setObjectName("ledgerSubtreeLabel")
        self.subtree = QTreeWidget()
        self.subtree.setObjectName("ledgerSubtree")
        self.subtree.setHeaderLabels(["Kind", "Title", "Status"])
        self.subtree.setRootIsDecorated(True)
        self.subtree.setUniformRowHeights(True)
        self.subtree.setToolTip("Double-click a node to open it")
        self.subtree.itemActivated.connect(self._open_subtree_item)
        # A fold group's ordered member sequence (left-click on a group in the graph lands here).
        self.folded_label = QLabel()
        self.folded_label.setObjectName("ledgerFoldedLabel")
        self.folded = QTreeWidget()
        self.folded.setObjectName("ledgerFoldedSteps")
        self.folded.setAccessibleName("Folded steps")
        self.folded.setHeaderLabels(list(FOLDED_COLUMNS))
        self.folded.setRootIsDecorated(False)
        self.folded.setUniformRowHeights(True)
        self.folded.setToolTip("The steps this group folds, oldest first. Double-click a step to open it.")
        self.folded.itemActivated.connect(self._open_subtree_item)
        self.folded_label.hide()
        self.folded.hide()
        sub_box = QWidget()
        sub_lay = QVBoxLayout(sub_box)
        sub_lay.setContentsMargins(0, 0, 0, 0)
        sub_lay.addWidget(self.folded_label)
        sub_lay.addWidget(self.folded, 1)
        sub_lay.addWidget(self.subtree_label)
        sub_lay.addWidget(self.subtree, 1)
        self._sub_box, self._sub_lay = sub_box, sub_lay
        #: a closed unit's subgraph (built on first render of a ``unit`` node)
        self.unit_view: QWidget | None = None

        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.addWidget(self.preview)
        split.addWidget(self.detail)
        split.addWidget(prov)
        split.addWidget(sub_box)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 3)
        split.setStretchFactor(2, 0)
        split.setStretchFactor(3, 2)

        # actions -------------------------------------------------------------------------------------
        self.fork_button = QPushButton(actions.FORK_TEXT)
        self.fork_button.setObjectName("ledgerForkButton")
        self.ask_button = QPushButton(actions.ASK_TEXT)
        self.ask_button.setObjectName("ledgerAskButton")
        self.ask_button.setToolTip(actions.ASK_TIP)
        self.jump_button = QPushButton(actions.JUMP_TEXT)
        self.jump_button.setObjectName("ledgerJumpButton")
        self.status_button = QPushButton()
        self.status_button.setObjectName("ledgerStatusButton")
        for b in (self.fork_button, self.ask_button, self.jump_button, self.status_button):
            b.setAutoDefault(False)
        chrome.set_variant(self.ask_button, "primary")
        for b in (self.copy_ref, self.fork_button, self.jump_button, self.status_button):
            chrome.set_variant(b, "flat")
        bar = QHBoxLayout()
        bar.addWidget(self.fork_button)
        bar.addWidget(self.ask_button)
        bar.addWidget(self.jump_button)
        bar.addStretch(1)
        bar.addWidget(self.status_button)

        self._preview_for: str | None = None  # the path the preview shows / is loading
        self.message = QLabel()
        self.message.setObjectName("ledgerWindowMessage")
        self.message.setWordWrap(True)
        self.message.hide()
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.setInterval(6000)
        self._message_timer.timeout.connect(self.message.hide)

        shape = theme.SHAPE
        # embedded: the chat pane is the card (its ring); the content sits on its fill, no second card
        self.content_card = _NodeCard(self, fill_role="window_base", rings=not embedded)
        self.content_card.setObjectName("ledgerNodeCard")
        outer = QVBoxLayout(self)
        margin = 0 if embedded else shape.pane_gutter
        outer.setContentsMargins(margin, margin, margin, margin)
        outer.addWidget(self.content_card)
        lay = QVBoxLayout(self.content_card)  # the card's padding is the inner margin
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(shape.space_sm)
        lay.addLayout(head)
        lay.addWidget(self.breadcrumb)
        lay.addWidget(self.title_label)
        lay.addWidget(self.superseded_note)
        lay.addWidget(self.verdict_label)
        lay.addWidget(self.verdict_history)
        lay.addWidget(split, 1)
        lay.addWidget(self.message)
        lay.addLayout(bar)
        panes.flatten_scroll_areas(self.content_card)  # detail / subtree sit on the card, no square frames

        self.copy_ref.clicked.connect(self._copy_reference)
        self.fork_button.clicked.connect(self.fork)
        self.ask_button.clicked.connect(self.ask)
        self.jump_button.clicked.connect(self.jump)
        self.status_button.clicked.connect(self.toggle_status)
        if not embedded:  # a tab closes from its tab (close button, middle-click, Ctrl+W)
            QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.close)
        hub.workspaceChanged.connect(self._on_workspace_changed)
        hints = QGuiApplication.styleHints()
        if hints is not None and hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(lambda _scheme: self._rerender_safely())
        self._render()

    def _rerender_safely(self) -> None:
        try:
            self._render()
        except RuntimeError:  # the window is being destroyed
            return

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            QTimer.singleShot(0, self._rerender_safely)
        elif event.type() == QEvent.Type.ActivationChange:
            self.content_card.update()  # the ring shows only while this window is active
        super().changeEvent(event)

    def showEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if not self.embedded and panes.tracker().active_pane(self) is None:
            panes.tracker().activate(self.content_card)  # the window's one pane

    # ------------------------------------------------------------------ data
    def set_ledger(self, ledger: Ledger) -> None:
        """Adopt a newer ledger read (from the panel or a reload) and redraw."""
        if ledger.session_id != self.session_id:
            return
        self.ledger = ledger
        self.node = ledger.node(self.node_id)
        self._render()

    def reload(self) -> None:
        self._reload_seq += 1
        seq = self._reload_seq
        run_async(
            self.core.get_ledger,
            self.session_id,
            on_result=lambda led: self.set_ledger(led) if seq == self._reload_seq else None,
            on_error=lambda exc: self.show_action_error("Could not refresh", error_text(exc)),
            context=self,
        )

    def _on_workspace_changed(self, session_id: str, aspect: str) -> None:
        if session_id == self.session_id and aspect == "ledger":
            self.reload()

    # ------------------------------------------------------------------ render
    def _render(self) -> None:
        node = self.node
        if node is None:
            self.setWindowTitle("Ledger node (removed)")
            self.title_label.setText("This node is no longer in the ledger.")
            for b in (self.fork_button, self.ask_button, self.jump_button, self.status_button, self.copy_ref):
                b.setEnabled(False)
            return
        dark = theme.is_dark()
        fill, border, text = theme.ledger_node_colors(node.kind, node.status, dark=dark)
        muted = theme.palette(dark).muted
        is_group = node.kind == "group"
        is_unit = node.kind == "unit"
        if is_group:
            kind_word = "Folded steps"
        elif is_unit:
            kind_word = "Contract · closed"
        else:
            kind_word = node.kind.replace("_", " ").capitalize()
        self.setWindowTitle(f"{kind_word} · {node.title}")
        self.titleChanged.emit(node.title or node.node_id)
        self.kind_badge.setText(f" {kind_word.upper()} ")
        shape = theme.SHAPE
        self.kind_badge.setStyleSheet(  # scoped to the badge: never touches the buttons' variant rules
            f"QLabel#ledgerKindBadge {{ background: {fill.name()}; color: {text.name()};"
            f" border: {shape.border_rest:g}px solid {border.name()}; border-radius: {shape.radius_badge}px;"
            f" padding: 1px 6px; font-weight: 600; }}"
        )
        status_border = theme.ledger_node_colors(node.kind, node.status, dark=dark)[1]
        self.status_label.setText(
            f"<span style='color:{status_border.name()}'>●</span> {html.escape(node.status.capitalize())}"
        )
        self.status_label.setTextFormat(Qt.TextFormat.RichText)
        self.id_label.setText(node.node_id)
        self.id_label.setToolTip(f"Reference: {ledger_ref_token(node.node_id)}")
        self.title_label.setText(node.title)

        chain = self.ledger.ancestors(node.node_id)
        if chain:
            crumbs = " › ".join(
                f"<a href='node:{html.escape(a.node_id)}'>{html.escape(_short(a.title, 40))}</a>" for a in chain
            )
            self.breadcrumb.setText(f"<span style='color:{muted}'>Under</span> {crumbs}")
            self.breadcrumb.show()
        else:
            self.breadcrumb.setText(f"<span style='color:{muted}'>Top-level node</span>")
            self.breadcrumb.show()

        if node.status == "superseded" and node.superseded_by:
            repl = self.ledger.node(node.superseded_by)
            label = html.escape(_short(repl.title, 60)) if repl is not None else html.escape(node.superseded_by)
            self.superseded_note.setText(f"Superseded by <a href='node:{html.escape(node.superseded_by)}'>{label}</a>")
            self.superseded_note.show()
        else:
            self.superseded_note.hide()

        if self.detail.toPlainText() != node.detail:
            self.detail.setPlainText(node.detail)
        # No detail, or a detail that only repeats the title: do not show the same text twice.
        self.detail.setVisible(bool(node.detail.strip()) and node.detail.strip() != node.title.strip())
        self._render_preview(node)

        f = self.prov_fields
        f["source"].setText(_SOURCE_LABELS.get(node.source_kind, node.source_kind))
        f["ref"].setText(node.source_ref or "—")
        f["session"].setText(node.session_id)
        f["turn"].setText(str(node.turn_id) if node.turn_id is not None else "—")
        f["message"].setText(str(node.message_id) if node.message_id is not None else "—")
        f["cli"].setText(node.message_uuid or "—")
        f["created"].setText(human_time(node.created_at) or "—")
        f["updated"].setText(human_time(node.updated_at) or "—")

        self._render_verdict(node)
        if is_unit:
            self.folded_label.hide()
            self.folded.hide()
            self.subtree_label.hide()
            self.subtree.hide()
            self._render_unit(node)
        elif is_group:
            if self.unit_view is not None:
                self.unit_view.hide()
            self._render_folded(node)
            self.subtree_label.hide()
            self.subtree.hide()
        else:
            if self.unit_view is not None:
                self.unit_view.hide()
            self.folded_label.hide()
            self.folded.hide()
            self.subtree_label.show()
            self._render_subtree(node)

        fork_reason = actions.fork_block_reason(self.ledger, node)
        self.fork_button.setEnabled(fork_reason is None)
        self.fork_button.setToolTip(fork_reason or actions.FORK_TIP)
        jump_reason = actions.jump_block_reason(node)
        self.jump_button.setEnabled(jump_reason is None)
        self.jump_button.setToolTip(jump_reason or actions.JUMP_TIP)
        self.ask_button.setEnabled(True)
        self.copy_ref.setEnabled(True)
        if is_unit:
            self.status_button.setText("Closed")
            self.status_button.setEnabled(False)
            self.status_button.setToolTip("A closed contract unit is kept by the ledger itself; open a node inside it.")
        elif is_group:
            self.status_button.setText("Folded")
            self.status_button.setEnabled(False)
            self.status_button.setToolTip("A fold group is kept by the ledger itself; open a step to change it.")
        elif node.status == "superseded":
            self.status_button.setText("Superseded")
            self.status_button.setEnabled(False)
            self.status_button.setToolTip("A superseded node is history; open its replacement instead.")
        elif node.status == "resolved":
            self.status_button.setText("Reopen")
            self.status_button.setEnabled(True)
            self.status_button.setToolTip("Mark this node active again.")
        else:
            self.status_button.setText("Mark resolved")
            self.status_button.setEnabled(True)
            self.status_button.setToolTip("Mark this node done / answered.")

    def _render_unit(self, unit: LedgerNode) -> None:
        """A closed contract unit: its subgraph in a :class:`LedgerUnitView` (fed by this window)."""
        from scigent.platforms.qt.workspace.ledger_unit_view import LedgerUnitView

        if self.unit_view is None:
            self.unit_view = LedgerUnitView(self.core, self.hub, self.ledger, unit.node_id, self._sub_box, live=False)
            self._sub_lay.addWidget(self.unit_view, 3)
        else:
            self.unit_view.set_ledger(self.ledger)  # type: ignore[attr-defined]
        self.unit_view.show()

    def _render_verdict(self, node: LedgerNode) -> None:
        """The verdict line (criterion / contract / unit) and a criterion's verdict history."""
        if node.kind not in VERDICT_KINDS:
            self.verdict_label.hide()
            self.verdict_history.hide()
            return
        state = getattr(node, "verdict", None) or "pending"
        dot = theme.ledger_verdict_dot_color(state).name()
        word = VERDICT_WORDS.get(state, state.capitalize())
        text = f"<span style='color:{dot}'>●</span> <b>{html.escape(word)}</b>"
        reason = (getattr(node, "verdict_reason", "") or "").strip() if node.kind == "criterion" else ""
        if reason:
            text += f" · {html.escape(reason)}"
        self.verdict_label.setText(text)
        self.verdict_label.show()
        rows = verdict_history_rows(self.ledger, node.node_id) if node.kind == "criterion" else []
        if rows:
            self.verdict_history.setText("Verdict history (newest first)\n" + "\n".join(rows))
            self.verdict_history.show()
        else:
            self.verdict_history.hide()

    def _render_folded(self, group: LedgerNode) -> None:
        """The group's members in seq order, one row each, with a row-level Jump button."""
        self.folded.clear()
        members = self.ledger.members(group.node_id)
        count = self.ledger.folded_count(group.node_id)
        if members:
            extra = f" · {count} nodes in all" if count > len(members) else ""
            self.folded_label.setText(f"Folded steps ({len(members)}, oldest first){extra}")
        else:
            self.folded_label.setText("This group folds no steps in this view.")
        self.folded_label.show()
        self.folded.setVisible(bool(members))
        now = time.time()
        for i, member in enumerate(members):
            turn = f"turn {member.turn_id}" if member.turn_id is not None else "—"
            when = relative_time(member.created_at, now)
            item = QTreeWidgetItem([member.kind, member.title, member.status, turn, when, ""])
            item.setData(0, Qt.ItemDataRole.UserRole, member.node_id)
            item.setToolTip(1, member.detail[:600] or member.title)
            item.setToolTip(4, human_time(member.created_at))
            _fill, border, _text = theme.ledger_node_colors(member.kind, "active")
            item.setForeground(0, border)
            if member.status == "superseded":
                for col in range(5):
                    font = item.font(col)
                    font.setStrikeOut(True)
                    item.setFont(col, font)
            self.folded.addTopLevelItem(item)
            jump = QToolButton()
            jump.setObjectName(f"ledgerFoldedJump{i}")
            jump.setText(JUMP_ROW_TEXT)
            jump.setAutoRaise(True)
            chrome.set_variant(jump, "flat")
            reason = actions.jump_block_reason(member)
            jump.setEnabled(reason is None)
            jump.setToolTip(reason or actions.JUMP_TIP)
            jump.clicked.connect(lambda _checked=False, nid=member.node_id: self.jump_to_member(nid))
            self.folded.setItemWidget(item, 5, jump)
        for col in (0, 2, 3, 4):
            self.folded.resizeColumnToContents(col)
        self.folded.setColumnWidth(1, max(220, self.folded.columnWidth(1)))

    def folded_member_ids(self) -> list[str]:
        """The node ids of the Folded steps rows, in display order (tests, accessibility)."""
        return [
            str(self.folded.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole))
            for i in range(self.folded.topLevelItemCount())
        ]

    def jump_to_member(self, node_id: str) -> None:
        """Row-level "Jump to turn" in the Folded steps list."""
        member = self.ledger.node(node_id)
        if member is not None:
            actions.jump_to_node(self.hub, self.ledger, member)

    def _render_subtree(self, node: LedgerNode) -> None:
        self.subtree.clear()
        # verdicts are shown as the criterion's verdict line / history, not as tree rows
        rows = tuple((child, depth) for child, depth in self.ledger.subtree(node.node_id) if child.kind != "verdict")
        # Fold groups hang under the same parent as their members: show each member under its group
        # (the graph's display tree), the group itself as a row too.
        group_ids = {child.node_id for child, _depth in rows if child.kind == "group"}
        self.subtree_label.setText(f"Under this node ({len(rows)})" if rows else "Nothing under this node yet.")
        self.subtree.setVisible(bool(rows))
        items: dict[str, QTreeWidgetItem] = {}
        pending: list[tuple[LedgerNode, QTreeWidgetItem]] = []
        for child, _depth in rows:
            item = QTreeWidgetItem([child.kind, child.title, child.status])
            item.setData(0, Qt.ItemDataRole.UserRole, child.node_id)
            item.setToolTip(1, child.detail[:600] or child.title)
            # The kind's ACTIVE hue: the faded resolved/superseded border is too low-contrast as text
            # (the Status column carries the status).
            _fill, border, _text = theme.ledger_node_colors(child.kind, "active")
            item.setForeground(0, border)
            if child.status == "superseded":
                for col in range(3):
                    font = item.font(col)
                    font.setStrikeOut(True)
                    item.setFont(col, font)
            items[child.node_id] = item
            pending.append((child, item))
        for child, item in pending:  # attach after every row exists: a group is minted after its members
            display_parent = child.folded_into if child.folded_into in group_ids else child.parent_id
            parent_item = items.get(display_parent or "")
            if parent_item is None:
                self.subtree.addTopLevelItem(item)
            else:
                parent_item.addChild(item)
        self.subtree.expandAll()
        self.subtree.resizeColumnToContents(0)
        self.subtree.setColumnWidth(1, max(200, self.subtree.columnWidth(1)))

    #: Largest figure file the preview decodes (the web media route's cap).
    MAX_PREVIEW_BYTES = 8 * 1024 * 1024

    def _render_preview(self, node: LedgerNode) -> None:
        rel = preview_path(node)
        if rel is None:
            self._preview_for = None
            self.preview.clear()
            self.preview.hide()
            return
        if rel == self._preview_for:
            return  # already shown (or loading)
        self._preview_for = rel
        self.preview.hide()
        run_async(
            self._load_preview_image,
            self.session_id,
            rel,
            on_result=lambda image, want=rel: self._show_preview(want, image),
            on_error=lambda _exc: None,
            context=self,
        )

    def _load_preview_image(self, session_id: str, rel: str) -> QImage | None:
        """Worker thread: resolve ``rel`` inside the workspace (``core.file_path``) and decode it."""
        path = self.core.file_path(session_id, rel)
        return self.decode_figure(path) if path is not None else None

    @classmethod
    def decode_figure(cls, path: object) -> QImage | None:
        """Decode an image file (``QImage`` is thread-safe), or None (missing / too big / unreadable)."""
        try:
            p = Path(str(path))
            if p.is_symlink() or not p.is_file() or p.stat().st_size > cls.MAX_PREVIEW_BYTES:
                return None
        except (OSError, ValueError):
            return None
        reader = QImageReader(str(p))
        reader.setAutoTransform(True)
        image = reader.read()
        return None if image.isNull() else image

    def _show_preview(self, rel: str, image: QImage | None) -> None:
        if rel != self._preview_for or image is None:
            return
        pix = QPixmap.fromImage(image)
        self.preview.setPixmap(
            pix.scaled(QSize(520, 360), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )
        self.preview.setToolTip(rel)
        self.preview.show()

    # ------------------------------------------------------------------ navigation
    def _open_node(self, node_id: str) -> QWidget | None:
        target = self.ledger.node(node_id)
        if target is None:
            self.show_action_error("Not found", "That node is not in this ledger view.")
            return None
        return open_ledger_node(self.core, self.hub, self.ledger, target, self.parentWidget() or self)

    def _open_link(self, href: str) -> None:
        if href.startswith("node:"):
            self._open_node(href[5:])

    def _open_subtree_item(self, item: QTreeWidgetItem, _col: int = 0) -> None:
        node_id = item.data(0, Qt.ItemDataRole.UserRole)
        if node_id:
            self._open_node(str(node_id))

    # ------------------------------------------------------------------ actions
    def fork(self) -> bool:
        if self.node is None:
            return False
        self.fork_button.setEnabled(False)
        self.show_info("Forking…")

        def forked(new_sid: str) -> None:
            self.show_info(f"Forked into a new session ({new_sid}).")
            self._render()

        def fork_failed(_exc: BaseException) -> None:
            self._render()  # re-enable "Fork from here" (the error is shown by the action)

        started = actions.fork_from_node(
            self.core, self.hub, self.ledger, self.node, context=self, on_forked=forked, on_error=fork_failed
        )
        if not started:
            self._render()
        return started

    def ask(self) -> None:
        if self.node is not None:
            actions.ask_about_node(self.hub, self.ledger, self.node)

    def jump(self) -> None:
        if self.node is not None:
            actions.jump_to_node(self.hub, self.ledger, self.node)

    def toggle_status(self) -> None:
        node = self.node
        if node is None or node.status == "superseded":
            return
        target = "active" if node.status == "resolved" else "resolved"
        self.status_button.setEnabled(False)
        run_async(
            self.core.set_ledger_node_status,
            self.session_id,
            node.node_id,
            target,
            on_result=self._on_status_set,
            on_error=self._on_status_error,
            context=self,
        )

    def _on_status_error(self, exc: BaseException) -> None:
        self.show_action_error("Could not change the status", error_text(exc))
        self._render()

    def _on_status_set(self, updated: LedgerNode) -> None:
        nodes = tuple(updated if n.node_id == updated.node_id else n for n in self.ledger.nodes)
        active = sum(1 for n in nodes if n.status == "active")
        self.ledger = Ledger(
            session_id=self.ledger.session_id,
            revision=self.ledger.revision + 1,
            nodes=nodes,
            total=self.ledger.total,
            active_total=active,
            truncated=self.ledger.truncated,
            forkable=self.ledger.forkable,
            fork_block_reason=self.ledger.fork_block_reason,
        )
        self.node = updated
        self._render()

    def _copy_reference(self) -> None:
        if self.node is not None:
            token = actions.copy_node_reference(self.node)
            self.show_info(f"Copied {token}")

    # ------------------------------------------------------------------ messages
    def show_info(self, text: str) -> None:
        self.message.setStyleSheet("")
        self.message.setText(text)
        self.message.show()
        self._message_timer.start()

    def show_action_error(self, title: str, message: str) -> None:
        color = theme.status_text_color("failed")
        self.message.setStyleSheet(f"color: {color.name()};")
        self.message.setText(f"<b>{html.escape(title)}.</b> {html.escape(message)}")
        self.message.setTextFormat(Qt.TextFormat.RichText)
        self.message.show()
        self._message_timer.start()


def verdict_history_rows(ledger: Ledger, criterion_id: str) -> list[str]:
    """The criterion's ``verdict`` children, newest first, as plain text rows:
    ``unmet · contract check · 5 min ago · the test file is missing``."""
    verdicts = [n for n in ledger.children_of(criterion_id) if n.kind == "verdict"]
    now = time.time()
    rows = []
    for v in reversed(verdicts):  # ``nodes`` are in seq order: the newest is last
        stage = (v.source_ref or "").rsplit(":", 1)[-1] if v.source_ref else ""
        parts = [v.title or "unknown"]
        if stage:
            parts.append(VERDICT_PASS_WORDS.get(stage, stage))
        when = relative_time(v.created_at, now)
        if when:
            parts.append(when)
        first = ((v.detail or "").strip().splitlines() or [""])[0].strip()
        if first and first != (v.title or "").strip():
            parts.append(first)
        rows.append(" · ".join(parts))
    return rows


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


__all__ = [
    "LedgerNodeLoader",
    "LedgerNodeWindow",
    "build_ledger_node_view",
    "ledger_node_key",
    "open_ledger_node",
    "open_ledger_node_window",
    "open_windows",
    "parse_ledger_node_key",
    "preview_path",
    "relative_time",
    "verdict_history_rows",
]
