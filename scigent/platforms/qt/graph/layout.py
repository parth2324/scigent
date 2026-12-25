"""Pure tree layout shared by the ledger (top-down) and the Subagents pane (left-to-right). No Qt.

The algorithm is the ledger's tidy layered tree (formerly ``workspace.ledger.layout_ledger``), lifted
and parameterised. It works in ABSTRACT axes:

* ``u`` = BREADTH: siblings sit side by side along it;
* ``v`` = DEPTH: children sit after their parent along it.

The last step maps ``(u, v)`` to scene ``(x, y)``: ``TOP_DOWN`` is ``x = u, y = v``; ``LEFT_RIGHT`` is
``x = v, y = u``. Routes map point by point, so orthogonal routes stay orthogonal (a ledger edge that
leaves a parent's bottom edge leaves its RIGHT edge in ``LEFT_RIGHT``).

Rules (docs/SUBAGENTS_GRAPH.md §2.1):

1. Uniform extent along depth, variable extent along breadth (``NodeSpec.breadth``; ``None`` = the
   standard extent). Every node at depth ``d`` shares one depth coordinate unless a grid block or a
   wrapped row pushes it further along depth.
2. No recursion: measuring is a post-order pass and placing a pre-order pass over explicit stacks, so
   an uncapped delegation depth cannot raise ``RecursionError``.
3. Spec order is child order (and root order).
4. Unknown parents and cycles become roots (every node on a parent cycle is a root).

``parent_align="center"`` centres a parent over its first-row children (the ledger look);
``"first"`` puts a parent level with its first child, which makes the layout STABLE under appends:
inserting a node never moves an existing node along depth, nodes before it in pre-order do not move,
and nodes after it only move further along breadth.
"""

from __future__ import annotations

import dataclasses
import enum
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

__all__ = [
    "GraphLayout",
    "LayoutParams",
    "NodeSpec",
    "Orientation",
    "layout_tree",
    "transpose",
]


class Orientation(enum.Enum):
    TOP_DOWN = "top_down"  # ledger
    LEFT_RIGHT = "left_right"  # subagents


@dataclass(frozen=True, slots=True)
class LayoutParams:
    orientation: Orientation = Orientation.TOP_DOWN
    node_w: float = 208.0  # scene width of a standard node (both orientations)
    node_h: float = 58.0  # scene height of a standard node
    sibling_gap: float = 20.0  # between siblings, along breadth (ledger H_GAP)
    level_gap: float = 36.0  # between a parent and its children, along depth (ledger V_GAP)
    root_gap: float = 40.0
    grid_min_children: int | None = 5  # None: never stack leaves in a grid
    grid_cols: int = 3
    row_wrap: float | None = 1400.0  # None: sibling blocks never wrap
    root_wrap: float | None = 1600.0
    parent_align: Literal["center", "first"] = "center"  # "first": parent aligned with its first child

    def replace(self, **changes: Any) -> LayoutParams:
        return dataclasses.replace(self, **changes)

    @property
    def breadth_extent(self) -> float:
        """A standard node's extent along breadth (its width TOP_DOWN, its height LEFT_RIGHT)."""
        return self.node_w if self.orientation is Orientation.TOP_DOWN else self.node_h

    @property
    def depth_extent(self) -> float:
        """Every node's extent along depth (its height TOP_DOWN, its width LEFT_RIGHT)."""
        return self.node_h if self.orientation is Orientation.TOP_DOWN else self.node_w


@dataclass(frozen=True, slots=True)
class NodeSpec:
    key: str
    parent: str | None  # EFFECTIVE parent (already filtered by the caller); None = root
    breadth: float | None = None  # this node's extent along breadth; None = the standard extent


@dataclass
class GraphLayout:
    """Layout result in scene coordinates (a superset of the ledger's former ``GraphLayout``)."""

    positions: dict[str, tuple[float, float]] = field(default_factory=dict)  # top-left
    sizes: dict[str, tuple[float, float]] = field(default_factory=dict)  # (w, h)
    #: (parent, child, via_grid): grid edges enter the child from the gutter beside it
    edges: list[tuple[str, str, bool]] = field(default_factory=list)
    #: (parent, child) -> the orthogonal polyline the edge follows (parent exit side ... child)
    routes: dict[tuple[str, str], list[tuple[float, float]]] = field(default_factory=dict)
    depth: dict[str, int] = field(default_factory=dict)
    parent: dict[str, str | None] = field(default_factory=dict)
    children: dict[str | None, list[str]] = field(default_factory=dict)  # ordered (keyboard navigation)
    order: list[str] = field(default_factory=list)  # pre-order (Tab / Home / End)
    width: float = 0.0
    height: float = 0.0
    hidden: int = 0  # nodes the caller filtered out (ledger: superseded)
    orientation: Orientation = Orientation.TOP_DOWN


