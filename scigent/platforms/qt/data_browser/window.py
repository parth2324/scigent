"""The data browser: a non-modal window showing what scigent has stored (window menu > Stored Data).

DECISIONS_2026-12-24, "Memory as sole truth, and a data browser". Left, a list: **Memory** first, then
every browsable table of the state DB by name (the core never lists ``messages``). Right, the selected
entry (empty until the user picks one):

* **Memory** — the user's standing context: *Project memory* (project facts) and *User memory
  (USER.md)* (preferences), listed readably. **Edit…** supersedes an entry and **Delete** retracts it,
  both through ``CoreFacade.edit_memory_entry`` / ``delete_memory_entry`` (the memory API; never SQL).
  Project facts come in L5 selection order (pinned, reinforcement, recency), each showing whether it is
  pinned, its reinforcement count and whether it fits the prompt's L5 budget ("in prompt" / "not in
  prompt", as the core computed it); **Pin** / **Unpin** (project facts only) goes through
  ``CoreFacade.set_memory_entry_pinned``.
* **A table** — strictly read-only: a search box (server-side, case-insensitive substring over the
  text / JSON columns, debounced), a paged grid (:data:`~scigent.platforms.qt.contracts.DATA_PAGE_SIZE`
  rows a page; Previous / Next) and a detail pane with the selected row's full values (JSON
  pretty-printed). Values arrive already secret-redacted from the core.

Strictly on demand: opening the window asks only for the table NAMES. A table's columns and first page
load when it is selected; the pager knows a next page exists from ``DataPage.has_more`` (no count);
**Count rows** runs a ``count(*)`` only when clicked. Memory loads the first time it is shown (and on
**Refresh**), never at open.

Every core call runs off the GUI thread (``run_async``); a sequence number drops a stale answer (a
slow page that lands after the user moved on). Calm at rest: one rounded card (``window_base``), flat
buttons, colours from ``rendering.theme`` only.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import shiboken6
from PySide6.QtCore import QEvent, QItemSelection, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt.contracts import DATA_PAGE_SIZE, DataPage, DataTable, MemoryEntry
from scigent.platforms.qt.data_browser.models import NULL_TEXT, DataPageModel
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade

logger = logging.getLogger(__name__)

#: The left list's first row: the memory view (not a table).
MEMORY_KEY = "\x00memory"
#: Search waits this long after the last keystroke (Enter searches at once).
SEARCH_DEBOUNCE_MS = 300
_KEY_ROLE = Qt.ItemDataRole.UserRole
_ENTRY_ROLE = Qt.ItemDataRole.UserRole + 1
#: The right-hand stack's pages.
_PAGE_EMPTY, _PAGE_MEMORY, _PAGE_TABLE = 0, 1, 2
_MEMORY_SECTIONS = (("project", "Project memory"), ("user", "User memory (USER.md)"))

_window: DataBrowserWindow | None = None


def open_data_browser(core: CoreFacade, parent: QWidget | None = None) -> DataBrowserWindow:
    """Show the data browser (raising the open one) and return it."""
    global _window
    window = _window
    if window is None or not shiboken6.isValid(window) or window.core is not core:
        window = DataBrowserWindow(core, parent)
        _window = window
        window.destroyed.connect(_forget)
        if parent is not None:
            geo = parent.window().frameGeometry()
            window.move(geo.left() + 60, geo.top() + 60)
        window.show()
    window.raise_()
    window.activateWindow()
    return window


def _forget(*_args: object) -> None:
    global _window
    _window = None


class _Card(PaneFrame):
    """The window's content card: ringed only while the window is the active window."""

    def ring_active(self) -> bool:
        return super().ring_active() and self.window().isActiveWindow()


def _plain_handles(split: QSplitter) -> None:
    """A splitter with the theme's plain pane-gutter handle (transparent at rest, a thin grip on hover;
    never the style's dotted grip marks)."""
    split.setChildrenCollapsible(False)
    split.setHandleWidth(theme.SHAPE.space_sm)
    split.setProperty("paneGutter", True)


