"""Standalone stdio MCP server over the addressable graph (plan 04 section 3.10; build item GR9).

    python -m scigent.code_dev.graph.mcp_stdio --root <dir> [--tools read|read+find|find-only]
                                               [--active-dir <dir>] [--no-edit] [--build-only]

Serves the graph read tools (``code_open``, ``code_rel``, ``code_find``) against a disk-backed
:class:`~scigent.code_dev.graph.disk_source.DiskTextSource`, for the benchmark's arm C
(``claude -p --mcp-config ...``). It needs no scigent session, no daemon and makes no model or API
calls. There is no buffer outside scigent, so edits are never served (``--no-edit`` is accepted
for command-line compatibility and changes nothing).

* ``--tools``: ``read`` = open + rel, ``read+find`` (default) = all three, ``find-only`` = the
  search-only arm.
* ``--build-only``: build the graph once, print one JSON line of stats (files, nodes, import
  edges, unparsed files, build time) and exit. This is the bench's index-build step.
* ``SCIGENT_GRAPH_TELEMETRY=<path.jsonl>``: append one record per call,
  ``{ts, tool, args, result_bytes, node_ids, paths, latency_ms, ok}`` (plan 05 I-GRAPH-TELEMETRY).
  Telemetry never fails a call.

Model-facing text has one authored home: each tool's description is the ``semantic_description``
of its bundled manifest (``scigent/tools/_bundled/code_dev/<tool>.yaml``, owned by GR7), and every
result line comes from :mod:`scigent.code_dev.graph.render`. This module only chooses what to show.

Seam (deviation, see the GR9 report): GR7's ``tools_read`` impls bind to the in-scigent runtime,
so the handlers here are a thin composition over :class:`GraphService` and ``render``. Replace
:class:`GraphReadTools` with a GR7 adapter once its backend seam is pinned.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scigent.code_dev.graph import render
from scigent.code_dev.graph.disk_source import DiskTextSource
from scigent.code_dev.graph.model import Kind, Node
from scigent.code_dev.graph.service import GraphService, ServiceSnapshot
from scigent.kernel.secret_paths import SECRET_DENIED, SecretPaths
from scigent.workspace.buffer.ids import SEP, IdError, to_canonical, to_canonical_with_line

__all__ = [
    "TELEMETRY_ENV",
    "TOOL_SETS",
    "GraphReadTools",
    "Telemetry",
    "ToolSpec",
    "build_stats",
    "main",
    "make_server",
]

log = logging.getLogger(__name__)

TELEMETRY_ENV = "SCIGENT_GRAPH_TELEMETRY"
TOOL_SETS: Mapping[str, tuple[str, ...]] = {
    "read": ("code_open", "code_rel"),
    "read+find": ("code_open", "code_rel", "code_find"),
    "find-only": ("code_find",),
}
RELS = ("parent", "children", "siblings", "imports", "imported_by")  # Q12: no call edges
FIND_KINDS = ("any", "file", "class", "function", "method")
VIEWS = ("auto", "body", "outline", "signature")
_MANIFEST_DIR = Path(__file__).resolve().parents[2] / "tools" / "_bundled" / "code_dev"
_SYMBOL_KINDS = {"class": {Kind.CLASS}, "function": {Kind.FUNCTION}, "method": {Kind.METHOD}}
_FINDABLE = {Kind.CLASS, Kind.FUNCTION, Kind.METHOD, Kind.NESTED}

_SCHEMAS: Mapping[str, dict[str, Any]] = {
    "code_open": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "view": {"type": "string", "enum": list(VIEWS), "default": "auto"},
            "max_lines": {"type": "integer", "minimum": 1, "default": 400},
        },
        "required": ["id"],
    },
    "code_rel": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "rel": {"type": "string", "enum": list(RELS)},
            "depth": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
            "page": {"type": "integer", "minimum": 0, "default": 0},
        },
        "required": ["id", "rel"],
    },
    "code_find": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "kind": {"type": "string", "enum": list(FIND_KINDS), "default": "any"},
            "page": {"type": "integer", "minimum": 0, "default": 0},
        },
        "required": ["name"],
    },
}


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]


def manifest_description(name: str, manifest_dir: Path = _MANIFEST_DIR) -> str:
    """The tool's ``semantic_description`` from its bundled manifest; ``""`` when not installed."""
    path = manifest_dir / f"{name}.yaml"
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # missing (GR7 not landed) or malformed: never stop the server
        log.warning("graph mcp: no usable manifest for %s (%s)", name, exc)
        return ""
    desc = data.get("semantic_description") if isinstance(data, dict) else None
    return desc.strip() if isinstance(desc, str) else ""


