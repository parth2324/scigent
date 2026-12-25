# Subagents graph (grows to the right): design and file plan

Status: design only (phase B, after the web-removal workflow lands). Written 2026-12-22 from a
read-only pass over `scigent/platforms/qt/**` at HEAD `7c2fc14`. Nothing under `scigent/`, `tests/`
or `packaging/` was changed. Per the repo truth policy this file is orientation: the code it names is
the authority, and each claim below cites the file it was read from.

User decisions this implements (2026-12-22):

* The Subagents pane is drawn as a GRAPH GROWING TO THE RIGHT: the horizontal counterpart of the
  ledger's top-down graph.
* Cards show the status colour and keep the existing flash borders (red while stopping, green on
  start, brighter green on finish).
* Left-click opens the transcript. Right-click gives Stop, with cascade. The ledger's menu does not
  change.
* The ledger and the Subagents pane share ONE graph widget, with an orientation option.
* Visual treatment follows the rounding and accent pass:
  rounder cards, and a thin accent-coloured rounded border on the active or selected item. The accent
  is the fixed indigo `#4F46E5` (light) / `#818CF8` (dark).

---

## 1. What exists today

### 1.1 Subagents pane (`scigent/platforms/qt/delegation/`)

| File | Role | Facts the graph must keep |
|---|---|---|
| `model.py` `ChildTreeModel(QAbstractItemModel)` | Delegation tree for ONE host session. The invisible root holds fan-out **group** rows (`key = "fanout:<parent>:<fanout_id>"`) and **child** rows at any depth. | Data arrives as a snapshot (`begin_snapshot` / `apply_snapshot`, where rows touched live win) and as live updates (`upsert`, `apply_progress`). Orphans are adopted when their parent arrives (`_adopt_orphans`: a remove followed by an insert). Rows are only ever **appended** (`_insert_node` uses `row = len(parent.rows)`). |
| | Coalescing | Field changes only mark a row dirty (`_mark_dirty` also marks every ancestor, because aggregates change). A 100 ms single-shot `flush` sends one `dataChanged` per dirty row. A 1 s `_elapsed_timer` sends `dataChanged(COL_ELAPSED)` for active rows and their group, and runs only while something is running or needs you. |
| | Signals | `summaryChanged(ActivitySummary)`, `childChanged(ChildSummary)` (sent after each flush), `transition(key, "started"/"finished")` (live only, never from a snapshot), `pendingChanged(key, "stopping"/"resuming"/None)`. |
| | Roles | `KeyRole`, `KindRole` ("child"/"group"), `ChildRole`, `StatusRole`, `DotStatusRole` (worst status in the subtree: failed > needs-you > running > stopped > done), `AggregateRole` (`SubtreeCounts`), `DetailRole` (persona · tool · N tool uses · tokens), `ProgressRole`, `PendingRole`. |
| | Queries | `descendants(key, active_only=)`, `subtree(key)` (cached), `child(id)`, `pending(id)`, `index_for(key)`, `children_list()`, `group_children(idx)`. |
| `subagents_panel.py` `SubagentsPanel` | Activity strip, toolbar and the `QTreeView` (`self.tree`). | Session following is driven by `hub.activeSessionChanged`. A generation counter guards stale snapshots, and progress that arrives during a load is buffered. Auto-expand: everything on the first snapshot, then only the ancestors of rows that start running. |
| | Stop | `stop_selected()`: roots that a selected ancestor already covers are skipped. One confirmation box (`confirm_cascade`, `QMessageBox` "Stop X and its N running children?") appears only when there are running descendants. `request_stop(id)` stops one row. `stop_child(id)` marks the row and its active descendants `pending="stopping"`, then calls `run_async(core.stop_child)`. On refusal or error, `_after_action` / `_action_failed` clear the pending marks. |
| | Flash wiring | `model.transition` → `flasher.flash(key, kind)`. `model.pendingChanged("stopping")` → flash `stopping`; clearing it → `flasher.stop`. `flasher.updated(keys)` → `_repaint_rows` repaints only those rows. |
| | Transcripts | `open_child(id)` → `hub.request_open_child(id)` → `transcript.SubagentTranscriptsPanel` opens a tab. The tab is loaded on demand. |
| | Actions and keys | `act_open` (Return), `act_stop` (Delete, plus Cmd+Backspace on macOS), `act_resume`, `act_refresh` (F5), Expand all / Collapse all. All are `WidgetWithChildrenShortcut`. |
| | Outbound signals | `summaryChanged(str)`, `activityChanged(ActivitySummary)` (feeds `status_line.DelegationStatusLine`, wired in `shell/main_window.py:515`), `hasChildrenChanged(bool)`. |
| `delegates.py` `ChildItemDelegate` | Two-line task cell, status dot, native progress bar, flash border edges per cell. | `status_icon()` cache; `clear_icon_cache()` on palette change. |
| `../flash.py` `FlashTracker` | ONE `QVariantAnimation` (600 ms period) drives every flashing key. `stopping` pulses until `stop()`. `started` / `finished` run 2 pulses (1.2 s) and then expire. Reduced motion draws a static border. | `paint_flash_border(painter, rect, color, radius=)` already supports rounded borders. `animations_enabled()` is the reduced-motion probe (env `SCIGENT_QT_REDUCE_MOTION`, the Windows SPI setting, `UI_General`). |
| `status_line.py` | The one-line chat status. It shares the flash vocabulary through its own `FlashTracker`. | Unaffected. |

### 1.2 Ledger graph (`scigent/platforms/qt/workspace/ledger.py`)

