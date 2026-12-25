"""Painting for the subagents tree: two-line task cell with a status EDGE, status label, native progress bar.

Everything is drawn with the current ``QStyle`` and palette (native look, live light/dark). Status
colours come from the theme module's single table (the accent-derived Subagents family). Like the
graph's node borders (user, 2026-12-23: no status dots), a row's status is a thin coloured edge at the
left of its Task cell, in the most CURRENT status of the row's subtree (``DotStatusRole``, the
``model.urgent_status`` rule); a running edge breathes, a launching / pending one is drawn hollow
(an outline; the graph's card frames stay solid). A row being flashed (``flash.FlashTracker``: stopping /
started / finished) gets a thin border: top + bottom edges in every cell, the left edge in the first
visual column and the right edge in the last.
"""

from __future__ import annotations

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QStyle, QStyledItemDelegate, QStyleOptionProgressBar, QStyleOptionViewItem

from scigent.platforms.qt.delegation.model import (
    COL_PROGRESS,
    COL_STATUS,
    COL_TASK,
    DetailRole,
    DotStatusRole,
    KeyRole,
    KindRole,
    ProgressRole,
    StatusRole,
)
from scigent.platforms.qt.flash import paint_flash_border
from scigent.platforms.qt.rendering import is_dark
from scigent.platforms.qt.rendering.theme import subagent_color, subagent_role

_ICON_CACHE: dict[tuple[str, bool, bool], QIcon] = {}


def status_colour(status: str, *, dark: bool | None = None) -> QColor:
    """The Subagents status colour (``rendering.theme.subagent_color``)."""
    return subagent_color(status, dark=dark)


def status_icon(status: str, *, ring: bool = False, dark: bool | None = None) -> QIcon:
    """A small filled dot (``ring=True``: hollow ring, used for 'launching') in the status colour (the
    child transcript's header and tabs; the Subagents list uses a status edge instead)."""
    dark = is_dark() if dark is None else dark
    key = (status, ring, dark)
    icon = _ICON_CACHE.get(key)
    if icon is None:
        icon = QIcon()
        for scale in (1, 2):
            size = 12 * scale
            pm = QPixmap(size, size)
            pm.setDevicePixelRatio(scale)
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            colour = subagent_color(status, dark=dark)
            if ring:
                p.setPen(colour)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(2, 2, 7, 7)
            else:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(colour)
                p.drawEllipse(2, 2, 8, 8)
            p.end()
            icon.addPixmap(pm)
        _ICON_CACHE[key] = icon
    return icon


def clear_icon_cache() -> None:
    _ICON_CACHE.clear()


