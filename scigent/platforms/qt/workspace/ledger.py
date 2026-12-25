"""The ``ledger`` panel: the session ledger as a DOWNWARD graph (goals on top, children below).

Every session has a ledger (``state/SESSION_LEDGER.md``): nodes with a parent pointer, a kind, a
status, a title + detail, provenance and a source anchor. This panel draws ``core.get_ledger(sid)``
in the shared graph widget (``scigent.platforms.qt.graph``: :class:`LedgerGraphView` is a
``GraphView`` with :data:`LEDGER_PARAMS`, TOP_DOWN):

* What it holds (ledger v2): ideas explored, questions and contracts. Only GRAPH-VISIBLE nodes are drawn
  (``Ledger.graph_visible``): legacy tool / delegation nodes, verdicts (a dot on their criterion) and
  top-level artifacts stay out of the graph.
* Folding (LEDGER_ONLY.md 4.3): the graph draws the FOLDED TOP LEVEL only (``Ledger.top_level``). A
  fold ``group`` node stands for a run of older steps (its members and their subtrees stay hidden);
  it shows its deterministic title and a ``(+n)`` badge. Left-click opens it in the node window,
  whose "Folded steps" list is the ordered member sequence. A closed contract ``unit`` is collapsed the
  same way (its contract points at it via ``folded_into``): drawn as the same stack card, kind label
  ``CONTRACT · closed``, no badge; left-click opens the node window, which hosts the unit's subgraph in
  :class:`~scigent.platforms.qt.workspace.ledger_unit_view.LedgerUnitView` (this graph widget again).
* Verdicts: a ``criterion``, ``contract`` or ``unit`` node carries a right-aligned dot on its kind line
  (``theme.ledger_verdict_dot_color``: met / unmet / unknown / pending). No dashed borders anywhere:
  a superseded node is muted and struck out.
* Layout (:func:`layout_ledger`, pure; a wrapper over ``graph.layout.layout_tree``): a tidy layered tree, roots side by side in seq order, each
  parent centred over its children. A parent with many LEAF children (tool results, artifacts) stacks
  them in a small grid under it (even when some siblings have children of their own), and rows of
  sibling subtrees or roots wrap, so a busy ledger grows down rather than into a very wide strip.
  Below a small zoom nodes are drawn as plain coloured boxes (level of detail), so "Fit" stays a
  legible overview.
  Superseded nodes are hidden unless "Show superseded" is on; their children re-attach to the nearest
  shown ancestor.
* Colours: ``theme.ledger_node_colors(kind, status)`` — the only colour source.
* Mouse model (user decision): HOVER = quick popup (:class:`LedgerHoverCard`: content-sized detail,
  never scrolling, provenance, created / updated); LEFT-click = the node as a chat-pane tab (a new
  window when the panel is used on its own: ``workspace.ledger_node_window.open_ledger_node``); RIGHT-click = context menu
  (``workspace.ledger_actions.build_ledger_node_menu``: Fork from here / Ask about this / Jump to turn).
  Both builders belong to the qt-window-core workstream; this panel emits :attr:`LedgerPanel.nodeOpenRequested`
  / :attr:`LedgerPanel.nodeMenuRequested` and then calls them. Drag pans, Ctrl+wheel (or the toolbar,
  or ``+`` / ``-`` / ``0``) zooms.
* Export: the toolbar's "Export…" button runs the shared "Export Share…" handler
  (``share_export.export_share_for``): a static HTML file of the transcript + ledger tree.
* Live: reloads (debounced) on ``workspaceChanged(sid, "ledger")``; an unchanged revision is not
  redrawn; zoom and scroll position survive a refresh.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt.contracts import CoreFacade
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.graph.hover import (
    HOVER_DELAY_MS,
    HOVER_HIDE_GRACE_MS,
    GraphHoverCard,
    HoverController,
    wrap_to_height,
)
from scigent.platforms.qt.graph.items import LOD_TEXT_MIN, GraphNodeItem, edge_path, paint_badge, paint_card_frame
from scigent.platforms.qt.graph.layout import GraphLayout, LayoutParams, NodeSpec, Orientation, layout_tree
from scigent.platforms.qt.graph.view import GraphView
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.share_export import export_share_for
from scigent.platforms.qt.workspace._common import EmptyState, SessionPanel, error_text, human_time, icon_tool
from scigent.state.session_ledger import fold_display_order

if TYPE_CHECKING:  # the pinned Qt types (contracts.Ledger / contracts.LedgerNode, qt-window-core)
    from scigent.platforms.qt.contracts import Ledger, LedgerNode

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------------------ geometry
BOX_W = 208.0
BOX_H = 58.0
H_GAP = 20.0
V_GAP = 36.0
ROOT_GAP = 40.0
#: A parent whose children are all leaves and number at least this many stacks them in a grid.
GRID_MIN_CHILDREN = 5
GRID_COLS = 3
#: A row of sibling subtrees (or of roots) wider than this wraps onto further rows, so a busy ledger
#: grows DOWN instead of into a strip dozens of drawer-widths wide (about 3x the default drawer).
ROW_WRAP_W = 1400.0
ROOT_WRAP_W = 1600.0
MIN_ZOOM, MAX_ZOOM = GraphView.MIN_ZOOM, GraphView.MAX_ZOOM

#: The ledger's layout preset: TOP_DOWN, grid and wrap on, parents centred (== the constants above).
LEDGER_PARAMS = LayoutParams(
    orientation=Orientation.TOP_DOWN,
    node_w=BOX_W,
    node_h=BOX_H,
    sibling_gap=H_GAP,
    level_gap=V_GAP,
    root_gap=ROOT_GAP,
    grid_min_children=GRID_MIN_CHILDREN,
    grid_cols=GRID_COLS,
    row_wrap=ROW_WRAP_W,
    root_wrap=ROOT_WRAP_W,
    parent_align="center",
)


def _folded_away(node: Any, by_id: dict[str, Any]) -> bool:
    """True when ``node`` or a structural ancestor is folded into a (known) group: it is not part of
    the top level (``state.session_ledger.top_level_nodes``)."""
    current = node
    hops = 0
    while current is not None and hops <= 64:
        group = getattr(current, "folded_into", None)
        if group is not None and group in by_id:
            return True
        parent = current.parent_id
        current = by_id.get(parent) if parent is not None else None
        hops += 1
    return False


def _top_level_order(nodes: Sequence[Any]) -> list[Any]:
    """``nodes`` (seq order) with every fold group moved to its FIRST MEMBER's position; the rule's
    one home is ``state.session_ledger.fold_display_order`` (the share export uses it too)."""
    return fold_display_order(nodes)


#: Kinds drawn collapsed (members reached via ``folded_into``): the data of
#: ``contracts.COLLAPSED_LEDGER_KINDS``; the panel asks ``Ledger.is_collapsed`` when it has one.
COLLAPSED_KINDS = ("group", "unit")
#: Kinds that carry a verdict dot (``LedgerNode.verdict``).
VERDICT_KINDS = ("criterion", "contract", "unit")

#: ``Ledger.graph_visible`` (or None: every node is visible).
Visible = Callable[[Any], bool] | None


def graph_visibility(ledger: Any) -> Visible:
    """The ledger's graph-visibility predicate (``Ledger.graph_visible``), or None for a ledger
    without one (every node visible)."""
    visible = getattr(ledger, "graph_visible", None)
    return visible if callable(visible) else None


def shown_nodes(
    nodes: Sequence[Any], *, show_superseded: bool, visible: Visible = None
) -> tuple[list[Any], dict[str, str | None], int]:
    """The nodes to draw — the graph-visible, folded TOP LEVEL, in seq order — and each one's
    EFFECTIVE parent (nearest shown ancestor). ``visible`` is ``Ledger.graph_visible`` (None = all).
    The count is of superseded nodes left out (folded ones are not counted: they are drawn as their
    group or unit)."""
    by_id = {n.node_id: n for n in nodes}
    top = [n for n in _top_level_order(nodes) if not _folded_away(n, by_id) and (visible is None or bool(visible(n)))]
    shown = [n for n in top if show_superseded or n.status != "superseded"]
    shown_ids = {n.node_id for n in shown}
    parent: dict[str, str | None] = {}
    for n in shown:
        p = n.parent_id
        seen: set[str] = set()
        while p is not None and p not in shown_ids:
            if p in seen or p not in by_id:  # unknown (truncated view) or a cycle: treat as a root
                p = None
                break
            seen.add(p)
            p = by_id[p].parent_id
        parent[n.node_id] = p
    return shown, parent, len(top) - len(shown)


def ledger_specs(shown: Sequence[Any], parent: dict[str, str | None]) -> list[NodeSpec]:
    """The shared layout's input for the shown nodes (seq order; standard node extent)."""
    return [NodeSpec(n.node_id, parent[n.node_id]) for n in shown]