def memory_standing(entry: MemoryEntry) -> list[str]:
    """A project fact's standing words for its list line: pinned, reinforcement count, and whether it
    fits the prompt's L5 budget. Nothing for a USER.md preference."""
    if entry.scope != "project":
        return []
    words = ["Pinned"] if entry.pinned else []
    if entry.reinforcement_count:
        n = entry.reinforcement_count
        words.append(f"reinforced {n} time{'s' if n != 1 else ''}")
    words.append("in prompt" if entry.in_prompt else "not in prompt")
    return words


def _muted(label: QLabel) -> QLabel:
    label.setStyleSheet(f"color: {theme.muted_color().name()};")
    return label


class DataBrowserWindow(QWidget):
    """What scigent has stored: memory (editable through the memory API) and every table (read-only)."""

    def __init__(self, core: CoreFacade, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("dataBrowserWindow")
        self.setWindowTitle("Stored Data")
        self.resize(1040, 680)
        self.core = core
        self.tables: dict[str, DataTable] = {}
        self.memory: list[MemoryEntry] = []
        self.memory_loaded = False  # the memory page is read the first time it is shown
        self.current_table: str | None = None
        self.offset = 0
        self.query = ""
        self.row_count: int | None = None  # the explicit "Count rows" answer for (current_table, query)
        self._page_seq = 0
        self._tables_seq = 0
        self._memory_seq = 0
        self._count_seq = 0
        shape = theme.SHAPE

        # ---- left: Memory + the tables
        self.nav = QListWidget()
        self.nav.setObjectName("dataBrowserNav")
        self.nav.setAccessibleName("Stored data")
        self.nav.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        memory_item = QListWidgetItem("Memory")
        memory_item.setData(_KEY_ROLE, MEMORY_KEY)
        memory_item.setToolTip("Project memory and user memory (USER.md)")
        self.nav.addItem(memory_item)
        # the SELECTION drives the right pane, not the current item: a focus-in makes row 0 current
        # (without selecting it), and that must not read anything
        self.nav.itemSelectionChanged.connect(self._on_nav_selection)

        # ---- right page 0: memory
        self.memory_list = QListWidget()
        self.memory_list.setObjectName("dataBrowserMemory")
        self.memory_list.setAccessibleName("Memory entries")
        self.memory_list.setWordWrap(True)
        self.memory_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.memory_list.currentItemChanged.connect(lambda *_a: self._sync_memory_buttons())
        self.memory_list.itemDoubleClicked.connect(lambda _item: self.prompt_edit())
        self.edit_button = QPushButton("Edit…")
        self.delete_button = QPushButton("Delete")
        self.pin_button = QPushButton("Pin")
        self.pin_button.setToolTip("Pinned project facts always come first in the prompt's project memory")
        self.refresh_memory_button = QPushButton("Refresh")
        for b in (self.edit_button, self.delete_button, self.pin_button, self.refresh_memory_button):
            b.setAutoDefault(False)
            chrome.set_variant(b, "flat")
        self.edit_button.clicked.connect(self.prompt_edit)
        self.delete_button.clicked.connect(self.prompt_delete)
        self.pin_button.clicked.connect(self.toggle_pin)
        self.refresh_memory_button.clicked.connect(self.reload_memory)
        memory_bar = QHBoxLayout()
        memory_bar.addWidget(self.edit_button)
        memory_bar.addWidget(self.delete_button)
        memory_bar.addWidget(self.pin_button)
        memory_bar.addStretch(1)
        memory_bar.addWidget(self.refresh_memory_button)
        memory_page = QWidget()
        mlay = QVBoxLayout(memory_page)
        mlay.setContentsMargins(0, 0, 0, 0)
        mlay.setSpacing(shape.space_sm)
        mlay.addWidget(
            _muted(QLabel("Standing context the agent reads. Editing replaces an entry; deleting forgets it."))
        )
        mlay.addWidget(self.memory_list, 1)
        mlay.addLayout(memory_bar)

        # ---- right page 1: one table
        self.table_title = QLabel()
        self.table_title.setObjectName("dataBrowserTableTitle")
        self.search_box = QLineEdit()
        self.search_box.setObjectName("dataBrowserSearch")
        self.search_box.setPlaceholderText("Search text columns")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.setAccessibleName("Search this table")
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self.apply_search)
        self.search_box.textEdited.connect(lambda _t: self._search_timer.start())
        self.search_box.returnPressed.connect(self.apply_search)
        self.page_model = DataPageModel(self)
        self.table_view = QTableView()
        self.table_view.setObjectName("dataBrowserGrid")
        self.table_view.setModel(self.page_model)
        self.table_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table_view.setWordWrap(False)
        self.table_view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table_view.horizontalHeader().setStretchLastSection(True)
        self.table_view.verticalHeader().setDefaultSectionSize(shape.space_xl)
        self.table_view.selectionModel().selectionChanged.connect(self._on_row_selected)
        self.detail = QPlainTextEdit()
        self.detail.setObjectName("dataBrowserDetail")
        self.detail.setReadOnly(True)
        self.detail.setAccessibleName("Row detail")
        self.detail.setPlaceholderText("Select a row to see its full values.")
        self.detail.setFont(theme.mono_font())
        self.prev_button = QPushButton("Previous")
        self.next_button = QPushButton("Next")
        self.count_button = QPushButton("Count rows")
        self.count_button.setToolTip("Count the rows of this table (matching the search)")
        for b in (self.prev_button, self.next_button, self.count_button):
            b.setAutoDefault(False)
            chrome.set_variant(b, "flat")
        self.prev_button.clicked.connect(self.prev_page)
        self.next_button.clicked.connect(self.next_page)
        self.count_button.clicked.connect(self.count_rows)
        self.page_label = _muted(QLabel())
        self.page_label.setObjectName("dataBrowserPageLabel")
        head = QHBoxLayout()
        head.addWidget(self.table_title)
        head.addStretch(1)
        head.addWidget(self.search_box, 1)
        pager = QHBoxLayout()
        pager.addWidget(self.page_label)
        pager.addWidget(self.count_button)
        pager.addStretch(1)
        pager.addWidget(self.prev_button)
        pager.addWidget(self.next_button)
        grid_split = QSplitter(Qt.Orientation.Vertical)
        _plain_handles(grid_split)
        grid_split.addWidget(self.table_view)
        grid_split.addWidget(self.detail)
        grid_split.setStretchFactor(0, 3)
        grid_split.setStretchFactor(1, 2)
        table_page = QWidget()
        tlay = QVBoxLayout(table_page)
        tlay.setContentsMargins(0, 0, 0, 0)
        tlay.setSpacing(shape.space_sm)
        tlay.addLayout(head)
        tlay.addWidget(_muted(QLabel("Read-only. Secrets are redacted.")))
        tlay.addWidget(grid_split, 1)
        tlay.addLayout(pager)

        empty_page = QWidget()
        elay = QVBoxLayout(empty_page)
        elay.setContentsMargins(0, 0, 0, 0)
        elay.addWidget(
            _muted(QLabel("Choose Memory or a table on the left.")),
            0,
            Qt.AlignmentFlag.AlignCenter,
        )
        self.stack = QStackedWidget()
        self.stack.addWidget(empty_page)  # _PAGE_EMPTY: nothing is read until the user picks an entry
        self.stack.addWidget(memory_page)  # _PAGE_MEMORY
        self.stack.addWidget(table_page)  # _PAGE_TABLE

        self.message = QLabel()
        self.message.setObjectName("dataBrowserMessage")
        self.message.setWordWrap(True)
        self.message.hide()

        split = QSplitter(Qt.Orientation.Horizontal)
        _plain_handles(split)
        split.addWidget(self.nav)
        split.addWidget(self.stack)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 4)
        split.setSizes([240, 800])

        self.content_card = _Card(self, fill_role="window_base")
        self.content_card.setObjectName("dataBrowserCard")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(shape.pane_gutter, shape.pane_gutter, shape.pane_gutter, shape.pane_gutter)
        outer.addWidget(self.content_card)
        lay = QVBoxLayout(self.content_card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(shape.space_sm)
        lay.addWidget(split, 1)
        lay.addWidget(self.message)
        panes.flatten_scroll_areas(self.content_card)

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.close)
        self.nav.setCurrentRow(-1)  # nothing selected: the right pane stays empty, nothing is read
        self._sync_memory_buttons()
        self._sync_pager()
        self.reload_tables()

    # ------------------------------------------------------------------ chrome
    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.ActivationChange:
            self.content_card.update()
        super().changeEvent(event)

    def showEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if panes.tracker().active_pane(self) is None:
            panes.tracker().activate(self.content_card)

    def show_message(self, text: str, *, error: bool = False) -> None:
        color = theme.status_text_color("failed") if error else theme.muted_color()
        self.message.setStyleSheet(f"color: {color.name()};")
        self.message.setText(text)
        self.message.setVisible(bool(text))

    # ------------------------------------------------------------------ navigation
    def _on_nav_selection(self) -> None:
        items = self.nav.selectedItems()
        if not items:
            return
        key = items[0].data(_KEY_ROLE)
        if key == MEMORY_KEY:
            self.stack.setCurrentIndex(_PAGE_MEMORY)
            if not self.memory_loaded:
                self.reload_memory()
        else:
            self.show_table(str(key))

    def select_table(self, name: str) -> None:
        """Select ``name`` in the left list (which opens it)."""
        for row in range(self.nav.count()):
            if self.nav.item(row).data(_KEY_ROLE) == name:
                self.nav.setCurrentRow(row)
                return

    def reload_tables(self) -> None:
        self._tables_seq += 1
        seq = self._tables_seq
        run_async(
            self.core.list_data_tables,
            on_result=lambda tables: self._set_tables(tables) if seq == self._tables_seq else None,
            on_error=lambda exc: self.show_message(f"Could not list the tables: {exc}", error=True),
            context=self,
        )

    def _set_tables(self, tables: list[DataTable]) -> None:
        current = self.current_table
        self.tables = {t.name: t for t in tables}
        while self.nav.count() > 1:
            self.nav.takeItem(1)
        for table in tables:
            item = QListWidgetItem(table.name)
            item.setData(_KEY_ROLE, table.name)
            self.nav.addItem(item)
        if current is not None and current in self.tables:
            self.nav.blockSignals(True)
            self.select_table(current)
            self.nav.blockSignals(False)

    # ------------------------------------------------------------------ tables
    def show_table(self, name: str) -> None:
        """Open ``name`` on its first page (search cleared): its columns and rows load now."""
        self.stack.setCurrentIndex(_PAGE_TABLE)
        self.current_table = name
        self.table_title.setText(name)
        self.search_box.blockSignals(True)
        self.search_box.clear()
        self.search_box.blockSignals(False)
        self._search_timer.stop()
        self.query = ""
        self.load_page(0)

    def apply_search(self) -> None:
        self._search_timer.stop()
        query = self.search_box.text().strip()
        if query == self.query and self.page_model.page is not None:
            return
        self.query = query
        self.load_page(0)

    def next_page(self) -> None:
        page = self.page_model.page
        if page is not None and page.has_more:
            self.load_page(page.offset + page.limit)

    def prev_page(self) -> None:
        page = self.page_model.page
        if page is not None and page.offset > 0:
            self.load_page(max(0, page.offset - page.limit))

    def load_page(self, offset: int) -> None:
        """Ask the core (off the GUI thread) for one page of the current table."""
        if self.current_table is None:
            return
        page = self.page_model.page
        if page is None or (page.table, page.query) != (self.current_table, self.query):
            self._forget_count()  # another table or search: an earlier count no longer applies
        self._page_seq += 1
        seq = self._page_seq
        self.offset = offset
        self.page_label.setText("Loading…")
        self.prev_button.setEnabled(False)
        self.next_button.setEnabled(False)
        self.count_button.setEnabled(False)
        run_async(
            self.core.read_data_page,
            self.current_table,
            offset=offset,
            limit=DATA_PAGE_SIZE,
            query=self.query,
            on_result=lambda page: self._set_page(page) if seq == self._page_seq else None,
            on_error=lambda exc: self._page_failed(exc) if seq == self._page_seq else None,
            context=self,
        )

    def _set_page(self, page: DataPage) -> None:
        if page.table != self.current_table:
            return
        self.page_model.set_page(page)
        self.detail.clear()
        self.show_message("")
        header = self.table_view.horizontalHeader()
        for col in range(self.page_model.columnCount()):
            self.table_view.resizeColumnToContents(col)
            header.resizeSection(col, min(header.sectionSize(col), 320))
        self._sync_pager()

    def _page_failed(self, exc: BaseException) -> None:
        self._sync_pager()
        self.show_message(f"Could not read the table: {exc}", error=True)

    def _sync_pager(self) -> None:
        page = self.page_model.page
        if page is None:
            self.page_label.setText("")
            self.prev_button.setEnabled(False)
            self.next_button.setEnabled(False)
            self.count_button.setEnabled(False)
            return
        shown = len(page.rows)
        matching = " matching" if page.query else ""
        if shown:
            of = f" of {self.row_count:,}{matching}" if self.row_count is not None else ""
            self.page_label.setText(f"Rows {page.offset + 1:,}–{page.offset + shown:,}{of}")
        else:
            self.page_label.setText(f"No rows{matching}")
        self.prev_button.setEnabled(page.offset > 0)
        self.next_button.setEnabled(page.has_more)
        self.count_button.setEnabled(shown > 0 and self.row_count is None)

    # ------------------------------------------------------------------ explicit count
    def count_rows(self) -> None:
        """Count the current table's rows (matching the search): a ``count(*)``, only on this click."""
        if self.current_table is None:
            return
        self._count_seq += 1
        seq, table, query = self._count_seq, self.current_table, self.query
        self.count_button.setEnabled(False)
        run_async(
            self.core.read_data_row_count,
            table,
            query=query,
            on_result=lambda n: self._set_count(n) if seq == self._count_seq else None,
            on_error=lambda exc: self._count_failed(exc) if seq == self._count_seq else None,
            context=self,
        )

    def _set_count(self, count: int) -> None:
        self.row_count = int(count)
        self._sync_pager()

    def _count_failed(self, exc: BaseException) -> None:
        self._sync_pager()
        self.show_message(f"Could not count the rows: {exc}", error=True)

    def _forget_count(self) -> None:
        self._count_seq += 1  # an in-flight count for the old table / search is dropped
        self.row_count = None

    def _on_row_selected(self, _selected: QItemSelection, _deselected: QItemSelection) -> None:
        rows = self.table_view.selectionModel().selectedRows()
        if not rows:
            self.detail.clear()
            return
        self.detail.setPlainText(self.row_detail(rows[0].row()))

    def row_detail(self, row: int) -> str:
        """The detail pane's text for ``row``: every column with its full (redacted) value."""
        values = self.page_model.row_values(row)
        blocks = []
        for column, value in zip(self.page_model.columns(), values, strict=False):
            label = f"{column.name}  ({column.type_name})" if column.type_name else column.name
            blocks.append(f"{label}\n{NULL_TEXT if value is None else value}")
        return "\n\n".join(blocks)

    # ------------------------------------------------------------------ memory
    def reload_memory(self) -> None:
        """Read the memory entries (the first time the memory page is shown, and on Refresh)."""
        self.memory_loaded = True
        self._memory_seq += 1
        seq = self._memory_seq
        run_async(
            self.core.list_memory_entries,
            on_result=lambda entries: self._set_memory(entries) if seq == self._memory_seq else None,
            on_error=lambda exc: self.show_message(f"Could not read memory: {exc}", error=True),
            context=self,
        )

    def _set_memory(self, entries: list[MemoryEntry]) -> None:
        selected = self.selected_entry()
        self.memory = list(entries)
        self.memory_list.clear()
        for scope, title in _MEMORY_SECTIONS:
            section = [e for e in entries if e.scope == scope]
            head = QListWidgetItem(f"{title}  ·  {len(section)}")
            head.setFlags(Qt.ItemFlag.NoItemFlags)
            head.setForeground(theme.muted_color())
            font = head.font()
            font.setBold(True)
            head.setFont(font)
            self.memory_list.addItem(head)
            if not section:
                empty = QListWidgetItem("Nothing stored yet.")
                empty.setFlags(Qt.ItemFlag.NoItemFlags)
                empty.setForeground(theme.muted_color())
                self.memory_list.addItem(empty)
            for entry in section:
                meta = [m for m in (*memory_standing(entry), entry.category, entry.project_name, entry.updated_at) if m]
                text = entry.content + (f"\n{'  ·  '.join(meta)}" if meta else "")
                item = QListWidgetItem(text)
                item.setData(_ENTRY_ROLE, (entry.scope, entry.id))
                self.memory_list.addItem(item)
                if selected is not None and (selected.scope, selected.id) == (entry.scope, entry.id):
                    self.memory_list.setCurrentItem(item)
        self._sync_memory_buttons()

    def selected_entry(self) -> MemoryEntry | None:
        item = self.memory_list.currentItem()
        key = item.data(_ENTRY_ROLE) if item is not None else None
        if key is None:
            return None
        return next((e for e in self.memory if (e.scope, e.id) == tuple(key)), None)

    def select_entry(self, scope: str, entry_id: int) -> None:
        for row in range(self.memory_list.count()):
            key = self.memory_list.item(row).data(_ENTRY_ROLE)
            if key is not None and tuple(key) == (scope, entry_id):
                self.memory_list.setCurrentRow(row)
                return

    def _sync_memory_buttons(self) -> None:
        entry = self.selected_entry()
        has = entry is not None
        self.edit_button.setEnabled(has)
        self.delete_button.setEnabled(has)
        is_fact = entry is not None and entry.scope == "project"
        self.pin_button.setEnabled(is_fact)
        self.pin_button.setText("Unpin" if is_fact and entry is not None and entry.pinned else "Pin")

    def ask_text(self, entry: MemoryEntry) -> str | None:
        """The edit dialog (a seam: tests replace it). None = cancelled."""
        text, ok = QInputDialog.getMultiLineText(self, "Edit memory", "Replace this entry with:", entry.content)
        return text if ok else None

    def confirm_delete(self, entry: MemoryEntry) -> bool:
        """The delete confirmation (a seam: tests replace it)."""
        what = "preference" if entry.scope == "user" else "project fact"
        answer = QMessageBox.question(
            self,
            "Delete memory",
            f"Forget this {what}?\n\n{entry.content}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Yes

    def prompt_edit(self) -> None:
        entry = self.selected_entry()
        if entry is None:
            return
        text = self.ask_text(entry)
        if text is None or text.strip() == entry.content.strip():
            return
        self.edit_memory(entry, text)

    def prompt_delete(self) -> None:
        entry = self.selected_entry()
        if entry is not None and self.confirm_delete(entry):
            self.delete_memory(entry)

    def edit_memory(self, entry: MemoryEntry, content: str) -> None:
        """Supersede ``entry`` through the core's memory API, then re-read the list."""
        run_async(
            self.core.edit_memory_entry,
            entry.scope,
            entry.id,
            content,
            on_result=lambda _r: self._memory_changed("Memory entry updated."),
            on_error=lambda exc: self.show_message(f"Could not update the entry: {exc}", error=True),
            context=self,
        )

    def delete_memory(self, entry: MemoryEntry) -> None:
        """Retract ``entry`` through the core's memory API, then re-read the list."""
        run_async(
            self.core.delete_memory_entry,
            entry.scope,
            entry.id,
            on_result=lambda _r: self._memory_changed("Memory entry deleted."),
            on_error=lambda exc: self.show_message(f"Could not delete the entry: {exc}", error=True),
            context=self,
        )

    def toggle_pin(self) -> None:
        """Pin the selected project fact (or unpin a pinned one) through the core's memory API."""
        entry = self.selected_entry()
        if entry is None or entry.scope != "project":
            return
        pinned = not entry.pinned
        self.pin_button.setEnabled(False)
        run_async(
            self.core.set_memory_entry_pinned,
            entry.scope,
            entry.id,
            pinned,
            on_result=lambda _r: self._memory_changed("Memory entry pinned." if pinned else "Memory entry unpinned."),
            on_error=lambda exc: self._pin_failed(exc),
            context=self,
        )

    def _pin_failed(self, exc: BaseException) -> None:
        self._sync_memory_buttons()
        self.show_message(f"Could not change the pin: {exc}", error=True)

    def _memory_changed(self, note: str) -> None:
        self.show_message(note)
        self.reload_memory()
