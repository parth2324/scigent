"""The Subagents pane drawn as a graph that GROWS TO THE RIGHT (docs/SUBAGENTS_GRAPH.md §2.4-§2.6, §3.1).

``ChildTreeModel`` stays the single source of truth; this module only reads it:

* :class:`ChildGraphAdapter` turns the model into layout specs (a pre-order walk; fan-out groups are
  thin "pill" nodes one depth step between the parent and its members). Structural changes are
  coalesced into ONE :attr:`~ChildGraphAdapter.structureChanged` per event-loop turn (a snapshot that
  inserts 40 rows lays out once); data changes only repaint (:attr:`~ChildGraphAdapter.nodesChanged`).
* :class:`ChildCardItem` / :class:`FanoutPillItem` paint one node (user, 2026-12-23): ONE uniform
  neutral interior for every state (``theme.subagent_card_fill``) and the status on the BORDER, in the
  accent-derived family (``theme.subagent_card_colors``: running = the accent, its border breathing via
  :class:`~scigent.platforms.qt.delegation.pulse.PulseClock`; failed a red, interrupted / stopped a
  yellow, done a green, all rotated from the accent; anything else the accent drained to grey;
  frames are always solid: no dashed borders, whatever the state). A card's and a pill's border take the most
  CURRENT state of the node and its subtree (``model.urgent_status``). No status dot. With contract
  criteria (``ChildSummary.contract_met`` / ``contract_total``; a pill sums its members) the status line
  is a progress line (user, 2026-12-24): the first met/total solid, the rest faint, with a soft pulse
  travelling left to right over the rest while the node runs (per-node phase from its id). On top: the flash ring OUTSIDE the border, the accent border when selected, badges (Needs you,
  Stopping… / Resuming…, ``(+n)`` when collapsed) and the elapsed time. Text is elided once per data
  change, never in ``paint()``.
* :class:`SubagentsGraphView` is the shared ``GraphView`` with :data:`SUBAGENT_PARAMS` (LEFT_RIGHT,
  parents level with their first child, so live growth never moves what is already drawn sideways)
  plus collapse / expand: a collapsed node hides its subtree; a finished fan-out of more than
  :data:`AUTO_COLLAPSE_DONE_AT` members collapses on its own; a user expand sticks.

Auto-focus (user, 2026-12-23): while the view is untouched, the start view centres on what is CURRENT
(:meth:`SubagentsGraphView.focus_keys`: running / waiting children and their fan-out pills, else the
most recently changed child), fitting their bounding box between fit-all and 100 %; a graph that fits
whole at a readable zoom simply shows whole. A manual pan / zoom stops it until Fit (``0``), a refresh
(:meth:`SubagentsGraphView.follow_current`) or a child starting.
"""

from __future__ import annotations

import time
import zlib
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from typing import Any

from PySide6.QtCore import QModelIndex, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QGuiApplication, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QGraphicsScene, QGraphicsView, QLabel, QVBoxLayout, QWidget

from scigent.platforms.qt.contracts import ChildSummary
from scigent.platforms.qt.delegation.model import (
    ACTIVE_STATUSES,
    COL_ELAPSED,
    STATUS_LABELS,
    AggregateRole,
    ChildRole,
    ChildTreeModel,
    DetailRole,
    DotStatusRole,
    KeyRole,
    KindRole,
    PendingRole,
    PermissionRole,
    ProgressRole,
    SubtreeCounts,
    format_cost,
    urgent_status,
)
from scigent.platforms.qt.delegation.pulse import PulseClock
from scigent.platforms.qt.flash import FlashTracker, animations_enabled
from scigent.platforms.qt.graph.hover import GraphHoverCard, wrap_to_height
from scigent.platforms.qt.graph.items import GraphNodeItem, paint_badge
from scigent.platforms.qt.graph.layout import LayoutParams, NodeSpec, Orientation
from scigent.platforms.qt.graph.view import GraphView
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

__all__ = [
    "AUTO_COLLAPSE_DONE_AT",
    "PILL_BREADTH",
    "SUBAGENT_PARAMS",
    "ChildCardItem",
    "ChildGraphAdapter",
    "ChildHoverCard",
    "FanoutPillItem",
    "SubagentsGraphView",
]

#: The subagents preset: one column per depth, read left -> right; a fan-out is a column of cards.
SUBAGENT_PARAMS = LayoutParams(
    orientation=Orientation.LEFT_RIGHT,
    node_w=216.0,
    node_h=64.0,  # card; the fan-out pill passes breadth=PILL_BREADTH
    sibling_gap=10.0,
    level_gap=40.0,
    root_gap=18.0,
    grid_min_children=None,  # transposed, a grid would read as depth
    row_wrap=None,
    root_wrap=None,
    parent_align="first",  # stability: live growth only pushes later nodes down
)
#: The fan-out pill's height (its extent along breadth in LEFT_RIGHT).
PILL_BREADTH = 28.0
#: A fan-out with more members than this collapses on its own once every member is terminal.
AUTO_COLLAPSE_DONE_AT = 12

_TERMINAL = frozenset({"completed", "failed", "stopped", "interrupted"})
#: Statuses the auto-focus treats as CURRENT (working or waiting on the user).
_CURRENT = frozenset({"launching", "running", "idle"})
#: Contract progress line: one left-to-right pass of the pulse over the unmet rest (s), the rest's
#: static opacity, and the pulse's length (a share of the rest, at least the px floor).
CONTRACT_TRAVEL_S = 2.4
CONTRACT_FAINT = 0.28
CONTRACT_PULSE_SHARE = 0.35
CONTRACT_PULSE_MIN_PX = 18.0
_LINE_W = 3.0


