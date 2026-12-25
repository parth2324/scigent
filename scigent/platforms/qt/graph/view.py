"""``GraphView``: the one graph widget the ledger (top-down) and the Subagents pane (left-to-right) share.

docs/SUBAGENTS_GRAPH.md §2.3. Scene + pan / zoom / fit, hover / click / context, selection and the
keyboard-current node, orientation-aware keyboard navigation, and two ways to show content:

* :meth:`GraphView.set_graph` — a full rebuild (the ledger: its scene is static between revisions);
* :meth:`GraphView.apply` — a diff by key: new items are created, gone ones removed, the rest moved,
  all in ONE 200 ms animation (:class:`LayoutAnimator`; reduced motion or ``animate=False`` jumps).

Mouse: a press and release on the same node within :attr:`GraphView.CLICK_SLOP` px is a click. A plain
click makes the node current + selected and emits :attr:`GraphView.nodeActivated`; Ctrl+click toggles
it in the selection and Shift+click extends the selection in pre-order, neither activating. Dragging
pans; Ctrl+wheel zooms. Right-click selects an unselected node first, then emits
:attr:`GraphView.nodeContextRequested`.

Viewport rule for live growth: :meth:`apply` keeps what the user is looking at still. While the user
has not panned or zoomed since the last :meth:`show_start` / :meth:`fit_all` ("untouched"), it
re-runs :meth:`show_start` instead, so a fresh graph keeps showing everything as it fills.

Start view (:meth:`GraphView.show_start`; re-chosen on every resize while untouched): the graph opens
fully visible whenever that is READABLE, i.e. at a zoom no lower than :meth:`GraphView.readable_floor`
(card body text >= :data:`READABLE_TEXT_PX` on screen). ``TOP_DOWN`` fits the WIDTH and keeps the top
anchored (it scrolls only vertically); ``LEFT_RIGHT`` fits the whole graph, else its height (capped so
the root and its first child column show whole, floored at the readable zoom), anchored at the root
(left). ``TOP_DOWN`` opens at 100 % anchored at the start only when even the floor cannot fit.
A view built with ``reflow=True`` (the ledger) also re-wraps its sibling rows to the viewport width,
so a wide tree grows DOWN into a narrow drawer instead of past its right edge.

:meth:`GraphView.focus_on` (orientation-neutral; the ledger does not call it) brings a scene rect into
view: fitted, never above 100 % nor below the fit-all zoom, centred, eased over ``FOCUS_MS`` (a jump
under reduced motion) and abandoned the moment the user scrolls or zooms. It leaves the view untouched.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QAccessible, QAccessibleEvent, QFontInfo, QGuiApplication, QPainter
from PySide6.QtWidgets import QGraphicsScene, QGraphicsView, QWidget

from scigent.platforms.qt.flash import animations_enabled
from scigent.platforms.qt.graph.items import EdgesItem, GraphNodeItem
from scigent.platforms.qt.graph.layout import GraphLayout, LayoutParams, NodeSpec, Orientation, layout_tree
from scigent.platforms.qt.rendering import theme

__all__ = ["ANIMATION_MS", "GraphView", "LayoutAnimator"]

ANIMATION_MS = 200
#: Scene margin around the laid-out graph.
SCENE_MARGIN = 24.0
#: The smallest on-screen size (px) of a card's BODY text a fitted start view may produce. Cards draw
#: their body in the application font (9 pt = 12 px at 96 dpi on Windows), so the zoom floor there is
#: 9 / 12 = 0.75; kind labels and badges (0.8-0.86x of the body) then stay >= ~7.5 px.
READABLE_TEXT_PX = 9.0
#: Pixels kept free when fitting, so rounding never brings up a scroll bar for a graph that fits.
FIT_SLACK = 2

_Pos = tuple[float, float]
_Routes = dict[tuple[str, str], list[tuple[float, float]]]


#: The smallest zoom :meth:`GraphView.fit_all` may use (far below MIN_ZOOM, which bounds manual zoom).
FIT_MIN_ZOOM = 0.002
#: Duration of an animated :meth:`GraphView.focus_on`.
FOCUS_MS = 320


class LayoutAnimator:
    """ONE ``QVariantAnimation`` per :meth:`GraphView.apply`: moved items interpolate, new items slide
    out of their parent's position from opacity 0, removed items fade out and are then deleted."""

    def __init__(self, view: GraphView) -> None:
        self.view = view
        self.anim = QVariantAnimation(view)
        self.anim.setStartValue(0.0)
        self.anim.setEndValue(1.0)
        self.anim.setDuration(ANIMATION_MS)
        self.anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.anim.valueChanged.connect(self._step)
        self.anim.finished.connect(self._finish)
        self._moves: dict[str, tuple[_Pos, _Pos]] = {}
        self._fade_in: set[str] = set()
        self._removed: list[GraphNodeItem] = []
        self._routes_from: _Routes = {}
        self._routes_to: _Routes = {}
        self._edges: list[tuple[str, str, bool]] = []

    @property
    def running(self) -> bool:
        return self.anim.state() == QVariantAnimation.State.Running

    def start(
        self,
        moves: dict[str, tuple[_Pos, _Pos]],
        fade_in: set[str],
        removed: list[GraphNodeItem],
        routes_from: _Routes,
        routes_to: _Routes,
        edges: list[tuple[str, str, bool]],
    ) -> None:
        self._moves, self._fade_in, self._removed = moves, fade_in, removed
        self._routes_from, self._routes_to, self._edges = routes_from, routes_to, edges
        self.anim.stop()
        self._step(0.0)
        self.anim.start()

    def stop(self) -> None:
        """Freeze where it is (items keep their interpolated positions) and drop removed items now."""
        if self.running:
            self.anim.stop()
        self._drop_removed()

    def _step(self, value: object) -> None:
        t = float(value)  # type: ignore[arg-type]
        items = self.view.items_by_id
        for key, ((ax, ay), (bx, by)) in self._moves.items():
            item = items.get(key)
            if item is not None:
                item.setPos(ax + (bx - ax) * t, ay + (by - ay) * t)
        for key in self._fade_in:
            item = items.get(key)
            if item is not None:
                item.setOpacity(t)
        for item in self._removed:
            item.setOpacity(1.0 - t)
        self.view.edges_item.interpolate(self._routes_from, self._routes_to, t, self._edges)

    def _finish(self) -> None:
        self._step(1.0)
        self._drop_removed()
        self._moves, self._fade_in = {}, set()

    def _drop_removed(self) -> None:
        scene = self.view.scene()
        for item in self._removed:
            if item.scene() is scene:
                scene.removeItem(item)
        self._removed = []


