"""The shared graph layout (``scigent.platforms.qt.graph.layout``): pure, no ``qapp``.

docs/SUBAGENTS_GRAPH.md §6. The ledger golden (``data/ledger_golden.json``) was captured from the
UNMODIFIED ``workspace.ledger.layout_ledger`` (HEAD 7385d94) before the layout moved here. To
regenerate it (only ever from a known-good ledger layout), run from the repo root::

    import importlib.util, json
    spec = importlib.util.spec_from_file_location("lt", "tests/qt/workspace/test_ws_ledger_graph.py")
    lt = importlib.util.module_from_spec(spec); spec.loader.exec_module(lt)
    from scigent.platforms.qt.workspace.ledger import layout_ledger
    def dump(lay):
        return {"positions": {k: list(v) for k, v in lay.positions.items()},
                "edges": [list(e) for e in lay.edges],
                "routes": [[p, c, [list(pt) for pt in r]] for (p, c), r in lay.routes.items()],
                "depth": lay.depth, "parent": lay.parent,
                "width": lay.width, "height": lay.height, "hidden": lay.hidden}
    cases = {}
    for sup in (False, True):
        cases[f"sample/superseded={sup}"] = dump(layout_ledger(lt.sample_nodes(), show_superseded=sup))
        cases[f"folded/superseded={sup}"] = dump(layout_ledger(lt.folded_nodes(), show_superseded=sup))
        for seed in (7, 8, 9):
            cases[f"random300/seed={seed}/superseded={sup}"] = dump(
                layout_ledger(lt.random_ledger(300, seed=seed), show_superseded=sup))
    with open("tests/qt/graph/data/ledger_golden.json", "w", newline="\\n") as f:
        json.dump(cases, f, separators=(",", ":"), sort_keys=True); f.write("\\n")
"""

from __future__ import annotations

import dataclasses
import importlib.util
import itertools
import json
import random
import time
from pathlib import Path
from typing import Any

import pytest

from scigent.platforms.qt.graph.layout import (
    GraphLayout,
    LayoutParams,
    NodeSpec,
    Orientation,
    layout_tree,
    transpose,
)

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "data" / "ledger_golden.json"
TD, LR = Orientation.TOP_DOWN, Orientation.LEFT_RIGHT


