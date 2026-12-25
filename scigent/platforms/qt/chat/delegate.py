"""``TranscriptDelegate``: paints rows from :class:`~.render.RowRenderer` layouts; lazy exact sizes.

``sizeHint`` must be cheap because ``QListView`` asks for EVERY row on each relayout. It returns the
cached exact height when known, the exact height for cheap rows (collapsed headers, notices, figures),
and otherwise a text-length estimate. ``paint`` (only ever called for visible rows) builds the exact
layout; when it differs from the height the view used, a single coalesced ``sizeHintChanged`` makes
the view relayout once with the now-cached heights. A 2,000-row transcript therefore builds documents
only for the rows the user actually sees.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPointF, QRectF, QSize, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QStyledItemDelegate, QStyleOptionViewItem, QWidget

from scigent.platforms.qt.chat.model import ROW_ROLE

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.chat.render import RowRenderer

_Index = QModelIndex | QPersistentModelIndex


class TranscriptDelegate(QStyledItemDelegate):
    def __init__(self, renderer: RowRenderer, view: QWidget) -> None:
        super().__init__(view)
        self.renderer = renderer
        self._view = view
        self._pending: QPersistentModelIndex | None = None
        self._flush = QTimer(self)
        self._flush.setSingleShot(True)
        self._flush.setInterval(0)
        self._flush.timeout.connect(self._emit_size_change)
        self.estimates = 0  # counters for tests / perf
        self.corrections = 0

    def content_width(self) -> int:
        return max(160, self._view.viewport().width())  # type: ignore[attr-defined]

    def sizeHint(self, option: QStyleOptionViewItem, index: _Index) -> QSize:
        row = index.data(ROW_ROLE)
        width = self.content_width()
        if row is None:
            return QSize(width, 0)
        height = self.renderer.cached_height(row, width)
        if height is None:
            # cheap rows, and rows already laid out at this width (e.g. the one streaming right now,
            # whose revision changes every delta) get their exact height straight away
            if self.renderer.is_cheap(row) or self.renderer.seen_at_width(row, width):
                height = self.renderer.exact_height(row, width)
            else:
                height = self.renderer.estimate_height(row, width)
                self.estimates += 1
        return QSize(width, height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: _Index) -> None:
        row = index.data(ROW_ROLE)
        if row is None:
            return
        width = self.content_width()
        lay = self.renderer.layout(row, width)
        rect = QRectF(option.rect)
        if lay.height != option.rect.height():
            self.corrections += 1
            self._schedule(index)
        hover = self.renderer.hover
        hovered = hover is not None and hover[0] == row.key
        hover_pos = (hover[1] if hovered else None) if hover is not None else None
        self.renderer.paint(
            painter, QRectF(rect.left(), rect.top(), width, lay.height), lay, hovered=hovered, hover_pos=hover_pos
        )

    def _schedule(self, index: _Index) -> None:
        if self._pending is None or not self._pending.isValid():
            self._pending = QPersistentModelIndex(index)
        if not self._flush.isActive():
            self._flush.start()

    def _emit_size_change(self) -> None:
        pending, self._pending = self._pending, None
        if pending is not None and pending.isValid():
            self.sizeHintChanged.emit(QModelIndex(pending))

    def row_origin(self, option_rect: QRectF) -> QPointF:
        return option_rect.topLeft()
