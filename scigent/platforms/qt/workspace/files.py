"""The ``files`` panel: a lazily-loaded folder tree and a flat "Changed" list.

* **Tree** — ``list_files(session, dir)`` per folder, on expand. A ``workspaceChanged(files)`` re-lists the
  root and every expanded folder, keeping expansion and selection.
* **Changed** — every file (a bounded recursive walk off the GUI thread), most recently modified first,
  with A/M/D badges for what changed since this panel first saw the session. With "Changed only" it
  shows just those. (The contract has no "files the agent changed" registry yet — see the workspace
  report; the badges are this panel's own snapshot diff.)
* Typing in the filter switches to ``search_files`` results.

Double-click / Enter opens a file in the viewer (``hub.request_open_file``).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMenu,
    QStackedWidget,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt.contracts import CoreFacade, FileEntry
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.workspace._common import (
    EmptyState,
    SessionPanel,
    error_text,
    human_size,
    human_time,
    icon_tool,
    open_externally,
    status_color,
)

PATH_ROLE = Qt.ItemDataRole.UserRole
KIND_ROLE = Qt.ItemDataRole.UserRole + 1
LOADED_ROLE = Qt.ItemDataRole.UserRole + 2
WALK_LIMIT = 5_000
_DUMMY = "…"


@dataclass(frozen=True, slots=True)
class ChangedFile:
    entry: FileEntry
    status: str | None  # "A" | "M" | "D" | None (unchanged)


def walk_files(core: CoreFacade, session_id: str, limit: int = WALK_LIMIT) -> list[FileEntry]:
    """Worker-thread helper: breadth-first listing of every file (bounded)."""
    out: list[FileEntry] = []
    queue: deque[str] = deque([""])
    while queue and len(out) < limit:
        for entry in core.list_files(session_id, queue.popleft()):
            if entry.is_dir:
                queue.append(entry.path)
            else:
                out.append(entry)
                if len(out) >= limit:
                    break
    return out


def diff_snapshot(
    baseline: dict[str, tuple[int, float]], files: list[FileEntry]
) -> tuple[list[ChangedFile], dict[str, tuple[int, float]]]:
    """Compare ``files`` against ``baseline`` → (rows most-recent-first incl. deletions, current snapshot)."""
    current = {f.path: (f.size, f.mtime) for f in files}
    rows: list[ChangedFile] = []
    for f in files:
        before = baseline.get(f.path)
        status = "A" if before is None else ("M" if before != (f.size, f.mtime) else None)
        rows.append(ChangedFile(f, status))
    for path in sorted(set(baseline) - set(current)):
        rows.append(ChangedFile(FileEntry(path, path.rsplit("/", 1)[-1], "binary", baseline[path][0]), "D"))
    rows.sort(key=lambda r: (-(r.entry.mtime or 0.0), r.entry.path))
    return rows, current


_STATUS_LABEL = {"A": "Added", "M": "Modified", "D": "Deleted"}


class FilesPanel(SessionPanel):
    aspects = ("files",)
    fileActivated = Signal(str)

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(core, hub, parent)
        style = self.style()
        self._dir_icon: QIcon = style.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self._file_icon: QIcon = style.standardIcon(QStyle.StandardPixmap.SP_FileIcon)

        # glyph-only, borderless-until-hover toolbar buttons (``icon_tool``); checked = the pressed fill
        self.tree_btn = icon_tool("Tree", "Tree: browse the folder tree", ("tree",), checkable=True)
        self.tree_btn.setChecked(True)
        self.changed_btn = icon_tool(
            "Changed", "Changed: every file, most recently modified first", ("view_list",), checkable=True
        )
        group = QButtonGroup(self)
        group.addButton(self.tree_btn)
        group.addButton(self.changed_btn)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter files…")
        self.filter.setClearButtonEnabled(True)
        self.changed_only = QCheckBox("Changed only")
        self.changed_only.setToolTip("Only files added, modified or deleted since the session was opened here")
        self.refresh_btn = icon_tool("Refresh", "Refresh the file list", ("refresh",), fallback_text="⟳")
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 4, 4, 2)
        bar.setSpacing(0)
        bar.addWidget(self.tree_btn)
        bar.addWidget(self.changed_btn)
        bar.addSpacing(6)
        bar.addWidget(self.filter, 1)
        bar.addWidget(self.refresh_btn)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Name", "Size", "Modified"])
        self.tree.setUniformRowHeights(True)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.flat = QTreeWidget()
        self.flat.setRootIsDecorated(False)
        self.flat.setHeaderLabels(["", "Path", "Size", "Modified"])
        self.flat.setUniformRowHeights(True)
        self.flat.header().setStretchLastSection(False)
        self.flat.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.flat.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.flat.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.flat.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        flat_page = QWidget()
        flat_lay = QVBoxLayout(flat_page)
        flat_lay.setContentsMargins(0, 0, 0, 0)
        flat_lay.setSpacing(2)
        flat_lay.addWidget(self.changed_only)
        flat_lay.addWidget(self.flat, 1)
        self._flat_page = flat_page
        self.empty = EmptyState("Select a session to see its files.")
        self.stack = QStackedWidget()
        for w in (self.empty, self.tree, flat_page):
            self.stack.addWidget(w)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addLayout(bar)
        lay.addWidget(self.stack, 1)

        self.tree_btn.toggled.connect(lambda on: on and self._show_mode())
        self.changed_btn.toggled.connect(lambda on: on and self._show_mode())
        self.changed_only.toggled.connect(lambda _on: self._fill_flat())
        self.refresh_btn.clicked.connect(self.reload)
        self._filter_timer = QTimer(self, singleShot=True, interval=200)
        self._filter_timer.timeout.connect(self._run_filter)
        self.filter.textChanged.connect(lambda _t: self._filter_timer.start())
        self.tree.itemExpanded.connect(self._on_expanded)
        for view in (self.tree, self.flat):
            view.itemActivated.connect(self._on_activated)
            view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            view.customContextMenuRequested.connect(lambda pos, v=view: self._context_menu(v, pos))

        self._baselines: dict[str, dict[str, tuple[int, float]]] = {}
        self._rows: list[ChangedFile] = []
        self._search_hits: list[FileEntry] | None = None
        self.loaded_once = False
        self.bind()

    # ------------------------------------------------------------------ modes
    def mode(self) -> str:
        return "changed" if self.changed_btn.isChecked() else "tree"

    def set_mode(self, mode: str) -> None:
        (self.changed_btn if mode == "changed" else self.tree_btn).setChecked(True)
        self._show_mode()

    def _show_mode(self) -> None:
        if not self.session_id:
            self.stack.setCurrentWidget(self.empty)
        elif self.mode() == "changed" or self._search_hits is not None:
            self.stack.setCurrentWidget(self._flat_page)
            self._fill_flat()
        else:
            self.stack.setCurrentWidget(self.tree)

    # ------------------------------------------------------------------ session
    def on_session_changed(self, session_id: str) -> None:
        self.tree.clear()
        self.flat.clear()
        self._rows = []
        self._search_hits = None
        self.loaded_once = False
        self.filter.blockSignals(True)
        self.filter.clear()
        self.filter.blockSignals(False)
        self.empty.set_text("Select a session to see its files." if not session_id else "Loading…")
        self.stack.setCurrentWidget(self.empty)
        if session_id:
            self.reload()

    def reload(self) -> None:
        if not self.session_id:
            return
        expanded = self.expanded_paths()
        self._list_dir(None, "", expanded)
        self._walk()
        if self.filter.text().strip():
            self._run_filter()

    # ------------------------------------------------------------------ tree
    def expanded_paths(self) -> set[str]:
        out: set[str] = set()

        def visit(item: QTreeWidgetItem) -> None:
            for i in range(item.childCount()):
                child = item.child(i)
                if child.isExpanded():
                    out.add(child.data(0, PATH_ROLE))
                    visit(child)

        visit(self.tree.invisibleRootItem())
        return out

    def _find_dir_item(self, path: str) -> QTreeWidgetItem | None:
        stack = [self.tree.invisibleRootItem()]
        while stack:
            item = stack.pop()
            for i in range(item.childCount()):
                child = item.child(i)
                if child.data(0, PATH_ROLE) == path and child.data(0, KIND_ROLE) == "dir":
                    return child
                stack.append(child)
        return None

    def _list_dir(self, item: QTreeWidgetItem | None, path: str, expanded: set[str]) -> None:
        def ok(entries: list[FileEntry]) -> None:
            parent = self.tree.invisibleRootItem() if not path else self._find_dir_item(path)
            if parent is None:
                return
            self._populate(parent, entries, expanded)
            if not path:
                self.loaded_once = True
                if not entries:
                    self.empty.set_text("This session's workspace is empty.")
                    if self.mode() == "tree" and self._search_hits is None:
                        self.stack.setCurrentWidget(self.empty)
                        return
                self._show_mode()

        def err(exc: BaseException) -> None:
            if not path:
                self.empty.set_text(f"Could not list files: {error_text(exc)}")
                self.stack.setCurrentWidget(self.empty)

        self.call(f"list:{path}", self.core.list_files, self.session_id, path, on_result=ok, on_error=err)

    def _populate(self, parent: QTreeWidgetItem, entries: list[FileEntry], expanded: set[str]) -> None:
        selected = {i.data(0, PATH_ROLE) for i in self.tree.selectedItems()}
        parent.takeChildren()
        parent.setData(0, LOADED_ROLE, True)
        for entry in entries:
            item = QTreeWidgetItem(
                [entry.name, "" if entry.is_dir else human_size(entry.size), human_time(entry.mtime)]
            )
            item.setData(0, PATH_ROLE, entry.path)
            item.setData(0, KIND_ROLE, entry.kind)
            item.setToolTip(0, entry.path)
            item.setIcon(0, self._dir_icon if entry.is_dir else self._file_icon)
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            parent.addChild(item)
            if entry.is_dir:
                item.addChild(QTreeWidgetItem([_DUMMY]))
                if entry.path in expanded:
                    item.setExpanded(True)  # triggers _on_expanded → loads it
            if entry.path in selected:
                item.setSelected(True)

    def _on_expanded(self, item: QTreeWidgetItem) -> None:
        if item.data(0, KIND_ROLE) == "dir":
            self._list_dir(item, item.data(0, PATH_ROLE), self.expanded_paths())

    # ------------------------------------------------------------------ changed list
    def _walk(self) -> None:
        sid = self.session_id

        def ok(files: list[FileEntry]) -> None:
            baseline = self._baselines.setdefault(sid, {f.path: (f.size, f.mtime) for f in files})
            self._rows, _current = diff_snapshot(baseline, files)
            if self.mode() == "changed" or self._search_hits is not None:
                self._fill_flat()

        self.call("walk", walk_files, self.core, sid, on_result=ok)

    def changed_rows(self) -> list[ChangedFile]:
        return list(self._rows)

    def _fill_flat(self) -> None:
        self.flat.clear()
        if self._search_hits is not None:
            rows = [ChangedFile(e, None) for e in self._search_hits]
        else:
            rows = [r for r in self._rows if r.status or not self.changed_only.isChecked()]
        for row in rows:
            e = row.entry
            item = QTreeWidgetItem(
                [row.status or "", e.path, "" if e.is_dir else human_size(e.size), human_time(e.mtime)]
            )
            item.setData(0, PATH_ROLE, e.path)
            item.setData(0, KIND_ROLE, e.kind)
            item.setIcon(1, self._dir_icon if e.is_dir else self._file_icon)
            item.setTextAlignment(2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if row.status:
                item.setForeground(0, status_color(row.status, text=True))
                item.setToolTip(0, _STATUS_LABEL[row.status])
                if row.status == "D":
                    font = item.font(1)
                    font.setStrikeOut(True)
                    item.setFont(1, font)
            self.flat.addTopLevelItem(item)
        self.changed_only.setVisible(self._search_hits is None)

    # ------------------------------------------------------------------ filter
    def _run_filter(self) -> None:
        q = self.filter.text().strip()
        if not q:
            self._search_hits = None
            self._show_mode()
            return

        def ok(hits: list[FileEntry]) -> None:
            self._search_hits = hits
            self.stack.setCurrentWidget(self._flat_page)
            self._fill_flat()

        self.call("search", self.core.search_files, self.session_id, q, limit=200, on_result=ok)

    # ------------------------------------------------------------------ actions
    def _on_activated(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        path, kind = item.data(0, PATH_ROLE), item.data(0, KIND_ROLE)
        if not path:
            return
        if kind == "dir":
            if self.stack.currentWidget() is self.tree:
                item.setExpanded(not item.isExpanded())
            return
        if item.text(0) == "D":
            return
        self.fileActivated.emit(path)
        self.hub.request_open_file(self.session_id, path)

    def _context_menu(self, view: QTreeWidget, pos: QPoint) -> None:
        item = view.itemAt(pos)
        if item is None or not item.data(0, PATH_ROLE):
            return
        path = item.data(0, PATH_ROLE)
        menu = QMenu(self)
        if item.data(0, KIND_ROLE) != "dir":
            menu.addAction("Open", lambda: self._on_activated(item))
            menu.addAction("Open externally", lambda: open_externally(self.core, self.session_id, path, context=self))
        copy = QAction("Copy path", menu)
        copy.triggered.connect(lambda: QGuiApplication.clipboard().setText(path))
        menu.addAction(copy)
        menu.exec(view.viewport().mapToGlobal(pos))