def layout_ledger(nodes: Sequence[Any], *, show_superseded: bool = False, visible: Visible = None) -> GraphLayout:
    """Lay ``nodes`` (anything with ``node_id`` / ``parent_id`` / ``status``, in seq order) out top-down.

    A thin wrapper over the shared :func:`~scigent.platforms.qt.graph.layout.layout_tree` with
    :data:`LEDGER_PARAMS`: each parent's LEAF children (when there are at least
    :data:`GRID_MIN_CHILDREN`) stack into one grid block; blocks flow left to right and wrap past
    :data:`ROW_WRAP_W` (roots past :data:`ROOT_WRAP_W`), so neither a goal with hundreds of leaves nor a
    ledger with many goals becomes an unreadably wide strip. ``hidden`` counts superseded nodes left out.
    ``visible`` is ``Ledger.graph_visible`` (None = every node).
    """
    shown, parent, hidden = shown_nodes(nodes, show_superseded=show_superseded, visible=visible)
    lay = layout_tree(ledger_specs(shown, parent), LEDGER_PARAMS)
    lay.hidden = hidden
    return lay


# ------------------------------------------------------------------------------------------ text
def _pretty(word: str | None) -> str:
    return (word or "").replace("_", " ")


def provenance_text(node: Any) -> str:
    """``tool · tool_audit:42 · turn 3 · message 118`` — where the node came from and what it anchors to."""
    parts = [_pretty(node.source_kind) or "unknown"]
    if node.source_ref:
        parts.append(node.source_ref)
    if node.turn_id is not None:
        parts.append(f"turn {node.turn_id}")
    if node.message_id is not None:
        parts.append(f"message {node.message_id}")
    if getattr(node, "message_uuid", None):
        parts.append(f"cli {node.message_uuid[:8]}")
    return " · ".join(parts)