| Piece | Today |
|---|---|
| Node filter | `shown_nodes()`: the folded top level (`_folded_away`, `_top_level_order`), superseded nodes hidden unless toggled, children re-attached to the nearest shown ancestor, cycle-safe. **Ledger-specific: stays in place.** |
| Layout engine | `layout_ledger()`: a pure tidy layered tree in TOP-DOWN coordinates with uniform `BOX_W × BOX_H = 208 × 58`. Gaps: `H_GAP 20`, `V_GAP 36`, `ROOT_GAP 40`. A parent with ≥ 5 leaf children stacks them in a 3-column **grid** block. Sibling blocks wrap past `ROW_WRAP_W 1400`, and roots wrap past `ROOT_WRAP_W 1600`. A parent is centred over its first-row children. Edges are orthogonal **routes** through a bus at `parent.bottom + V_GAP/2`, a gutter for grid leaves, and a trunk for wrapped rows. The result is `GraphLayout(positions, edges, depth, parent, width, height, hidden, routes)`. Recursion in `measure`/`place` is bounded by the store's depth cap of 16. |
| Edges | `edge_path()`: ONE `QPainterPath` in ONE `QGraphicsPathItem` (z = -1), whatever the node count. |
| Node item | `LedgerNodeItem(QGraphicsItem)`, `DeviceCoordinateCache`. LOD: below `LOD_TEXT_MIN = 0.35` it draws a plain box in the kind hue (accent when selected). Otherwise a rounded rect (radius 7), a 1.4 px border (2.4 when selected or hovered), a kind label, a 2-line title, a fold-group stack offset and a `(+n)` badge. Colours come from `theme.ledger_node_colors(kind, status)`. |
| View | `LedgerGraphView(QGraphicsView)`: `ScrollHandDrag` panning, Ctrl+wheel zoom (×1.15 per step), keys `+`/`-`/`0`. `MIN_ZOOM 0.02`, `MAX_ZOOM 2.5`. `fit_all()` never zooms past 100 %. `show_top()` fits when the result is readable at ≥ 60 %, otherwise shows 100 % at the first root, top-aligned. A click is a press and release on the same node within 4 px. Hover tracking uses `set_state(hovered=)`. Signals: `nodeClicked(str)`, `nodeContextRequested(str, QPoint)`, `nodeHovered(str)`, `zoomChanged(float)`. `set_nodes()` **clears the scene and rebuilds** on every call. |
| Hover card | `LedgerHoverCard(QFrame)`: a frameless `ToolTip` window that stays open while the pointer is over the node or the card. 300 ms show delay, 250 ms hide grace. `show_at()` puts it below the node and flips it above when there is no room. |
| Panel | `LedgerPanel(SessionPanel)`: the draw key `(session, revision, nodes, show_superseded, dark)` skips no-op redraws. Zoom and centre survive a refresh. Left-click → `nodeOpenRequested` → `ledger_node_window.open_ledger_node_window`. Right-click → `nodeMenuRequested` → `ledger_actions.build_ledger_node_menu` plus the panel's "Add note here…". `exec_menu` is a test seam. |
| External surface (must not break) | `tests/qt/workspace/test_ws_ledger_graph.py` imports `BOX_H, BOX_W, LedgerPanel, layout_ledger, provenance_text` and uses `lg.MIN_ZOOM`, `lg.MAX_ZOOM`, `lg.ROW_WRAP_W`, `lg.group_badge`, `panel.view.items_by_id`, `panel.view.set_zoom`. `LedgerPanel` is also imported by `test_ledger_node_window.py`, `test_ws_research_panels.py`, `test_shell_export_share.py` and `workspace/panels.py`. |

### 1.3 A recorded decision this supersedes

`TODO.md` §"The Subagents tab stays a TREE" (2026-12-22) says to keep the hierarchical
`QTreeView`/`ChildTreeModel`. The new decision changes the **view** only. The hierarchy, arbitrary
depth, expand/collapse, auto-expand, aggregates, worst-status colour, cascade stop and flashes all
carry over to the graph, and `ChildTreeModel` stays the single source of truth. The TODO row should
be amended in the same change that lands the graph.

---

## 2. Target shape: one shared graph package

A new package, `scigent/platforms/qt/graph/`, owns everything that does not depend on what a node
*is*. Each use keeps its node painting, its content and its actions. Ownership row to add to
`ARCHITECTURE.md` §5: `graph/`, `tests/qt/graph/` → **workspace** (the current owner of the graph
code), with delegation as a co-consumer.

```
scigent/platforms/qt/graph/
  __init__.py      re-exports the public names below
  layout.py        PURE (no Qt): Orientation, LayoutParams, NodeSpec, GraphLayout, layout_tree(), transpose()
  items.py         GraphNodeItem base, EdgesItem, paint helpers (card frame, badge, overview box), edge_path()
  view.py          GraphView: scene, pan/zoom/fit, hover/click/context, selection + current node,
                   keyboard navigation, incremental apply() with animation, update_nodes()
  hover.py         GraphHoverCard base (window, timers, show_at) + HoverController (delay/grace wiring)
```

Per use:

```
workspace/ledger.py      shown_nodes(), LEDGER_PARAMS, layout_ledger() (thin wrapper), LedgerNodeItem(GraphNodeItem),
                         LedgerHoverCard(GraphHoverCard), LedgerGraphView(GraphView) (compat shim), LedgerPanel
delegation/graph.py      NEW: SUBAGENT_PARAMS, ChildGraphAdapter (model -> specs), ChildCardItem, FanoutPillItem,
                         ChildHoverCard, SubagentsGraphView(GraphView)
delegation/subagents_panel.py   hosts Graph | List in a QStackedWidget, shared actions read the active view's selection
rendering/theme.py       + child_card_colors(status, *, dark) and the radius tokens of the rounding pass
```

