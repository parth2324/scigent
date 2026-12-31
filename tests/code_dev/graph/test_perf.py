"""GR10: graph performance gates on the real ``scigent/`` tree (plan 04 section 7 item 11; plan
section 6 row GR10). Marked ``slow``; deselect with ``-m "not slow"``.

Gates (each number is also recorded, see below):

* **cold build** of ``minimal_harness/scigent`` under 5 s. Measured end to end through
  ``DiskTextSource`` (disk read + decode + buffer segmentation + extraction + import resolution),
  which is what a first graph call costs with a cold buffer.
* **region update** median under 5 ms: a body edit of one function, delivered as the buffer's
  ``ChangeEvent`` to :meth:`GraphService.on_change`. The gated figure is the graph's own work: the
  source's snapshot is cut before the clock starts, because in scigent the buffer already holds
  the committed partition (its commit budget is BUF8's). The figure including the snapshot cut is
  recorded alongside, ungated.
* **1-hop query** p95 under 20 ms: ``snapshot()`` + one containment or import hop (children,
  parent, siblings, imports, imported-by) + ``render_rel``, the shape of a ``code_rel`` call.
  Exact and subtoken name lookup (``code_find``'s index step) are recorded, ungated.

Recording: every figure goes to ``record_property`` (junit XML), to stdout (``-s``) and, when
``SCIGENT_PERF_OUT`` names a directory, to ``<dir>/graph_perf.json`` (merged per test).

The tree is read only; edits go to an in-memory copy (``FakeTextSource``). Timings depend on the
machine and its load; the gates carry the plan's numbers unchanged.
"""

from __future__ import annotations

import gc
import json
import os
import random
import re
import statistics
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

import scigent
from scigent.code_dev.graph.model import Kind, Rel
from scigent.code_dev.graph.render import RelHit, Speller, render_rel
from scigent.code_dev.graph.service import GraphService, walk_files
from scigent.workspace.buffer.types import ChangeEvent

pytestmark = pytest.mark.slow

SCIGENT_ROOT = Path(scigent.__file__).resolve().parent
ROOT = str(SCIGENT_ROOT).replace("\\", "/")

COLD_BUILD_GATE_S = 5.0
REGION_UPDATE_MEDIAN_GATE_MS = 5.0
ONE_HOP_P95_GATE_MS = 20.0

SEED = 1010
EDIT_FILES = 20
EDITS_PER_FILE = 10
QUERY_NODES = 200
WARMUP = 10