def _wrap_two_lines(text: str, fm: QFontMetricsF, width: float) -> list[str]:
    words = " ".join((text or "").split()).split(" ")
    lines: list[str] = []
    cur = ""
    for i, w in enumerate(words):
        trial = f"{cur} {w}".strip()
        if fm.horizontalAdvance(trial) <= width or not cur:
            cur = trial
            continue
        lines.append(cur)
        if len(lines) == 1:
            cur = w
            continue
        cur = ""
        rest = " ".join(words[i:])
        lines[-1] = fm.elidedText(f"{lines[-1]} {rest}", Qt.TextElideMode.ElideRight, width)
        return lines
    if cur:
        lines.append(cur)
    if len(lines) > 2:
        lines = [lines[0], fm.elidedText(" ".join(lines[1:]), Qt.TextElideMode.ElideRight, width)]
    return [fm.elidedText(line, Qt.TextElideMode.ElideRight, width) for line in lines]


# ------------------------------------------------------------------------------------------ items
#: A fold group is drawn as a small stack of cards: the back card is offset by this much.
STACK_OFFSET = 4.0


#: The verdict dot on a criterion / contract / unit node's kind line (diameter, px).
VERDICT_DOT = 8.0


def group_badge(count: int) -> str:
    """The count badge of a fold group box: ``(+n)``."""
    return f"(+{count})"


def kind_label(node: Any) -> str:
    """The node's KIND line word: ``FOLDED STEPS`` (group), ``CONTRACT · closed`` (unit), else the kind
    in capitals (``SUB RESULT``)."""
    if node.kind == "group":
        return "FOLDED STEPS"
    if node.kind == "unit":
        return "CONTRACT · closed"
    return _pretty(node.kind).upper()


#: How a tally state reads in words (``pending`` = no verdict yet).
_TALLY_WORDS = ("met", "unmet", "unknown", "open")


def unit_tally_text(tally: Sequence[int] | None) -> str:
    """``2 met · 1 unmet · 1 open`` for a ``(met, unmet, unknown, pending)`` tally (``Ledger.unit_tally``);
    zero counts are left out; no criteria at all reads ``No criteria``."""
    parts = [f"{int(n)} {word}" for n, word in zip(tally or (), _TALLY_WORDS, strict=False) if int(n)]
    return " · ".join(parts) if parts else "No criteria"


class LedgerNodeItem(GraphNodeItem):
    """One node box: kind label (+ status mark) over a two-line title.

    A fold ``group`` is drawn as a stack (a second card peeking out behind it) with a ``(+n)`` badge
    on the kind line, ``n`` = the steps it folds (``Ledger.folded_count``). A closed contract ``unit``
    is the same stack, labelled ``CONTRACT · closed``, without a badge. ``criterion`` / ``contract`` /
    ``unit`` nodes carry a verdict dot right-aligned on the kind line. The frame (always solid), the
    accent border when selected and the level-of-detail box come from the shared :class:`GraphNodeItem`."""

    PAD = 8.0

    def __init__(self, node: Any, *, dark: bool, folded: int = 0) -> None:
        super().__init__(node.node_id, (BOX_W, BOX_H), dark=dark)
        self.node = node
        self.node_id: str = node.node_id
        self.is_group = node.kind == "group"
        self.is_unit = node.kind == "unit"
        self.stacked = node.kind in COLLAPSED_KINDS
        self.folded = folded
        self.badge = group_badge(folded) if self.is_group else ""
        self.has_verdict_dot = node.kind in VERDICT_KINDS
        self.STACK_EXTENT = STACK_OFFSET if self.stacked else 0.0
        self._font = QFont(QGuiApplication.font())
        self._small = QFont(self._font)
        self._small.setPointSizeF(max(6.5, self._font.pointSizeF() * 0.8))
        self._small.setBold(True)
        fm = QFontMetricsF(self._font)
        self._lines = _wrap_two_lines(node.title, fm, BOX_W - 2 * self.PAD)
        self._line_h = fm.height()
        self._kind_h = QFontMetricsF(self._small).height()

    def colors(self) -> tuple[QColor, QColor, QColor]:
        return theme.ledger_node_colors(self.node.kind, self.node.status, dark=self._dark)

    def verdict_color(self) -> QColor | None:
        """The verdict dot's colour, or None for a kind without one."""
        if not self.has_verdict_dot:
            return None
        return theme.ledger_verdict_dot_color(getattr(self.node, "verdict", None), dark=self._dark)

    def verdict_dot_rect(self) -> QRectF:
        """Where the verdict dot sits: right-aligned on the kind line."""
        d = VERDICT_DOT
        return QRectF(BOX_W - self.PAD - d, 4.0 + (self._kind_h - d) / 2, d, d)

    def paint_behind(self, painter: QPainter, rect: QRectF) -> None:
        if not self.stacked:  # the folded steps / closed unit peek out behind: a stack, not a strip
            return
        fill, border, _text = self.colors()
        paint_card_frame(
            painter,
            rect.translated(STACK_OFFSET, STACK_OFFSET),
            fill,
            border,
            radius=self.RADIUS,
            selected=self.selected,
            hovered=self.hovered,
            accent=theme.accent_color(dark=self._dark),
        )

    def paint_overview(self, painter: QPainter, rect: QRectF) -> None:
        # Overview zoom: a plain box in the kind's hue (text would be unreadable noise).
        _fill, border, _text = self.colors()
        color = theme.accent_color(dark=self._dark) if self.selected else border
        if self.stacked:
            self.overview_box(painter, rect.translated(STACK_OFFSET, STACK_OFFSET), color)
        self.overview_box(painter, rect, color)

    def paint_content(self, painter: QPainter, rect: QRectF) -> None:
        # No left kind strip (user, 2026-12-22): the kind label + border hue already carry the kind.
        node = self.node
        _fill, border, text = self.colors()
        painter.setFont(self._small)
        painter.setPen(
            theme.status_text_color("stopped", dark=self._dark)
            if node.status != "active"
            else theme.ledger_kind_color(node.kind, dark=self._dark)
        )
        label = kind_label(node)
        if node.status == "resolved" and not self.is_unit:  # a closed unit's label already says so
            label += "  ✓ resolved"
        elif node.status == "superseded":
            label += "  · superseded"
        dot = self.verdict_color()
        room = VERDICT_DOT + 4.0 if dot is not None else 0.0
        kind_rect = QRectF(self.PAD, 4.0, BOX_W - 2 * self.PAD - room, self._kind_h)
        elided = QFontMetricsF(self._small).elidedText(label, Qt.TextElideMode.ElideRight, kind_rect.width())
        painter.drawText(kind_rect, Qt.AlignmentFlag.AlignLeft, elided)
        if self.badge:
            paint_badge(painter, kind_rect.topRight(), self.badge, painter.pen().color(), font=self._small)
        if dot is not None:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(dot)
            painter.drawEllipse(self.verdict_dot_rect())
            painter.restore()
        font = QFont(self._font)
        font.setStrikeOut(node.status == "superseded")
        painter.setFont(font)
        painter.setPen(text)
        y = 4.0 + self._kind_h + 1.0
        for line in self._lines:
            painter.drawText(QRectF(self.PAD, y, BOX_W - 2 * self.PAD, self._line_h), Qt.AlignmentFlag.AlignLeft, line)
            y += self._line_h


