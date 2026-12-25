"""Graph scene items shared by the ledger and the Subagents pane (docs/SUBAGENTS_GRAPH.md §2.2).

:class:`GraphNodeItem` owns a node's state (selected / hovered / current) and its FRAME; subclasses
paint the content. The paint template:

1. level of detail: below :data:`LOD_TEXT_MIN` the item paints :meth:`GraphNodeItem.paint_overview`
   (a filled box in the border hue; unrounded below :data:`LOD_BOX_MIN`, cheaper at fit-all zoom);
2. :func:`paint_card_frame`: the border at rest in the item's hue, thicker when hovered, and the
   ACCENT colour when selected (the active-item treatment of docs/ui_refs/active_pane_and_buttons.png);
3. :meth:`GraphNodeItem.paint_content`;
4. the flash ring OUTSIDE the frame (:meth:`GraphNodeItem.outline_color`), so a red "stopping" ring
   never hides the card's own status hue;
5. a faint accent focus ring on the keyboard-current node while the view has focus.

Geometry comes from ``theme.SHAPE`` (radius_node, border widths, focus ring); colours from
``rendering.theme``. Edges are ONE path item (:class:`EdgesItem`) whatever the node count.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QGraphicsItem, QGraphicsPathItem, QStyleOptionGraphicsItem, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.flash import paint_flash_border
from scigent.platforms.qt.graph.layout import GraphLayout
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

__all__ = [
    "LOD_BOX_MIN",
    "LOD_TEXT_MIN",
    "EdgesItem",
    "GraphNodeItem",
    "edge_path",
    "paint_badge",
    "paint_card_frame",
    "routes_path",
]

#: Below this zoom a node is drawn as a plain coloured box (level of detail): text would be noise.
LOD_TEXT_MIN = 0.35
#: Below this zoom the overview box is not even rounded (cheapest at fit-all zoom).
LOD_BOX_MIN = 0.15

_Route = Sequence[tuple[float, float]]


# ------------------------------------------------------------------------------------------ helpers
def paint_card_frame(
    painter: QPainter,
    rect: QRectF,
    fill: QColor,
    border: QColor,
    *,
    radius: float,
    selected: bool,
    hovered: bool,
    accent: QColor,
) -> None:
    """The rounded card: ``fill`` + a solid border inside ``rect``. At rest the border is ``border`` at
    ``SHAPE.border_active``; hovered it is thicker (``SHAPE.focus_ring``); selected it is ``accent`` at
    the same thicker width. Borders are always solid (calm at rest)."""
    color = accent if selected else border
    width = SHAPE.focus_ring if (selected or hovered) else SHAPE.border_active
    chrome.paint_rounded_card(painter, rect, fill=fill, border=color, width=width, radius=radius)


def paint_badge(painter: QPainter, rect_right_top: QPointF, text: str, color: QColor, *, font: QFont) -> QRectF:
    """Draw ``text`` (e.g. ``(+n)``) right-aligned so its box ends at ``rect_right_top``; returns the box.

    The ledger's fold-badge look: small bold text in ``color``, no pill behind it."""
    fm = QFontMetricsF(font)
    w = fm.horizontalAdvance(text)
    box = QRectF(rect_right_top.x() - w, rect_right_top.y(), w, fm.height())
    painter.save()
    painter.setFont(font)
    painter.setPen(color)
    painter.drawText(box, int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop), text)
    painter.restore()
    return box


def routes_path(edges: Iterable[tuple[str, str, bool]], routes: Mapping[tuple[str, str], _Route]) -> QPainterPath:
    """Every route of ``edges`` as ONE orthogonal path."""
    path = QPainterPath()
    for p, c, _grid in edges:
        route = routes.get((p, c))
        if not route:
            continue
        path.moveTo(QPointF(*route[0]))
        for point in route[1:]:
            path.lineTo(QPointF(*point))
    return path


