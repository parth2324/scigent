"""The ``subagents`` panel: activity strip + children / fan-out GRAPH (or List) + stop / resume / open.

Purpose (user, 2026-12-22): the big picture of a session's delegation, and stopping specific
subagents. The shell hosts it as the "Subagents" tab of the chat pane's side drawer.

Follows the active session (``hub.activeSessionChanged``). Initial and refresh data come from
``core.list_children`` (always through ``run_async``); live data from ``childUpserted`` /
``childProgress`` / ``childFinished``. Opening a transcript is a UI intent
(``hub.request_open_child``): the main window opens it as a tab of the chat pane.

Two views of the same ``ChildTreeModel`` in a stack (docs/SUBAGENTS_GRAPH.md §3): the GRAPH (default;
``delegation.graph.SubagentsGraphView``, growing to the right: left-click a card opens its transcript,
a fan-out pill toggles collapse, right-click opens a menu led by Stop) and the LIST (the original
``QTreeView``: the screen-reader and dense bulk-selection path). The shared actions read the showing
view's selection; switching views carries the selection across. The choice is remembered for the
process (``set_view_mode(..., remember=True)``, which the toolbar toggles use).

Behaviour in both views: any depth; expand/collapse per node plus expand / collapse all; nodes with
running descendants auto-expand; parents show a subtree aggregate and the worst status colour. Stopping a
parent stops its whole subtree (both cores cascade ``stop_child``): one short confirmation when it has
running descendants, a leaf stops at once, and every affected row flashes a thin red border until it
is terminal. Started / finished rows pulse green twice (``flash.FlashTracker``; static under reduced
motion).

Status colours are the Subagents scheme (``theme.subagent_*``, derived from the accent): the graph's
node BORDERS and the list's left status EDGES (no dots); running = the accent, breathing
(``delegation.pulse``, only while such a node / row is on screen), failed red, interrupted / stopped
yellow, done green, anything else grey, all rotated from the accent. Both views use the same urgency
rule (``model.urgent_status``). Behind both views, fixed to the viewport, the animated black-hole S
(``delegation.backdrop``). Auto-focus: the graph frames the CURRENT work
(``SubagentsGraphView.focus_keys``); the list scrolls to the first current row when the tab shows, on a
refresh and when a child starts.
"""

from __future__ import annotations

import logging
import sys

from PySide6.QtCore import QEvent, QItemSelection, QItemSelectionModel, QModelIndex, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence, QPainter, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt.contracts import ChildProgress, ChildSummary, CoreFacade, CoreStatus
from scigent.platforms.qt.delegation.backdrop import BackdropTreeView, SubagentsBackdrop
from scigent.platforms.qt.delegation.delegates import ChildItemDelegate, clear_icon_cache
from scigent.platforms.qt.delegation.graph import ChildCardItem, ChildHoverCard, SubagentsGraphView
from scigent.platforms.qt.delegation.model import (
    COL_COST,
    COL_ELAPSED,
    COL_PROGRESS,
    COL_STATUS,
    COL_TASK,
    ActivitySummary,
    AggregateRole,
    ChildRole,
    ChildTreeModel,
    DotStatusRole,
    KeyRole,
    KindRole,
)
from scigent.platforms.qt.delegation.pulse import PulseClock
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.flash import FlashTracker
from scigent.platforms.qt.graph.hover import HoverController
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

_MESSAGE_MS = 6000
VIEW_MODES: tuple[str, ...] = ("graph", "list")
#: The Graph | List choice, remembered GLOBALLY for the process (like the drawer's tab): new panels
#: open in the mode the user last picked with the toolbar toggles.
_remembered_view_mode = "graph"


