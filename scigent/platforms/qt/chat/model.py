"""``TranscriptModel``: one row per displayed transcript item, updated incrementally.

Rows are cheap records (:class:`Row`) that wrap a frozen contracts item plus view state (expanded,
revision). The model never renders anything; the delegate turns a row into a cached layout keyed by
``(row.key, row.rev, width)``, so a streaming delta bumps ONE row's revision and only that row is
re-rendered.

Folding: a :class:`ToolResult` whose :class:`ToolCall` (same ``call_id``) is in the model is not a
row of its own; it is attached to the call row (``Row.result``) and shown when the call is expanded.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from typing import Any

from PySide6.QtCore import QAbstractListModel, QModelIndex, QPersistentModelIndex, Qt

from scigent.platforms.qt.contracts import (
    AssistantText,
    ImageItem,
    SystemNotice,
    Thinking,
    ToolCall,
    ToolResult,
    TranscriptItem,
    UserText,
    is_live_item_id,
)

ROW_ROLE = int(Qt.ItemDataRole.UserRole) + 1
ITEM_ID_ROLE = int(Qt.ItemDataRole.UserRole) + 2

_Index = QModelIndex | QPersistentModelIndex


@dataclasses.dataclass(slots=True, eq=False)
class Row:
    """A displayed row. ``rev`` changes whenever anything that affects rendering changes."""

    item: TranscriptItem
    result: ToolResult | None = None  # folded tool output (ToolCall rows only)
    expanded: bool = False
    rev: int = 0

    @property
    def key(self) -> str:
        return self.item.id

    def bump(self) -> None:
        self.rev += 1


def plain_summary(row: Row) -> str:
    """Accessible / copyable plain text for a row."""
    item = row.item
    if isinstance(item, UserText):
        extra = f"\nAttached: {', '.join(item.attachments)}" if item.attachments else ""
        return f"You: {item.text}{extra}"
    if isinstance(item, AssistantText):
        return item.text
    if isinstance(item, Thinking):
        return f"Thinking: {item.text}"
    if isinstance(item, ToolCall):
        out = f"\n{row.result.output}" if row.result is not None else ""
        return f"Tool {item.title or item.name} ({item.status}){out}"
    if isinstance(item, ToolResult):
        return f"Tool output: {item.output}"
    if isinstance(item, ImageItem):
        return f"Figure: {item.caption or item.path or 'image'}"
    if isinstance(item, SystemNotice):
        return item.text
    return ""


class TranscriptModel(QAbstractListModel):
    """Ordered rows of ONE transcript (a host session or a child session)."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._rows: list[Row] = []
        self._by_id: dict[str, Row] = {}
        self._pos: dict[str, int] = {}  # row key -> index (rebuilt lazily after shifts)
        self._pos_valid = True
        self._calls: dict[str, Row] = {}  # call_id -> ToolCall row
        self._orphan_results: dict[str, Row] = {}  # call_id -> standalone ToolResult row
        self._folded_ids: dict[str, str] = {}  # folded ToolResult id -> call row key

    # ------------------------------------------------------------------------------------ Qt API
    def rowCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008 - Qt default idiom
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        row = self._rows[index.row()]
        if role == ROW_ROLE:
            return row
        if role == ITEM_ID_ROLE:
            return row.key
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return plain_summary(row)
        return None

    def flags(self, index: _Index) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable

    # ------------------------------------------------------------------------------------ queries
    def rows(self) -> list[Row]:
        return self._rows

    def row_at(self, i: int) -> Row:
        return self._rows[i]

    def row_for_id(self, item_id: str) -> Row | None:
        row = self._by_id.get(item_id)
        if row is None and item_id in self._folded_ids:
            row = self._by_id.get(self._folded_ids[item_id])
        return row

    def index_of(self, item_id: str) -> int:
        row = self.row_for_id(item_id)
        if row is None:
            return -1
        if not self._pos_valid:
            self._pos = {r.key: i for i, r in enumerate(self._rows)}
            self._pos_valid = True
        return self._pos.get(row.key, -1)

    def index_for_id(self, item_id: str) -> QModelIndex:
        i = self.index_of(item_id)
        return self.index(i, 0) if i >= 0 else QModelIndex()

    def contains(self, item_id: str) -> bool:
        return item_id in self._by_id or item_id in self._folded_ids

    def oldest_id(self) -> str | None:
        return self._rows[0].key if self._rows else None

    # ------------------------------------------------------------------------------------ mutation
    def clear(self) -> None:
        self.beginResetModel()
        self._rows.clear()
        self._by_id.clear()
        self._pos.clear()
        self._calls.clear()
        self._orphan_results.clear()
        self._folded_ids.clear()
        self._pos_valid = True
        self.endResetModel()

    def reset(self, items: Iterable[TranscriptItem]) -> None:
        self.beginResetModel()
        self._rows.clear()
        self._by_id.clear()
        self._calls.clear()
        self._orphan_results.clear()
        self._folded_ids.clear()
        for item in items:
            row = self._make_row(item)
            if row is not None:
                self._rows.append(row)
        self._pos_valid = False
        self.endResetModel()

    def reconcile(self, page: Sequence[TranscriptItem]) -> tuple[bool, dict[str, str]]:
        """Merge a freshly fetched NEWEST page into the rows without losing view state.

        Used at a turn end (``transcriptReset``): the live rows a core minted (ids starting with
        ``contracts.LIVE_ITEM_PREFIX``) are replaced by their persisted twins in the page, older pages the user
        loaded stay in place above the page, and unchanged rows keep their :class:`Row` object (same
        ``rev`` ⇒ the renderer's layout cache still hits, expanded state survives).

        Live rows of a response that is STILL streaming (a streaming segment or an in-progress tool
        call carries its ``response_id``) are kept after the page. Returns ``(overlapped, key_map)``:
        ``overlapped`` is False when the page shares no persisted row with the model (a gap: the
        caller should reload instead); ``key_map`` maps every removed row key to the key of the row
        that now occupies its place (for scroll anchors).
        """
        page_ids = {it.id for it in page}
        old_rows = list(self._rows)
        persisted_old = [r for r in old_rows if not is_live_item_id(r.key)]
        if persisted_old and not any(r.key in page_ids or self._folded_owner(r) in page_ids for r in persisted_old):
            return False, {}
        current_resps = {
            r.item.response_id
            for r in old_rows
            if is_live_item_id(r.key)
            and r.item.response_id
            and (
                getattr(r.item, "streaming", False)
                or (isinstance(r.item, ToolCall) and r.item.status in ("pending", "in_progress"))
            )
        }
        prefix: list[Row] = []
        for r in old_rows:
            if r.key in page_ids or is_live_item_id(r.key):
                break
            prefix.append(r)
        prefix_ids = {r.key for r in prefix}
        live_kept = [
            r
            for r in old_rows
            if is_live_item_id(r.key) and r.item.response_id in current_resps and r.key not in page_ids
        ]
        old_by_id = {r.key: r for r in old_rows}
        old_results = {r.key: r.result for r in old_rows}
        # Calls that were live and now have a persisted twin keep their expanded state (same call_id).
        live_call_expanded = {
            r.item.call_id: r.expanded for r in old_rows if is_live_item_id(r.key) and isinstance(r.item, ToolCall)
        }

        self.beginResetModel()
        self._rows = []
        self._by_id.clear()
        self._calls.clear()
        self._orphan_results.clear()
        self._folded_ids.clear()
        sequence: list[TranscriptItem | Row] = [*prefix]
        sequence.extend(it for it in page if it.id not in prefix_ids)
        sequence.extend(live_kept)
        for entry in sequence:
            if isinstance(entry, Row):
                row = entry
                row.result = None
                self._register(row)
                continue
            existing = old_by_id.get(entry.id)
            if existing is not None:
                # A live row the page also carries (a mid-turn snapshot) is fresher in the model: the
                # deltas since the snapshot were applied to it. Persisted rows take the page's copy.
                if existing.item != entry and not is_live_item_id(entry.id):
                    existing.item = entry
                    existing.bump()
                existing.result = None
                row = existing
            else:
                row = Row(entry)
                if isinstance(entry, ToolCall) and live_call_expanded.get(entry.call_id):
                    row.expanded = True
            self._register(row)
        for r in self._rows:
            if r.result is not old_results.get(r.key) and r.result != old_results.get(r.key):
                r.bump()
        self._pos_valid = False
        self.endResetModel()

        # Removed keys -> the nearest surviving row (the first row that is new to the model).
        survivors = {r.key for r in self._rows}
        new_keys = [r.key for r in self._rows if r.key not in old_by_id]
        fallback = new_keys[0] if new_keys else (self._rows[-1].key if self._rows else "")
        key_map = {r.key: fallback for r in old_rows if r.key not in survivors and fallback}
        return True, key_map

    def _folded_owner(self, row: Row) -> str | None:
        return row.result.id if row.result is not None else None

    def _register(self, row: Row) -> None:
        """Append ``row`` during a rebuild, folding a ToolResult into its call like :meth:`_make_row`."""
        item = row.item
        if isinstance(item, ToolResult) and item.call_id in self._calls:
            call_row = self._calls[item.call_id]
            call_row.result = item
            self._folded_ids[item.id] = call_row.key
            return
        self._by_id[item.id] = row
        if isinstance(item, ToolCall) and item.call_id:
            self._calls[item.call_id] = row
        elif isinstance(item, ToolResult) and item.call_id:
            self._orphan_results[item.call_id] = row
        self._rows.append(row)

    def prepend(self, items: Sequence[TranscriptItem]) -> int:
        """Insert an older page above the current rows; returns how many rows were added."""
        new_rows: list[Row] = []
        for item in items:
            if self.contains(item.id):
                continue
            row = self._make_row(item)
            if row is not None:
                new_rows.append(row)
        # Older calls may adopt results that were shown as orphans in the newer page.
        adopted = [
            self._orphan_results[r.item.call_id]
            for r in new_rows
            if isinstance(r.item, ToolCall) and r.item.call_id in self._orphan_results
        ]
        for orphan in adopted:
            self._remove_row(orphan)
            call_row = self._calls[orphan.item.call_id]  # type: ignore[union-attr]
            call_row.result = orphan.item  # type: ignore[assignment]
            self._folded_ids[orphan.key] = call_row.key
            self._orphan_results.pop(orphan.item.call_id, None)  # type: ignore[union-attr]
        if not new_rows:
            return 0
        self.beginInsertRows(QModelIndex(), 0, len(new_rows) - 1)
        self._rows[0:0] = new_rows
        self._pos_valid = False
        self.endInsertRows()
        return len(new_rows)

    def append(self, item: TranscriptItem) -> None:
        if self.contains(item.id):
            self.update(item)
            return
        if isinstance(item, ToolResult) and item.call_id in self._calls:
            call_row = self._calls[item.call_id]
            call_row.result = item
            call_row.bump()
            self._folded_ids[item.id] = call_row.key
            self._changed(call_row)
            return
        row = self._make_row(item)
        if row is None:
            return
        n = len(self._rows)
        self.beginInsertRows(QModelIndex(), n, n)
        self._rows.append(row)
        if self._pos_valid:
            self._pos[row.key] = n
        self.endInsertRows()

    def update(self, item: TranscriptItem) -> None:
        """Full replacement of an item by id (appends when unknown)."""
        if item.id in self._folded_ids:
            call_row = self._by_id[self._folded_ids[item.id]]
            call_row.result = item  # type: ignore[assignment]
            call_row.bump()
            self._changed(call_row)
            return
        row = self._by_id.get(item.id)
        if row is None:
            self.append(item)
            return
        row.item = item
        row.bump()
        self._changed(row)

    def apply_delta(self, item_id: str, kind: str, delta: str) -> bool:
        """Append streamed text to an item; False when the item is unknown (caller may reload)."""
        row = self._by_id.get(item_id)
        if row is None:
            return False
        item = row.item
        if (kind == "thinking" and isinstance(item, Thinking)) or (kind == "text" and isinstance(item, AssistantText)):
            row.item = dataclasses.replace(item, text=item.text + delta, streaming=True)
        elif isinstance(item, AssistantText | Thinking):  # kind mismatch: still append, it is text
            row.item = dataclasses.replace(item, text=item.text + delta)
        else:
            return False
        row.bump()
        self._changed(row)
        return True

    def set_expanded(self, item_id: str, expanded: bool) -> None:
        row = self._by_id.get(item_id)
        if row is not None and row.expanded != expanded:
            row.expanded = expanded
            row.bump()
            self._changed(row)

    def toggle_expanded(self, item_id: str) -> bool:
        row = self._by_id.get(item_id)
        if row is None:
            return False
        self.set_expanded(item_id, not row.expanded)
        return row.expanded

    def touch(self, item_id: str) -> None:
        """Mark a row dirty (e.g. an image it shows finished loading)."""
        row = self._by_id.get(item_id)
        if row is not None:
            row.bump()
            self._changed(row)

    def touch_all(self) -> None:
        for row in self._rows:
            row.bump()
        if self._rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._rows) - 1, 0))

    # ------------------------------------------------------------------------------------ helpers
    def _make_row(self, item: TranscriptItem) -> Row | None:
        if isinstance(item, ToolResult) and item.call_id in self._calls:
            call_row = self._calls[item.call_id]
            call_row.result = item
            call_row.bump()
            self._folded_ids[item.id] = call_row.key
            return None
        row = Row(item)
        self._by_id[item.id] = row
        if isinstance(item, ToolCall) and item.call_id:
            self._calls[item.call_id] = row
        elif isinstance(item, ToolResult) and item.call_id:
            self._orphan_results[item.call_id] = row
        return row

    def _remove_row(self, row: Row) -> None:
        i = self.index_of(row.key)
        if i < 0:
            return
        self.beginRemoveRows(QModelIndex(), i, i)
        del self._rows[i]
        self._by_id.pop(row.key, None)
        self._pos_valid = False
        self.endRemoveRows()

    def _changed(self, row: Row) -> None:
        i = self.index_of(row.key)
        if i >= 0:
            idx = self.index(i, 0)
            self.dataChanged.emit(idx, idx)