def edge_path(layout: GraphLayout) -> QPainterPath:
    """All edges of ``layout`` as ONE orthogonal path (one scene item, however many nodes)."""
    return routes_path(layout.edges, layout.routes)


def _lerp_route(a: _Route, b: _Route, t: float) -> list[tuple[float, float]]:
    return [(ax + (bx - ax) * t, ay + (by - ay) * t) for (ax, ay), (bx, by) in zip(a, b, strict=True)]


class EdgesItem(QGraphicsPathItem):
    """The one edge item (z -1, cosmetic pen in the muted colour)."""

    def __init__(self, *, dark: bool) -> None:
        super().__init__()
        self.setZValue(-1)
        self._edges: list[tuple[str, str, bool]] = []
        self.routes: dict[tuple[str, str], list[tuple[float, float]]] = {}
        self.set_dark(dark)

    def set_dark(self, dark: bool) -> None:
        pen = QPen(theme.with_alpha(theme.muted_color(dark=dark), 0.75))
        pen.setWidthF(SHAPE.border_rest)
        pen.setCosmetic(True)
        self.setPen(pen)

    def set_routes(
        self,
        routes: Mapping[tuple[str, str], _Route],
        edges: Iterable[tuple[str, str, bool]] | None = None,
    ) -> None:
        """Show ``routes`` (drawn in ``edges`` order when given)."""
        self.routes = {k: list(v) for k, v in routes.items()}
        self._edges = list(edges) if edges is not None else [(p, c, False) for p, c in self.routes]
        self.setPath(routes_path(self._edges, self.routes))

    def interpolate(
        self,
        a: Mapping[tuple[str, str], _Route],
        b: Mapping[tuple[str, str], _Route],
        t: float,
        edges: Iterable[tuple[str, str, bool]] | None = None,
    ) -> dict[tuple[str, str], list[tuple[float, float]]]:
        """Routes at ``t`` between ``a`` and ``b``: an edge in both with the same point count moves point
        by point; one only in ``b`` (or with another shape) appears at ``t == 1``; one only in ``a`` is
        kept until then. Shows the result and returns it."""
        out: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for key, rb in b.items():
            ra = a.get(key)
            if t >= 1.0:
                out[key] = list(rb)
            elif ra is not None and len(ra) == len(rb):
                out[key] = _lerp_route(ra, rb, t)
            elif ra is not None:
                out[key] = list(ra)
        if t < 1.0:
            for key, ra in a.items():
                if key not in b:
                    out[key] = list(ra)
        order = list(edges) if edges is not None else []
        seen = {(p, c) for p, c, _g in order}
        order += [(p, c, False) for p, c in out if (p, c) not in seen]
        self.routes = out
        self._edges = order
        self.setPath(routes_path(order, out))
        return out