def contract_phase(key: str) -> float:
    """A node's stable pulse phase offset in [0, 1) (crc32 of its id), so nodes are out of sync."""
    return zlib.crc32(key.encode("utf-8")) / 2**32


def _walk(model: ChildTreeModel, parent: QModelIndex = QModelIndex()) -> Iterable[QModelIndex]:  # noqa: B008
    """Pre-order over the model's rows (iterative: delegation depth is not capped)."""
    stack = [model.index(r, 0, parent) for r in reversed(range(model.rowCount(parent)))]
    while stack:
        idx = stack.pop()
        yield idx
        stack.extend(model.index(r, 0, idx) for r in reversed(range(model.rowCount(idx))))


# ------------------------------------------------------------------------------------------ adapter
class ChildGraphAdapter(QObject):
    """The only code that reads :class:`ChildTreeModel` for the graph (see the module docstring)."""

    structureChanged = Signal()  # coalesced: rows inserted / removed / moved / reset
    nodesChanged = Signal(object)  # frozenset[str]: keys whose data changed
    elapsedChanged = Signal(object)  # frozenset[str]: keys whose elapsed column ticked (only)

    def __init__(self, model: ChildTreeModel, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self.structureChanged.emit)
        for sig in (model.rowsInserted, model.rowsRemoved, model.rowsMoved):
            sig.connect(lambda *_a: self._timer.start())
        model.modelReset.connect(self._timer.start)
        model.layoutChanged.connect(lambda *_a: self._timer.start())
        model.dataChanged.connect(self._on_data_changed)

    def _on_data_changed(self, tl: QModelIndex, br: QModelIndex, roles: Any = ()) -> None:
        key = tl.data(KeyRole)
        if not key:
            return
        if tl.column() == COL_ELAPSED and br.column() == COL_ELAPSED:
            self.elapsedChanged.emit(frozenset({key}))
            return
        self.nodesChanged.emit(frozenset({key}))

    def key_for(self, index: QModelIndex) -> str:
        return index.siblingAtColumn(0).data(KeyRole) or "" if index.isValid() else ""

    def specs(self, collapsed: AbstractSet[str] = frozenset()) -> list[NodeSpec]:
        """Pre-order specs of every row not hidden under a collapsed node."""
        out: list[NodeSpec] = []
        stack: list[tuple[QModelIndex, str | None]] = []
        root = QModelIndex()
        stack.extend((self.model.index(r, 0, root), None) for r in reversed(range(self.model.rowCount(root))))
        while stack:
            idx, parent = stack.pop()
            key = idx.data(KeyRole)
            group = idx.data(KindRole) == "group"
            out.append(NodeSpec(key, parent, PILL_BREADTH if group else None))
            if key in collapsed:
                continue
            n = self.model.rowCount(idx)
            stack.extend((self.model.index(r, 0, idx), key) for r in reversed(range(n)))
        return out


# ------------------------------------------------------------------------------------------ items
def _small_font(font: QFont, factor: float = 0.86) -> QFont:
    small = QFont(font)
    if small.pointSizeF() > 0:
        small.setPointSizeF(max(7.0, small.pointSizeF() * factor))
    return small