### 2.1 Layout core with orientation (`graph/layout.py`)

The layout works in **abstract axes**:

* `u` is the BREADTH axis, where siblings sit side by side.
* `v` is the DEPTH axis, where children sit after their parent.

The algorithm is the current `layout_ledger` body, lifted verbatim and parameterised. The final step
maps `(u, v)` to `(x, y)`:

* `TOP_DOWN`: `x = u`, `y = v`.
* `LEFT_RIGHT`: `x = v`, `y = u`.

Routes are mapped point by point in the same way, so every orthogonal route stays orthogonal. For
example, a ledger edge that leaves the parent's bottom edge leaves the parent's **right** edge in
`LEFT_RIGHT`, runs down a vertical bus at `parent.right + level_gap/2`, and enters the child's
**left** edge.

```python
class Orientation(enum.Enum):
    TOP_DOWN = "top_down"      # ledger
    LEFT_RIGHT = "left_right"  # subagents

@dataclass(frozen=True, slots=True)
class LayoutParams:
    orientation: Orientation = Orientation.TOP_DOWN
    node_w: float = 208.0            # scene width of a standard node (both orientations)
    node_h: float = 58.0             # scene height of a standard node
    sibling_gap: float = 20.0        # between siblings, along breadth (ledger H_GAP)
    level_gap: float = 36.0          # between a parent and its children, along depth (ledger V_GAP)
    root_gap: float = 40.0
    grid_min_children: int | None = 5   # None: never stack leaves in a grid
    grid_cols: int = 3
    row_wrap: float | None = 1400.0     # None: sibling blocks never wrap
    root_wrap: float | None = 1600.0
    parent_align: Literal["center", "first"] = "center"  # "first": parent aligned with its first child

@dataclass(frozen=True, slots=True)
class NodeSpec:
    key: str
    parent: str | None          # EFFECTIVE parent (already filtered by the caller); None = root
    breadth: float | None = None  # this node's extent along breadth; None = the standard extent

@dataclass
class GraphLayout:                       # superset of today's ledger GraphLayout (same field names)
    positions: dict[str, tuple[float, float]]           # top-left, scene coords
    sizes: dict[str, tuple[float, float]]               # w, h per node
    edges: list[tuple[str, str, bool]]                  # (parent, child, via_grid)
    routes: dict[tuple[str, str], list[tuple[float, float]]]
    depth: dict[str, int]
    parent: dict[str, str | None]
    children: dict[str | None, list[str]]               # NEW: ordered, for keyboard navigation
    order: list[str]                                    # NEW: pre-order, for Tab / Home / End
    width: float; height: float
    hidden: int = 0
    orientation: Orientation = Orientation.TOP_DOWN

def layout_tree(specs: Sequence[NodeSpec], params: LayoutParams) -> GraphLayout: ...
def transpose(layout: GraphLayout) -> GraphLayout: ...   # swaps x/y in positions, sizes, routes, width/height
```

Rules for the generalisation, kept deliberately small:

1. **Uniform extent along depth, variable extent along breadth.** Every node at depth `d` shares one
   depth coordinate, so columns (LR) or rows (TD) line up. A node may be thinner along breadth: the
   subagent fan-out *pill* is 28 px tall against a 64 px card. The ledger passes `breadth=None`
   everywhere, so its output does not change.
2. **No recursion.** `measure` and `place` become an explicit post-order stack followed by a
   pre-order stack. The ledger was safe at depth 16, but delegation depth is not capped in the
   contract (`ChildSummary.depth`).
3. **Spec order is child order.** Callers pass specs in display order: seq order for the ledger,
   model row order for subagents.
4. Unknown parents and cycles become roots, as `shown_nodes` already does for the ledger. The core
   guards against this too, so a bad snapshot cannot hang the GUI.

Presets:

```python
LEDGER_PARAMS = LayoutParams()  # == today's constants; TOP_DOWN, grid on, wrap on, centred
SUBAGENT_PARAMS = LayoutParams(
    orientation=Orientation.LEFT_RIGHT,
    node_w=216.0, node_h=64.0,          # card; the fan-out pill passes breadth=28
    sibling_gap=10.0, level_gap=40.0, root_gap=18.0,
    grid_min_children=None,             # a fan-out is a column of cards, not a grid
    row_wrap=None, root_wrap=None,      # one column per depth: depth reads left -> right
    parent_align="first",               # stability, see 2.4
)
```

Why subagents turn off grid and wrap: transposed, the ledger's grid would turn one fan-out into
several columns, and those columns would read as depth. That breaks the "right = deeper" reading.
Large fan-outs are kept compact by collapsing instead (§2.4).

### 2.2 Node item base (`graph/items.py`)

```python
class GraphNodeItem(QGraphicsItem):
    """One node. Owns state + frame; subclasses paint content."""
    RADIUS: float              # theme radius token (rounding pass); cards 10 px, pills fully round
    OUTLINE_MARGIN = 3.0       # room OUTSIDE the frame for the flash ring + focus ring

    def __init__(self, key: str, size: tuple[float, float], *, dark: bool) -> None
    key: str; selected: bool; hovered: bool; current: bool   # current = keyboard focus node
    def set_state(self, *, selected=None, hovered=None, current=None) -> None
    def set_dark(self, dark: bool) -> None                     # live light/dark without a rebuild
    def outline_color(self) -> QColor | None                   # hook: flash colour now (None = none)
    def boundingRect(self) -> QRectF                           # frame + OUTLINE_MARGIN (+ stack offset)
    def paint(self, painter, option, widget=None) -> None      # template, below
    # subclass hooks
    def colors(self) -> tuple[QColor, QColor, QColor]          # fill, border, text
    def paint_content(self, painter: QPainter, rect: QRectF) -> None
    def paint_overview(self, painter: QPainter, rect: QRectF) -> None  # default: filled box, border hue

def paint_card_frame(painter, rect, fill, border, *, radius, selected, hovered, dashed=False, accent) -> None
def paint_badge(painter, rect_right_top: QPointF, text: str, color: QColor, *, font) -> QRectF
def edge_path(layout: GraphLayout) -> QPainterPath
class EdgesItem(QGraphicsPathItem)   # z -1, cosmetic pen, set_routes(routes) / interpolate(a, b, t)
```