# --------------------------------------------------------------------------------------------
# Read tools over one GraphService
# --------------------------------------------------------------------------------------------


def _qualified_match(canon: str, tail: str) -> bool:
    """``tail`` (``Agent::run`` or ``agent::run``) is a suffix of the symbol path, optionally led
    by the file's stem: ``pkg/agent.py::Agent::run`` matches both."""
    file_id, _, sym = canon.partition(SEP)
    stem = file_id.rpartition("/")[2].partition(".")[0]
    return any(form == tail or form.endswith(SEP + tail) for form in (sym, f"{stem}{SEP}{sym}"))


@dataclass(frozen=True, slots=True)
class Result:
    text: str
    node_ids: tuple[str, ...] = ()
    ok: bool = True


class GraphReadTools:
    """``code_open`` / ``code_rel`` / ``code_find`` for one caller (active directory) on one graph."""

    def __init__(self, service: GraphService, source: DiskTextSource, active_dir: str | None = None,
                 *, caps: render.Caps = render.DEFAULT_CAPS, wait_s: float = 30.0) -> None:  # fmt: skip
        self.service = service
        self.source = source
        self.root = service.root
        self.active_dir = (active_dir or service.root).replace("\\", "/").rstrip("/") or "/"
        self.speller = render.Speller(self.active_dir, self.root)
        self.caps = caps
        self.wait_s = wait_s
        try:
            here = to_canonical(self.active_dir + "/", self.active_dir, self.root)
        except IdError:
            here = "./"
        self._here = [p for p in here.rstrip("/").split("/") if p not in ("", ".")]

    # -- helpers -----------------------------------------------------------------------------
    def _snap(self, heal: Iterable[str] = ()) -> ServiceSnapshot:
        return self.service.snapshot(wait_s=self.wait_s, heal=heal)

    def _partial(self, snap: ServiceSnapshot, text: str) -> str:
        return f"{render.render_partial(*snap.partial)}\n{text}" if snap.partial else text

    def _lookup(self, raw: str, *, allow_line: bool) -> tuple[ServiceSnapshot, str | None, str]:
        """``(snapshot, canonical id or None, prefix)``; ``prefix`` carries a renamed notice."""
        try:
            if allow_line:
                canon, line = to_canonical_with_line(raw, self.active_dir, self.root)
            else:
                canon, line = to_canonical(raw, self.active_dir, self.root), None
        except IdError:
            return self._snap(), None, ""
        canon = self.service.canonical(canon)
        file_part = canon.partition(SEP)[0]
        if line is not None:
            canon = self.service.innermost(file_part, line) or canon
        snap = self._snap(heal=[file_part] if not canon.endswith("/") else ())
        if canon in snap.nodes:
            return snap, canon, ""
        if not canon.endswith("/") and SEP not in canon and canon + "/" in snap.nodes:
            return snap, canon + "/", ""  # a bare name that is a directory
        alias = snap.follow_alias(canon)
        if alias is not None:
            node = snap.nodes[alias]
            return snap, alias, render.render_renamed(canon, alias, self.speller, gen=node.gen or None) + "\n"
        return snap, None, ""

    def _no_match(self, raw: str, snap: ServiceSnapshot) -> Result:
        try:
            canon: str | None = to_canonical_with_line(raw, self.active_dir, self.root)[0]
        except IdError:
            canon = None
        text = render.render_no_match(raw, snap.nodes.keys(), self.speller, canon=canon)
        return Result(self._partial(snap, text), ok=False)

    def _descendants(self, snap: ServiceSnapshot, node_id: str) -> list[Node]:
        out: list[Node] = []
        stack = list(reversed(snap.children(node_id)))
        while stack:
            cid = stack.pop()
            node = snap.nodes.get(cid)
            if node is not None:
                out.append(node)
            stack.extend(reversed(snap.children(cid)))
        return out

    def _file_lines(self, file_id: str) -> list[str] | None:
        path = self.service.path_of(file_id)
        if SecretPaths.current().matches(path):  # TL-1: a secret's text is never served
            return None
        snap = self.source.snapshot(path)
        content = getattr(snap, "content", None)
        return content.splitlines() if isinstance(content, str) else None

    # -- code_open ---------------------------------------------------------------------------
    def code_open(self, id: str, view: str = "auto", max_lines: int = 400) -> Result:
        if view not in VIEWS:
            view = "auto"
        snap, canon, prefix = self._lookup(id, allow_line=True)
        if canon is None:
            return self._no_match(id, snap)
        node = snap.nodes[canon]
        if SecretPaths.current().matches(self.service.path_of(canon.partition(SEP)[0])):
            return Result(SECRET_DENIED.format(what=f"code_open of '{id}'"), ok=False)  # TL-1
        max_lines = max(1, int(max_lines))
        if node.kind is Kind.DIR:
            entries = [
                render.DirEntry(
                    c, () if c.endswith("/") else tuple(s for s in snap.children(c) if not s.endswith("@global"))
                )
                for c in snap.children(canon)
            ]
            text = render.render_dir_tree(canon, entries, self.speller, caps=self.caps)
            shown = (canon, *(e.id for e in entries))
        elif view == "signature":
            lines = [render.render_header(node, self.speller)] + ([node.sig] if node.sig else [])
            text, shown = render.finish(lines, self.caps), (canon,)
        elif node.kind is Kind.FILE and view == "body":
            content = self._file_lines(canon) or []
            text = render.render_body(node, "\n".join(content), self.speller, first_line=1,
                                      max_lines=max_lines, child_ids=snap.children(canon), caps=self.caps)  # fmt: skip
            shown = (canon,)
        elif node.kind is Kind.FILE or view == "outline":
            kids = self._descendants(snap, canon)
            text = render.render_outline(node, kids, self.speller, global_text=self._global_text(snap, canon),
                                         global_first_line=self._global_start(snap, canon), caps=self.caps)  # fmt: skip
            shown = (canon, *(k.id for k in kids))
        else:
            text, shown = self._open_symbol(snap, node, max_lines), (canon,)
        return Result(self._partial(snap, prefix + text), tuple(shown))

    def _owned_runs(self, snap: ServiceSnapshot, node: Node) -> list[tuple[int, int]]:
        """1-based inclusive line runs the node owns. A chunked region (``@global``, a class
        ``@shell``) owns its span minus the spans of the regions it wraps."""
        a, b = node.span
        if a <= 0:
            return []
        if node.kind not in (Kind.GLOBAL, Kind.SHELL):
            return [(a, b)]
        holder = snap.parent(node.id)
        holes = [
            n.span for c in (snap.children(holder) if holder else ())
            if c != node.id and (n := snap.nodes.get(c)) is not None and n.span[0] > 0
        ]  # fmt: skip
        runs: list[tuple[int, int]] = []
        start = None
        for line in range(a, b + 1):
            inside = any(lo <= line <= hi for lo, hi in holes)
            if not inside and start is None:
                start = line
            elif inside and start is not None:
                runs.append((start, line - 1))
                start = None
        if start is not None:
            runs.append((start, b))
        return runs

    def _open_symbol(self, snap: ServiceSnapshot, node: Node, max_lines: int) -> str:
        """The node's exact text with file line numbers; a chunked region renders one block per
        owned run (the header once), all from :mod:`render`."""
        content = self._file_lines(node.id.partition(SEP)[0]) or []
        runs = self._owned_runs(snap, node) or [(max(node.span[0], 1), max(node.span[0], 1) - 1)]
        kids = snap.children(node.id)
        out: list[str] = []
        left = max_lines
        for i, (lo, hi) in enumerate(runs):
            body = "\n".join(content[lo - 1 : hi])
            block = render.render_body(node, body, self.speller, first_line=lo, max_lines=max(left, 0),
                                       child_ids=kids, caps=self.caps).split("\n")  # fmt: skip
            if i > 0:
                block = block[1 + bool(node.sig) :]
            out.extend(block)
            left -= hi - lo + 1
            if left <= 0:
                break  # the block just rendered carries the cut footer when lines remain
        return render.finish(out, self.caps)

    def _global_node(self, snap: ServiceSnapshot, file_id: str) -> Node | None:
        return snap.nodes.get(f"{file_id}{SEP}@global")

    def _global_text(self, snap: ServiceSnapshot, file_id: str) -> str | None:
        """The ``@global`` text when its lines are contiguous (so the numbering is exact)."""
        g = self._global_node(snap, file_id)
        if g is None or g.span[0] <= 0:
            return None
        lines = self._file_lines(file_id)
        if lines is None:
            return None
        a, b = g.span
        if any(n.span[0] > 0 and a <= n.span[0] <= b for n in self._top_level(snap, file_id)):
            return None  # chunked around other regions
        return "\n".join(lines[a - 1 : b])

    def _global_start(self, snap: ServiceSnapshot, file_id: str) -> int:
        g = self._global_node(snap, file_id)
        return max(g.span[0], 1) if g is not None else 1

    def _top_level(self, snap: ServiceSnapshot, file_id: str) -> list[Node]:
        return [n for c in snap.children(file_id) if (n := snap.nodes.get(c)) is not None and n.kind is not Kind.GLOBAL]

    # -- code_rel ----------------------------------------------------------------------------
    def _hop(self, snap: ServiceSnapshot, node_id: str, rel: str) -> list[str]:
        if rel == "children":
            return list(snap.children(node_id))
        if rel == "parent":
            up = snap.parent(node_id)
            return [up] if up is not None else []
        if rel == "siblings":
            up = snap.parent(node_id)
            return [c for c in snap.children(up) if c != node_id] if up is not None else []
        file_id = node_id.partition(SEP)[0]
        if rel == "imports":
            return sorted({e.dst for e in snap.imports(file_id)})
        return list(snap.imported_by(file_id))  # imported_by

    def _hits(self, snap: ServiceSnapshot, node_id: str, rel: str, depth: int,
              seen: set[str]) -> list[render.RelHit]:  # fmt: skip
        hits = []
        for hid in self._hop(snap, node_id, rel):
            if hid in seen:
                continue
            seen.add(hid)
            kids = self._hits(snap, hid, rel, depth - 1, seen) if depth > 1 and rel != "parent" else []
            hits.append(render.RelHit(hid, children=tuple(kids)))
        return hits

    def code_rel(self, id: str, rel: str, depth: int = 1, page: int = 0) -> Result:
        snap, canon, prefix = self._lookup(id, allow_line=False)
        if canon is None:
            return self._no_match(id, snap)
        if rel not in RELS:
            return Result(f"unknown rel {rel!r}; one of: {', '.join(RELS)}", ok=False)
        depth = min(max(int(depth), 1), 3)
        hits = self._hits(snap, canon, rel, depth, {canon})
        text = render.render_rel(rel, canon, hits, self.speller, depth=depth, page=max(int(page), 0), caps=self.caps)
        shown: list[str] = []
        stack = list(hits)
        while stack:
            h = stack.pop()
            shown.append(h.id)
            stack.extend(h.children)
        return Result(self._partial(snap, prefix + text), (canon, *sorted(shown)))

    # -- code_find ---------------------------------------------------------------------------
    def code_find(self, name: str, kind: str = "any", page: int = 0) -> Result:
        snap = self._snap()
        if kind not in FIND_KINDS:
            kind = "any"
        query = (name or "").strip()
        ranked: list[str] = []
        if query:
            if kind in ("any", "file"):
                ranked += self._find_files(snap, query)
            if kind != "file":
                ranked += self._find_symbols(snap, query, kind)
        seen: set[str] = set()
        order = [i for i in ranked if not (i in seen or seen.add(i))]
        hits = [render.FindHit(i, str(snap.nodes[i].kind), snap.nodes[i].sig) for i in order if i in snap.nodes]
        text = render.render_find(query, hits, self.speller, kind=kind, page=max(int(page), 0), caps=self.caps)
        per = self.caps.find_results
        start = max(int(page), 0) * per
        return Result(self._partial(snap, text), tuple(h.id for h in hits[start : start + per]))

    def _find_files(self, snap: ServiceSnapshot, query: str) -> list[str]:
        q = query.casefold()
        exact, stem = [], []
        for fid in snap.files:
            base = fid.rpartition("/")[2]
            if base.casefold() == q or fid.casefold() == q:
                exact.append(fid)
            elif base.rpartition(".")[0].casefold() == q:
                stem.append(fid)
        return sorted(exact) + sorted(stem)

    def _find_symbols(self, snap: ServiceSnapshot, query: str, kind: str) -> list[str]:
        want = _SYMBOL_KINDS.get(kind, _FINDABLE)
        tail = query.replace(".", SEP).strip(":")
        leaf = tail.rpartition(SEP)[2]
        exact = list(snap.lookup(leaf)) if leaf else []
        tiers: list[list[str]] = []
        if SEP in tail:  # qualified suffix first: Agent::run, agent.run
            tiers.append([i for i in exact if _qualified_match(i, tail)])
        tiers.append(exact)
        tiers.append(list(snap.lookup(leaf, subtoken=True)) if leaf else [])
        out: list[str] = []
        for tier in tiers:
            out += sorted(
                (i for i in tier if (n := snap.nodes.get(i)) is not None and n.kind in want), key=self._distance_key
            )
        return out

    def _distance_key(self, canon: str) -> tuple[int, str]:
        """Path distance from the active directory, then the id (plan 04 3.7 tie-break)."""
        a = self._here
        b = [p for p in canon.partition(SEP)[0].split("/")[:-1] if p]
        common = 0
        for x, y in zip(a, b, strict=False):
            if x != y:
                break
            common += 1
        return (len(a) + len(b) - 2 * common, canon)

    # -- dispatch ----------------------------------------------------------------------------
    def call(self, name: str, args: Mapping[str, Any]) -> Result:
        fn: Callable[..., Result] | None = {"code_open": self.code_open, "code_rel": self.code_rel,
                                             "code_find": self.code_find}.get(name)  # fmt: skip
        if fn is None:
            return Result(f"unknown tool {name!r}", ok=False)
        allowed = _SCHEMAS[name]["properties"]
        kwargs = {k: v for k, v in args.items() if k in allowed}
        missing = [k for k in _SCHEMAS[name]["required"] if k not in kwargs]
        if missing:
            return Result(f"missing argument(s): {', '.join(missing)}", ok=False)
        try:
            return fn(**kwargs)
        except (TypeError, ValueError) as exc:
            return Result(f"bad arguments: {exc}", ok=False)
        except Exception:  # never raise into the transport (plan 04 3.9 {ok:false} contract)
            log.exception("graph mcp: %s failed", name)
            return Result(f"{name} failed; see server log", ok=False)


