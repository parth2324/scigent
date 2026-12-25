"""Read-only Qt models of the data browser: one page of a table, as the core served it.

The cells are ``DataPage.rows`` strings the core ALREADY redacted; this model only shortens them for the
grid (first line, :data:`PREVIEW_CHARS`) and never offers an edit (no ``ItemIsEditable``, no
``setData``): the grid is a viewer. The full value of a cell is shown by the window's detail pane.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPersistentModelIndex, Qt

from scigent.platforms.qt.contracts import DataColumn, DataPage
from scigent.platforms.qt.rendering import theme

#: Longest cell preview in the grid (the detail pane shows the whole value).
PREVIEW_CHARS = 160
#: How SQL NULL reads in the grid and the detail pane.
NULL_TEXT = "NULL"

_Index = QModelIndex | QPersistentModelIndex


def preview(value: str | None) -> str:
    """One grid line for a cell: its first line, capped at :data:`PREVIEW_CHARS` (an ellipsis marks more)."""
    if value is None:
        return NULL_TEXT
    first, _sep, rest = value.partition("\n")
    more = bool(rest.strip())
    if len(first) > PREVIEW_CHARS:
        first, more = first[:PREVIEW_CHARS], True
    return first + (" …" if more else "")


class DataPageModel(QAbstractTableModel):
    """One :class:`DataPage` as a read-only table model (rows of display strings)."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._page: DataPage | None = None

    # ------------------------------------------------------------------ data
    @property
    def page(self) -> DataPage | None:
        return self._page

    def set_page(self, page: DataPage | None) -> None:
        self.beginResetModel()
        self._page = page
        self.endResetModel()

    def columns(self) -> tuple[DataColumn, ...]:
        return self._page.columns if self._page is not None else ()

    def row_values(self, row: int) -> tuple[str | None, ...]:
        if self._page is None or not 0 <= row < len(self._page.rows):
            return ()
        return self._page.rows[row]

    # ------------------------------------------------------------------ Qt model
    def rowCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: N802, B008 - Qt override
        if parent.isValid() or self._page is None:
            return 0
        return len(self._page.rows)

    def columnCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: N802, B008 - Qt override
        if parent.isValid() or self._page is None:
            return 0
        return len(self._page.columns)

    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or self._page is None:
            return None
        value = self._page.rows[index.row()][index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            return preview(value)
        if role == Qt.ItemDataRole.ForegroundRole and value is None:
            return theme.muted_color()
        if role == Qt.ItemDataRole.TextAlignmentRole and self._page.columns[index.column()].kind == "number":
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def headerData(  # noqa: N802 - Qt override
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if self._page is None:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(self._page.columns):
            column = self._page.columns[section]
            if role == Qt.ItemDataRole.DisplayRole:
                return column.name
            if role == Qt.ItemDataRole.ToolTipRole:
                return f"{column.name} ({column.type_name})" if column.type_name else column.name
        if orientation == Qt.Orientation.Vertical and role == Qt.ItemDataRole.DisplayRole:
            return str(self._page.offset + section + 1)
        return None

    def flags(self, index: _Index) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable  # never editable

    def setData(self, index: _Index, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        return False  # the grid is a viewer: there is no write path