# ------------------------------------------------------------------------------------------ helpers
_Block = tuple[Any, float, float]  # (payload, extent along breadth, extent along depth)


def _pack_rows(blocks: list[_Block], wrap: float | None, gap: float) -> list[list[_Block]]:
    """Greedy rows of blocks no wider (along breadth) than ``wrap``; a single wider block gets a row
    of its own. ``wrap=None`` never wraps."""
    if wrap is None:
        return [blocks] if blocks else []
    rows: list[list[_Block]] = []
    cur: list[_Block] = []
    cur_w = 0.0
    for block in blocks:
        w = block[1]
        if cur and cur_w + gap + w > wrap:
            rows.append(cur)
            cur, cur_w = [], 0.0
        cur_w = w if not cur else cur_w + gap + w
        cur.append(block)
    if cur:
        rows.append(cur)
    return rows


def _row_width(row: list[_Block], gap: float) -> float:
    return sum(b[1] for b in row) + gap * (len(row) - 1)


def _effective_parents(specs: Sequence[NodeSpec]) -> tuple[list[str], dict[str, str | None], dict[str, float | None]]:
    """Keys in spec order (first wins on duplicates), parents with unknown ones and cycles as roots."""
    keys: list[str] = []
    parent: dict[str, str | None] = {}
    breadth: dict[str, float | None] = {}
    for s in specs:
        if s.key in parent:
            continue
        keys.append(s.key)
        parent[s.key] = s.parent
        breadth[s.key] = s.breadth
    for k in keys:
        if parent[k] is not None and parent[k] not in parent:
            parent[k] = None
    # cycles: colour walk; every node ON a cycle becomes a root (its tail still hangs under it)
    state: dict[str, int] = {}  # 1 = on the current walk, 2 = done
    for k in keys:
        if k in state:
            continue
        path: list[str] = []
        cur: str | None = k
        while cur is not None and cur not in state:
            state[cur] = 1
            path.append(cur)
            cur = parent[cur]
        if cur is not None and state.get(cur) == 1:  # closed a loop: cur .. end of path
            loop = path[path.index(cur) :]
            for n in loop:
                parent[n] = None
        for n in path:
            state[n] = 2
    return keys, parent, breadth