# --------------------------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------------------------


class Telemetry:
    """Appends one JSON line per call to ``path`` (``None``: off). Never raises."""

    def __init__(self, path: str | None) -> None:
        self.path = path or None
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Telemetry:
        return cls((env if env is not None else os.environ).get(TELEMETRY_ENV))

    def record(self, tool: str, args: Mapping[str, Any], result: Result, latency_ms: float) -> None:
        if self.path is None:
            return
        paths = sorted({i.partition(SEP)[0] for i in result.node_ids if not i.startswith("ext:")})
        row = {
            "ts": time.time(),
            "tool": tool,
            "args": dict(args),
            "result_bytes": len(result.text.encode("utf-8", "surrogatepass")),
            "node_ids": list(result.node_ids),
            "paths": paths,
            "latency_ms": round(latency_ms, 3),
            "ok": result.ok,
        }
        try:
            line = json.dumps(row, ensure_ascii=False, default=str)
            with self._lock, open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        except Exception:
            log.warning("graph mcp: telemetry write failed", exc_info=True)


# --------------------------------------------------------------------------------------------
# Server and CLI
# --------------------------------------------------------------------------------------------


def tool_specs(tool_set: str, manifest_dir: Path = _MANIFEST_DIR) -> list[ToolSpec]:
    return [ToolSpec(n, manifest_description(n, manifest_dir), _SCHEMAS[n]) for n in TOOL_SETS[tool_set]]