class ChildItemDelegate(QStyledItemDelegate):
    """Task column: status edge + title + muted detail line. Status column: label. Progress: native bar."""

    def __init__(self, parent=None, *, flasher=None) -> None:
        super().__init__(parent)
        self.flasher = flasher  # flash.FlashTracker | None
        self.pulse = None  # delegation.pulse.PulseClock | None: a running row's edge breathes

    # ----------------------------------------------------------------------------------- sizing
    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        base = super().sizeHint(option, index)
        fm = QFontMetrics(option.font)
        small = QFontMetrics(self._small_font(option.font))
        height = fm.height() + small.height() + 8
        return QSize(base.width(), max(base.height(), height))

    @staticmethod
    def _small_font(font: QFont) -> QFont:
        small = QFont(font)
        if small.pointSizeF() > 0:
            small.setPointSizeF(max(7.0, small.pointSizeF() * 0.88))
        return small

    # --------------------------------------------------------------------------------- painting
    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        col = index.column()
        if col == COL_TASK:
            self._paint_task(painter, option, index)
        elif col == COL_STATUS:
            self._paint_status(painter, option, index)
        elif col == COL_PROGRESS:
            self._paint_progress(painter, option, index)
        else:
            super().paint(painter, option, index)
        self._paint_flash(painter, option, index)

    def _paint_flash(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        if self.flasher is None or not self.flasher.active:
            return
        color = self.flasher.color(index.data(KeyRole) or "")
        if color is None:
            return
        pos = option.viewItemPosition
        positions = QStyleOptionViewItem.ViewItemPosition
        left = pos in (positions.Beginning, positions.OnlyOne, positions.Invalid)
        right = pos in (positions.End, positions.OnlyOne, positions.Invalid)
        paint_flash_border(painter, option.rect, color, left=left, right=right)

    def _background(self, painter: QPainter, option: QStyleOptionViewItem, index) -> QStyleOptionViewItem:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        opt.icon = QIcon()
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        return opt

    def _text_colour(self, opt: QStyleOptionViewItem, *, muted: bool = False) -> QColor:
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        group = (
            QPalette.ColorGroup.Normal if opt.state & QStyle.StateFlag.State_Active else QPalette.ColorGroup.Inactive
        )
        if selected:
            return opt.palette.color(group, QPalette.ColorRole.HighlightedText)
        if muted:
            return opt.palette.color(group, QPalette.ColorRole.PlaceholderText)
        return opt.palette.color(group, QPalette.ColorRole.Text)

    #: The status edge: width and the gap before the title (logical px).
    EDGE_W = 3
    EDGE_GAP = 6

    @classmethod
    def status_edge_rect(cls, cell: QRect) -> QRect:
        """Where the status edge sits in a Task cell: the rect a pulse tick repaints."""
        return QRect(cell.left() + 2, cell.top() + 4, cls.EDGE_W, max(1, cell.height() - 8))

    def _paint_edge(self, painter: QPainter, opt: QStyleOptionViewItem, index) -> None:
        status = index.data(DotStatusRole) or index.data(StatusRole) or "stopped"
        colour = subagent_color(status)
        edge = QRectF(self.status_edge_rect(opt.rect))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.pulse is not None and self.pulse.running and subagent_role(status) == "subagent_running":
            painter.setOpacity(painter.opacity() * self.pulse.opacity())
        radius = self.EDGE_W / 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(colour)
        painter.drawRoundedRect(edge, radius, radius)
        painter.restore()

    def _paint_task(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        opt = self._background(painter, option, index)
        self._paint_edge(painter, opt, index)
        rect = opt.rect.adjusted(2 + self.EDGE_W + self.EDGE_GAP, 3, -4, -3)
        title = index.data(Qt.ItemDataRole.DisplayRole) or ""
        detail = index.data(DetailRole) or ""
        is_group = index.data(KindRole) == "group"
        title_font = QFont(opt.font)
        if is_group:
            title_font.setBold(True)
        small = self._small_font(opt.font)
        fm, sfm = QFontMetrics(title_font), QFontMetrics(small)
        painter.save()
        painter.setFont(title_font)
        painter.setPen(self._text_colour(opt))
        top = QRect(rect.left(), rect.top(), rect.width(), fm.height())
        painter.drawText(
            top,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            fm.elidedText(title, Qt.TextElideMode.ElideRight, rect.width()),
        )
        if detail:
            painter.setFont(small)
            painter.setPen(self._text_colour(opt, muted=True))
            bottom = QRect(rect.left(), top.bottom() + 1, rect.width(), sfm.height())
            painter.drawText(
                bottom,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                sfm.elidedText(detail, Qt.TextElideMode.ElideRight, rect.width()),
            )
        painter.restore()

    def _paint_status(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        opt = self._background(painter, option, index)
        label = index.data(Qt.ItemDataRole.DisplayRole) or ""
        text_rect = opt.rect.adjusted(4, 0, -4, 0)
        painter.save()
        painter.setFont(opt.font)
        painter.setPen(self._text_colour(opt))
        fm = QFontMetrics(opt.font)
        painter.drawText(
            text_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            fm.elidedText(label, Qt.TextElideMode.ElideRight, text_rect.width()),
        )
        painter.restore()

    def _paint_progress(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        """Count / percent on the first line, a thin native progress bar on the second."""
        opt = self._background(painter, option, index)
        value = index.data(ProgressRole)
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        rect = opt.rect.adjusted(6, 3, -6, -3)
        fm = QFontMetrics(opt.font)
        painter.save()
        painter.setFont(opt.font)
        painter.setPen(self._text_colour(opt))
        text_rect = QRect(rect.left(), rect.top(), rect.width(), fm.height())
        painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)
        painter.restore()
        if value is None:
            return
        bar = QStyleOptionProgressBar()
        if opt.widget is not None:
            bar.initFrom(opt.widget)
        bar_height = 6
        top = min(text_rect.bottom() + 4, rect.bottom() - bar_height)
        bar.rect = QRect(rect.left(), top, rect.width(), bar_height)
        bar.state = QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_Horizontal
        bar.minimum = 0
        bar.maximum = 1000
        bar.progress = int(round(max(0.0, min(1.0, float(value))) * 1000))
        bar.textVisible = False
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ProgressBar, bar, painter, opt.widget)