def _ledger_tests() -> Any:
    spec = importlib.util.spec_from_file_location(
        "_ledger_graph_tests", HERE.parent / "workspace" / "test_ws_ledger_graph.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------------------------------ helpers
def random_forest(n: int, rng: random.Random, *, breadths: tuple[float | None, ...] = (None,)) -> list[NodeSpec]:
    """``n`` specs in PRE-ORDER (display order), random shape, random breadth per node."""
    children: dict[str | None, list[str]] = {None: []}
    keys: list[str] = []
    for i in range(n):
        key = f"n{i:03d}"
        parent = None if not keys or rng.random() < 0.15 else rng.choice(keys[-40:])
        children.setdefault(parent, []).append(key)
        children[key] = []
        keys.append(key)
    parent_of = {k: p for p, ks in children.items() for k in ks}
    breadth = {k: rng.choice(breadths) for k in keys}
    out: list[NodeSpec] = []
    stack = list(reversed(children[None]))
    while stack:
        k = stack.pop()
        out.append(NodeSpec(k, parent_of[k], breadth[k]))
        stack.extend(reversed(children[k]))
    return out


def rects(lay: GraphLayout) -> dict[str, tuple[float, float, float, float]]:
    return {k: (x, y, *lay.sizes[k]) for k, (x, y) in lay.positions.items()}


def overlaps(lay: GraphLayout) -> list[tuple[str, str]]:
    boxes = sorted(rects(lay).items(), key=lambda kv: (kv[1][1], kv[1][0]))
    bad = []
    for i, (a, (ax, ay, aw, ah)) in enumerate(boxes):
        for b, (bx, by, bw, bh) in boxes[i + 1 :]:
            if by >= ay + ah:
                break
            if ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah:
                bad.append((a, b))
    return bad


def depth_coord(lay: GraphLayout, key: str) -> float:
    x, y = lay.positions[key]
    return y if lay.orientation is TD else x


def breadth_coord(lay: GraphLayout, key: str) -> float:
    x, y = lay.positions[key]
    return x if lay.orientation is TD else y


PARAM_GRID = [
    LayoutParams(grid_min_children=g, row_wrap=w, root_wrap=w, parent_align=a)
    for g, w, a in itertools.product((None, 5), (None, 1400.0), ("center", "first"))
]


# ------------------------------------------------------------------------------------------ 1. ledger
def test_ledger_layout_matches_the_golden_exactly() -> None:
    from scigent.platforms.qt.workspace.ledger import LEDGER_PARAMS, ledger_specs, shown_nodes

    lt = _ledger_tests()
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(golden) == 10
    for name, want in golden.items():
        kind, *rest = name.split("/")
        sup = name.endswith("True")
        if kind == "sample":
            nodes = lt.sample_nodes()
        elif kind == "folded":
            nodes = lt.folded_nodes()
        else:
            nodes = lt.random_ledger(300, seed=int(rest[0].split("=")[1]))
        shown, parent, hidden = shown_nodes(nodes, show_superseded=sup)
        lay = layout_tree(ledger_specs(shown, parent), LEDGER_PARAMS)
        assert {k: list(v) for k, v in lay.positions.items()} == want["positions"], name
        assert [list(e) for e in lay.edges] == want["edges"], name  # including the historical order
        assert {(p, c): [list(pt) for pt in r] for (p, c), r in lay.routes.items()} == {
            (p, c): r for p, c, r in want["routes"]
        }, name
        assert lay.depth == want["depth"] and lay.parent == want["parent"], name
        assert (lay.width, lay.height) == (want["width"], want["height"]), name
        assert hidden == want["hidden"], name


def test_layout_ledger_wrapper_is_the_shared_engine() -> None:
    from scigent.platforms.qt.workspace import ledger as lg

    lt = _ledger_tests()
    nodes = lt.random_ledger(300, seed=8)
    lay = lg.layout_ledger(nodes)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["random300/seed=8/superseded=False"]
    assert {k: list(v) for k, v in lay.positions.items()} == golden["positions"]
    assert lay.hidden == golden["hidden"] and lay.orientation is TD
    assert lg.LEDGER_PARAMS == LayoutParams()  # the defaults ARE the ledger's constants


# ------------------------------------------------------------------------------------------ 2. symmetry
@pytest.mark.parametrize(
    "params", PARAM_GRID, ids=lambda p: f"grid={p.grid_min_children}-wrap={p.row_wrap}-{p.parent_align}"
)
def test_orientation_symmetry(params: LayoutParams) -> None:
    rng = random.Random(f"sym-{params}")
    for n in (1, 2, 7, 40, 300):
        specs = random_forest(n, rng, breadths=(None, 28.0, 90.0))
        w, h = 216.0, 64.0
        lr = layout_tree(specs, params.replace(orientation=LR, node_w=w, node_h=h))
        td = transpose(layout_tree(specs, params.replace(orientation=TD, node_w=h, node_h=w)))
        assert lr.positions == td.positions
        assert lr.sizes == td.sizes
        assert lr.routes == td.routes
        assert (lr.width, lr.height) == (td.width, td.height)
        assert lr.orientation is td.orientation is LR
        assert lr.edges == td.edges and lr.order == td.order


# ------------------------------------------------------------------------------------------ 3. invariants
def _check_invariants(lay: GraphLayout, specs: list[NodeSpec], params: LayoutParams) -> None:
    n = len(specs)
    roots = [s for s in specs if s.parent is None]
    assert overlaps(lay) == []
    assert len(lay.edges) == n - len(roots)
    assert set(lay.positions) == {s.key for s in specs}
    td = lay.orientation is TD
    D = params.depth_extent
    plain = params.grid_min_children is None and params.row_wrap is None and params.root_wrap is None
    if plain:
        by_depth: dict[int, set[float]] = {}
        for k, d in lay.depth.items():
            by_depth.setdefault(d, set()).add(depth_coord(lay, k))
        assert all(len(v) == 1 for v in by_depth.values()), by_depth
        for p, c, _grid in lay.edges:
            assert depth_coord(lay, c) == depth_coord(lay, p) + D + params.level_gap
        for parent, kids in lay.children.items():
            coords = [breadth_coord(lay, k) for k in kids]
            assert coords == sorted(coords) and len(set(coords)) == len(coords), parent
    for p, c, grid in lay.edges:
        route = lay.routes[(p, c)]
        for (ax, ay), (bx, by) in itertools.pairwise(route):
            assert ax == bx or ay == by, (p, c, route)  # axis-aligned
        px, py, pw, ph = (*lay.positions[p], *lay.sizes[p])
        cx, cy, cw, ch = (*lay.positions[c], *lay.sizes[c])
        exit_point = (px + pw / 2, py + ph) if td else (px + pw, py + ph / 2)
        assert route[0] == pytest.approx(exit_point), (p, c)
        if td:
            entry = (cx, cy + ch / 2) if grid else (cx + cw / 2, cy)
        else:
            entry = (cx + cw / 2, cy) if grid else (cx, cy + ch / 2)
        assert route[-1] == pytest.approx(entry), (p, c, grid)


@pytest.mark.parametrize("orientation", [TD, LR])
@pytest.mark.parametrize(
    "params", PARAM_GRID, ids=lambda p: f"grid={p.grid_min_children}-wrap={p.row_wrap}-{p.parent_align}"
)
def test_invariants_hold_in_both_orientations(orientation: Orientation, params: LayoutParams) -> None:
    rng = random.Random(f"inv-{orientation}-{params}")
    params = params.replace(orientation=orientation)
    for n in (1, 5, 33, 120, 300):
        specs = random_forest(n, rng, breadths=(None, None, 28.0))
        _check_invariants(layout_tree(specs, params), specs, params)


# ------------------------------------------------------------------------------------------ 4. stability
def test_appending_nodes_never_moves_what_is_drawn_sideways_or_before() -> None:
    from scigent.platforms.qt.delegation.graph import PILL_BREADTH, SUBAGENT_PARAMS

    params = SUBAGENT_PARAMS
    assert params.orientation is LR and params.parent_align == "first"
    rng = random.Random(42)
    children: dict[str | None, list[str]] = {None: []}
    breadth: dict[str, float | None] = {}
    parent_of: dict[str, str | None] = {}

    def specs() -> list[NodeSpec]:
        out, stack = [], list(reversed(children[None]))
        while stack:
            k = stack.pop()
            out.append(NodeSpec(k, parent_of[k], breadth[k]))
            stack.extend(reversed(children[k]))
        return out

    prev: GraphLayout | None = None
    for i in range(200):
        key = f"k{i:03d}"
        parent = None if not parent_of or rng.random() < 0.08 else rng.choice(list(parent_of))
        children.setdefault(parent, []).append(key)  # the model only ever APPENDS rows
        children[key] = []
        parent_of[key] = parent
        breadth[key] = PILL_BREADTH if rng.random() < 0.2 else None
        lay = layout_tree(specs(), params)
        if prev is not None:
            before = lay.order[: lay.order.index(key)]
            for k, (x, y) in prev.positions.items():
                nx, ny = lay.positions[k]
                assert nx == x, (key, k)  # depth (x) never changes
                if k in before:
                    assert (nx, ny) == (x, y), (key, k)  # earlier in pre-order: untouched
                else:
                    assert ny >= y, (key, k)  # later: only pushed down
        assert overlaps(lay) == []
        prev = lay


# ------------------------------------------------------------------------------------------ 5. edge cases
def test_empty_unknown_parent_cycles_and_deep_chains() -> None:
    p = LayoutParams()
    empty = layout_tree([], p)
    assert empty.positions == {} and empty.width == 0.0 and empty.height == 0.0 and empty.order == []
    lone = layout_tree([NodeSpec("a", "missing")], p)
    assert lone.positions == {"a": (0.0, 0.0)} and lone.parent == {"a": None}
    cyc = layout_tree([NodeSpec("a", "b"), NodeSpec("b", "a"), NodeSpec("c", "a"), NodeSpec("s", "s")], p)
    assert cyc.parent["a"] is None and cyc.parent["b"] is None and cyc.parent["s"] is None
    assert cyc.parent["c"] == "a" and set(cyc.positions) == {"a", "b", "c", "s"}
    dup = layout_tree([NodeSpec("a", None), NodeSpec("a", "zzz"), NodeSpec("b", "a")], p)
    assert dup.order == ["a", "b"]
    for orientation in (TD, LR):
        chain = [NodeSpec("d0", None)] + [NodeSpec(f"d{i}", f"d{i - 1}") for i in range(1, 200)]
        lay = layout_tree(chain, p.replace(orientation=orientation))  # no RecursionError
        assert lay.depth["d199"] == 199 and overlaps(lay) == []


def test_children_and_order_feed_keyboard_navigation() -> None:
    specs = [NodeSpec("r", None), NodeSpec("a", "r"), NodeSpec("a1", "a"), NodeSpec("b", "r"), NodeSpec("r2", None)]
    lay = layout_tree(specs, LayoutParams(orientation=LR))
    assert lay.order == ["r", "a", "a1", "b", "r2"]
    assert lay.children[None] == ["r", "r2"] and lay.children["r"] == ["a", "b"] and lay.children["a1"] == []


def test_transpose_is_an_involution() -> None:
    specs = random_forest(80, random.Random(3), breadths=(None, 28.0))
    lay = layout_tree(specs, LayoutParams())
    back = transpose(transpose(lay))
    assert dataclasses.asdict(back) == dataclasses.asdict(lay)


# ------------------------------------------------------------------------------------------ 6. perf
def _best_of(fn, runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t)
    return best


def test_five_hundred_nodes_lay_out_in_under_50ms() -> None:
    from scigent.platforms.qt.delegation.graph import SUBAGENT_PARAMS

    specs = random_forest(500, random.Random(11), breadths=(None, 28.0))
    for params in (LayoutParams(), SUBAGENT_PARAMS):
        assert _best_of(lambda p=params: layout_tree(specs, p)) < 0.05


def test_three_hundred_ledger_nodes_in_under_200ms() -> None:
    from scigent.platforms.qt.workspace.ledger import layout_ledger

    nodes = _ledger_tests().random_ledger(300)
    assert _best_of(lambda: layout_ledger(nodes, show_superseded=True)) < 0.2