# ------------------------------------------------------------------------------------------ node item
class GraphNodeItem(QGraphicsItem):
    """One node. Owns state + frame; subclasses paint content (see the module docstring)."""

    RADIUS: float = float(SHAPE.radius_node)
    #: Room OUTSIDE the frame for the flash ring + focus ring.
    OUTLINE_MARGIN = 3.0
    #: Extra extent right/below the frame (ledger fold groups: the stacked card behind).
    STACK_EXTENT = 0.0

    def __init__(self, key: str, size: tuple[float, float], *, dark: bool) -> None:
        super().__init__()
        self.key = key
        self.size = (float(size[0]), float(size[1]))
        self.selected = False
        self.hovered = False
        self.current = False
        self._dark = dark
        self.lod = 1.0  # level of detail of the last paint
        self.setCacheMode(QGraphicsItem.CacheMode.DeviceCoordinateCache)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    # ------------------------------------------------------------------ state
    @property
    def dark(self) -> bool:
        return self._dark

    def set_state(
        self, *, selected: bool | None = None, hovered: bool | None = None, current: bool | None = None
    ) -> None:
        changed = False
        for name, value in (("selected", selected), ("hovered", hovered), ("current", current)):
            if value is not None and getattr(self, name) != value:
                setattr(self, name, value)
                changed = True
        if changed:
            self.update()

    def set_dark(self, dark: bool) -> None:
        if dark != self._dark:
            self._dark = dark
            self.update()

    def set_size(self, size: tuple[float, float]) -> None:
        size = (float(size[0]), float(size[1]))
        if size != self.size:
            self.prepareGeometryChange()
            self.size = size

    def frame_rect(self) -> QRectF:
        return QRectF(0.0, 0.0, self.size[0], self.size[1])

    def outline_color(self) -> QColor | None:
        """Hook: the flash colour now (``None`` = no ring)."""
        return None

    def view_has_focus(self) -> bool:
        scene = self.scene()
        if scene is None:
            return False
        return any(v.hasFocus() for v in scene.views())

    # ------------------------------------------------------------------ geometry
    def boundingRect(self) -> QRectF:  # noqa: N802 - Qt override
        m = self.OUTLINE_MARGIN + SHAPE.border_rest  # + antialiasing bleed of the outer rings
        extra = self.STACK_EXTENT
        return QRectF(-m, -m, self.size[0] + 2 * m + extra, self.size[1] + 2 * m + extra)

    # ------------------------------------------------------------------ subclass hooks
    def colors(self) -> tuple[QColor, QColor, QColor]:
        """``(fill, border, text)``."""
        t = theme.palette(self._dark)
        return QColor(t.window_base), QColor(t.muted), QColor(t.text)

    def paint_behind(self, painter: QPainter, rect: QRectF) -> None:
        """Hook: drawn before the frame (ledger fold groups: the stacked card)."""

    def paint_content(self, painter: QPainter, rect: QRectF) -> None:
        """Hook: the node's text and marks inside ``rect`` (the frame rect)."""

    def paint_overview(self, painter: QPainter, rect: QRectF) -> None:
        """Hook: the overview-zoom look; default a filled box in the border hue (accent when selected)."""
        _fill, border, _text = self.colors()
        self.overview_box(painter, rect, theme.accent_color(dark=self._dark) if self.selected else border)

    def overview_box(self, painter: QPainter, rect: QRectF, color: QColor) -> None:
        """A filled box: rounded at overview zoom, a plain rect below :data:`LOD_BOX_MIN`."""
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        if self.lod >= LOD_BOX_MIN:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.drawRoundedRect(rect, self.RADIUS, self.RADIUS)
        else:
            painter.drawRect(rect)

    # ------------------------------------------------------------------ template
    def level_of_detail(self, painter: QPainter, option: QStyleOptionGraphicsItem) -> float:
        return option.levelOfDetailFromTransform(painter.worldTransform())

    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, _widget: QWidget | None = None) -> None:
        rect = self.frame_rect()
        self.lod = self.level_of_detail(painter, option)
        if self.lod < LOD_TEXT_MIN:
            self.paint_overview(painter, rect)
            return
        fill, border, _text = self.colors()
        self.paint_behind(painter, rect)
        paint_card_frame(
            painter,
            rect,
            fill,
            border,
            radius=self.RADIUS,
            selected=self.selected,
            hovered=self.hovered,
            accent=theme.accent_color(dark=self._dark),
        )
        self.paint_content(painter, rect)
        ring = self.outline_color()
        if ring is not None:
            m = self.OUTLINE_MARGIN
            paint_flash_border(painter, rect.adjusted(-m, -m, m, m), ring, radius=self.RADIUS + m)
        if self.current and self.view_has_focus():
            gap = SHAPE.focus_gap
            focus = theme.with_alpha(theme.accent_color(dark=self._dark), 0.5)
            chrome.paint_rounded_card(
                painter,
                rect.adjusted(
                    -gap - SHAPE.border_rest, -gap - SHAPE.border_rest, gap + SHAPE.border_rest, gap + SHAPE.border_rest
                ),
                fill=None,
                border=focus,
                width=SHAPE.border_rest,
                radius=self.RADIUS + gap + SHAPE.border_rest,
            )