class SubagentsPanel(QWidget):
    """Delegation tree for the active host session."""

    summaryChanged = Signal(str)  # human summary text ("3 running · 4 done — $0.84"), for a status bar
    #: The structured summary (``ActivitySummary``): running / done / failed / stopped counts + cost.
    activityChanged = Signal(object)
    #: True once the shown session has any child, False when it has none (edge-triggered). Lets the
    #: shell reveal the panel on demand instead of showing it by default.
    hasChildrenChanged = Signal(bool)

    #: Set False in tests / embedders to stop parents without the confirmation box.
    confirm_cascade = True
    #: True: a right-click on a graph node stops it at once (the running-descendants confirmation
    #: still applies). False (default, SUBAGENTS_GRAPH §8 decision 1): a menu led by Stop.
    right_click_stops = False

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SubagentsPanel")
        self._core = core
        self._hub = hub
        self._generation = 0
        self._loading = False
        self._buffered_progress: list[ChildProgress] = []
        self._auto_expand = True
        self._has_children = False

        self.model = ChildTreeModel(self)
        self.flasher = FlashTracker(self)
        self.confirm_box: QMessageBox | None = None

        # --- header: icon buttons only, right-aligned. The running / done / failed counts are already
        # shown by the status line and the rows, so they are not repeated here; the summary lives in
        # the panel's accessibleDescription for screen readers.
        self.message = QLabel(self)
        self.message.setObjectName("subagentsMessage")
        self.message.setWordWrap(True)
        self.message.hide()
        self._message_timer = QTimer(self)
        self._message_timer.setSingleShot(True)
        self._message_timer.timeout.connect(self.message.hide)

        # --- actions
        self.act_open = QAction("Open transcript", self)
        self.act_open.setShortcut(QKeySequence(Qt.Key.Key_Return))
        self.act_open.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.act_open.triggered.connect(self.open_selected)
        self.act_stop = QAction("Stop", self)
        # Delete everywhere; Cmd+Backspace too on macOS (Qt maps Ctrl to Cmd), the Finder idiom.
        stop_keys = [QKeySequence(Qt.Key.Key_Delete)]
        if sys.platform == "darwin":
            stop_keys.append(QKeySequence(Qt.Modifier.CTRL | Qt.Key.Key_Backspace))
        self.act_stop.setShortcuts(stop_keys)
        self.act_stop.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.act_stop.setToolTip(
            f"Stop the selected subagent ({stop_keys[0].toString(QKeySequence.SequenceFormat.NativeText)})"
        )
        self.act_stop.triggered.connect(self.stop_selected)
        self.act_resume = QAction("Resume", self)
        self.act_resume.triggered.connect(self.resume_selected)
        self.act_refresh = QAction("Refresh", self)
        self.act_refresh.setShortcut(QKeySequence(QKeySequence.StandardKey.Refresh))
        self.act_refresh.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.act_refresh.triggered.connect(self.refresh)
        self.act_expand = QAction("Expand all", self)
        self.act_expand.setObjectName("subagentsExpandAll")
        self.act_expand.triggered.connect(self.expand_all)
        self.act_collapse = QAction("Collapse all", self)
        self.act_collapse.setObjectName("subagentsCollapseAll")
        self.act_collapse.triggered.connect(self.collapse_all)
        self._apply_action_glyphs()
        for act in (self.act_open, self.act_stop, self.act_refresh):
            self.addAction(act)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(2)
        bar.addStretch(1)
        self.buttons: dict[str, QToolButton] = {}
        for name, act in (
            ("open", self.act_open),
            ("stop", self.act_stop),
            ("resume", self.act_resume),
            ("refresh", self.act_refresh),
        ):
            btn = QToolButton(self)
            btn.setDefaultAction(act)
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            btn.setAccessibleName(act.text())
            chrome.set_variant(btn, "icon")
            bar.addWidget(btn)
            self.buttons[name] = btn
        # Graph | List toggle, next to "⋯"
        self.view_buttons: dict[str, QToolButton] = {}
        for mode, glyph, label in (("graph", "view_graph", "Graph view"), ("list", "view_list", "List view")):
            vb = QToolButton(self)
            vb.setObjectName(f"subagentsView{mode.title()}")
            vb.setCheckable(True)
            vb.setAutoExclusive(True)
            vb.setIcon(chrome.glyph_icon(glyph))
            vb.setAccessibleName(label)
            vb.setToolTip(label)
            vb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            chrome.set_variant(vb, "icon")
            vb.clicked.connect(lambda _c=False, m=mode: self.set_view_mode(m, remember=True))
            bar.addWidget(vb)
            self.view_buttons[mode] = vb
            self.buttons[f"view_{mode}"] = vb
        more = QToolButton(self)
        more.setObjectName("subagentsMore")
        more.setIcon(chrome.glyph_icon("more"))
        more.setAccessibleName("More subagent actions")
        more.setToolTip("More")
        more.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        chrome.set_variant(more, "icon")
        # the menu opens by hand (no ``setMenu``): only the three dots show, never a menu-indicator caret
        self.more_menu = QMenu(more)
        self.more_menu.setObjectName("subagentsMoreMenu")
        self.more_menu.addAction(self.act_expand)
        self.more_menu.addAction(self.act_collapse)
        more.clicked.connect(self._open_more_menu)
        bar.addWidget(more)
        self.buttons["more"] = more

        # --- tree
        self.tree = BackdropTreeView(self)
        self.tree.setObjectName("subagentsTree")
        self.tree.setModel(self.model)
        self.tree_delegate = ChildItemDelegate(self.tree, flasher=self.flasher)
        self.tree.setItemDelegate(self.tree_delegate)
        # the list's running dots breathe too (only while one is on screen)
        self.tree_pulse = PulseClock(self)
        self.tree_delegate.pulse = self.tree_pulse
        self.tree_pulse.tick.connect(self._tree_pulse_tick)
        self.tree.verticalScrollBar().valueChanged.connect(lambda _v: self._sync_tree_pulse())
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setUniformRowHeights(True)  # every row is two lines: keeps layout O(1) under churn
        self.tree.setAlternatingRowColors(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.setAllColumnsShowFocus(True)
        self.tree.setAnimated(False)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(COL_TASK, QHeaderView.ResizeMode.Stretch)
        for col, width in ((COL_STATUS, 104), (COL_PROGRESS, 72), (COL_COST, 56), (COL_ELAPSED, 64)):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            header.resizeSection(col, width)
        header.setMinimumSectionSize(40)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.doubleClicked.connect(self._double_clicked)
        self.tree.selectionModel().selectionChanged.connect(lambda *_: self._update_actions())

        # --- graph (default view) + the stack that holds both views
        self.graph = SubagentsGraphView(self.model, self.flasher, self)
        self.graph.set_dark(theme.is_dark())
        self.graph.nodeActivated.connect(self._graph_activated)
        self.graph.nodeContextRequested.connect(self._graph_context)
        self.graph.selectionChanged.connect(lambda _keys: self._update_actions())
        self.graph.currentChanged.connect(lambda _key: self._update_actions())
        self.graph.adapter.nodesChanged.connect(self._refresh_hover)
        self.hover_card = ChildHoverCard(self)
        self.hover = HoverController(self.graph, self.hover_card, self._fill_hover)
        self.views = QStackedWidget(self)
        self.views.setObjectName("subagentsViews")
        self.views.addWidget(self.graph)
        self.views.addWidget(self.tree)
        panes.flatten_scroll_areas(self.views)
        self.view_mode = "graph"
        self.context_menu: QMenu | None = None

        self.placeholder = QLabel("Delegated tasks for this session appear here.", self)
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)
        self.placeholder.setEnabled(False)

        # the animated S behind both views (and the placeholder), fixed to the viewport
        self.backdrop = SubagentsBackdrop(self, self._backdrop_target, hub)
        self.graph.backdrop = self.backdrop
        self.tree.backdrop = self.backdrop

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)
        layout.addLayout(bar)
        layout.addWidget(self.message)
        layout.addWidget(self.views, 1)
        layout.addWidget(self.placeholder, 1)
        self.set_view_mode(_remembered_view_mode)

        # --- model + hub wiring
        self.model.summaryChanged.connect(self._on_summary)
        self.model.childChanged.connect(lambda _c: self._update_actions())
        self.model.rowsInserted.connect(self._on_rows_inserted)
        self.model.transition.connect(self._on_transition)
        self.model.pendingChanged.connect(self._on_pending_changed)
        self.flasher.updated.connect(self._repaint_rows)
        hub.activeSessionChanged.connect(self.set_session)
        hub.childUpserted.connect(self._on_child_upserted)
        hub.childFinished.connect(self._on_child_upserted)
        hub.childProgress.connect(self._on_child_progress)
        hub.coreStatusChanged.connect(self._on_core_status)

        self._on_summary(self.model.summary)
        self._update_actions()
        if hub.active_session_id:
            self.set_session(hub.active_session_id)

    # ------------------------------------------------------------------------------- session
    @property
    def session_id(self) -> str:
        return self.model.root_session

    def set_session(self, session_id: str) -> None:
        session_id = session_id or ""
        if session_id == self.model.root_session:
            return
        self._generation += 1
        self._auto_expand = True
        self._buffered_progress.clear()
        self.flasher.clear()
        self.hover.hide()
        self.model.reset(session_id)
        self.backdrop.set_session(session_id)
        self._update_actions()
        if session_id:
            self.refresh()

    def refresh(self) -> None:
        sid = self.model.root_session
        if not sid:
            return
        self._generation += 1
        generation = self._generation
        self._loading = True
        self.model.begin_snapshot()
        run_async(
            self._core.list_children,
            sid,
            on_result=lambda children: self._on_snapshot(generation, children),
            on_error=lambda exc: self._on_snapshot_error(generation, exc),
            context=self,
        )

    def _on_snapshot(self, generation: int, children: list[ChildSummary]) -> None:
        if generation != self._generation:
            return
        self.graph.follow_current(animate=False)  # a load / refresh re-arms the auto-focus (and lands there)
        self._loading = False
        self.model.apply_snapshot(children)
        buffered, self._buffered_progress = self._buffered_progress, []
        for progress in buffered:
            self.model.apply_progress(progress)
        if self._auto_expand:
            self.tree.expandAll()
            self.graph.expand_all()
            self._auto_expand = False  # later changes only auto-expand rows that start running
        else:
            for c in self.model.children_list():
                if c.status in ("launching", "running"):
                    self._expand_ancestors(c.id)
        self._update_actions()
        QTimer.singleShot(0, self, self.focus_list_current)

    def _on_snapshot_error(self, generation: int, exc: BaseException) -> None:
        if generation != self._generation:
            return
        self._loading = False
        self._buffered_progress.clear()
        self.show_message(f"Could not load subagents: {exc}")

    def _on_core_status(self, status: CoreStatus) -> None:
        if status.state == "ready" and self.model.root_session:
            self.refresh()

    # ------------------------------------------------------------------------------- live events
    def _on_child_upserted(self, _parent_id: str, child: ChildSummary) -> None:
        self.model.upsert(child)

    def _on_child_progress(self, _parent_id: str, progress: ChildProgress) -> None:
        if not self.model.apply_progress(progress) and self._loading:
            self._buffered_progress.append(progress)

    def _on_rows_inserted(self, parent: QModelIndex, _first: int, _last: int) -> None:
        if self._auto_expand:
            # expand the new row's ancestors and the new row itself (so nested children are visible)
            idx = parent
            while idx.isValid():
                self.tree.expand(idx)
                idx = idx.parent()
            for row in range(_first, _last + 1):
                self.tree.expand(self.model.index(row, 0, parent))

    def _on_transition(self, key: str, kind: str) -> None:
        self.flasher.flash(key, kind)
        if kind == "started":
            self._expand_ancestors(key)
            self.focus_list_current()

    def _on_pending_changed(self, key: str, pending: object) -> None:
        if pending == "stopping":
            self.flasher.flash(key, "stopping")
        elif self.flasher.kind(key) == "stopping":
            self.flasher.stop(key)

    def _expand_ancestors(self, key: str) -> None:
        """Auto-expand: a node with a running descendant is opened so the running row is visible."""
        idx = self.model.index_for(key).parent()
        while idx.isValid():
            if not self.tree.isExpanded(idx):
                self.tree.expand(idx)
            idx = idx.parent()
        self.graph.expand_ancestors(key)

    def expand_all(self) -> None:
        self.tree.expandAll()
        self.graph.expand_all()

    def collapse_all(self) -> None:
        self.tree.collapseAll()
        self.graph.collapse_all()

    def _repaint_rows(self, keys) -> None:
        """Repaint only the flashed rows (full viewport width), never the whole tree."""
        viewport = self.tree.viewport()
        width = viewport.width()
        for key in keys:
            idx = self.model.index_for(key)
            if not idx.isValid():
                continue
            rect = self.tree.visualRect(idx)
            if rect.isValid() and rect.height() > 0:
                viewport.update(QRect(0, rect.top(), width, rect.height()))

    # ------------------------------------------------------------------------------- auto-focus
    def current_list_key(self) -> str:
        """The row the list scrolls to: the first CURRENT child (pre-order) the graph also frames,
        else its most recently changed / finished child."""
        keys = self.graph.focus_keys()
        child_keys = [k for k in keys if not k.startswith("fanout:")]
        if child_keys:
            return child_keys[0]
        for c in self.model.children_list():  # nothing laid out yet (list-only use): first current child
            if c.status in ("launching", "running", "idle"):
                return c.id
        return ""

    def focus_list_current(self) -> None:
        """Scroll the list so the current row is centred (selection and current row unchanged)."""
        key = self.current_list_key()
        idx = self.model.index_for(key) if key else QModelIndex()
        if idx.isValid():
            self.tree.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtCenter)
        self._sync_tree_pulse()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        QTimer.singleShot(0, self, self.focus_list_current)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().hideEvent(event)
        self.tree_pulse.want(False)

    def _visible_running_rows(self) -> list[QRect]:
        if self.view_mode != "list" or not self.tree.isVisible() or not self.model.summary.running:
            return []
        viewport = self.tree.viewport().rect()
        rects = []
        idx = self.tree.indexAt(viewport.topLeft())
        while idx.isValid():  # only the rows on screen, top to bottom
            rect = self.tree.visualRect(idx.siblingAtColumn(COL_TASK))
            if not rect.isValid() or rect.top() > viewport.bottom():
                break
            if theme.subagent_role(idx.siblingAtColumn(COL_TASK).data(DotStatusRole) or "") == "subagent_running":
                rects.append(ChildItemDelegate.status_edge_rect(rect).adjusted(-1, -1, 1, 1))
            idx = self.tree.indexBelow(idx)
        return rects

    def _sync_tree_pulse(self) -> None:
        self.tree_pulse.want(bool(self._visible_running_rows()))

    def _tree_pulse_tick(self) -> None:
        rects = self._visible_running_rows()
        if not rects:
            self.tree_pulse.want(False)
            return
        viewport = self.tree.viewport()
        for rect in rects:
            viewport.update(rect)

    def _on_summary(self, summary: ActivitySummary) -> None:
        self._sync_tree_pulse()
        self.backdrop.set_busy_children(summary.running > 0)
        text = summary.text()
        self.setAccessibleDescription(text)
        has_rows = summary.total > 0
        self.views.setVisible(has_rows)
        self.placeholder.setVisible(not has_rows)
        self.summaryChanged.emit(text)
        self.activityChanged.emit(summary)
        if has_rows != self._has_children:
            self._has_children = has_rows
            self.hasChildrenChanged.emit(has_rows)

    @property
    def has_children(self) -> bool:
        return self._has_children

    # ------------------------------------------------------------------------------- selection
    # ------------------------------------------------------------------------------- views
    def set_view_mode(self, mode: str, *, remember: bool = False) -> None:
        """Show the ``"graph"`` or the ``"list"`` view; the selection is carried across.
        ``remember=True`` (the toolbar toggles) makes it the mode new panels open in."""
        global _remembered_view_mode
        if mode not in VIEW_MODES:
            raise ValueError(f"unknown view mode {mode!r}; expected one of {VIEW_MODES}")
        if remember:
            _remembered_view_mode = mode
        if mode != self.view_mode:
            keys, current = self._active_selection()
            self.view_mode = mode
            if mode == "graph":
                self.graph.set_selected(keys, current=current)
            else:
                self._select_in_tree(keys, current)
        self.views.setCurrentWidget(self.graph if mode == "graph" else self.tree)
        for m, button in self.view_buttons.items():
            button.setChecked(m == mode)
        self._update_actions()
        if hasattr(self, "tree_pulse"):
            self._sync_tree_pulse()

    # ------------------------------------------------------------------------------- backdrop
    def _backdrop_target(self) -> tuple[QWidget | None, QRect]:
        """Where the backdrop shows now: the current view's viewport, or the panel behind the
        placeholder (no children yet)."""
        if self.views.isVisible():
            viewport = self.views.currentWidget().viewport()
            return viewport, viewport.rect()
        return self, self.placeholder.geometry()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if not self.views.isVisible() and self.placeholder.isVisible():
            p = QPainter(self)
            try:
                p.setClipRegion(event.region())
                self.backdrop.paint(p, self.placeholder.geometry())
            finally:
                p.end()

    def _select_in_tree(self, keys, current: str) -> None:
        sel = QItemSelection()
        for key in keys:
            idx = self.model.index_for(key)
            if idx.isValid():
                sel.select(idx, idx.siblingAtColumn(self.model.columnCount() - 1))
        sm = self.tree.selectionModel()
        cur = self.model.index_for(current) if current else QModelIndex()
        if cur.isValid():
            sm.setCurrentIndex(cur, QItemSelectionModel.SelectionFlag.NoUpdate)
        sm.select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)

    def _active_selection(self) -> tuple[frozenset[str], str]:
        """``(selected keys, current key)`` of whichever view is showing."""
        if self.view_mode == "graph":
            return self.graph.selected_keys(), self.graph.current_key()
        keys = frozenset(k for k in (i.data(KeyRole) for i in self.tree.selectionModel().selectedRows(0)) if k)
        idx = self.tree.currentIndex()
        return keys, (idx.siblingAtColumn(0).data(KeyRole) or "") if idx.isValid() else ""

    # ------------------------------------------------------------------------------- selection
    def selected_children(self) -> list[ChildSummary]:
        """Selected children; a selected fan-out group contributes all of its members."""
        out: dict[str, ChildSummary] = {}
        keys, _current = self._active_selection()
        for key in keys:
            idx = self.model.index_for(key)
            if not idx.isValid():
                continue
            if idx.data(KindRole) == "group":
                for c in self.model.group_children(idx):
                    out.setdefault(c.id, c)
            else:
                c = idx.data(ChildRole)
                if c is not None:
                    out.setdefault(c.id, c)
        # always read the freshest state from the model
        return [self.model.child(cid) or c for cid, c in out.items()]

    def current_child(self) -> ChildSummary | None:
        _keys, current = self._active_selection()
        idx = self.model.index_for(current) if current else QModelIndex()
        if not idx.isValid() or idx.data(KindRole) == "group":
            return None
        return idx.data(ChildRole)

    def select_child(self, child_id: str) -> bool:
        """Make ``child_id`` current and selected in BOTH views (the showing one scrolls to it)."""
        idx = self.model.index_for(child_id)
        if not idx.isValid():
            return False
        self.tree.setCurrentIndex(idx)
        self.tree.scrollTo(idx)
        self.graph.expand_ancestors(child_id)
        self.graph.set_current(child_id, select=True)
        self.graph.ensure_node_visible(child_id)
        return True

    def _update_actions(self) -> None:
        sel = self.selected_children()
        self.act_stop.setEnabled(any(c.can_stop and not c.terminal for c in sel))
        self.act_resume.setEnabled(any(c.can_resume and c.terminal for c in sel))
        self.act_open.setEnabled(self.current_child() is not None)
        self.act_refresh.setEnabled(bool(self.model.root_session))

    # ------------------------------------------------------------------------------- actions
    def open_selected(self) -> None:
        child = self.current_child()
        if child is not None:
            self.open_child(child.id)

    def open_child(self, child_id: str) -> None:
        self._hub.request_open_child(child_id)

    def stop_selected(self) -> None:
        targets = [c for c in self.selected_children() if c.can_stop and not c.terminal]
        # a selected descendant of another selected row is covered by the ancestor's cascade
        covered = {d.id for c in targets for d in self.model.descendants(c.id)}
        roots = [c for c in targets if c.id not in covered]
        if not roots:
            return
        # a selected fan-out group is a parent too: its running members count as running children
        selected_keys = sorted(self._active_selection()[0])
        running_below = {d.id for k in selected_keys if k for d in self.model.descendants(k, active_only=True)}
        if running_below and self.confirm_cascade:
            groups = [k for k in selected_keys if k and k.startswith("fanout:")]
            if len(roots) == 1:
                name = roots[0].title
            elif len(groups) == 1 and len(selected_keys) == 1:
                name = "this fan-out"
            else:
                name = f"{len(roots)} subagents"
            n = len(running_below)
            self._confirm(
                f"Stop {name} and its {n} running child{'ren' if n != 1 else ''}?",
                lambda: [self.stop_child(c.id) for c in roots],
            )
            return
        for c in roots:
            self.stop_child(c.id)

    def request_stop(self, child_id: str) -> None:
        """Stop one row as the user asked: confirm first when it has running descendants."""
        child = self.model.child(child_id)
        if child is None:
            return
        n = len(self.model.descendants(child_id, active_only=True))
        if n and self.confirm_cascade:
            self._confirm(
                f"Stop {child.title} and its {n} running child{'ren' if n != 1 else ''}?",
                lambda: self.stop_child(child_id),
            )
        else:
            self.stop_child(child_id)

    def _confirm(self, text: str, on_yes) -> None:
        if self.confirm_box is not None:
            self.confirm_box.close()
        box = QMessageBox(self)
        box.setObjectName("confirmCascadeStop")
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Stop subagents")
        box.setText(text)
        stop = box.addButton("Stop", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(stop)

        def done(_result: int) -> None:
            self.confirm_box = None
            if box.clickedButton() is stop:
                on_yes()

        box.finished.connect(done)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.confirm_box = box
        box.open()  # window-modal, non-blocking

    def resume_selected(self) -> None:
        for child in self.selected_children():
            if child.can_resume and child.terminal:
                self.resume_child(child.id)

    def stop_child(self, child_id: str) -> None:
        """Stop ``child_id`` and (core-side cascade) its whole subtree; every active row flashes red."""
        self.model.set_pending(child_id, "stopping")
        for d in self.model.descendants(child_id, active_only=True):
            self.model.set_pending(d.id, "stopping")
        run_async(
            self._core.stop_child,
            child_id,
            on_result=lambda ok: self._after_action(child_id, ok, "stop"),
            on_error=lambda exc: self._action_failed(child_id, exc, "stop"),
            context=self,
        )

    def resume_child(self, child_id: str) -> None:
        self.model.set_pending(child_id, "resuming")
        run_async(
            self._core.resume_child,
            child_id,
            on_result=lambda ok: self._after_action(child_id, ok, "resume"),
            on_error=lambda exc: self._action_failed(child_id, exc, "resume"),
            context=self,
        )

    def _after_action(self, child_id: str, ok: bool, verb: str) -> None:
        if not ok:
            self.model.set_pending(child_id, None)
            if verb == "stop":
                for d in self.model.descendants(child_id):
                    if self.model.pending(d.id) == "stopping":
                        self.model.set_pending(d.id, None)
            child = self.model.child(child_id)
            name = child.title if child else child_id
            self.show_message(f"Could not {verb} “{name}” — it may have already finished.")
        self._update_actions()

    def _action_failed(self, child_id: str, exc: BaseException, verb: str) -> None:
        self.model.set_pending(child_id, None)
        if verb == "stop":
            for d in self.model.descendants(child_id):
                if self.model.pending(d.id) == "stopping":
                    self.model.set_pending(d.id, None)
        self.show_message(f"Could not {verb} subagent: {exc}")
        self._update_actions()

    def show_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.show()
        self._message_timer.start(_MESSAGE_MS)

    # ------------------------------------------------------------------------------- UI events
    def _double_clicked(self, index: QModelIndex) -> None:
        idx = index.siblingAtColumn(0)
        if idx.data(KindRole) == "group":
            self.tree.setExpanded(idx, not self.tree.isExpanded(idx))
            return
        child = idx.data(ChildRole)
        if child is not None:
            self.open_child(child.id)

    def _graph_activated(self, key: str) -> None:
        """Left-click / Enter on a graph node: a card opens its transcript, a pill toggles collapse."""
        idx = self.model.index_for(key)
        if not idx.isValid():
            return
        if idx.data(KindRole) == "group":
            self.graph.toggle_collapsed(key)
            return
        self.open_child(key)

    def _graph_context(self, key: str, global_pos: QPoint) -> None:
        """Right-click on a graph node (already selected by the view): a menu led by Stop, or, with
        :attr:`right_click_stops`, the stop itself (cascade confirmation included)."""
        self.hover.hide()
        self._update_actions()
        if self.right_click_stops:
            if self.act_stop.isEnabled():
                self.stop_selected()
            return
        self.context_menu = self.build_graph_menu(key)
        self.context_menu.popup(global_pos)

    def _open_more_menu(self) -> None:
        more = self.buttons["more"]
        self.more_menu.popup(more.mapToGlobal(QPoint(0, more.height())))

    def build_graph_menu(self, key: str) -> QMenu:
        """The graph's context menu: Stop first (the default action), then Open transcript, Resume,
        Collapse/Expand this node, Expand all, Collapse all and Refresh."""
        menu = QMenu(self)
        menu.setObjectName("subagentsGraphMenu")
        menu.addAction(self.act_stop)
        menu.setDefaultAction(self.act_stop)
        menu.addSeparator()
        menu.addAction(self.act_open)
        menu.addAction(self.act_resume)
        menu.addSeparator()
        if self.graph.has_children(key):
            collapsed = key in self.graph.collapsed
            toggle = menu.addAction("Expand" if collapsed else "Collapse")
            toggle.setObjectName("subagentsToggleCollapse")
            toggle.triggered.connect(lambda _c=False, k=key: self.graph.toggle_collapsed(k))
        menu.addAction(self.act_expand)
        menu.addAction(self.act_collapse)
        menu.addAction(self.act_refresh)
        return menu

    def _fill_hover(self, key: str) -> bool:
        idx = self.model.index_for(key)
        if not idx.isValid():
            return False
        if idx.data(KindRole) == "group":
            node_key = idx.data(KeyRole)
            fanout = node_key.rsplit(":", 1)[-1]
            self.hover_card.set_group(node_key, fanout, self.model.rowCount(idx), idx.data(AggregateRole))
            return True
        child = idx.data(ChildRole)
        if child is None:
            return False
        item = self.graph.items_by_id.get(key)
        elapsed = item.elapsed if isinstance(item, ChildCardItem) else ""
        self.hover_card.set_child(child, idx.data(AggregateRole), elapsed=elapsed)
        return True

    def _refresh_hover(self, keys) -> None:
        if self.hover_card.isVisible() and self.hover_card.key in keys:
            self._fill_hover(self.hover_card.key)

    def _context_menu(self, pos: QPoint) -> None:
        idx = self.tree.indexAt(pos)
        if idx.isValid() and not self.tree.selectionModel().isRowSelected(idx.row(), idx.parent()):
            self.tree.setCurrentIndex(idx)
        self._update_actions()
        menu = QMenu(self)
        menu.addAction(self.act_open)
        menu.addSeparator()
        menu.addAction(self.act_stop)
        menu.addAction(self.act_resume)
        menu.addSeparator()
        menu.addAction(self.act_expand)
        menu.addAction(self.act_collapse)
        menu.addAction(self.act_refresh)
        menu.popup(self.tree.viewport().mapToGlobal(pos))

    def _apply_action_glyphs(self) -> None:
        """Code-drawn glyphs (chrome.glyph_icon) for the toolbar / menu actions, in the current scheme."""
        self.act_open.setIcon(chrome.glyph_icon("open"))
        self.act_stop.setIcon(chrome.glyph_icon("stop", role="danger"))
        self.act_resume.setIcon(chrome.glyph_icon("play"))
        self.act_refresh.setIcon(chrome.glyph_icon("refresh"))

    def changeEvent(self, event: QEvent) -> None:  # live light/dark switching
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange, QEvent.Type.StyleChange):
            clear_icon_cache()
            self.tree.viewport().update()
            if hasattr(self, "graph"):
                self.graph.set_dark(theme.is_dark())
                if hasattr(self, "view_buttons"):
                    for mode, button in self.view_buttons.items():
                        button.setIcon(chrome.glyph_icon("view_graph" if mode == "graph" else "view_list"))
                    self.buttons["more"].setIcon(chrome.glyph_icon("more"))
                    self._apply_action_glyphs()
        super().changeEvent(event)

    #: Below this width the Cost and Elapsed columns are hidden so the Task column stays readable
    #: (both values remain in the row tooltip / child transcript header).
    NARROW_WIDTH = 500

    def resizeEvent(self, event: QResizeEvent) -> None:
        narrow = event.size().width() < self.NARROW_WIDTH
        for col in (COL_COST, COL_ELAPSED):
            if self.tree.isColumnHidden(col) != narrow:
                self.tree.setColumnHidden(col, narrow)
        super().resizeEvent(event)