The paint template runs in this order:

1. LOD check: `levelOfDetailFromTransform < LOD_TEXT_MIN (0.35)` → `paint_overview` and stop. Below
   0.15 it draws an unrounded rect, which is cheaper at fit-all zoom.
2. `paint_card_frame`. At rest the border is 1.4 px in the item's hue. Hovered is 2.0 px. **Selected
   is a 2 px border in the accent colour**, the reference picture's active treatment, using
   `theme.accent_color()`.
3. `paint_content`.
4. If `outline_color()` is set, call `flash.paint_flash_border(rect.adjusted(-3, -3, 3, 3), color,
   radius=RADIUS + 3)`. The flash is a ring **outside** the status border, so a red "stopping" ring
   never hides the card's own status hue.
5. If `current` and the view has focus, draw a 1 px accent focus ring at 50 % alpha with a 2 px
   offset. This is the visible keyboard-focus indicator the button pass also keeps.

The cache mode stays `DeviceCoordinateCache`. A flashing item calls `update()` on each tick, which
re-renders only that item.

### 2.3 Shared view (`graph/view.py`)

`GraphView(QGraphicsView)` absorbs everything in `LedgerGraphView` today and adds selection,
keyboard navigation and incremental updates.

```python
class GraphView(QGraphicsView):
    nodeActivated = Signal(str)               # left-click (no drag) or Enter on the current node
    nodeContextRequested = Signal(str, QPoint) # right-click / Menu key / Shift+F10, global pos
    nodeHovered = Signal(str)                 # "" when leaving every node
    currentChanged = Signal(str)
    selectionChanged = Signal(frozenset)      # keys
    zoomChanged = Signal(float)

    MIN_ZOOM = 0.02; MAX_ZOOM = 2.5; CLICK_SLOP = 4
    def __init__(self, params: LayoutParams, *, item_factory: Callable[[str], GraphNodeItem],
                 index_method=QGraphicsScene.ItemIndexMethod.BspTreeIndex, parent=None)
    params: LayoutParams                      # read-only; orientation lives here
    items_by_id: dict[str, GraphNodeItem]
    layout_result: GraphLayout
    # content
    def set_graph(self, specs: Sequence[NodeSpec]) -> GraphLayout          # full rebuild (ledger today)
    def apply(self, specs: Sequence[NodeSpec], *, animate: bool | None = None) -> GraphLayout
        # diff by key: create new items, drop gone ones, move the rest; one LayoutAnimator run
    def update_nodes(self, keys: Iterable[str]) -> None                    # repaint only these items
    def set_dark(self, dark: bool) -> None
    # geometry
    def node_at(self, view_pos: QPoint) -> str
    def node_view_rect(self, key: str) -> QRectF | None
    def zoom(self) -> float; def set_zoom(self, v: float) -> None; def zoom_by(self, f: float) -> None
    def fit_all(self) -> None                 # never > 100 %
    def show_start(self) -> None              # TD: today's show_top; LR: same rule, anchored LEFT-top
    def ensure_node_visible(self, key: str, margin: int = 24) -> None
    def anchor_state(self) -> object; def restore_anchor(self, state: object) -> None
    # selection / focus
    def selected_keys(self) -> frozenset[str]
    def set_selected(self, keys: Iterable[str], *, current: str | None = None) -> None
    def current_key(self) -> str
    def set_current(self, key: str, *, select: bool = True) -> None
```

* **Mouse.** The 4 px click rule is the ledger's. A plain left-click sets the current node and
  selects it, then emits `nodeActivated`. Ctrl+click toggles the node in the selection and
  Shift+click extends the selection in pre-order. Neither one activates, which is how several cards
  are selected for a bulk Stop. Dragging on empty space or on a node pans. Ctrl+wheel zooms. A
  right-click on an unselected node selects it first, as `SubagentsPanel._context_menu` does today,
  then emits `nodeContextRequested`.
* **Keyboard** (orientation-aware, worked out from `layout_result.children/parent/order`):

  | Key | `LEFT_RIGHT` | `TOP_DOWN` |
  |---|---|---|
  | deeper: first child (expands a collapsed node first) | Right | Down |
  | shallower: parent | Left | Up |
  | previous / next sibling (falls to the nearest node at the same depth by breadth) | Up / Down | Left / Right |
  | Home / End | first / last in pre-order | same |
  | Enter / Return | `nodeActivated(current)` | same |
  | Menu, Shift+F10 | `nodeContextRequested(current, node's global centre)` | same |
  | Space / Ctrl+Space | select current / toggle | same |
  | `+` `-` `0` | zoom in / out / fit (as today) | same |

  Navigation calls `ensure_node_visible`. The view sets its own `accessibleName` to the node's text
  (the hook `accessible_text(key)`), then posts a `QAccessibleEvent(NameChanged)` and a focus event.
  Screen readers announce "Task p03, Working, 2 of 8 done" while the user arrows through the graph.
  The List view (§3.5) stays as the full screen-reader path.