# A one-line def header whose body starts on the next line (multi-line signatures are skipped).
_HEADER = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+\w+[ \t]*\(.*\).*:[ \t]*(?:#.*)?$")

_CACHE: dict[str, object] = {}


def _no_stat(_path: str) -> None:
    return None


def _p95(xs: list[float]) -> float:
    return statistics.quantiles(xs, n=20, method="inclusive")[-1] if len(xs) > 1 else xs[0]


def _summary(xs: list[float]) -> dict[str, float]:
    return {
        "n": len(xs),
        "median_ms": round(statistics.median(xs), 4),
        "p95_ms": round(_p95(xs), 4),
        "max_ms": round(max(xs), 4),
    }


@contextmanager
def _no_gc() -> Iterator[None]:
    """Keep collector pauses out of millisecond samples (they are the allocator's, not ours)."""
    was = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


@pytest.fixture
def record(record_property) -> Callable[[str, dict], None]:
    """Record one test's figures: junit property, stdout, optional ``$SCIGENT_PERF_OUT`` JSON."""

    def put(key: str, figures: dict) -> None:
        record_property(key, json.dumps(figures, sort_keys=True))
        print(f"\n[graph perf] {key}: {json.dumps(figures, sort_keys=True)}")
        out_dir = os.environ.get("SCIGENT_PERF_OUT")
        if out_dir:
            out = Path(out_dir) / "graph_perf.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
            data[key] = figures
            out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")

    return put


@pytest.fixture
def scigent_graph(make_text_source) -> tuple[object, GraphService]:
    """An in-memory copy of ``scigent/`` and its built graph, shared by this module's tests
    (the source factory fixture is function-scoped, so the module memoises the result)."""
    hit = _CACHE.get("graph")
    if hit is None:
        files = {p: Path(p).read_bytes() for p in walk_files(ROOT)}
        src = make_text_source(files=files)
        g = GraphService(ROOT, src, lister=src.paths, stat=_no_stat)
        g.build()
        hit = _CACHE["graph"] = (src, g)
    return hit  # type: ignore[return-value]


# --------------------------------------------------------------------------------------------
# Cold build
# --------------------------------------------------------------------------------------------


def _calibrate_ms() -> float:
    """A fixed pure-Python loop, recorded next to every figure so runs on loaded or slower
    machines can be compared (about 100-200 ms on an idle modern laptop)."""
    t0 = time.perf_counter()
    s = 0
    for i in range(2_000_000):
        s += i
    return round((time.perf_counter() - t0) * 1000.0, 1)


def _cold_build(source) -> tuple[float, float, object]:
    g = GraphService(ROOT, source)
    c0, t0 = time.process_time(), time.perf_counter()
    snap = g.build()
    return time.perf_counter() - t0, time.process_time() - c0, snap


def test_cold_build_of_scigent_under_5s(disk_source, record) -> None:
    files = walk_files(ROOT)
    assert len(files) > 300, "expected the whole scigent package"
    calib = _calibrate_ms()
    attempts: list[tuple[float, float]] = []
    wall, cpu, snap = _cold_build(disk_source)
    attempts.append((wall, cpu))
    if wall >= COLD_BUILD_GATE_S:  # one retry (a fresh service; DiskTextSource caches no snapshots)
        wall, cpu, snap = _cold_build(disk_source)
        attempts.append((wall, cpu))
    wall, cpu = min(attempts)

    py = [f for f in snap.files if f.endswith(".py")]
    regions = sum(1 for n in snap.nodes.values() if n.region is not None)
    imports = sum(1 for r in snap.files.values() for e in r.out_edges if e.rel is Rel.IMPORTS)
    record(
        "cold_build",
        {
            "seconds": round(wall, 3),
            "cpu_seconds": round(cpu, 3),
            "attempts": [[round(w, 3), round(c, 3)] for w, c in attempts],
            "gate_s": COLD_BUILD_GATE_S,
            "calibration_ms": calib,
            "files": len(snap.files),
            "py_files": len(py),
            "nodes": len(snap.nodes),
            "regions": regions,
            "import_edges": imports,
        },
    )
    assert snap.partial is None
    assert len(py) > 300 and regions > 1000 and imports > 1000  # a real graph, not an empty one
    assert "code_dev/graph/service.py::GraphService" in snap.nodes
    assert wall < COLD_BUILD_GATE_S, (
        f"cold build took {wall:.2f}s wall / {cpu:.2f}s cpu (gate {COLD_BUILD_GATE_S}s; calibration {calib} ms)"
    )


# --------------------------------------------------------------------------------------------
# Region update
# --------------------------------------------------------------------------------------------


def _edit_sites(text: str) -> list[int]:
    """Character offsets where one indented statement can go: the first body line of a one-line
    def header, before its first non-blank line."""
    sites: list[int] = []
    lines = text.splitlines(keepends=True)
    pos = 0
    for i, line in enumerate(lines):
        nxt = pos + len(line)
        if _HEADER.match(line.rstrip("\r\n")):
            j, at = i + 1, nxt
            while j < len(lines) and not lines[j].strip():
                at += len(lines[j])
                j += 1
            if j < len(lines):
                head = len(line) - len(line.lstrip(" \t"))
                body = len(lines[j]) - len(lines[j].lstrip(" \t"))
                if body > head:
                    sites.append(at)
        pos = nxt
    return sites


def _insert(text: str, at: int, k: int) -> str:
    rest = text[at:]
    indent = rest[: len(rest) - len(rest.lstrip(" \t"))]
    return f"{text[:at]}{indent}_gr10_probe = {k}\n{rest}"


def test_region_update_median_under_5ms(scigent_graph, record) -> None:
    src, g = scigent_graph
    rng = random.Random(SEED)
    snap0 = g.snapshot()
    funcs_kinds = (Kind.FUNCTION, Kind.METHOD)
    candidates = []
    for fid, rec in sorted(snap0.files.items()):
        if not fid.endswith(".py") or "syntax_error" in rec.flags:
            continue
        kinds = [snap0.nodes[e.dst].kind for e in rec.out_edges if e.dst in snap0.nodes]
        if sum(k in funcs_kinds for k in kinds) >= 4:
            candidates.append(fid)
    picked = rng.sample(candidates, min(EDIT_FILES, len(candidates)))
    assert len(picked) >= 10

    graph_only: list[float] = []
    with_snapshot: list[float] = []
    k = 0
    with _no_gc():
        for fid in picked:
            path = g.path_of(fid)
            for _ in range(EDITS_PER_FILE):
                text = src._text_or_none(path)
                sites = _edit_sites(text)
                if not sites:
                    break
                k += 1
                src.set_text(path, _insert(text, rng.choice(sites), k), flushed=False)
                event = ChangeEvent(path, src.version(path), (), "op")
                measure_snapshot = k % 2 == 0  # alternate: half the samples include the cut
                if not measure_snapshot:
                    src.snapshot(path)  # the buffer already holds the committed partition
                gen_before = g.snapshot().generation
                t0 = time.perf_counter()
                g.on_change(event)
                ms = (time.perf_counter() - t0) * 1000.0
                assert g.snapshot().generation > gen_before, f"update not applied for {fid}"
                if k <= WARMUP:
                    continue
                (with_snapshot if measure_snapshot else graph_only).append(ms)

    # the probe text landed in the graph (read-your-writes), and nothing went syntax_error
    snap = g.snapshot()
    probed = [f for f in picked if "syntax_error" not in snap.files[f].flags]
    assert probed == picked
    stats = _summary(graph_only)
    record(
        "region_update",
        {
            "graph_only": stats,
            "including_snapshot_cut": _summary(with_snapshot),
            "gate_median_ms": REGION_UPDATE_MEDIAN_GATE_MS,
            "calibration_ms": _calibrate_ms(),
            "files": len(picked),
        },
    )
    assert len(graph_only) >= 50
    assert stats["median_ms"] < REGION_UPDATE_MEDIAN_GATE_MS, (
        f"region update median {stats['median_ms']:.2f} ms (gate {REGION_UPDATE_MEDIAN_GATE_MS} ms)"
    )


# --------------------------------------------------------------------------------------------
# 1-hop query
# --------------------------------------------------------------------------------------------


def _one_hop(g: GraphService, rel: str, node_id: str) -> tuple[str, list[RelHit]]:
    snap = g.snapshot()
    file_id = node_id.partition("::")[0]
    if rel == "children":
        ids = snap.children(node_id)
    elif rel == "parent":
        up = snap.parent(node_id)
        ids = (up,) if up else ()
    elif rel == "siblings":
        up = snap.parent(node_id)
        ids = tuple(c for c in snap.children(up) if c != node_id) if up else ()
    elif rel == "imports":
        return file_id, [RelHit(e.dst, e.lines) for e in snap.imports(file_id)]
    else:  # imported_by
        return file_id, [RelHit(i) for i in snap.imported_by(file_id)]
    return node_id, [RelHit(i) for i in ids]


def test_one_hop_query_p95_under_20ms(scigent_graph, record) -> None:
    _src, g = scigent_graph
    snap = g.snapshot()
    rng = random.Random(SEED + 1)
    pool = sorted(n for n in snap.nodes if not n.startswith("ext:"))
    nodes = rng.sample(pool, min(QUERY_NODES, len(pool)))
    rels = ("children", "parent", "siblings", "imports", "imported_by")
    speller = Speller(ROOT, ROOT)

    hop: list[float] = []
    per_rel: dict[str, list[float]] = {r: [] for r in rels}
    answered = 0
    with _no_gc():
        for i, node_id in enumerate(nodes):
            for rel in rels:
                t0 = time.perf_counter()
                target, hits = _one_hop(g, rel, node_id)
                text = render_rel(rel, target, hits, speller)
                ms = (time.perf_counter() - t0) * 1000.0
                assert text
                answered += bool(hits)
                if i < 2:  # warm-up (lazy caches, first render)
                    continue
                hop.append(ms)
                per_rel[rel].append(ms)

        names = rng.sample(sorted(snap.defs_by_name), min(100, len(snap.defs_by_name)))
        exact: list[float] = []
        subtoken: list[float] = []
        for name in names:
            t0 = time.perf_counter()
            assert g.snapshot().lookup(name)
            exact.append((time.perf_counter() - t0) * 1000.0)
            t0 = time.perf_counter()
            g.snapshot().lookup(name, subtoken=True)
            subtoken.append((time.perf_counter() - t0) * 1000.0)

    stats = _summary(hop)
    record(
        "one_hop_query",
        {
            "all": stats,
            "by_rel": {r: _summary(v) for r, v in per_rel.items()},
            "lookup_exact": _summary(exact),
            "lookup_subtoken": _summary(subtoken),
            "gate_p95_ms": ONE_HOP_P95_GATE_MS,
            "calibration_ms": _calibrate_ms(),
            "nodes": len(nodes),
        },
    )
    assert answered > len(nodes)  # most nodes have a parent at least: real answers, not empties
    assert stats["p95_ms"] < ONE_HOP_P95_GATE_MS, f"1-hop p95 {stats['p95_ms']:.2f} ms (gate {ONE_HOP_P95_GATE_MS} ms)"
