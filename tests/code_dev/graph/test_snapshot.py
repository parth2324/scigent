"""GR6: snapshot isolation (plan 04 section 3.5; plan section 6 row GR6, "snapshot isolation stress").

Readers take a snapshot and never observe a mixed file record: every record's nodes are exactly
the snapshot's nodes for that file, the name and importer indexes agree with the records, the
generation only moves forward, and a held snapshot never changes while the writer keeps going.
Readers never block on the writer.
"""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path

from scigent.code_dev.graph.model import Kind, Rel
from scigent.code_dev.graph.service import GraphService

_NAMED = {Kind.CLASS, Kind.FUNCTION, Kind.METHOD, Kind.NESTED}


def _root(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/")


def _check(snap) -> None:
    """Every invariant a consistent snapshot holds; raises AssertionError otherwise."""
    file_nodes: set[str] = set()
    names: dict[str, set[str]] = {}
    importers: dict[str, set[str]] = {}
    for fid, rec in snap.files.items():
        assert rec.file_id == fid
        for n in rec.nodes:
            assert snap.nodes.get(n.id) is n, f"{n.id} mixed between records"
            assert n.id.partition("::")[0] == fid
            file_nodes.add(n.id)
            if n.kind in _NAMED:
                names.setdefault(n.name, set()).add(n.id)
        for e in rec.out_edges:
            if e.rel is Rel.CONTAINS:
                assert e.src in snap.nodes and e.dst in snap.nodes, f"dangling containment {e}"
            else:
                importers.setdefault(e.dst, set()).add(fid)
    dirs = {k for k, v in snap.nodes.items() if v.kind is Kind.DIR}
    assert set(snap.nodes) == file_nodes | dirs
    assert dirs == set(snap.dir_children)
    assert {k: set(v) for k, v in snap.defs_by_name.items()} == names
    assert {k: set(v) for k, v in snap.importers.items()} == importers
    listed = {c for kids in snap.dir_children.values() for c in kids if not c.endswith("/")}
    assert listed == set(snap.files)


def _digest(snap) -> tuple:
    return (
        snap.generation,
        tuple((fid, rec.buffer_gen, rec.nodes, rec.out_edges) for fid, rec in snap.files.items()),
        tuple(snap.nodes),
        tuple(snap.defs_by_name.items()),
        tuple(snap.importers.items()),
    )


def test_readers_never_see_mixed_records_under_concurrent_writes(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    g = GraphService(root, src, lister=src.paths, stat=lambda p: None)
    first = g.build()
    held = _digest(first)
    py = [p for p in src.paths() if p.endswith(".py") and src._text_or_none(p) is not None]
    stop = threading.Event()
    errors: list[BaseException] = []
    checks = [0]

    def reader() -> None:
        last = 0
        try:
            while not stop.is_set():
                snap = g.snapshot()
                assert snap.generation >= last
                last = snap.generation
                _check(snap)
                checks[0] += 1
        except BaseException as exc:  # surfaced by the main thread
            errors.append(exc)
            stop.set()

    def writer() -> None:
        rng = random.Random(5)
        try:
            for k in range(150):
                if stop.is_set():
                    return
                path = rng.choice(py)
                text = src._text_or_none(path)
                if text is None:  # e.g. a coding cookie pushed below line 2 by our prepends
                    continue
                choice = rng.random()
                if choice < 0.4:
                    text += f"\n\ndef w_{k}():\n    return {k}\n"
                elif choice < 0.7:
                    text = text.replace("def ", f"def r{k}_", 1)
                elif choice < 0.85:
                    text = "import json\n" + text
                else:
                    new = f"{root}/minipkg/w_{k}.py"
                    src.set_bytes(new, b"from . import helpers\n")
                    g.refresh([new])
                src.set_text(path, text, flushed=False)
                g.refresh([path])
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    readers = [threading.Thread(target=reader) for _ in range(4)]
    w = threading.Thread(target=writer)
    for t in readers:
        t.start()
    w.start()
    w.join(120)
    for t in readers:
        t.join(30)
    assert not errors, errors[0]
    assert checks[0] > 0
    assert _digest(first) == held  # a held snapshot never changes
    _check(g.snapshot())


def test_readers_do_not_block_while_the_writer_holds_its_lock(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    g = GraphService(root, src, lister=src.paths, stat=lambda p: None)
    g.build()
    got = []
    with g._wlock:  # a writer mid-update
        t = threading.Thread(target=lambda: got.append(g.snapshot()))
        t0 = time.perf_counter()
        t.start()
        t.join(5)
        elapsed = time.perf_counter() - t0
    assert got and got[0].files and elapsed < 2.0


def test_snapshot_mappings_are_read_only(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    snap = GraphService(root, src, lister=src.paths, stat=lambda p: None).build()
    for mapping in (snap.files, snap.nodes, snap.importers, snap.defs_by_name, snap.dir_children, snap.aliases):
        try:
            mapping["x"] = 1  # type: ignore[index]
        except TypeError:
            continue
        raise AssertionError("snapshot mapping is writable")