* **`LayoutAnimator`** (private, in `view.py`) runs ONE `QVariantAnimation` of 200 ms (OutCubic) per
  `apply()`. Moved items interpolate from their old positions to new ones. **New items start at their
  parent's position, at opacity 0, and slide out to their target** (to the right in LR). Removed
  items fade out and are then deleted. Edge routes with the same point count interpolate point by
  point. Others snap at the end. Reduced motion (`flash.animations_enabled()` False) or
  `animate=False` jumps straight to the target. A new `apply()` during a running animation restarts
  from the current interpolated positions, so nothing jumps.
* **Scene index.** The ledger keeps `BspTreeIndex`, because its scene is static between revisions.
  Subagents pass `NoIndex`, because their items move during animation and BSP rebuilds would cost
  more than linear hit tests over a few hundred items.
* **Live growth keeps the viewport still.** `apply()` saves the scene point at the viewport's
  top-left (TD keeps the ledger's centre-based behaviour) and restores it afterwards. Insertions only
  push later nodes down (§2.4), so whatever the user is looking at stays put. Exception: if the user
  has not panned or zoomed since the last `show_start()`/`fit_all()` ("untouched"), the view re-runs
  `show_start()`. A fresh session therefore keeps showing the whole fan-out as it fills.

### 2.4 Live update model (subagents)

`ChildGraphAdapter(QObject)` in `delegation/graph.py` is the only code that reads the model for the
graph:

```python
class ChildGraphAdapter(QObject):
    structureChanged = Signal()               # coalesced: rows inserted / removed / moved / reset
    nodesChanged = Signal(object)             # frozenset[str] keys whose data changed
    def __init__(self, model: ChildTreeModel, parent=None)
    def specs(self, collapsed: AbstractSet[str]) -> list[NodeSpec]   # pre-order walk of the model
    def key_for(self, index: QModelIndex) -> str
```

* `rowsInserted`, `rowsRemoved`, `rowsMoved` and `modelReset` → `structureChanged`, coalesced with a
  0 ms single-shot timer, so a snapshot that inserts 40 rows causes ONE layout. The view then calls
  `apply(adapter.specs(collapsed))`.
* `dataChanged(tl, br)` → `nodesChanged({KeyRole of tl})`. The model's 100 ms flush already
  coalesces these, and the 1 s elapsed tick arrives on this same path. The view calls
  `update_nodes(keys)`. **There is no relayout on a data change:** card size never depends on data,
  so layout cost is paid only for structure.
* **Children appear to the right; existing nodes keep their position.** The model only ever appends
  rows, and `SUBAGENT_PARAMS.parent_align = "first"` puts a parent level with its first child
  instead of centred over all of them. Inserting a node therefore never changes the depth (x)
  coordinate of any existing node. Nodes that come before the new one in pre-order do not move at
  all. Nodes after it move only DOWN, by the new node's breadth plus a gap, and that move is
  animated. Orphan adoption (`_adopt_orphans`) is the one structural move, and it animates the same
  way. These are layout invariants and are tested (§6).
* **Fan-out groups** are pill nodes, one depth step between the parent and the members. The pill
  reads "Fan-out · 8" and the aggregate "6/8 done, 1 running", and is coloured by `DotStatusRole`.
  This keeps the model's shape, and it gives a cascade Stop target for the whole fan-out, as group
  selection in the tree does today.
* **Collapse and expand** replace tree expansion. `SubagentsGraphView.collapsed: set[str]` holds the
  collapsed keys. A collapsed node hides its subtree and shows a `(+n)` badge (`paint_badge`, the
  ledger's fold-badge look) plus the aggregate in its detail line. The current tree rules carry over:
  * After the first snapshot everything is expanded.
  * Later, a node that starts running (`transition "started"`) expands its ancestors.
  * New: a fan-out group with more than `AUTO_COLLAPSE_DONE_AT = 12` members collapses on its own once
    every member is terminal. A user expand sticks.
  * Expand all and Collapse all stay in the "⋯" menu.

### 2.5 Subagent node painting (`delegation/graph.py`)

`ChildCardItem(GraphNodeItem)` is 216 × 64 in LR:

```
 ╭──────────────────────────────────────────╮   border = status hue (1.4 px) / accent 2 px when selected
 │ ● Fit growth curve           Needs you  2m 04s│   dot = DotStatusRole (worst in subtree); ring when launching/pending
 │   analyst · run_python · 12 tool uses        │   muted DetailRole (aggregate prefix when it has children)
 │ ▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬───────────────────── │   3 px progress along the bottom inside the radius (ProgressRole)
 ╰──────────────────────────────────────────╯
```

* **Colours.** A new function, `theme.child_card_colors(status, *, dark) -> (fill, border, text)`,
  goes in `rendering/theme.py`. It uses the same `_mix` recipe as `ledger_node_colors`: a soft status
  tint on `window_base`, the status hue as the border, and body text. Terminal `completed` uses the
  faded "resolved" recipe. `stopped`/`interrupted` use the muted one. This adds no new colour: the
  values come from `STATUS_COLORS`, and text uses `STATUS_TEXT_COLORS`.
* **Elapsed** is right-aligned on line 1 (`format_elapsed`). It refreshes through the model's 1 s
  tick → `update_nodes`. `ChildCardItem.update(elapsed_rect)` repaints only that rect.
* **Badges.**
  * Amber **Needs you** pill: `status == "idle"`, `STATUS_COLORS["needs_you"]`, text from
    `STATUS_TEXT_COLORS`.
  * **Stopping…** / **Resuming…** while `PendingRole` is set (the dot turns into a ring, as in
    `delegates.py`).
  * `(+n)` when collapsed.
* **Flash.** `outline_color()` returns `flasher.color(key)`. `FlashTracker.updated(keys)` →
  `view.update_nodes(keys)`. That is the same "repaint only the affected rows" contract as
  `_repaint_rows`, now per item. The behaviour is unchanged:
  * Red pulses continuously from the stop request until the node is terminal, on the target and on
    every active descendant.
  * Green pulses twice on start.
  * Brighter green pulses twice on finish.
  * Reduced motion draws a static ring.
* **Overview LOD.** A filled rounded box in the `DotStatusRole` hue, plus a 4 px amber corner pip
  when the node needs you. At fit-all zoom, "who is blocked" still shows.
* `FanoutPillItem(GraphNodeItem)` is 216 × 28, fully rounded, and shows the bold "Fan-out · n" plus
  the aggregate.
* Text layout (elided title, detail line) is cached on the item and rebuilt only in
  `set_child(summary)`, never in `paint()`.

`LedgerNodeItem` keeps its current painting. It moves onto the base: `colors()` →
`ledger_node_colors`, `paint_content` = kind label, title and badge. Its radius comes from the
rounding-pass token instead of the hard-coded 7. Its selected border becomes the shared accent frame.

### 2.6 Hover card (`graph/hover.py`)

```python
class GraphHoverCard(QFrame):            # = today's LedgerHoverCard minus set_node()
    MAX_BODY_H = 260
    key: str
    hide_timer: QTimer                   # HOVER_HIDE_GRACE_MS 250
    def show_at(self, global_pos: QPoint, *, node_rect: QRect) -> None
        # TD: below the node, flip above. LR: right of the node, flip left; clamp to the screen.
class HoverController(QObject):
    def __init__(self, view: GraphView, card: GraphHoverCard,
                 fill: Callable[[str], bool], *, delay_ms=300) -> None   # fill(key) -> card ready?
    def show_now(self, key: str) -> bool                                 # test entry point
```

* `LedgerHoverCard(GraphHoverCard).set_node(node, folded=)` is today's content, unchanged.
* `ChildHoverCard(GraphHoverCard).set_child(summary, counts)` shows title, persona, status, last
  tool, tool uses (`n / max`), tokens, cost, elapsed, the last-message preview, the error (in the
  failed text colour) and the id. The footer reads "Click to open the transcript · right-click to
  stop". While the card is visible it refreshes on `adapter.nodesChanged` for its key.
* The controller hides the card on click, on context menu, on `hideEvent` and on a session change,
  as `LedgerPanel` does today.

---

## 3. Interactions

### 3.1 Subagents

| Gesture | Result |
|---|---|
| Hover (300 ms) | `ChildHoverCard` |
| **Left-click card** | Selects it and opens its transcript: `panel.open_child(id)` → `hub.request_open_child(id)`. Transcript tabs stay on demand, exactly as now. |
| Left-click fan-out pill | Selects it and toggles collapse. A pill has no transcript. |
| Ctrl / Shift + click | Multi-select, with no transcript. This feeds bulk Stop and Resume. |
| **Right-click card or pill** | Context menu. Its first item is **Stop** (default action, Delete shown as the shortcut), followed by Open transcript, Resume, Collapse/Expand subtree, Expand all, Collapse all and Refresh. Stop runs the **existing** `stop_selected()`: one confirmation only when there are running descendants, cascade marking, red flash on every affected node, rollback on refusal. |
| Delete (Cmd+Backspace on macOS) | `act_stop` on the graph selection, unchanged. |
| Enter | Open the transcript of the current card. For a pill, toggle it. |

Decision to confirm with the user: is "right-click = Stop" a **menu led by Stop** (proposed) or an
**immediate stop on right-click**? An immediate stop has no undo and fires on stray clicks. A leaf
would stop with no confirmation, because the cascade confirmation only appears when there are
running descendants. The proposal keeps the stop to one right-click plus one click or Enter. If the
user wants it literal, the panel can take a flag
`SubagentsPanel.right_click_stops = True`. The confirmation for running descendants would still
apply.

### 3.2 Ledger

There is no behaviour change. Left-click → `nodeOpenRequested` (node window). Right-click →
`nodeMenuRequested` (`build_ledger_node_menu` plus "Add note here…"). The new keyboard navigation
and Enter/Menu keys emit those same two signals, so the ledger gains keyboard access for free.

### 3.3 Selection bridging inside `SubagentsPanel`

Today `selected_children()`, `current_child()` and `stop_selected()` read
`self.tree.selectionModel()`. They become reads of `self._active_selection()`, which returns
`(selected_keys, current_key)` from whichever view is showing. Each key goes through the same
resolution as today: a group key → `model.group_children`/`descendants`, a child key →
`model.child(key)`. `self.tree` stays an attribute, so the existing tree tests keep passing. When the
user switches views, the selection is copied across:
`view.set_selected(keys)` ↔ `selectionModel.select(index_for(key))`.

### 3.4 Status strip and placeholder

The strip and placeholder are unchanged. `_on_summary` toggles the stack between the active view and
the placeholder, where today it toggles the tree.

### 3.5 Graph | List

The current `QTreeView` stays as a **List** view behind a two-state toggle in the toolbar, next to
"⋯". The graph is the default. The List view costs nothing to keep: the code and its 20-plus tests
already exist. It is the best path for screen readers and for dense bulk selection, and it is what
`TODO.md` asked for an hour earlier. The choice is remembered globally, matching the drawer-width
decision in `shell/drawers.py`. This is a decision to confirm: dropping the List view later deletes
code only.

---

## 4. Performance budget (hundreds of nodes)

| Path | Cost | Budget / guard |
|---|---|---|
| Structure change → `layout_tree` | O(n), iterative | 500 nodes < 50 ms. The ledger's 300-node test stays at < 200 ms. |
| `apply()` diff | O(n) dict diff + 1 animation | Only new or removed items are created or destroyed. Existing items are moved. |
| Data change (10 Hz × N children) | Model flush (100 ms) → `update_nodes(keys)` | No relayout. The graph-mode analogue of `test_sixteen_children_at_ten_hz_stay_smooth` keeps the same flush bound. |
| Elapsed tick (1 Hz) | `update(elapsed_rect)` per active card | No full-item re-render. |
| Flash (~60 fps while active) | `update()` per flashing item only | The animation stops when no keys remain (`FlashTracker._run`). |
| Edges | ONE path item, rebuilt per layout (and per animation frame while animating) | 500 edges × about 4 points per frame for 200 ms is negligible. |
| Painting at overview zoom | LOD box, no text | `LOD_TEXT_MIN` 0.35 / 0.15 as in §2.2. |
| Text | Elided strings cached per item | Rebuilt only on `set_child`. |

---

## 5. Public interfaces summary

* `scigent.platforms.qt.graph`: `Orientation`, `LayoutParams`, `NodeSpec`, `GraphLayout`,
  `layout_tree`, `transpose`, `GraphNodeItem`, `EdgesItem`, `edge_path`, `paint_card_frame`,
  `paint_badge`, `GraphView`, `GraphHoverCard`, `HoverController`, `LOD_TEXT_MIN`.
* `workspace/ledger.py` keeps every name in its `__all__`, plus `MIN_ZOOM`, `MAX_ZOOM`,
  `ROW_WRAP_W`, `H_GAP`, `V_GAP`, `GRID_*`, `LOD_TEXT_MIN` and `HOVER_*` as module constants
  (re-exported, or aliases of `LEDGER_PARAMS` fields). It also keeps
  `layout_ledger(nodes, *, show_superseded=False) -> GraphLayout`, which becomes
  `layout_tree(specs_from(shown_nodes(...)), LEDGER_PARAMS)` with `hidden` filled in.
  `LedgerGraphView` becomes `GraphView(LEDGER_PARAMS, item_factory=...)` and keeps:
  * `set_nodes(nodes, *, show_superseded, dark, folded)`;
  * `nodeClicked`, as an alias signal re-emitting `nodeActivated`;
  * `show_top()`, which is `show_start()`.
* `delegation/graph.py`: `SUBAGENT_PARAMS`, `AUTO_COLLAPSE_DONE_AT`, `ChildGraphAdapter`,
  `ChildCardItem`, `FanoutPillItem`, `ChildHoverCard`, and `SubagentsGraphView(GraphView)` with
  `collapsed`, `toggle_collapsed(key)`, `expand_all()`, `collapse_all()` and
  `expand_ancestors(key)`.
* `SubagentsPanel` gains:
  * `graph: SubagentsGraphView`;
  * `view_mode: Literal["graph", "list"]` and `set_view_mode(mode)`;
  * `right_click_stops: bool = False`.

  Its existing signals and methods are unchanged.
* `rendering/theme.py` gains `child_card_colors(status, *, dark=None)` and the radius tokens owned
  by the rounding pass.

---

## 6. Test plan (pytest-qt, `QT_QPA_PLATFORM=offscreen`)

**Before any refactor:** dump `layout_ledger` output (positions, routes, edges, width, height) for
`sample_nodes()` and `random_ledger(300, seed=7..9)` from `test_ws_ledger_graph.py` into
`tests/qt/graph/data/ledger_golden.json`. This pins today's ledger.

`tests/qt/graph/test_graph_layout.py` (pure, no `qapp`):

1. **Ledger equivalence:** `layout_tree(..., LEDGER_PARAMS)` matches the golden JSON exactly.
2. **Orientation symmetry:** for random forests (1–300 nodes, mixed breadths, every combination of
   grid/wrap/align settings),
   `layout_tree(specs, p.replace(orientation=LR, node_w=w, node_h=h)) == transpose(layout_tree(specs,
   p.replace(orientation=TD, node_w=h, node_h=w)))` (positions, sizes, routes, width, height).
3. **Invariants in both orientations:**
   * no two node rects overlap;
   * every node at depth `d` shares one depth coordinate;
   * a child's depth coordinate equals `parent + depth_extent + level_gap`;
   * siblings keep spec order along breadth;
   * `len(edges) == n - roots`;
   * every route segment is axis-aligned, starts at the parent's exit-side midpoint (TD bottom, LR
     right) and ends at the child's entry side (TD top, LR left, or the grid gutter).
4. **Stability (`parent_align="first"`, LR):** append specs one at a time, in random tree order, up
   to 200 nodes. After each insertion:
   * no existing node changes x;
   * nodes before the new one in pre-order do not move;
   * the others' y only grows.
5. Empty input, an unknown parent → a root, a cycle → roots, depth 200 (no `RecursionError`).
6. Perf: 500 nodes < 50 ms. 300 ledger nodes < 200 ms (the existing bound).

`tests/qt/graph/test_graph_view.py`:

* `fit_all` never exceeds 1.0. Zoom clamps to `[MIN_ZOOM, MAX_ZOOM]`. `show_start` puts the first
  root at the top in TD and at the left in LR.
* A press and release within 4 px emits `nodeActivated`, and a 10 px drag does not.
  `contextMenuEvent` on a node emits `nodeContextRequested`. Ctrl+click toggles selection without
  activating.
* Keyboard, both orientations: deeper/shallower/sibling keys move `current_key` as in the table in
  §2.3. Enter → `nodeActivated`. Menu → `nodeContextRequested`. The current node is scrolled into
  view.
* `apply()`:
  * with `animate=False`, item positions equal the layout at once;
  * with `animate=True`, they equal it after `qtbot.wait(250)`;
  * a new item starts at its parent's position with opacity 0;
  * removed keys leave `items_by_id`;
  * the viewport's top-left scene point is unchanged after an insertion below it once the user has
    panned.
* `update_nodes({k})` calls `update()` only on item `k` (monkeypatched counter).
* LOD: rendering at zoom 0.2 calls `paint_overview`, not `paint_content` (spy subclass).
* `HoverController`: the card shows after the delay, stays while the pointer is on it, and hides
  after the grace period. `show_at` flips at the screen edge (LR: left of the node).

`tests/qt/delegation/test_subagents_graph.py` (reuses the fixtures of `test_delegation_tree_polish.py`
and `test_delegation_panel.py`):

* **Mirror:** after the seeded fan-out snapshot, the graph keys equal the model keys. Group pills
  exist. Every child's x is greater than its parent's right edge.
* **Live:** `childUpserted` for a new grandchild puts it right of its parent, and no pre-existing
  node changes x. One snapshot with 40 rows triggers exactly one `apply()` (counter).
* **Click:** a left-click on a card emits `hub.openChildRequested(id)` and opens a transcript tab.
  A left-click on a pill toggles collapse and does not open a transcript.
* **Cascade stop wiring:**
  * Right-click on a parent with running children shows a menu whose default action is Stop.
    Triggering it with `confirm_cascade=True` shows `confirmCascadeStop`.
  * Accepting it calls `core.stop_child` once, with the parent id, and makes `flasher.keys()` equal
    the parent plus its active descendants (mirrors `test_stopping_a_parent_confirms_once_and_cascades`).
  * A leaf stops with no box.
  * A refused stop clears every flash and pending mark.
  * Delete with the graph focused stops the selection.
* **Flash timing:**
  * With `animate=True`, a `started` transition gives `outline_color(k)` a non-None alpha within one
    period. After `PULSE_MS * PULSES` it is None and the item was repainted.
  * `stopping` persists until the child is terminal.
  * With `SCIGENT_QT_REDUCE_MOTION=1` the ring is static, and `apply()` jumps instead of animating.
* **Badges and colours:**
  * `idle` shows the amber Needs-you badge.
  * A pending stop shows "Stopping…" and a ring dot.
  * A collapsed group shows `(+n)`.
  * The card border equals `child_card_colors(status)[1]` in light and in dark.
  * The selected card's border is the accent colour (`#4F46E5` / `#818CF8`).
* **Elapsed:** monkeypatch `time.monotonic` forward 65 s, fire the model's elapsed tick, and the
  card text shows `1m 05s`. Only active cards repaint.
* **Collapse rules:** first snapshot fully expanded; a "started" transition expands the node's
  ancestors; a 13-member all-done fan-out auto-collapses; a user expand sticks.
* **Graph | List:** switching keeps the selection both ways. All existing tree tests still pass with
  `view_mode="list"`.
* **Perf:** the graph-mode version of `test_sixteen_children_at_ten_hz_stay_smooth` (same flush
  bound), and 300 children across 30 fan-outs build and fit in under 300 ms.
* Screenshots (the existing `shot` fixture): graph in light and dark, with a red ring on a cascade.

The existing ledger tests (`test_ws_ledger_graph.py`, `test_ledger_node_window.py`,
`test_ws_research_panels.py`, `test_shell_export_share.py`) must pass **unchanged**. They are the
regression net for the extraction.

---

## 7. File plan and order of work (phase B, after the web removal merges)

| Step | Files | Gate |
|---|---|---|
| 1 | `tests/qt/graph/data/ledger_golden.json` (+ a generator script in the test module's docstring) | Golden captured from the unmodified `layout_ledger` |
| 2 | NEW `graph/__init__.py`, `graph/layout.py`; `workspace/ledger.py` `layout_ledger` → wrapper | Golden equivalence + all ledger tests green |
| 3 | NEW `graph/items.py`, `graph/view.py`, `graph/hover.py`; `workspace/ledger.py` items/view/card become subclasses (compat names kept) | Ledger tests unchanged and green; `test_graph_view.py` |
| 4 | `graph/layout.py` orientation + `parent_align` + iterative walk; `test_graph_layout.py` | Symmetry and stability invariants |
| 5 | `rendering/theme.py` `child_card_colors` (+ radius tokens, shared with the rounding pass) | Theme contrast test extended to card text on card fill |
| 6 | NEW `delegation/graph.py`; `delegation/subagents_panel.py` (stack, toggle, selection bridging, menu, `right_click_stops`); `delegation/panels.py` docstring | `test_subagents_graph.py` + every existing delegation test |
| 7 | `ARCHITECTURE.md` §5 ownership row for `graph/`; `TODO.md` amend "stays a TREE" → "graph (LR) + List"; `delegation/__init__.py`/module docstrings | Docs only |

Untouched: `ChildTreeModel` (no change needed; the graph consumes its existing signals and roles),
`flash.py`, `status_line.py`, `transcript.py`, `ledger_node_window.py`, `ledger_actions.py`, the
core, the contracts.

## 8. Open decisions (for the user)

1. **Right-click:** a menu led by Stop (proposed), or an immediate stop
   (`right_click_stops`)? See §3.1.
2. **Keep the List view** as a toggle (proposed), or graph only?
3. **Parent alignment:** `"first"`, with stable positions as nodes arrive (proposed for live
   subagents), or a centred tidy tree. A centred tree looks better but nudges parents on every new
   child.
4. **Auto-collapse** finished fan-outs over 12 members: yes (proposed) or never?
5. The `launching` colour disagrees between two places. `theme._STATUS_ROLES` maps it to "stopped"
   (grey), while `model.child_role` counts it as running. Cards follow the tree today (grey ring).
   Should a launching card use the indigo ring instead?