class GraphView(QGraphicsView):
    """See the module docstring."""

    nodeActivated = Signal(str)  # left-click (no drag) or Enter on the current node
    nodeContextRequested = Signal(str, QPoint)  # right-click / Menu key / Shift+F10, global position
    nodeHovered = Signal(str)  # "" when leaving every node
    currentChanged = Signal(str)
    selectionChanged = Signal(frozenset)  # keys
    zoomChanged = Signal(float)

    MIN_ZOOM = 0.02
    MAX_ZOOM = 2.5
    CLICK_SLOP = 4

    def __init__(
        self,
        params: LayoutParams,
        *,
        item_factory: Callable[[str], GraphNodeItem],
        index_method: QGraphicsScene.ItemIndexMethod = QGraphicsScene.ItemIndexMethod.BspTreeIndex,
        reflow: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._params = params
        #: TOP_DOWN only: wrap sibling rows (and the grid) to the viewport width (see the module doc).
        self._reflow = reflow and params.orientation is Orientation.TOP_DOWN
        self._layout_params = params  # what the shown layout was computed with
        #: True after fit_all on a reflowing graph: the overview uses the natural (unwrapped) layout,
        #: because a column wrapped to the drawer is the worst shape to see whole. show_start ends it.
        self._overview = False
        self._specs: list[NodeSpec] = []  # what set_graph last drew (a reflow re-lays it out)
        self.item_factory = item_factory
        scene = QGraphicsScene(self)
        scene.setItemIndexMethod(index_method)
        self.setScene(scene)
        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        lr = params.orientation is Orientation.LEFT_RIGHT
        self.setAlignment(
            (Qt.AlignmentFlag.AlignLeft if lr else Qt.AlignmentFlag.AlignHCenter) | Qt.AlignmentFlag.AlignTop
        )
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setProperty("graphView", True)  # the app stylesheet's thin scroll bars
        self.items_by_id: dict[str, GraphNodeItem] = {}
        self.layout_result = GraphLayout(orientation=params.orientation)
        self._dark = False
        self.edges_item = EdgesItem(dark=self._dark)
        scene.addItem(self.edges_item)
        self.animator = LayoutAnimator(self)
        self._press: tuple[QPoint, str, Qt.KeyboardModifier] | None = None
        self._hover_id = ""
        self._selected: set[str] = set()
        self._current = ""
        self._untouched = True
        self._programmatic = 0
        self._focus_anim: QVariantAnimation | None = None
        self.applies = 0  # instrumentation for tests: apply() calls
        self.horizontalScrollBar().valueChanged.connect(self._scrolled)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)

    # ---------------------------------------------------------------- properties
    @property
    def params(self) -> LayoutParams:
        return self._params

    @property
    def layout_params(self) -> LayoutParams:
        """The parameters the shown layout used: :attr:`params`, re-wrapped to the width when reflowing."""
        return self._layout_params

    @property
    def edges(self) -> EdgesItem:
        """The one edge item (the ledger's former ``edges`` attribute)."""
        return self.edges_item

    @property
    def untouched(self) -> bool:
        return self._untouched

    @contextlib.contextmanager
    def _quiet(self) -> Iterator[None]:
        """Scroll / zoom changes made by the view itself do not count as the user touching it."""
        self._programmatic += 1
        try:
            yield
        finally:
            self._programmatic -= 1

    def _scrolled(self, _value: int) -> None:
        if not self._programmatic:
            self._untouched = False

    # ---------------------------------------------------------------- content
    def set_dark(self, dark: bool) -> None:
        self._dark = dark
        self.edges_item.set_dark(dark)
        for item in self.items_by_id.values():
            item.set_dark(dark)

    def _make_item(self, key: str, size: tuple[float, float]) -> GraphNodeItem:
        item = self.item_factory(key)
        item.set_size(size)
        item.set_dark(self._dark)
        return item

    def set_graph(self, specs: Sequence[NodeSpec]) -> GraphLayout:
        """Full rebuild: clear the scene and draw ``specs`` (display order). Selection survives for the
        keys still present."""
        self.animator.stop()
        scene = self.scene()
        for item in self.items_by_id.values():
            scene.removeItem(item)
        self.items_by_id.clear()
        self._hover_id = ""
        self._specs = list(specs)
        self._layout_params = self._reflowed_params()
        lay = layout_tree(specs, self._layout_params)
        self.layout_result = lay
        self.edges_item.set_routes(lay.routes, lay.edges)
        for key in lay.order:
            item = self._make_item(key, lay.sizes[key])
            item.setPos(*lay.positions[key])
            scene.addItem(item)
            self.items_by_id[key] = item
        self._update_scene_rect()
        self._restore_marks()
        return lay

    def apply(self, specs: Sequence[NodeSpec], *, animate: bool | None = None) -> GraphLayout:
        """Diff ``specs`` against what is shown (by key) and move there, animated unless reduced motion
        (``flash.animations_enabled``) or ``animate=False``. A call during a running animation restarts
        from the current interpolated positions."""
        self.applies += 1
        animate = animations_enabled() if animate is None else animate
        old_routes = dict(self.edges_item.routes)
        self.animator.stop()
        anchor = self.anchor_state()
        self._specs = list(specs)
        self._layout_params = self._reflowed_params()
        lay = layout_tree(specs, self._layout_params)
        scene = self.scene()
        gone = [k for k in self.items_by_id if k not in lay.positions]
        removed: list[GraphNodeItem] = []
        for key in gone:
            item = self.items_by_id.pop(key)
            if animate:
                removed.append(item)
            else:
                scene.removeItem(item)
        moves: dict[str, tuple[_Pos, _Pos]] = {}
        fade_in: set[str] = set()
        for key in lay.order:
            target = lay.positions[key]
            item = self.items_by_id.get(key)
            if item is None:
                item = self._make_item(key, lay.sizes[key])
                self.items_by_id[key] = item
                start = self._spawn_point(key, lay)
                if animate:
                    item.setOpacity(0.0)
                    item.setPos(*start)
                    fade_in.add(key)
                    moves[key] = (start, target)
                else:
                    item.setPos(*target)
                scene.addItem(item)
            else:
                item.set_size(lay.sizes[key])
                item.setOpacity(1.0)
                here = (item.pos().x(), item.pos().y())
                if animate and here != target:
                    moves[key] = (here, target)
                else:
                    item.setPos(*target)
        self.layout_result = lay
        self._update_scene_rect()
        if self._hover_id not in self.items_by_id:
            self._hover_id = ""
        self._restore_marks()
        if animate and (moves or removed or old_routes != lay.routes):
            self.animator.start(moves, fade_in, removed, old_routes, lay.routes, lay.edges)
        else:
            for item in removed:
                scene.removeItem(item)
            self.edges_item.set_routes(lay.routes, lay.edges)
        if self._untouched:
            self.show_start()
        else:
            self.restore_anchor(anchor)
        return lay

    def _spawn_point(self, key: str, lay: GraphLayout) -> _Pos:
        """Where a new item starts: its (already shown) nearest ancestor's current position."""
        parent = lay.parent.get(key)
        while parent is not None:
            item = self.items_by_id.get(parent)
            if item is not None and item.scene() is self.scene():
                return (item.pos().x(), item.pos().y())
            parent = lay.parent.get(parent)
        return lay.positions[key]

    def _update_scene_rect(self) -> None:
        lay = self.layout_result
        m = SCENE_MARGIN
        with self._quiet():
            self.scene().setSceneRect(QRectF(-m, -m, lay.width + 2 * m, lay.height + 2 * m))

    def _restore_marks(self) -> None:
        """Re-apply selection / current / hover marks to the (possibly new) items; drop gone keys."""
        before = frozenset(self._selected)
        self._selected = {k for k in self._selected if k in self.items_by_id}
        if self._current and self._current not in self.items_by_id:
            self._current = ""
            self.currentChanged.emit("")
        for key, item in self.items_by_id.items():
            item.set_state(selected=key in self._selected, current=key == self._current, hovered=key == self._hover_id)
        if frozenset(self._selected) != before:
            self.selectionChanged.emit(frozenset(self._selected))

    def update_nodes(self, keys: Iterable[str]) -> None:
        """Repaint only these items (data changed; no relayout)."""
        for key in keys:
            item = self.items_by_id.get(key)
            if item is not None:
                item.update()

    # ---------------------------------------------------------------- geometry
    def node_at(self, view_pos: QPoint) -> str:
        for item in self.items(view_pos):
            if isinstance(item, GraphNodeItem) and item.key in self.items_by_id:
                return item.key
        return ""

    def node_view_rect(self, key: str) -> QRectF | None:
        item = self.items_by_id.get(key)
        if item is None:
            return None
        return self.mapFromScene(item.mapRectToScene(item.frame_rect())).boundingRect().toRectF()

    def zoom(self) -> float:
        return self.transform().m11()

    def set_zoom(self, value: float) -> None:
        value = max(self.MIN_ZOOM, min(self.MAX_ZOOM, value))
        factor = value / (self.zoom() or 1.0)
        if abs(factor - 1.0) > 1e-6:
            if not self._programmatic:
                self._untouched = False
            with self._quiet():
                self.scale(factor, factor)
            self.zoomChanged.emit(self.zoom())

    def zoom_by(self, factor: float) -> None:
        self.set_zoom(self.zoom() * factor)

    @staticmethod
    def readable_floor() -> float:
        """The lowest zoom a fitted start view may use: card body text (the application font) stays
        >= :data:`READABLE_TEXT_PX` on screen. 0.75 for 9 pt text at 96 dpi; never above 1."""
        px = QFontInfo(QGuiApplication.font()).pixelSize()
        return min(1.0, READABLE_TEXT_PX / px) if px > 0 else 0.75

    def _fit_box(self) -> tuple[float, float, float]:
        """``(width, height, scroll-bar extent)`` the viewport can offer a fitted graph: its size with
        no scroll bar shown, less :data:`FIT_SLACK` (rounding), and what a scroll bar would take."""
        full = self.maximumViewportSize()
        bar = float(max(self.verticalScrollBar().sizeHint().width(), self.horizontalScrollBar().sizeHint().height()))
        return float(full.width() - FIT_SLACK), float(full.height() - FIT_SLACK), bar

    def _reflowed_params(self) -> LayoutParams:
        """:attr:`params`, with (when reflowing) the sibling-row / root wraps and the grid's columns cut
        to the number of standard cards that fit across the viewport at :meth:`readable_floor`
        (quantised: a resize relayouts only when that number changes)."""
        p = self._params
        if not self._reflow or self._overview:
            return p
        w, _h, bar = self._fit_box()
        across = (w - bar) / self.readable_floor() - 2 * SCENE_MARGIN  # scene units; a v-bar may show
        step = p.breadth_extent + p.sibling_gap
        cards = max(1, int((across + p.sibling_gap) // step))
        wrap = cards * step - p.sibling_gap
        return p.replace(
            row_wrap=wrap if p.row_wrap is None else min(p.row_wrap, wrap),
            root_wrap=wrap if p.root_wrap is None else min(p.root_wrap, wrap),
            # a grid block is GAP + cols * (cell + GAP) - GAP wide: one less column than cards fit
            grid_cols=max(1, min(p.grid_cols, int(across // step))),
        )

    def _set_scale(self, value: float) -> None:
        with self._quiet():
            self.resetTransform()
            if abs(value - 1.0) > 1e-9:
                self.scale(value, value)
        self.zoomChanged.emit(self.zoom())

    def _relayout(self) -> None:
        hidden = self.layout_result.hidden
        self.set_graph(self._specs)
        self.layout_result.hidden = hidden

    def fit_all(self) -> None:
        """Whole graph in view, never enlarged past 100%. A reflowing graph switches to its natural
        (unwrapped) layout first: the overview shape (see :attr:`_overview`)."""
        if self._reflow and not self._overview and self.items_by_id:
            self._overview = True
            if self._reflowed_params() != self._layout_params:
                self._relayout()
        rect = self.scene().sceneRect()
        if rect.isEmpty():
            return
        self.stop_focus()
        self._set_scale(self.fit_all_zoom())
        with self._quiet():
            self.centerOn(rect.center())
        self._untouched = True

    def fit_all_zoom(self) -> float:
        """The zoom :meth:`fit_all` would use now (whole scene, never above 100 %)."""
        rect = self.scene().sceneRect()
        if rect.isEmpty():
            return 1.0
        w, h, _bar = self._fit_box()
        # fit what is visible NOW too: scroll bars shown before the fit hide only on a later event
        vp = self.viewport().size()
        w, h = min(w, float(vp.width() - FIT_SLACK)), min(h, float(vp.height() - FIT_SLACK))
        # an explicit fit always shows everything: MIN_ZOOM bounds manual zooming, not the overview
        return max(FIT_MIN_ZOOM, min(w / rect.width(), h / rect.height(), 1.0))

    def focus_target(self, rect: QRectF, *, max_zoom: float = 1.0) -> tuple[float, QPointF]:
        """``(zoom, scene centre)`` that frames the scene ``rect`` with a :data:`SCENE_MARGIN` border:
        clamped to ``[fit_all_zoom(), max_zoom]``, centred on it."""
        w, h, _bar = self._fit_box()
        m = SCENE_MARGIN
        fit = min(w / max(1.0, rect.width() + 2 * m), h / max(1.0, rect.height() + 2 * m))
        return max(self.fit_all_zoom(), min(fit, max_zoom)), rect.center()

    def view_centre(self) -> QPointF:
        """The scene point at the viewport's centre."""
        return self.mapToScene(self.viewport().rect().center())

    def rect_in_view(self, rect: QRectF) -> bool:
        """True when the scene ``rect`` is wholly inside the viewport now (to a pixel or two)."""
        shown = self.mapFromScene(rect).boundingRect()
        return self.viewport().rect().adjusted(-2, -2, 2, 2).contains(shown)

    def focus_on(self, rect: QRectF, *, max_zoom: float = 1.0, animate: bool = False) -> None:
        """Bring the scene ``rect`` into view (module docstring; :meth:`focus_target`)."""
        if rect.isEmpty() or self.scene().sceneRect().isEmpty():
            return
        self.move_view_to(*self.focus_target(rect, max_zoom=max_zoom), animate=animate)

    def move_view_to(
        self, zoom: float, centre: QPointF, *, animate: bool = False, settle: Callable[[], None] | None = None
    ) -> None:
        """Zoom to ``zoom`` centred on the scene point ``centre``: eased over :data:`FOCUS_MS` when
        ``animate`` and motion is allowed, else at once. Leaves the view untouched; a user scroll /
        zoom during the animation stops it where it is. ``settle`` runs when an animation ends with the
        view still untouched (to re-snap a target whose geometry moved meanwhile)."""
        self.stop_focus()
        self._untouched = True
        if not (animate and animations_enabled() and self.isVisible()):
            self._set_scale(zoom)
            with self._quiet():
                self.centerOn(centre)
            return
        z0, c0 = self.zoom(), self.view_centre()
        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(FOCUS_MS)
        anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

        def step(value: object) -> None:
            if not self._untouched:  # the user took over: leave the view where it is
                anim.stop()
                return
            t = float(value)  # type: ignore[arg-type]
            self._set_scale(z0 + (zoom - z0) * t)
            with self._quiet():
                self.centerOn(QPointF(c0.x() + (centre.x() - c0.x()) * t, c0.y() + (centre.y() - c0.y()) * t))

        def done() -> None:
            if self._focus_anim is anim:
                self._focus_anim = None
            if settle is not None and self._untouched:
                settle()

        anim.valueChanged.connect(step)
        anim.finished.connect(done)
        self._focus_anim = anim
        anim.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)

    def stop_focus(self) -> None:
        """Stop a running :meth:`focus_on` animation where it is."""
        anim, self._focus_anim = self._focus_anim, None
        if anim is not None:
            with contextlib.suppress(RuntimeError):  # already deleted (finished)
                anim.stop()

    @property
    def focusing(self) -> bool:
        """True while an animated :meth:`focus_on` runs."""
        anim = self._focus_anim
        try:
            return anim is not None and anim.state() == QVariantAnimation.State.Running
        except RuntimeError:  # deleted when it finished
            return False

    def start_zoom(self) -> tuple[float, bool]:
        """``(zoom, fitted)`` of the start view (module docstring): the fitted zoom when it is at least
        :meth:`readable_floor`, else ``(1.0, False)``."""
        rect = self.scene().sceneRect()
        w, h, bar = self._fit_box()
        floor = self.readable_floor()
        gw, gh = rect.width(), rect.height()
        if self._params.orientation is Orientation.TOP_DOWN:
            s = min(1.0, w / gw)  # fit the width ...
            if gh * s > h:  # ... a vertical scroll bar will show: fit the width beside it
                s = min(1.0, (w - bar) / gw)
        else:
            s = min(1.0, w / gw, h / gh)  # the whole graph ...
            if s < floor:  # ... else its height (all siblings), scrolling along depth from the root,
                s = min(1.0, h / gh)
                if gw * s > w:
                    s = min(1.0, (h - bar) / gh)
                # ... but never so large that the root's first child column is cut at the right edge,
                # and never under the readable floor (anchored at the root's left edge by show_start)
                p = self._params
                columns = 2 * p.depth_extent + p.level_gap + 2 * SCENE_MARGIN
                return (max(floor, min(s, w / columns)), True)
        return (s, True) if s >= floor else (1.0, False)

    def show_start(self) -> None:
        """The start view (module docstring). TOP_DOWN: fitted to the width, top-aligned, else 100% at
        the first root (the ledger's ``show_top``); LEFT_RIGHT: anchored at the left-top corner."""
        if self._overview:  # leaving the fit-all overview: back to the readable, wrapped layout
            self._overview = False
            if self._reflow and self.items_by_id and self._reflowed_params() != self._layout_params:
                self._relayout()
        rect = self.scene().sceneRect()
        if rect.isEmpty():
            return
        zoom, fitted = self.start_zoom()
        self._set_scale(zoom)
        vp = self.viewport().rect()
        half_h = vp.height() / 2.0 / zoom
        with self._quiet():
            if self._params.orientation is Orientation.LEFT_RIGHT:
                self.centerOn(QPointF(rect.left() + vp.width() / 2.0 / zoom, rect.top() + half_h))
            elif fitted:
                self.centerOn(QPointF(rect.center().x(), rect.top() + half_h))
            else:
                first = next(iter(self.items_by_id.values()), None)
                x = first.sceneBoundingRect().center().x() if first is not None else rect.center().x()
                self.centerOn(QPointF(x, rect.top() + half_h))
                self._clear_left_edge()
        self._untouched = True

    def _clear_left_edge(self) -> None:
        """Scroll so no card is cut by the viewport's LEFT edge: the leftmost partly visible card starts
        ``SHAPE.pane_padding`` in (a cut shows only on the right, next to the scroll bar's "more")."""
        pad = theme.SHAPE.pane_padding
        width = self.viewport().width()
        cut = [
            r.left()
            for key in self.items_by_id
            if (r := self.node_view_rect(key)) is not None and r.left() < pad and r.right() > 0 and r.left() > -width
        ]
        if cut:
            h = self.horizontalScrollBar()
            h.setValue(h.value() - round(pad - min(cut)))

    def ensure_node_visible(self, key: str, margin: int = 24) -> None:
        item = self.items_by_id.get(key)
        if item is not None:
            self.ensureVisible(item.mapRectToScene(item.frame_rect()), margin, margin)

    def anchor_state(self) -> object:
        """``(zoom, scene point)``: the viewport's top-left (LEFT_RIGHT) or centre (TOP_DOWN)."""
        vp = self.viewport().rect()
        point = vp.topLeft() if self._params.orientation is Orientation.LEFT_RIGHT else vp.center()
        return (self.zoom(), self.mapToScene(point), self._params.orientation)

    def restore_anchor(self, state: object) -> None:
        zoom, scene_point, orientation = state  # type: ignore[misc]
        with self._quiet():
            if abs(self.zoom() - zoom) > 1e-9:
                self.resetTransform()
                self.scale(zoom, zoom)
            if orientation is Orientation.LEFT_RIGHT:
                for _ in range(2):  # a scroll-bar range change after the first pass needs a second
                    now = self.mapToScene(self.viewport().rect().topLeft())
                    dx, dy = (scene_point.x() - now.x()) * zoom, (scene_point.y() - now.y()) * zoom
                    h, v = self.horizontalScrollBar(), self.verticalScrollBar()
                    h.setValue(h.value() + round(dx))
                    v.setValue(v.value() + round(dy))
            else:
                self.centerOn(scene_point)

    # ---------------------------------------------------------------- selection / focus
    def selected_keys(self) -> frozenset[str]:
        return frozenset(self._selected)

    def set_selected(self, keys: Iterable[str], *, current: str | None = None) -> None:
        new = {k for k in keys if k in self.items_by_id}
        changed = new != self._selected
        for key in self._selected ^ new:
            item = self.items_by_id.get(key)
            if item is not None:
                item.set_state(selected=key in new)
        self._selected = new
        if current is not None:
            self._set_current_key(current)
        if changed:
            self.selectionChanged.emit(frozenset(new))

    def current_key(self) -> str:
        return self._current

    def set_current(self, key: str, *, select: bool = True) -> None:
        if key and key not in self.items_by_id:
            return
        if select:
            self.set_selected({key} if key else set(), current=key)
        else:
            self._set_current_key(key)

    def _set_current_key(self, key: str) -> None:
        if key and key not in self.items_by_id:
            key = ""
        if key == self._current:
            return
        old = self.items_by_id.get(self._current)
        if old is not None:
            old.set_state(current=False)
        self._current = key
        new = self.items_by_id.get(key)
        if new is not None:
            new.set_state(current=True)
        self.currentChanged.emit(key)

    def accessible_text(self, key: str) -> str:
        """Hook: what a screen reader announces for ``key`` while arrowing through the graph."""
        return key

    def _announce(self, key: str) -> None:
        text = self.accessible_text(key)
        if not text:
            return
        self.setAccessibleName(text)
        with contextlib.suppress(Exception):  # accessibility is best effort (offscreen has no bridge)
            QAccessible.updateAccessibility(QAccessibleEvent(self, QAccessible.Event.NameChanged))
            QAccessible.updateAccessibility(QAccessibleEvent(self, QAccessible.Event.Focus))

    # ---------------------------------------------------------------- keyboard
    def expand_for_navigation(self, key: str) -> bool:
        """Hook: expand a collapsed ``key`` before moving deeper; True when the layout changed."""
        return False

    def _go(self, key: str) -> None:
        if not key:
            return
        self.set_current(key, select=True)
        self.ensure_node_visible(key)
        self._announce(key)

    def _breadth(self, key: str) -> float:
        x, y = self.layout_result.positions[key]
        return x if self._params.orientation is Orientation.TOP_DOWN else y

    def _sibling(self, key: str, step: int) -> str:
        lay = self.layout_result
        sibs = lay.children.get(lay.parent.get(key), [])
        if key in sibs:
            i = sibs.index(key) + step
            if 0 <= i < len(sibs):
                return sibs[i]
        depth = lay.depth.get(key)
        here = self._breadth(key)
        same = [k for k in lay.order if lay.depth.get(k) == depth and k != key]
        if step < 0:
            before = [k for k in same if self._breadth(k) < here]
            return max(before, key=self._breadth, default="")
        after = [k for k in same if self._breadth(k) > here]
        return min(after, key=self._breadth, default="")

    def navigate(self, action: str) -> str:
        """Move the current node: ``deeper`` / ``shallower`` / ``prev`` / ``next`` / ``home`` / ``end``.
        Returns the new current key ("" when nothing moved)."""
        lay = self.layout_result
        if not lay.order:
            return ""
        cur = self._current if self._current in self.items_by_id else ""
        if action == "end":
            target = lay.order[-1]
        elif not cur or action == "home":  # nothing current yet: any move starts at the first node
            target = lay.order[0]
        elif action == "deeper":
            kids = lay.children.get(cur) or []
            if not kids and self.expand_for_navigation(cur):
                kids = self.layout_result.children.get(cur) or []
            target = kids[0] if kids else ""
        elif action == "shallower":
            target = lay.parent.get(cur) or ""
        elif action in ("prev", "next"):
            target = self._sibling(cur, -1 if action == "prev" else 1)
        else:
            return ""
        if target:
            self._go(target)
        return target

    def _nav_action(self, key: int) -> str:
        td = self._params.orientation is Orientation.TOP_DOWN
        table = {
            Qt.Key.Key_Down: "deeper" if td else "next",
            Qt.Key.Key_Up: "shallower" if td else "prev",
            Qt.Key.Key_Right: "next" if td else "deeper",
            Qt.Key.Key_Left: "prev" if td else "shallower",
            Qt.Key.Key_Home: "home",
            Qt.Key.Key_End: "end",
        }
        return table.get(Qt.Key(key), "")

    def node_global_centre(self, key: str) -> QPoint:
        rect = self.node_view_rect(key)
        local = rect.center().toPoint() if rect is not None else self.viewport().rect().center()
        return self.viewport().mapToGlobal(local)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        key = event.key()
        mods = event.modifiers()
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.zoom_by(1.2)
            return
        if key == Qt.Key.Key_Minus:
            self.zoom_by(1 / 1.2)
            return
        if key == Qt.Key.Key_0:
            self.fit_all()
            return
        action = self._nav_action(key)
        if action and self.items_by_id:
            self._untouched = False
            self.navigate(action)
            event.accept()
            return
        cur = self._current if self._current in self.items_by_id else ""
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and cur:
            self.nodeActivated.emit(cur)
            event.accept()
            return
        if (key == Qt.Key.Key_Menu or (key == Qt.Key.Key_F10 and mods & Qt.KeyboardModifier.ShiftModifier)) and cur:
            self.nodeContextRequested.emit(cur, self.node_global_centre(cur))
            event.accept()
            return
        if key == Qt.Key.Key_Space and cur:
            if mods & Qt.KeyboardModifier.ControlModifier:
                self.set_selected(self._selected ^ {cur})
            else:
                self.set_selected(self._selected | {cur})
            event.accept()
            return
        super().keyPressEvent(event)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().focusInEvent(event)
        self.update_nodes([self._current])

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().focusOutEvent(event)
        self.update_nodes([self._current])

    # ---------------------------------------------------------------- mouse
    def wheelEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120.0
            if steps:
                self.zoom_by(1.15**steps)
            event.accept()
            return
        self._untouched = False
        super().wheelEvent(event)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        pos = event.position().toPoint()
        self._press = (
            (pos, self.node_at(pos), event.modifiers()) if event.button() == Qt.MouseButton.LeftButton else None
        )
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().mouseReleaseEvent(event)
        press, self._press = self._press, None
        if press is None or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        start, key, mods = press
        if (pos - start).manhattanLength() <= self.CLICK_SLOP and key and self.node_at(pos) == key:
            self._clicked(key, mods)
        self.viewport().setCursor(
            Qt.CursorShape.PointingHandCursor if self.node_at(pos) else Qt.CursorShape.OpenHandCursor
        )

    def _clicked(self, key: str, mods: Qt.KeyboardModifier) -> None:
        if mods & Qt.KeyboardModifier.ControlModifier:
            self.set_selected(self._selected ^ {key}, current=key)
            return
        if mods & Qt.KeyboardModifier.ShiftModifier and self._current in self.items_by_id:
            order = self.layout_result.order
            a, b = order.index(self._current), order.index(key)
            lo, hi = min(a, b), max(a, b)
            self.set_selected(self._selected | set(order[lo : hi + 1]))
            self._set_current_key(key)
            return
        self.set_current(key, select=True)
        self.nodeActivated.emit(key)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().mouseMoveEvent(event)
        if event.buttons() & Qt.MouseButton.LeftButton:
            if (
                self._press is not None
                and (event.position().toPoint() - self._press[0]).manhattanLength() > self.CLICK_SLOP
            ):
                self._untouched = False
            return  # panning
        key = self.node_at(event.position().toPoint())
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if key else Qt.CursorShape.OpenHandCursor)
        self._set_hover(key)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self._set_hover("")
        super().leaveEvent(event)

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        key = self.node_at(event.pos())
        if key:
            if key not in self._selected:
                self.set_current(key, select=True)
            else:
                self._set_current_key(key)
            self.nodeContextRequested.emit(key, event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)

    def _set_hover(self, key: str) -> None:
        if key == self._hover_id:
            return
        old = self.items_by_id.get(self._hover_id)
        if old is not None:
            old.set_state(hovered=False)
        self._hover_id = key
        new = self.items_by_id.get(key)
        if new is not None:
            new.set_state(hovered=True)
        self.nodeHovered.emit(key)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        with self._quiet():
            super().resizeEvent(event)
        # The first show (and a drawer-width change) arrives after set_graph/apply already chose the
        # initial view at a provisional size: while the user has not scrolled or zoomed, choose again
        # (re-wrapping a reflowing graph first when another number of cards now fits across).
        if not (self._untouched and self.items_by_id):
            return
        if self._overview:  # a resize (or a scroll bar coming and going) keeps the fit-all overview
            self.fit_all()
            return
        if self._reflow and self._reflowed_params() != self._layout_params:
            hidden = self.layout_result.hidden
            self.set_graph(self._specs)
            self.layout_result.hidden = hidden
        if not self.scene().sceneRect().isEmpty():
            self.show_start()