def make_server(tools: GraphReadTools, tool_set: str = "read+find", *, telemetry: Telemetry | None = None,
                manifest_dir: Path = _MANIFEST_DIR) -> Any:  # fmt: skip
    """A low-level ``mcp`` server exposing ``tool_set`` backed by ``tools``."""
    import anyio
    from mcp import types
    from mcp.server.lowlevel import Server

    specs = {s.name: s for s in tool_specs(tool_set, manifest_dir)}
    telemetry = telemetry or Telemetry(None)
    server: Server = Server("scigent-codegraph")

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        return [
            types.Tool(name=s.name, description=s.description, inputSchema=dict(s.input_schema)) for s in specs.values()
        ]

    @server.call_tool(validate_input=False)
    async def _call(name: str, arguments: dict[str, Any] | None) -> list[types.TextContent]:
        args = dict(arguments or {})
        t0 = time.perf_counter()
        if name not in specs:
            result = Result(f"unknown tool {name!r}", ok=False)
        else:
            result = await anyio.to_thread.run_sync(tools.call, name, args)
        telemetry.record(name, args, result, (time.perf_counter() - t0) * 1000.0)
        return [types.TextContent(type="text", text=result.text)]

    return server


def build_stats(service: GraphService) -> dict[str, Any]:
    t0 = time.perf_counter()
    snap = service.build()
    build_ms = (time.perf_counter() - t0) * 1000.0
    edges = sum(len(snap.imports(f)) for f in snap.files)
    unparsed = sum(1 for r in snap.files.values() if any(f.startswith("unparsed") for f in r.flags))
    return {
        "root": service.root,
        "files": len(snap.files),
        "nodes": len(snap.nodes),
        "import_edges": edges,
        "unparsed_files": unparsed,
        "build_ms": round(build_ms, 1),
        "partial": snap.is_partial,
    }


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m scigent.code_dev.graph.mcp_stdio")
    p.add_argument("--root", required=True, help="graph root directory")
    p.add_argument("--active-dir", default=None, help="directory ids are spelled from (default: root)")
    p.add_argument("--tools", choices=sorted(TOOL_SETS), default="read+find")
    p.add_argument("--no-edit", action="store_true", help="accepted for compatibility; edits are never served")
    p.add_argument("--build-only", action="store_true", help="build once, print JSON stats, exit")
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    ns = _parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)  # stdout is the MCP transport
    root = os.path.abspath(ns.root)
    if not os.path.isdir(root):
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    active = os.path.abspath(ns.active_dir) if ns.active_dir else root
    source = DiskTextSource()
    service = GraphService(root, source)
    if ns.build_only:
        print(json.dumps(build_stats(service), sort_keys=True))
        return 0
    service.snapshot(wait_s=0)  # start the cold build now so the first call is fast
    tools = GraphReadTools(service, source, active.replace("\\", "/"))
    server = make_server(tools, ns.tools, telemetry=Telemetry.from_env())

    import anyio
    from mcp.server.stdio import stdio_server

    async def _run() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