class _ModelNodeItem(GraphNodeItem):
    """Shared plumbing: read the model row for ``key``, cache text, flash ring, collapse badge."""

    PAD = float(SHAPE.space_sm)

    def __init__(
        self, key: str, size: tuple[float, float], *, model: ChildTreeModel, flasher: FlashTracker | None, dark: bool
    ) -> None:
        super().__init__(key, size, dark=dark)
        self.model = model
        self.flasher = flasher
        self.collapsed = False
        self.hidden_count = 0
        self._font = QFont(QGuiApplication.font())
        self._small = _small_font(self._font)
        self._bold_small = QFont(self._small)
        self._bold_small.setBold(True)
        self.status = "stopped"
        self.dot_status = "stopped"
        self.pending: str | None = None
        self.counts: SubtreeCounts | None = None
        self.pulse: PulseClock | None = None  # set by the view: the running border's breath
        self.contract_met = 0
        self.contract_total = 0  # 0 = no criteria: the plain status line
        self.phase = contract_phase(key)
        self.init_fields()
        self.refresh()

    def init_fields(self) -> None:
        """Hook: subclass caches, set before the first :meth:`refresh`."""

    def index(self) -> QModelIndex:
        return self.model.index_for(self.key)

    def refresh(self) -> None:
        """Re-read the row (data changed) and rebuild the cached text; then repaint."""
        self.update()

    def set_collapsed(self, collapsed: bool, hidden: int) -> None:
        if (collapsed, hidden) != (self.collapsed, self.hidden_count):
            self.collapsed, self.hidden_count = collapsed, hidden
            self.refresh()

    def outline_color(self) -> QColor | None:
        if self.flasher is None or not self.flasher.active:
            return None
        return self.flasher.color(self.key, dark=self._dark)

    def colors(self) -> tuple[QColor, QColor, QColor]:
        """The uniform fill, a neutral hairline border, the body text. The status is not the border any
        more (user, 2026-12-24): it is a thin line just above the bottom border (:meth:`status_line_color`)."""
        fill, _status, text = theme.subagent_card_colors(self.dot_status, dark=self._dark)
        return fill, theme.palette(self._dark).hairline(), text

    def status_line_color(self) -> QColor:
        """The node's most current status hue (same colouring rules as before), breathing while running."""
        _fill, hue, _text = theme.subagent_card_colors(self.dot_status, dark=self._dark)
        if self.pulsing and self.pulse is not None and self.pulse.running:
            hue = theme.with_alpha(hue, self.pulse.opacity())
        return hue

    def _status_line_span(self, rect: QRectF) -> tuple[float, float, float]:
        """``(x0, x1, y)`` of the status line: a little above the bottom border, inset past the radius."""
        inset = self.RADIUS + 6.0
        return rect.left() + inset, rect.right() - inset, rect.bottom() - 5.0

    def status_line_rect(self) -> QRectF:
        """The status line's paint extent (round caps included)."""
        x0, x1, y = self._status_line_span(self.frame_rect())
        return QRectF(x0 - _LINE_W, y - _LINE_W, x1 - x0 + 2 * _LINE_W, 2 * _LINE_W)

    def contract_travel(self, now: float | None = None) -> float | None:
        """Where the progress pulse is along the unmet rest (0..1), or None when it does not travel
        (not running, no clock running, or reduced motion: the clock never starts)."""
        if not (self.pulsing and self.pulse is not None and self.pulse.running):
            return None
        t = time.monotonic() if now is None else now
        return (t / CONTRACT_TRAVEL_S + self.phase) % 1.0

    def paint_status_line(self, painter: QPainter, rect: QRectF) -> None:
        """A 3 px status line inside the card, a little above the bottom border, inset past the corner
        radius; with contract criteria, a progress line (see the module doc)."""
        x0, x1, y = self._status_line_span(rect)
        painter.save()
        if self.contract_total <= 0:
            pen = QPen(self.status_line_color(), _LINE_W)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(x0, y), QPointF(x1, y))
            painter.restore()
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        _fill, hue, _text = theme.subagent_card_colors(self.dot_status, dark=self._dark)
        frac = min(1.0, max(0.0, self.contract_met / self.contract_total))
        split = x0 + frac * (x1 - x0)
        pen = QPen(hue, _LINE_W)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        if frac < 1.0:
            pen.setColor(theme.with_alpha(hue, CONTRACT_FAINT))
            painter.setPen(pen)
            painter.drawLine(QPointF(split, y), QPointF(x1, y))
            travel = self.contract_travel()
            if travel is not None:
                rest = x1 - split
                seg = max(CONTRACT_PULSE_MIN_PX, CONTRACT_PULSE_SHARE * rest)
                cx = split - seg / 2 + travel * (rest + seg)
                grad = QLinearGradient(cx - seg / 2, y, cx + seg / 2, y)
                grad.setColorAt(0.0, theme.with_alpha(hue, 0.0))
                grad.setColorAt(0.5, hue)
                grad.setColorAt(1.0, theme.with_alpha(hue, 0.0))
                painter.save()
                painter.setClipRect(QRectF(split, y - _LINE_W, rest + _LINE_W / 2, 2 * _LINE_W))
                painter.setPen(QPen(QBrush(grad), _LINE_W, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
                painter.drawLine(QPointF(cx - seg / 2, y), QPointF(cx + seg / 2, y))
                painter.restore()
        if frac > 0.0:
            pen.setColor(hue)
            painter.setPen(pen)
            painter.drawLine(QPointF(x0, y), QPointF(split, y))
        painter.restore()

    @property
    def pulsing(self) -> bool:
        """True when this node's border breathes (its most current status is running)."""
        return theme.subagent_role(self.dot_status) == "subagent_running"

    def pulse_rect(self) -> QRectF:
        """What a pulse tick repaints: the progress line when there are criteria, else the whole node."""
        return self.status_line_rect() if self.contract_total > 0 else self.boundingRect()

    def badge_text(self) -> str:
        return f"(+{self.hidden_count})" if self.collapsed and self.hidden_count else ""


class ChildCardItem(_ModelNodeItem):
    """A subagent card (216 × 64): title + badge + elapsed / detail; the status is a line above the bottom border."""

    def __init__(
        self, key: str, *, model: ChildTreeModel, flasher: FlashTracker | None = None, dark: bool = False
    ) -> None:
        super().__init__(key, (SUBAGENT_PARAMS.node_w, SUBAGENT_PARAMS.node_h), model=model, flasher=flasher, dark=dark)

    def init_fields(self) -> None:
        self.child: ChildSummary | None = None
        self.title = ""
        self.detail = ""
        self.elapsed = ""
        self.progress: float | None = None
        self._title_line = ""
        self._detail_line = ""
        self._badge = ""
        self.permission = ""  # PermissionRole: a permission request is waiting on this card

    # ------------------------------------------------------------------ data
    def refresh(self) -> None:
        idx = self.index()
        if idx.isValid():
            self.set_child(idx.data(ChildRole), idx)
        super().refresh()

    def set_child(self, summary: ChildSummary | None, idx: QModelIndex | None = None) -> None:
        """Cache everything ``paint()`` needs (elided text included) from the model row."""
        idx = idx if idx is not None else self.index()
        self.child = summary
        if summary is None:
            return
        self.status = summary.status
        self.contract_met, self.contract_total = summary.contract_met, summary.contract_total
        self.pending = idx.data(PendingRole)
        self.permission = idx.data(PermissionRole) or ""
        self.counts = idx.data(AggregateRole)
        # the border: its own status + its subtree, by the pills' / status line's urgency rule
        self.dot_status = urgent_status(self.counts, own=summary.status) if self.counts else summary.status
        self.progress = idx.data(ProgressRole)
        self.title = summary.title
        self.detail = idx.data(DetailRole) or ""
        self.elapsed = idx.siblingAtColumn(COL_ELAPSED).data() or ""
        if self.pending == "stopping":
            self._badge = "Stopping…"
        elif self.pending == "resuming":
            self._badge = "Resuming…"
        elif self.permission:  # waiting on a permission request (permissions.badges)
            self._badge = self.permission
        elif summary.status == "idle":
            self._badge = "Needs you"
        else:
            self._badge = ""
        w = self.size[0] - 2 * self.PAD
        fm, sfm, bfm = QFontMetricsF(self._font), QFontMetricsF(self._small), QFontMetricsF(self._bold_small)
        right = self._elapsed_width() + (bfm.horizontalAdvance(self._badge) + 2 * SHAPE.space_sm if self._badge else 0)
        self._title_line = fm.elidedText(self.title, Qt.TextElideMode.ElideRight, max(10.0, w - right - SHAPE.space_xs))
        badge = self.badge_text()
        detail_w = w - (bfm.horizontalAdvance(badge) + SHAPE.space_xs if badge else 0)
        self._detail_line = sfm.elidedText(self.detail, Qt.TextElideMode.ElideRight, max(10.0, detail_w))

    def _elapsed_width(self) -> float:
        """A stable width ("00m 00s") while the child is active, so the title does not re-elide every
        second; a finished child reserves only its final text."""
        fm = QFontMetricsF(self._small)
        if self.status in ACTIVE_STATUSES:
            return fm.horizontalAdvance("00m 00s") + SHAPE.space_xs
        return fm.horizontalAdvance(self.elapsed) + SHAPE.space_xs if self.elapsed else 0.0

    def elapsed_rect(self) -> QRectF:
        w = self._elapsed_width()
        h = QFontMetricsF(self._font).height()
        return QRectF(self.size[0] - self.PAD - w, self.PAD - 1, w, h + 2)

    def tick_elapsed(self) -> None:
        """The model's 1 s tick: refresh the elapsed text and repaint only its rect."""
        idx = self.index()
        text = idx.siblingAtColumn(COL_ELAPSED).data() if idx.isValid() else ""
        if text != self.elapsed:
            self.elapsed = text or ""
            self.update(self.elapsed_rect())

    def needs_you(self) -> bool:
        return bool(self.permission) or self.status == "idle" or self.dot_status == "idle"

    # ------------------------------------------------------------------ paint
    def paint_overview(self, painter: QPainter, rect: QRectF) -> None:
        hue = (
            theme.accent_color(dark=self._dark)
            if self.selected
            else theme.subagent_color(self.dot_status, dark=self._dark)
        )
        self.overview_box(painter, rect, hue)
        if self.needs_you():
            pip = SHAPE.space_xs * 3  # big enough to survive overview zoom
            painter.setBrush(theme.status_color("idle", dark=self._dark))
            painter.drawEllipse(QRectF(rect.right() - pip * 1.5, rect.top() + pip / 2, pip, pip))

    def paint_content(self, painter: QPainter, rect: QRectF) -> None:
        self.paint_status_line(painter, rect)
        _fill, _border, text = self.colors()
        t = theme.palette(self._dark)
        pad = self.PAD
        fm = QFontMetricsF(self._font)
        line_h = fm.height()
        x0 = pad
        # line 1: title · badge · elapsed
        el = self.elapsed_rect()
        painter.setFont(self._small)
        painter.setPen(QColor(t.muted))
        painter.drawText(
            el.adjusted(0, 0, 0, 0), int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), self.elapsed
        )
        right = el.left()
        if self._badge:
            bfm = QFontMetricsF(self._bold_small)
            bw = bfm.horizontalAdvance(self._badge) + 2 * SHAPE.space_sm - SHAPE.space_xs
            bh = bfm.height() + 2
            brect = QRectF(right - bw - SHAPE.space_xs, pad + (line_h - bh) / 2, bw, bh)
            role = (
                "idle"
                if self._badge in ("Needs you", self.permission)
                else ("failed" if self.pending == "stopping" else "running")
            )
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.with_alpha(theme.subagent_color(role, dark=self._dark), 0.18))
            painter.drawRoundedRect(brect, bh / 2, bh / 2)
            painter.setFont(self._bold_small)
            painter.setPen(theme.subagent_text_color(role, dark=self._dark))
            painter.drawText(brect, int(Qt.AlignmentFlag.AlignCenter), self._badge)
            painter.restore()
        painter.setFont(self._font)
        painter.setPen(text)
        painter.drawText(
            QRectF(x0, pad, rect.width() - x0 - pad, line_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            self._title_line,
        )
        # line 2: muted detail (+ the collapsed badge)
        sfm = QFontMetricsF(self._small)
        y2 = pad + line_h + 1
        painter.setFont(self._small)
        painter.setPen(QColor(t.muted))
        painter.drawText(
            QRectF(x0, y2, rect.width() - x0 - pad, sfm.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            self._detail_line,
        )
        badge = self.badge_text()
        if badge:
            paint_badge(painter, QPointF(rect.width() - pad, y2), badge, QColor(t.muted), font=self._bold_small)


class FanoutPillItem(_ModelNodeItem):
    """A fan-out group (216 × 28, fully rounded): bold "Fan-out · n" + the aggregate."""

    def __init__(
        self, key: str, *, model: ChildTreeModel, flasher: FlashTracker | None = None, dark: bool = False
    ) -> None:
        super().__init__(key, (SUBAGENT_PARAMS.node_w, PILL_BREADTH), model=model, flasher=flasher, dark=dark)

    def init_fields(self) -> None:
        self.label = ""
        self.aggregate = ""
        self._label_line = ""
        self._agg_line = ""

    @property
    def RADIUS(self) -> float:  # type: ignore[override]  # noqa: N802 - fully round
        return self.size[1] / 2.0

    def refresh(self) -> None:
        idx = self.index()
        if idx.isValid():
            members = self.model.rowCount(idx)
            self.label = f"Fan-out · {members}"
            met = total = 0
            for row in range(members):
                member = self.model.index(row, 0, idx).data(ChildRole)
                if isinstance(member, ChildSummary) and member.contract_total > 0:
                    met, total = met + member.contract_met, total + member.contract_total
            self.contract_met, self.contract_total = met, total
            self.counts = idx.data(AggregateRole)
            self.aggregate = self.counts.text() if self.counts else ""
            # the pill (border, overview box) shows its most CURRENT member state, calm when all done
            self.dot_status = urgent_status(self.counts) or idx.data(DotStatusRole) or "completed"
            self.status = self.dot_status
            bfm, sfm = QFontMetricsF(self._bold_small), QFontMetricsF(self._small)
            w = self.size[0] - 2 * self.RADIUS
            badge = self.badge_text()
            self._label_line = self.label
            lw = bfm.horizontalAdvance(self.label) + SHAPE.space_sm
            agg_w = w - lw - (bfm.horizontalAdvance(badge) + SHAPE.space_xs if badge else 0)
            self._agg_line = sfm.elidedText(self.aggregate, Qt.TextElideMode.ElideRight, max(10.0, agg_w))
        super().refresh()

    def paint_overview(self, painter: QPainter, rect: QRectF) -> None:
        hue = (
            theme.accent_color(dark=self._dark)
            if self.selected
            else theme.subagent_color(self.dot_status, dark=self._dark)
        )
        self.overview_box(painter, rect, hue)

    def paint_content(self, painter: QPainter, rect: QRectF) -> None:
        self.paint_status_line(painter, rect)
        t = theme.palette(self._dark)
        x = self.RADIUS
        bfm = QFontMetricsF(self._bold_small)
        painter.setFont(self._bold_small)
        painter.setPen(QColor(t.text))
        painter.drawText(
            QRectF(x, 0, rect.width() - 2 * x, rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            self._label_line,
        )
        x += bfm.horizontalAdvance(self.label) + SHAPE.space_sm
        painter.setFont(self._small)
        painter.setPen(QColor(t.muted))
        painter.drawText(
            QRectF(x, 0, rect.width() - x - self.RADIUS, rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            self._agg_line,
        )
        badge = self.badge_text()
        if badge:
            top = (rect.height() - bfm.height()) / 2
            paint_badge(
                painter, QPointF(rect.width() - self.RADIUS, top), badge, QColor(t.muted), font=self._bold_small
            )


# ------------------------------------------------------------------------------------------ hover card
class ChildHoverCard(GraphHoverCard):
    """Hover popup of a subagent card: the facts the card has no room for.

    Content-sized and never scrolling (:class:`GraphHoverCard`): the free-text fields (title, last
    message, error) are cut to a few lines each, ending in an ellipsis; the transcript has the rest."""

    MAX_FIELD_H = 72  # px per free-text field (about four lines)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, orientation=Orientation.LEFT_RIGHT)
        self.setObjectName("ChildHoverCard")
        self.body = QLabel()
        self.body.setTextFormat(Qt.TextFormat.RichText)
        self.body.setWordWrap(True)
        self.footer = QLabel()
        self.footer.setTextFormat(Qt.TextFormat.RichText)
        self.footer.setWordWrap(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SHAPE.space_md, SHAPE.space_sm, SHAPE.space_md, SHAPE.space_sm)
        lay.setSpacing(SHAPE.space_xs)
        lay.addWidget(self.body)
        lay.addWidget(self.footer)
        self.setFixedWidth(self.MIN_W)

    @staticmethod
    def _esc(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def set_child(self, summary: ChildSummary, counts: SubtreeCounts | None = None, *, elapsed: str = "") -> None:
        t = theme.palette()
        self.key = summary.id
        self.footer.setText(
            f"<span style='color:{t.muted}'><i>Click to open the transcript · right-click to stop</i></span>"
        )
        self.body.setText(self._child_html(summary, counts, elapsed, None))
        width = self.fit_width(self.body, self.footer)
        self.body.setText(self._child_html(summary, counts, elapsed, width))
        theme.fill_surface(self, role="tooltip")
        self.adjustSize()

    def _child_html(self, summary: ChildSummary, counts: SubtreeCounts | None, elapsed: str, width: int | None) -> str:
        """The body; with ``width`` the free-text fields are wrapped and cut to ``MAX_FIELD_H``."""
        t = theme.palette()
        esc = self._esc
        font = self.body.font()

        def cut(text: str, *, bold: bool = False, italic: bool = False) -> str:
            if width is None:
                return esc(text)
            f = QFont(font)
            f.setBold(bold)
            f.setItalic(italic)
            return esc(wrap_to_height(text, f, width, self.MAX_FIELD_H)[0]).replace("\n", "<br>")

        status = theme.subagent_text_color(summary.status)
        lines = [f"<b>{cut(summary.title, bold=True)}</b>"]
        meta = [f"<span style='color:{status.name()}'>{esc(STATUS_LABELS.get(summary.status, summary.status))}</span>"]
        if summary.persona:
            meta.append(esc(summary.persona))
        lines.append(" · ".join(meta))
        if summary.current_tool:
            lines.append(f"Last tool: {esc(summary.current_tool)}")
        uses = f"{summary.iterations_used}" + (f" / {summary.iterations_max}" if summary.iterations_max else "")
        lines.append(f"Tool uses: {uses}")
        tokens = next(
            (
                getattr(summary, a)
                for a in ("tokens", "tokens_used", "total_tokens")
                if isinstance(getattr(summary, a, None), int)
            ),
            None,
        )
        if tokens:
            lines.append(f"Tokens: {tokens:,}")
        lines.append(f"Cost: {format_cost(summary.cost_usd)}" + (f" · {esc(elapsed)}" if elapsed else ""))
        if counts is not None and counts.total:
            lines.append(f"Below: {esc(counts.text())}")
        if summary.last_message_preview:
            lines.append(f"<i>{cut(summary.last_message_preview, italic=True)}</i>")
        if summary.error:
            err = theme.subagent_text_color("failed")
            lines.append(f"<span style='color:{err.name()}'>{cut('Error: ' + summary.error)}</span>")
        lines.append(f"<span style='color:{t.muted}'><small>{esc(summary.id)}</small></span>")
        return "<br>".join(lines)

    def set_group(self, key: str, fanout_id: str, members: int, counts: SubtreeCounts | None) -> None:
        t = theme.palette()
        self.key = key
        agg = counts.text() if counts is not None else ""
        self.body.setText(
            f"<b>Fan-out · {members}</b> <span style='color:{t.muted}'>{self._esc(fanout_id)}</span><br>{self._esc(agg)}"
        )
        self.footer.setText(
            f"<span style='color:{t.muted}'><i>Click to collapse or expand · right-click to stop the fan-out</i></span>"
        )
        self.fit_width(self.body, self.footer)
        theme.fill_surface(self, role="tooltip")
        self.adjustSize()


# ------------------------------------------------------------------------------------------ view
class SubagentsGraphView(GraphView):
    """The shared graph view for ONE host session's delegation tree, growing to the right."""

    def __init__(
        self, model: ChildTreeModel, flasher: FlashTracker | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(
            SUBAGENT_PARAMS,
            item_factory=self._make_node_item,
            index_method=QGraphicsScene.ItemIndexMethod.NoIndex,  # items move while animating
            parent=parent,
        )
        self.setObjectName("subagentsGraph")
        self.setAccessibleName("Subagents graph")
        self.model = model
        self.flasher = flasher
        self.backdrop: Any = None  # delegation.backdrop.SubagentsBackdrop, set by the panel
        # The backdrop is painted in VIEWPORT coordinates behind the scene, so a partial (smart) update
        # while a collapse / expand animates (items slide, the scene rect and its alignment shift) left
        # stale pixels until the next full repaint. Repaint the whole viewport every time.
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.adapter = ChildGraphAdapter(model, self)
        self.collapsed: set[str] = set()
        self._user_expanded: set[str] = set()  # a user expand beats auto-collapse
        # the running borders' breath: ticks only while a running node is on screen (and motion is allowed)
        self.pulse = PulseClock(self)
        self.pulse.tick.connect(self._pulse_tick)
        self._pulsing: set[str] = set()
        self._pulse_sync = QTimer(self)  # coalesces "is a running dot on screen?" to once per turn
        self._pulse_sync.setSingleShot(True)
        self._pulse_sync.setInterval(0)
        self._pulse_sync.timeout.connect(self._sync_pulse)
        # auto-focus (module docstring): the last child whose status changed, and whether the next
        # start view may animate (a live change) or must jump (a resize, the first layout)
        self._last_changed = ""
        self._focus_animate = False
        self._focus_animate_next = True  # follow_current's choice for the coming refocus
        self._refocus_timer = QTimer(self)
        self._refocus_timer.setSingleShot(True)
        self._refocus_timer.setInterval(0)
        self._refocus_timer.timeout.connect(self._refocus)
        self.adapter.structureChanged.connect(self.relayout)
        self.adapter.nodesChanged.connect(self._on_nodes_changed)
        self.adapter.elapsedChanged.connect(self._on_elapsed)
        model.modelReset.connect(self._on_reset)
        if flasher is not None:
            flasher.updated.connect(self.update_nodes)
        self.relayout(animate=False)

    # ------------------------------------------------------------------ items
    def _make_node_item(self, key: str) -> GraphNodeItem:
        kind = self.model.index_for(key).data(KindRole)
        cls = FanoutPillItem if kind == "group" else ChildCardItem
        item = cls(key, model=self.model, flasher=self.flasher, dark=self._dark)
        item.pulse = self.pulse
        return item

    def card(self, key: str) -> GraphNodeItem | None:
        return self.items_by_id.get(key)

    # ------------------------------------------------------------------ structure
    def relayout(self, *, animate: bool | None = None) -> None:
        self.collapsed &= {k for k in self.collapsed if self.model.index_for(k).isValid()}
        self._auto_collapse()
        specs = self.adapter.specs(self.collapsed)
        if any(sp.key not in self.items_by_id and self._is_current(sp.key) for sp in specs):
            self._untouched = True  # a child started: follow it again, even after a manual pan
        # ease only from a view already showing something (a first layout lands at once)
        self._focus_animate = bool(self.items_by_id) and (animations_enabled() if animate is None else animate)
        try:
            self.apply(specs, animate=animate)
        finally:
            self._focus_animate = False
        self._sync_collapse_marks()
        self._pulsing = {k for k, it in self.items_by_id.items() if isinstance(it, _ModelNodeItem) and it.pulsing}
        self._pulse_sync.start()

    def _sync_collapse_marks(self) -> None:
        for key, item in self.items_by_id.items():
            if isinstance(item, _ModelNodeItem):
                hidden = len(self.model.descendants(key)) + self._hidden_groups(key) if key in self.collapsed else 0
                item.set_collapsed(key in self.collapsed, hidden)

    def _hidden_groups(self, key: str) -> int:
        """Fan-out pills below ``key`` (they are nodes too, but not children)."""
        idx = self.model.index_for(key)
        return sum(1 for i in _walk(self.model, idx) if i.data(KindRole) == "group") if idx.isValid() else 0

    def _on_reset(self) -> None:
        self.collapsed.clear()
        self._user_expanded.clear()
        self._last_changed = ""
        self._pulsing.clear()
        self._untouched = True  # another session: start from its current work

    def _on_nodes_changed(self, keys: frozenset[str]) -> None:
        refocus = False
        for key in keys:
            item = self.items_by_id.get(key)
            if isinstance(item, _ModelNodeItem):
                before = item.status
                item.refresh()
                if item.pulsing:
                    self._pulsing.add(key)
                else:
                    self._pulsing.discard(key)
                if isinstance(item, ChildCardItem) and item.status != before:
                    self._last_changed = key
                    was, now = before in _CURRENT, item.status in _CURRENT
                    if now and not was:
                        self._untouched = True  # a child started: follow it again
                    refocus = refocus or was != now
        groups = [k for k in keys if k.startswith("fanout:")]
        if groups and self._auto_collapse(groups):
            self.relayout()
        elif refocus and self._untouched:
            self._refocus_timer.start()
        if not self.pulse.running:
            self._pulse_sync.start()

    def _on_elapsed(self, keys: frozenset[str]) -> None:
        for key in keys:
            item = self.items_by_id.get(key)
            if isinstance(item, ChildCardItem):
                item.tick_elapsed()

    def _auto_collapse(self, keys: Iterable[str] | None = None) -> bool:
        """Collapse finished fan-outs of more than AUTO_COLLAPSE_DONE_AT members (unless the user
        expanded them). True when something new collapsed."""
        if keys is None:
            keys = [i.data(KeyRole) for i in _walk(self.model) if i.data(KindRole) == "group"]
        changed = False
        for key in keys:
            if key in self.collapsed or key in self._user_expanded:
                continue
            idx = self.model.index_for(key)
            if not idx.isValid():
                continue
            members = self.model.group_children(idx)
            if len(members) > AUTO_COLLAPSE_DONE_AT and all(m.status in _TERMINAL for m in members):
                self.collapsed.add(key)
                changed = True
        return changed

    # ------------------------------------------------------------------ auto-focus
    def _is_current(self, key: str) -> bool:
        idx = self.model.index_for(key)
        child = idx.data(ChildRole) if idx.isValid() else None
        return child is not None and child.status in _CURRENT

    def focus_keys(self) -> list[str]:
        """What the auto-focus frames: every shown CURRENT child (running / launching / waiting) and
        the fan-out pills holding them; else the most recently changed child; else nothing."""
        current = [k for k, it in self.items_by_id.items() if isinstance(it, ChildCardItem) and it.status in _CURRENT]
        if current:
            parents = self.layout_result.parent
            groups = {p for k in current if (p := parents.get(k)) and p.startswith("fanout:")}
            return current + sorted(groups)
        if self._last_changed in self.items_by_id:
            return [self._last_changed]
        latest, when = "", -1.0
        for k, it in self.items_by_id.items():
            child = it.child if isinstance(it, ChildCardItem) else None
            if child is not None and (t := child.finished_at or child.started_at or 0.0) > when:
                latest, when = k, t
        return [latest] if latest else []

    def focus_rect(self) -> QRectF | None:
        """The scene bounding box of :meth:`focus_keys` (layout targets, not mid-animation positions)."""
        lay = self.layout_result
        rect: QRectF | None = None
        for key in self.focus_keys():
            if key not in lay.positions:
                continue
            (x, y), (w, h) = lay.positions[key], lay.sizes[key]
            r = QRectF(x, y, w, h)
            rect = r if rect is None else rect.united(r)
        return rect

    def show_start(self) -> None:
        """The start view (``GraphView.show_start``) when it already shows all of :meth:`focus_rect`;
        else the current work framed (``GraphView.focus_target``). A live change eases there from the
        view on screen; a resize or the first layout jumps."""
        self.stop_focus()
        animate = self._focus_animate and animations_enabled() and self.isVisible()
        before = self.anchor_state() if animate else None
        super().show_start()
        rect = self.focus_rect()
        settle = None
        if rect is not None and not self.rect_in_view(rect):
            zoom, centre = self.focus_target(rect)
        elif before is not None:  # back to the start view: snap to it exactly once there
            zoom, centre = self.zoom(), self.view_centre()
            settle = super().show_start
        else:
            return
        if before is not None:
            self.restore_anchor(before)
            if abs(self.zoom() - zoom) < 1e-3 and (self.view_centre() - centre).manhattanLength() < 1.0:
                self.move_view_to(zoom, centre)  # already there (to the pixel): settle without motion
                return
        self.move_view_to(zoom, centre, animate=before is not None, settle=settle)

    def follow_current(self, *, animate: bool = True) -> None:
        """Re-arm the auto-focus (refresh / Fit-like intent) and frame the current work on the next
        event-loop turn (after a pending relayout)."""
        self._untouched = True
        self._focus_animate_next = animate
        self._refocus_timer.start()

    def _refocus(self) -> None:
        if not self._untouched or not self.items_by_id:
            return
        self._focus_animate = self._focus_animate_next and animations_enabled()
        self._focus_animate_next = True
        try:
            self.show_start()
        finally:
            self._focus_animate = False

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if self._untouched and self.items_by_id:
            self.follow_current(animate=False)  # the tab just opened: land on the current work
        self._sync_pulse()

    def hideEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().hideEvent(event)
        self.stop_focus()
        self.pulse.want(False)

    # ------------------------------------------------------------------ running borders' breath
    def _visible_pulsing(self) -> Iterable[_ModelNodeItem]:
        if not self._pulsing or not self.isVisible():
            return
        view = self.mapToScene(self.viewport().rect()).boundingRect()
        for key in self._pulsing:
            item = self.items_by_id.get(key)
            if isinstance(item, _ModelNodeItem) and view.intersects(item.sceneBoundingRect()):
                yield item

    def _sync_pulse(self) -> None:
        self.pulse.want(next(iter(self._visible_pulsing()), None) is not None)

    def _pulse_tick(self) -> None:
        items = list(self._visible_pulsing())
        if not items:
            self.pulse.want(False)  # resumes when a running node scrolls back into view
            for item in self.items_by_id.values():  # (a static border again)
                if isinstance(item, _ModelNodeItem) and item.pulsing:
                    item.update()
            return
        for item in items:
            item.update(item.pulse_rect())

    # ------------------------------------------------------------------ backdrop (the animated S)
    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802 - Qt override
        """The pane fill, then the backdrop in VIEWPORT coordinates (it never pans or zooms)."""
        super().drawBackground(painter, rect)
        backdrop = getattr(self, "backdrop", None)  # (a paint can come before __init__ finishes)
        if backdrop is None:
            return
        painter.save()
        try:
            painter.resetTransform()
            backdrop.paint(painter, self.viewport().rect())
        finally:
            painter.restore()

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802 - Qt override
        super().scrollContentsBy(dx, dy)
        if getattr(self, "backdrop", None) is not None:
            self.viewport().update()  # a blit would carry the fixed backdrop along with the scene

    def _scrolled(self, value: int) -> None:
        super()._scrolled(value)
        if getattr(self, "_pulsing", None):  # (scroll bars can move before __init__ finishes)
            self._pulse_sync.start()

    # ------------------------------------------------------------------ collapse API
    def has_children(self, key: str) -> bool:
        idx = self.model.index_for(key)
        return idx.isValid() and self.model.rowCount(idx) > 0

    def toggle_collapsed(self, key: str) -> None:
        if key in self.collapsed:
            self.collapsed.discard(key)
            self._user_expanded.add(key)
        elif self.has_children(key):
            self.collapsed.add(key)
            self._user_expanded.discard(key)
        else:
            return
        self.relayout()

    def set_collapsed(self, key: str, collapsed: bool) -> None:
        if (key in self.collapsed) != collapsed:
            self.toggle_collapsed(key)

    def expand_all(self) -> None:
        """Everything open; an explicit expand sticks (auto-collapse leaves those alone). No relayout
        when nothing was collapsed (a first snapshot lays out once)."""
        if self.collapsed:
            self._user_expanded |= self.collapsed
            self.collapsed.clear()
            self.relayout()

    def collapse_all(self) -> None:
        self.collapsed = {i.data(KeyRole) for i in _walk(self.model) if self.model.rowCount(i) > 0}
        self._user_expanded.clear()
        self.relayout()

    def expand_ancestors(self, key: str) -> None:
        """Open every ancestor of ``key`` so it is drawn (a node that starts running)."""
        idx = self.model.index_for(key).parent()
        changed = False
        while idx.isValid():
            k = idx.data(KeyRole)
            if k in self.collapsed:
                self.collapsed.discard(k)
                self._user_expanded.add(k)
                changed = True
            idx = idx.parent()
        if changed:
            self.relayout()

    def expand_for_navigation(self, key: str) -> bool:
        if key in self.collapsed:
            self.toggle_collapsed(key)
            return True
        return False

    # ------------------------------------------------------------------ text
    def accessible_text(self, key: str) -> str:
        idx = self.model.index_for(key)
        if not idx.isValid():
            return key
        if idx.data(KindRole) == "group":
            counts = idx.data(AggregateRole)
            return f"Fan-out of {self.model.rowCount(idx)}" + (
                f", {counts.done} of {counts.total} done" if counts and counts.total else ""
            )
        child = idx.data(ChildRole)
        status = STATUS_LABELS.get(child.status, child.status)
        counts = idx.data(AggregateRole)
        tail = f", {counts.done} of {counts.total} done" if counts is not None and counts.total else ""
        return f"{child.title}, {status}{tail}"