# ------------------------------------------------------------------------------------------ layout
def layout_tree(specs: Sequence[NodeSpec], params: LayoutParams) -> GraphLayout:
    """Lay ``specs`` (display order) out as a tidy layered tree; see the module docstring.

    Each parent's children are laid out as BLOCKS: its LEAF children (when there are at least
    ``grid_min_children``) stack into one grid block, first; every other child (a subtree, or a leaf of
    a small family) is its own block. Blocks flow along breadth and wrap onto further rows past
    ``row_wrap`` (roots likewise past ``root_wrap``). Edges into a wrapped row run along a trunk in the
    gutter before the children, never through a sibling.
    """
    p = params
    B = p.breadth_extent
    D = p.depth_extent
    GAP = p.sibling_gap
    LGAP = p.level_gap
    keys, parent, breadth_of = _effective_parents(specs)
    out = GraphLayout(parent=dict(parent), orientation=p.orientation)
    children: dict[str | None, list[str]] = {None: []}
    for k in keys:
        children[k] = []
    for k in keys:
        children[parent[k]].append(k)
    out.children = children
    bre: dict[str, float] = {k: (B if breadth_of[k] is None else float(breadth_of[k])) for k in keys}  # type: ignore[arg-type]
    roots = children[None]

    # pre-order (also the iteration order for the post-order measure pass)
    order: list[str] = []
    stack = list(reversed(roots))
    while stack:
        n = stack.pop()
        order.append(n)
        stack.extend(reversed(children[n]))
    out.order = order

    widths: dict[str, float] = {}
    heights: dict[str, float] = {}
    plans: dict[str, tuple[list[list[_Block]], float, float]] = {}
    grid_min = p.grid_min_children

    def grid_shape(leaves: tuple[str, ...]) -> tuple[int, float, float, float]:
        cols = min(p.grid_cols, len(leaves))
        rows = -(-len(leaves) // cols)
        cell = max(bre[k] for k in leaves)
        return cols, GAP + cols * cell + (cols - 1) * GAP, rows * D + (rows - 1) * (LGAP / 2.0), cell

    # ---- measure (post-order: reversed pre-order visits every child before its parent)
    for nid in reversed(order):
        kids = children[nid]
        if not kids:
            widths[nid], heights[nid] = bre[nid], D
            continue
        leaves = [k for k in kids if not children[k]]
        blocks: list[_Block] = []
        if grid_min is not None and len(leaves) >= grid_min:
            _cols, gw, gh, _cell = grid_shape(tuple(leaves))
            blocks.append((("grid", tuple(leaves)), gw, gh))
            blocks.extend((("node", k), widths[k], heights[k]) for k in kids if children[k])
        else:
            blocks.extend((("node", k), widths[k], heights[k]) for k in kids)
        rows = _pack_rows(blocks, p.row_wrap, GAP)
        area_w = max(_row_width(r, GAP) for r in rows)
        area_h = sum(max(b[2] for b in r) for r in rows) + LGAP * (len(rows) - 1)
        plans[nid] = (rows, area_w, area_h)
        widths[nid] = max(bre[nid], area_w)
        heights[nid] = D + LGAP + area_h

    # ---- place, pass 1 (pre-order): block origin of every node, grid leaves final
    origin: dict[str, tuple[float, float]] = {}  # (block left along breadth, top along depth)
    pos: dict[str, tuple[float, float]] = {}  # abstract (u, v) top-left
    pending: dict[str, list[tuple[str, str, int, float]]] = {}  # nid -> (kind, child, row index, row top)
    #: nid -> its first-row children: (child key, None) or (None, (left, breadth)) for a grid's end cells
    row0: dict[str, list[tuple[str | None, tuple[float, float] | None]]] = {}
    area_left_of: dict[str, float] = {}
    grid_cells: dict[str, float] = {}

    def place_roots() -> None:
        root_rows = _pack_rows([(r, widths[r], heights[r]) for r in roots], p.root_wrap, p.root_gap)
        v = 0.0
        for row in root_rows:
            left = 0.0
            for root, rw, _rh in row:
                origin[root] = (left, v)
                out.depth[root] = 0
                left += rw + p.root_gap
            out.width = max(out.width, _row_width(row, p.root_gap))
            v += max(b[2] for b in row) + LGAP * 1.5
        out.height = max(0.0, v - LGAP * 1.5)

    place_roots()
    for nid in order:
        if nid in grid_cells:  # a grid leaf: placed (finally) by its parent
            continue
        left, v = origin[nid]
        w = widths[nid]
        bn = bre[nid]
        pos[nid] = (left + (w - bn) / 2.0, v) if p.parent_align == "center" else (left, v)
        if nid not in plans:
            continue
        rows, area_w, _area_h = plans[nid]
        area_left = left + (w - area_w) / 2.0 if p.parent_align == "center" else left
        area_left_of[nid] = area_left
        ry = v + D + LGAP
        firsts: list[tuple[str | None, tuple[float, float] | None]] = []
        pend: list[tuple[str, str, int, float]] = []
        depth = out.depth[nid]
        for r_index, row in enumerate(rows):
            x = area_left
            for payload, bw, _bh in row:
                kind, value = payload
                if kind == "grid":
                    cols, _gw, _gh, cell = grid_shape(value)
                    for i, k in enumerate(value):
                        rr, cc = divmod(i, cols)
                        pos[k] = (x + GAP + cc * (cell + GAP), ry + rr * (D + LGAP / 2.0))
                        out.depth[k] = depth + 1
                        grid_cells[k] = cell
                        pend.append(("grid", k, r_index, ry))
                    if r_index == 0:
                        first = x + GAP
                        last = x + GAP + (cols - 1) * (cell + GAP)
                        firsts.append((None, (first, cell)))
                        firsts.append((None, (last, cell)))
                else:
                    origin[value] = (x, ry)
                    out.depth[value] = depth + 1
                    pend.append(("node", value, r_index, ry))
                    if r_index == 0:
                        firsts.append((value, None))  # its final position is known in pass 2
                x += bw + GAP
            ry += max(b[2] for b in row) + LGAP
        pending[nid] = pend
        row0[nid] = firsts

    # ---- place, pass 2 (post-order): centre parents over their final first-row children, routes
    routes: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for nid in reversed(order):
        if nid not in plans:
            continue
        v = origin[nid][1]
        bn = bre[nid]
        if p.parent_align == "center":
            lefts = [(pos[k][0], bre[k]) if k is not None else fixed for k, fixed in row0[nid]]  # type: ignore[misc]
            if lefts:
                if all(b == bn for _l, b in lefts):  # uniform: the ledger's exact formula
                    pos[nid] = ((min(a for a, _b in lefts) + max(a for a, _b in lefts)) / 2.0, v)
                else:  # centred over the span of the first-row extents
                    span = (min(a for a, _b in lefts) + max(a + b for a, b in lefts)) / 2.0
                    pos[nid] = (span - bn / 2.0, v)
                # never outside its own block (variable breadths can skew the span)
                block_left = origin[nid][0]
                u = min(max(pos[nid][0], block_left), block_left + widths[nid] - bn)
                if u != pos[nid][0]:
                    pos[nid] = (u, v)
        px, _pv = pos[nid]
        start = (px + bn / 2.0, v + D)
        bus = v + D + LGAP / 2.0
        trunk = area_left_of[nid] - GAP / 2.0
        for kind, k, r_index, row_top in pending[nid]:
            cx, cy = pos[k]
            if kind == "grid":
                gutter = cx - GAP / 2.0
                mid = cy + D / 2.0
                routes[(nid, k)] = [start, (start[0], bus), (gutter, bus), (gutter, mid), (cx, mid)]
                continue
            centre = cx + bre[k] / 2.0
            if r_index == 0:
                routes[(nid, k)] = [start, (start[0], bus), (centre, bus), (centre, cy)]
            else:
                row_bus = row_top - LGAP / 2.0
                routes[(nid, k)] = [
                    start,
                    (start[0], bus),
                    (trunk, bus),
                    (trunk, row_bus),
                    (centre, row_bus),
                    (centre, cy),
                ]

    # ---- edges in the ledger's historical order: a child's subtree edges precede its own edge
    edges: list[tuple[str, str, bool]] = []
    for root in roots:
        frames: list[tuple[str, Any]] = [(root, _iter_blocks(plans.get(root)))]
        while frames:
            nid, it = frames[-1]
            item = next(it, None)
            if item is None:
                frames.pop()
                if frames:
                    edges.append((frames[-1][0], nid, False))
                continue
            kind, value = item
            if kind == "grid":
                edges.extend((nid, k, True) for k in value)
            else:
                frames.append((value, _iter_blocks(plans.get(value))))
    out.edges = edges

    # ---- map abstract (u, v) to the scene
    td = p.orientation is Orientation.TOP_DOWN
    if td:
        out.positions = {k: pos[k] for k in order}
        out.sizes = {k: (bre[k], D) for k in order}
        out.routes = routes
    else:
        out.positions = {k: (pos[k][1], pos[k][0]) for k in order}
        out.sizes = {k: (D, bre[k]) for k in order}
        out.routes = {e: [(b, a) for a, b in r] for e, r in routes.items()}
        out.width, out.height = out.height, out.width
    return out


def _iter_blocks(plan: tuple[list[list[_Block]], float, float] | None):
    if plan is None:
        return iter(())
    return (payload for row in plan[0] for payload, _w, _h in row)


def transpose(layout: GraphLayout) -> GraphLayout:
    """Swap x/y in positions, sizes, routes and width/height; flip the orientation."""
    flipped = Orientation.LEFT_RIGHT if layout.orientation is Orientation.TOP_DOWN else Orientation.TOP_DOWN
    return GraphLayout(
        positions={k: (y, x) for k, (x, y) in layout.positions.items()},
        sizes={k: (h, w) for k, (w, h) in layout.sizes.items()},
        edges=list(layout.edges),
        routes={e: [(b, a) for a, b in r] for e, r in layout.routes.items()},
        depth=dict(layout.depth),
        parent=dict(layout.parent),
        children={k: list(v) for k, v in layout.children.items()},
        order=list(layout.order),
        width=layout.height,
        height=layout.width,
        hidden=layout.hidden,
        orientation=flipped,
    )