# ------------------------------------------------------------------------------------------ hover card
class LedgerHoverCard(GraphHoverCard):
    """The hover popup: kind/status, title, the detail, provenance, timestamps.

    A frameless tool-tip window (:class:`GraphHoverCard`) that sizes itself to its content and never
    scrolls: the detail is hard-wrapped and cut to ``MAX_DETAIL_H`` (last line ending in an ellipsis,
    the footer then says a click opens the full view); the title is cut to ``MAX_TITLE_H``. The FULL
    detail stays on :attr:`full_detail`.
    """

    MAX_DETAIL_H = GraphHoverCard.MAX_BODY_H
    MAX_TITLE_H = 64

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, orientation=Orientation.TOP_DOWN)
        self.setObjectName("LedgerHoverCard")
        self.node_id = ""
        self.full_detail = ""
        self.truncated = False
        self.header = QLabel()
        self.header.setTextFormat(Qt.TextFormat.RichText)
        self.header.setWordWrap(True)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.footer = QLabel()
        self.footer.setTextFormat(Qt.TextFormat.RichText)
        self.footer.setWordWrap(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        lay.addWidget(self.header)
        lay.addWidget(self.detail)
        lay.addWidget(self.footer)
        self.setFixedWidth(self.MIN_W)

    def set_node(
        self,
        node: Any,
        *,
        folded: int = 0,
        tally: Sequence[int] | None = None,
        contract: Any = None,
    ) -> None:
        """Show ``node``. A fold group gets its ``folded`` count; a closed ``unit`` lists its ``tally``
        (``Ledger.unit_tally``) and the first detail line of its ``contract`` (``Ledger.unit_contract``)
        in place of its own detail."""
        self.node_id = self.key = node.node_id
        t = theme.palette()
        ink = theme.ledger_kind_text_color(node.kind)  # small bold text on the tooltip fill: 4.5:1
        status = node.status + (f" → {node.superseded_by}" if node.superseded_by else "")
        is_group = node.kind == "group"
        is_unit = node.kind == "unit"
        kind = f"FOLDED STEPS {group_badge(folded)}" if is_group else kind_label(node)
        verdict = getattr(node, "verdict", None) if node.kind in VERDICT_KINDS else None
        mark = ""
        if node.kind in VERDICT_KINDS:
            dot = theme.ledger_verdict_dot_color(verdict)
            mark = f" <span style='color:{dot.name()}'>●</span> {html.escape(verdict or 'pending')}"
        meta = (
            f"<span style='color:{ink.name()}'><b>{html.escape(kind)}</b></span>{mark}"
            f" <span style='color:{t.muted}'>· {html.escape(status)} · {html.escape(node.node_id)}</span>"
        )
        if is_unit:
            lines = [unit_tally_text(tally)]
            first = ((getattr(contract, "detail", "") or "").strip().splitlines() or [""])[0].strip()
            if first and first != node.title.strip():
                lines.append(first)
            detail = "\n".join(lines)
        else:
            detail = (node.detail or "").strip()
            if detail == node.title.strip():
                detail = ""  # never the title twice
            elif detail:
                detail = node.detail or ""
        show_detail = bool(detail)
        self.full_detail = detail
        created, updated = human_time(node.created_at), human_time(node.updated_at)
        times = f"Created {created}" + (f" · updated {updated}" if updated and updated != created else "")
        prov = f"<span style='color:{t.muted}'>{html.escape(provenance_text(node))}<br>{html.escape(times)}"
        # 1) the width the content wants (unwrapped), clamped to [MIN_W, MAX_W]
        self.header.setText(f"{meta}<br><b>{html.escape(node.title)}</b>")
        self.detail.setText(self.full_detail)
        self.detail.setVisible(show_detail)
        self.footer.setText(prov + "</span>")
        text_w = self.fit_width(self.header, self.footer, *((self.detail,) if show_detail else ()))
        # 2) cut to the height budgets at that width: no scroll bar, ever
        bold = QFont(self.header.font())
        bold.setBold(True)
        title, _ = wrap_to_height(node.title, bold, text_w, self.MAX_TITLE_H)
        self.header.setText(f"{meta}<br><b>{html.escape(title).replace(chr(10), '<br>')}</b>")
        self.truncated = False
        if show_detail:
            wrapped, self.truncated = wrap_to_height(self.full_detail, self.detail.font(), text_w, self.MAX_DETAIL_H)
            self.detail.setText(wrapped)
        if self.truncated:
            hint = "Trimmed · click the node for the full view · right-click for Fork / Ask / Jump"
        elif is_group:
            hint = "Click to see the folded steps in order · right-click for Fork / Ask / Jump"
        elif is_unit:
            hint = "Click to open the closed contract · right-click for Fork / Ask / Jump"
        else:
            hint = "Click to open · right-click for Fork / Ask / Jump"
        self.footer.setText(f"{prov}<br><i>{html.escape(hint)}</i></span>")
        theme.fill_surface(self, role="tooltip")
        self.adjustSize()

    def show_at(self, global_pos: QPoint, *, node_rect: QRect | None = None, node_height: int | None = None) -> None:
        """Show just below ``global_pos`` (the node's bottom edge); flip ABOVE the node when there is
        no room below. ``node_height`` (compat) is the node's on-screen height (zoom applied)."""
        if node_rect is None:
            tall = int(BOX_H) if node_height is None else int(node_height)
            node_rect = QRect(global_pos.x(), global_pos.y() - tall - 6, 1, tall)
        super().show_at(global_pos, node_rect=node_rect)


# ------------------------------------------------------------------------------------------ view
class LedgerGraphView(GraphView):
    """The shared :class:`GraphView` with :data:`LEDGER_PARAMS` and :class:`LedgerNodeItem` (compat shim).

    It REFLOWS: sibling rows and leaf grids wrap to the drawer width (``GraphView(reflow=True)``), so
    the tree opens fitted to the width at a readable zoom and grows down. ``nodeClicked`` re-emits
    ``nodeActivated``; :meth:`show_top` is :meth:`GraphView.show_start`."""

    nodeClicked = Signal(str)  # left-click (no drag), or Enter on the current node

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(LEDGER_PARAMS, item_factory=self._make_ledger_item, reflow=True, parent=parent)
        self.setObjectName("LedgerGraphView")
        self.setAccessibleName("Session ledger graph")
        self._nodes_by_id: dict[str, Any] = {}
        self._folded: dict[str, int] = {}
        self.nodeActivated.connect(self.nodeClicked.emit)

    def _make_ledger_item(self, key: str) -> LedgerNodeItem:
        return LedgerNodeItem(self._nodes_by_id[key], dark=self._dark, folded=self._folded.get(key, 0))

    # ---------------------------------------------------------------- content
    def set_nodes(
        self,
        nodes: Sequence[Any],
        *,
        show_superseded: bool,
        dark: bool,
        folded: Mapping[str, int] | None = None,
        visible: Visible = None,
    ) -> GraphLayout:
        """Draw ``nodes`` (the FULL stored set, seq order): the layout keeps the graph-visible
        (``visible`` = ``Ledger.graph_visible``), folded top level. ``folded`` = ``group id -> (+n)``
        count (``Ledger.folded_count``). A full rebuild."""
        self._nodes_by_id = {n.node_id: n for n in nodes}
        self._folded = dict(folded or {})
        self.set_dark(dark)
        shown, parent, hidden = shown_nodes(nodes, show_superseded=show_superseded, visible=visible)
        lay = self.set_graph(ledger_specs(shown, parent))
        lay.hidden = hidden
        return lay

    def show_top(self) -> None:
        """Initial view of a session: fitted to the width when readable (``GraphView.readable_floor``),
        top-aligned; else 100% at the first root, top."""
        self.show_start()

    def accessible_text(self, key: str) -> str:
        node = self._nodes_by_id.get(key)
        if node is None:
            return key
        if node.kind == "group":
            kind = "Folded steps"
        elif node.kind == "unit":
            kind = "Closed contract"
        else:
            kind = _pretty(node.kind)
        text = f"{kind}: {node.title}, {node.status}"
        if node.kind in VERDICT_KINDS:
            text += f", {getattr(node, 'verdict', None) or 'pending'}"
        return text


# ------------------------------------------------------------------------------------------ add note
class AddNoteDialog(QDialog):
    def __init__(self, parent_title: str | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add ledger note")
        self.title = QLineEdit()
        self.title.setMaxLength(200)
        self.title.setPlaceholderText("What should survive compaction?")
        self.detail = QPlainTextEdit()
        self.detail.setPlaceholderText("Details (optional)")
        self.detail.setMaximumHeight(140)
        form = QFormLayout()
        form.addRow("Under", QLabel(html.escape(parent_title) if parent_title else "(top level)"))
        form.addRow("Title", self.title)
        form.addRow("Detail", self.detail)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok.setEnabled(False)
        self.title.textChanged.connect(lambda t: self.ok.setEnabled(bool(t.strip())))
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)

    def values(self) -> tuple[str, str]:
        return self.title.text().strip(), self.detail.toPlainText()[:8000]


# ------------------------------------------------------------------------------------------ panel
class _ElidedLabel(QLabel):
    """A one-line label that paints its text elided to the width (``text()`` stays the full text).

    It never sets a minimum width; the full text is also its tooltip.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt override
        super().setText(text)
        self.setToolTip(text)

    def elided_text(self) -> str:
        r = self.contentsRect()
        return self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, r.width()))

    def paintEvent(self, _event: Any) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setPen(self.palette().color(self.foregroundRole()))
        p.drawText(self.contentsRect(), int(self.alignment() | Qt.AlignmentFlag.AlignVCenter), self.elided_text())
        p.end()


class LedgerPanel(SessionPanel):
    """The Ledger drawer tab (see the module docstring)."""

    aspects = ("ledger",)

    nodeOpenRequested = Signal(str, str)  # session, node — left-click intent
    nodeMenuRequested = Signal(str, str, QPoint)  # session, node, global pos — right-click intent

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(core, hub, parent)
        # The summary (and an "Add note here" error) has its own row under the toolbar, so the variant
        # buttons never squeeze it to a stray character; it elides in a narrow drawer and its tooltip
        # carries the full text. It never sets the drawer's minimum width.
        self.summary = _ElidedLabel()
        self.summary.setObjectName("ledgerSummary")
        # Every toolbar button is glyph-only and borderless until hover (``icon_tool``): the tooltip
        # carries the words and the shortcut, the accessible name the action. One dedicated glyph
        # per action (no look-alike stand-ins: a "copy" sheet here would read as Copy).
        self.export_button = icon_tool(
            "Export…", "Export… this session (transcript + ledger) as a static HTML file", ("export",)
        )
        self.export_button.setObjectName("ledgerExportShare")
        # checkable: the pressed fill shows while superseded nodes are on
        self.show_superseded = icon_tool(
            "Show superseded", "Show superseded nodes and their chains", ("history",), checkable=True
        )
        self.show_superseded.setObjectName("ledgerShowSuperseded")
        self.zoom_out = icon_tool("Zoom out", "Zoom out (-)", ("minus",), fallback_text="−")
        self.zoom_in = icon_tool("Zoom in", "Zoom in (+)", ("plus",))
        self.zoom_fit = icon_tool("Fit", "Fit the whole graph (0)", ("fit",))
        bar = QHBoxLayout()
        bar.setContentsMargins(6, 4, 6, 0)
        bar.setSpacing(0)
        bar.addWidget(self.export_button)
        bar.addWidget(self.show_superseded)
        bar.addSpacing(theme.SHAPE.space_sm)
        bar.addWidget(self.zoom_out)
        bar.addWidget(self.zoom_in)
        bar.addWidget(self.zoom_fit)
        bar.addStretch(1)
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(6 + theme.SHAPE.button_margin, 0, 6, 2)  # past the ring margin
        summary_row.addWidget(self.summary, 1)

        self.view = LedgerGraphView()
        self.graph_empty = EmptyState(
            "The ledger is empty. Goals, decisions and findings recorded in this session appear here as a graph."
        )
        self.graph_stack = QStackedWidget()
        self.graph_stack.addWidget(self.graph_empty)
        self.graph_stack.addWidget(self.view)

        page = QWidget()
        pv = QVBoxLayout(page)
        pv.setContentsMargins(0, 0, 0, 0)
        pv.setSpacing(0)
        pv.addLayout(bar)
        pv.addLayout(summary_row)
        pv.addWidget(self.graph_stack, 1)
        self.page = page
        self.empty = EmptyState("Select a session to see its ledger.")
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(page)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.stack)

        self.card = LedgerHoverCard(self)
        #: hover delay / grace / placement (the shared ``graph.hover`` wiring)
        self.hover = HoverController(self.view, self.card, self._fill_card, delay_ms=HOVER_DELAY_MS)

        self.ledger: Ledger | None = None
        self.nodes_by_id: dict[str, LedgerNode] = {}
        self.selected_id = ""
        self._drawn_key: tuple[Any, ...] | None = None
        self._fresh_session = True
        self.node_windows: list[QWidget] = []
        #: test seam: how a context menu is shown (``QMenu.exec`` blocks)
        self.exec_menu: Callable[[Any, QPoint], Any] = lambda menu, pos: menu.exec(pos)

        self.show_superseded.toggled.connect(lambda _c: self._redraw(keep_view=True))
        # Light/dark switches re-colour the graph (and the hover card) at once, not at the next
        # ledger revision: the draw key includes the scheme, so a redraw rebuilds every item.
        hints = QGuiApplication.styleHints()
        if hints is not None and hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(lambda _scheme: self.refresh_theme())
        self.export_button.clicked.connect(self.export_share)
        self.zoom_in.clicked.connect(lambda: self.view.zoom_by(1.2))
        self.zoom_out.clicked.connect(lambda: self.view.zoom_by(1 / 1.2))
        self.zoom_fit.clicked.connect(self.view.fit_all)
        self.view.nodeClicked.connect(self._on_node_clicked)
        self.view.nodeContextRequested.connect(self._on_node_context)
        self.nodeOpenRequested.connect(lambda _s, nid: self.open_node_window(nid))
        self.nodeMenuRequested.connect(lambda _s, nid, pos: self.show_node_menu(nid, pos))
        self.bind()

    def export_share(self) -> None:
        """The toolbar's "Export…": the shared handler (``share_export.export_share_for``)."""
        export_share_for(self.core, self.session_id, self)

    # ------------------------------------------------------------------ data
    def on_session_changed(self, session_id: str) -> None:
        self.ledger = None
        self.nodes_by_id = {}
        self.selected_id = ""
        self._drawn_key = None
        self._fresh_session = True
        self.hover.hide()
        self.view.set_nodes((), show_superseded=False, dark=theme.is_dark())
        self.empty.set_text("Select a session to see its ledger." if not session_id else "Loading…")
        self.stack.setCurrentWidget(self.empty)
        if session_id:
            self.reload()

    def reload(self) -> None:
        if not self.session_id:
            return
        self.call(
            "ledger",
            self.core.get_ledger,
            self.session_id,
            on_result=self.show_ledger,
            on_error=lambda e: self._show_empty(f"Could not load the ledger: {error_text(e)}"),
        )

    def _show_empty(self, text: str) -> None:
        self.empty.set_text(text)
        self.stack.setCurrentWidget(self.empty)

    def show_ledger(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.nodes_by_id = {n.node_id: n for n in ledger_nodes(ledger)}
        if self.selected_id not in self.nodes_by_id:
            self.selected_id = ""
        self.stack.setCurrentWidget(self.page)
        self._redraw(keep_view=not self._fresh_session)
        self._fresh_session = False

    def _redraw(self, *, keep_view: bool) -> None:
        ledger = self.ledger
        if ledger is None:
            return
        dark = theme.is_dark()
        nodes = ledger_nodes(ledger)
        key = (ledger.session_id, ledger.revision, nodes, self.show_superseded.isChecked(), dark)
        if key == self._drawn_key:
            return
        self._drawn_key = key
        center = self.view.mapToScene(self.view.viewport().rect().center())
        folded = self._folded_counts(ledger, nodes)
        visible = graph_visibility(ledger)
        lay = self.view.set_nodes(
            nodes, show_superseded=self.show_superseded.isChecked(), dark=dark, folded=folded, visible=visible
        )
        self.view.set_selected({self.selected_id} if self.selected_id else ())
        if self.card.isVisible() and self.card.node_id in self.nodes_by_id:
            self._set_card(self.card.node_id)
        seen = [x for x in nodes if visible is None or visible(x)]
        # a group / unit is a view over nodes, not one itself
        stored = [x for x in seen if x.kind not in COLLAPSED_KINDS]
        n = len(stored)
        if visible is None:
            active = ledger.active_total or sum(1 for x in stored if x.status == "active")
        else:
            active = sum(1 for x in stored if x.status == "active")
        text = f"{n} node{'s' if n != 1 else ''} · {active} active"
        folded_away = sum(folded.values())  # members + what hangs under them (Ledger.folded_count)
        if folded_away:
            groups = len(folded)
            text += f" · {folded_away} folded into {groups} group{'s' if groups != 1 else ''}"
        units = sum(1 for x in seen if x.kind == "unit")
        if units:
            text += f" · {units} closed unit{'s' if units != 1 else ''}"
        if lay.hidden and not self.show_superseded.isChecked():
            text += f" · {lay.hidden} superseded hidden"
        total = getattr(ledger, "total", 0) or 0
        if ledger.truncated or total > len(nodes):
            text += f" · showing {len(nodes)} of {max(total, len(nodes))}"
        self.summary.setText(text)
        self.show_superseded.setEnabled(lay.hidden > 0 or any(x.status == "superseded" for x in nodes))
        if not lay.positions:
            self.graph_stack.setCurrentWidget(self.graph_empty)
            return
        self.graph_stack.setCurrentWidget(self.view)
        if keep_view and not self.view.untouched:  # the user's pan / zoom sticks
            self.view.centerOn(center)
        elif keep_view:
            self.view.show_top()
        else:
            QTimer.singleShot(0, self.view.show_top)  # after the stack has sized the view
            self.view.show_top()

    @staticmethod
    def _folded_counts(ledger: Any, nodes: Sequence[Any]) -> dict[str, int]:
        """``group id -> (+n)`` for every graph-visible fold group of ``ledger`` (units carry no badge)."""
        count = getattr(ledger, "folded_count", None)
        if not callable(count):
            return {}
        visible = graph_visibility(ledger)
        return {
            x.node_id: int(count(x.node_id)) for x in nodes if x.kind == "group" and (visible is None or visible(x))
        }

    def refresh_theme(self) -> None:
        """Re-colour after a light/dark change: rebuild the items (the key changes with the scheme)."""
        try:
            self._redraw(keep_view=True)
            if self.card.isVisible() and self.card.node_id in self.nodes_by_id:
                self._set_card(self.card.node_id)
        except RuntimeError:  # the panel is being destroyed
            return

    def changeEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            QTimer.singleShot(0, self.refresh_theme)
        super().changeEvent(event)

    def visible_node_ids(self) -> list[str]:
        return list(self.view.layout_result.positions)

    # ------------------------------------------------------------------ interaction
    def select_node(self, node_id: str) -> None:
        self.selected_id = node_id if node_id in self.nodes_by_id else ""
        self.view.set_selected({self.selected_id} if self.selected_id else (), current=self.selected_id)

    def _on_node_clicked(self, node_id: str) -> None:
        self.select_node(node_id)
        self.card.hide()
        self.nodeOpenRequested.emit(self.session_id, node_id)

    def _on_node_context(self, node_id: str, global_pos: QPoint) -> None:
        self.select_node(node_id)
        self.card.hide()
        self.nodeMenuRequested.emit(self.session_id, node_id, global_pos)

    def open_node_window(self, node_id: str) -> QWidget | None:
        """LEFT-click: the node as a chat-pane tab (in the main window), else in its own non-modal window
        (``ledger_node_window.open_ledger_node``)."""
        node = self.nodes_by_id.get(node_id)
        if node is None or self.ledger is None:
            return None
        try:
            from scigent.platforms.qt.workspace.ledger_node_window import open_ledger_node
        except ImportError:  # pragma: no cover - the qt-window-core workstream provides it
            logger.warning("ledger node window is not available")
            return None
        window = open_ledger_node(self.core, self.hub, self.ledger, node, parent=self)
        if window is not None and window.isWindow():
            self.node_windows = [w for w in self.node_windows if _alive(w)] + [window]
        return window

    def show_node_menu(self, node_id: str, global_pos: QPoint) -> Any:
        """RIGHT-click: Fork from here / Ask about this / Jump to turn (built by ``ledger_actions``)."""
        node = self.nodes_by_id.get(node_id)
        if node is None or self.ledger is None:
            return None
        try:
            from scigent.platforms.qt.workspace.ledger_actions import build_ledger_node_menu
        except ImportError:  # pragma: no cover - the qt-window-core workstream provides it
            logger.warning("ledger node menu is not available")
            return None
        menu = build_ledger_node_menu(self.core, self.hub, self.ledger, node, self)
        if hasattr(self.core, "add_ledger_node") and node.kind not in COLLAPSED_KINDS:
            # Panel-owned: adding a child note needs no left-click (which would open a window). A fold
            # group (or a closed unit) is a view over older work, not a place to file notes.
            menu.addSeparator()
            add_here = menu.addAction("Add note here…")
            add_here.setObjectName("ledgerAddNoteHere")
            add_here.triggered.connect(lambda _checked=False, nid=node_id: self.add_note_under(nid))
        self.exec_menu(menu, global_pos)
        return menu

    def add_note_under(self, node_id: str) -> None:
        """Select ``node_id`` and open the Add-note dialog with it as the parent."""
        self.select_node(node_id)
        self.add_note()

    # ------------------------------------------------------------------ hover
    def show_hover(self, node_id: str) -> bool:
        """Pop the hover card for ``node_id`` just below its box (also the test entry point)."""
        return self.hover.show_now(node_id)

    def _fill_card(self, node_id: str) -> bool:
        if node_id not in self.nodes_by_id:
            return False
        self._set_card(node_id)
        return True

    def _set_card(self, node_id: str) -> None:
        node = self.nodes_by_id[node_id]
        count = getattr(self.ledger, "folded_count", None)
        folded = int(count(node_id)) if node.kind == "group" and callable(count) else 0
        tally, contract = unit_summary(self.ledger, node)
        self.card.set_node(node, folded=folded, tally=tally, contract=contract)

    def hideEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self.hover.hide()
        super().hideEvent(event)

    # ------------------------------------------------------------------ add note
    def add_note(self) -> None:
        if not self.session_id or not hasattr(self.core, "add_ledger_node"):
            return
        parent = self.nodes_by_id.get(self.selected_id)
        if parent is not None and parent.kind in COLLAPSED_KINDS:  # file the note beside the folded work
            parent = self.nodes_by_id.get(parent.parent_id) if parent.parent_id else None
        dlg = AddNoteDialog(parent.title if parent is not None else None, self)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dlg.accepted.connect(lambda: self._submit_note(dlg.values(), parent.node_id if parent else None))
        dlg.open()
        self.add_dialog = dlg

    def _submit_note(self, values: tuple[str, str], parent_id: str | None) -> None:
        title, detail = values
        if not title:
            return
        self.call(
            "add_note",
            self.core.add_ledger_node,
            self.session_id,
            title=title,
            detail=detail,
            kind="note",
            parent_id=parent_id,
            on_result=lambda _node: self.schedule_reload(),
            on_error=lambda e: self.summary.setText(f"Could not add the note: {error_text(e)}"),
        )


def unit_summary(ledger: Any, node: Any) -> tuple[tuple[int, int, int, int] | None, Any]:
    """``(tally, contract)`` of a closed ``unit`` node (``Ledger.unit_tally`` / ``Ledger.unit_contract``);
    ``(None, None)`` for any other node or a ledger without them."""
    if node.kind != "unit" or ledger is None:
        return None, None
    tally_of = getattr(ledger, "unit_tally", None)
    contract_of = getattr(ledger, "unit_contract", None)
    tally = tuple(tally_of(node.node_id)) if callable(tally_of) else None
    contract = contract_of(node.node_id) if callable(contract_of) else None
    return tally, contract  # type: ignore[return-value]


def ledger_nodes(ledger: Any) -> tuple[Any, ...]:
    """``ledger.nodes`` (the pinned ``contracts.Ledger``); empty for a core that still serves the retired shape."""
    return tuple(getattr(ledger, "nodes", None) or ())


def _alive(widget: QWidget) -> bool:
    try:
        widget.objectName()
    except RuntimeError:
        return False
    return True


__all__ = [
    "BOX_H",
    "BOX_W",
    "COLLAPSED_KINDS",
    "GRID_COLS",
    "GRID_MIN_CHILDREN",
    "HOVER_DELAY_MS",
    "HOVER_HIDE_GRACE_MS",
    "H_GAP",
    "LEDGER_PARAMS",
    "LOD_TEXT_MIN",
    "MAX_ZOOM",
    "MIN_ZOOM",
    "ROW_WRAP_W",
    "VERDICT_DOT",
    "VERDICT_KINDS",
    "V_GAP",
    "GraphLayout",
    "LedgerGraphView",
    "LedgerHoverCard",
    "LedgerNodeItem",
    "LedgerPanel",
    "graph_visibility",
    "group_badge",
    "kind_label",
    "layout_ledger",
    "edge_path",
    "ledger_specs",
    "provenance_text",
    "shown_nodes",
    "unit_summary",
    "unit_tally_text",
]
