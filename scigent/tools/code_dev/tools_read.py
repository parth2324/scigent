"""Graph read tools of the code-dev persona: ``code_open``, ``code_rel``, ``code_find`` (plan 04 3.7; GR7).

Owner decisions (``docs/plans/DECISIONS_2026-12-24.md``):

* **Q12, addressing only.** ``code_rel`` offers containment (``parent`` / ``children`` /
  ``siblings``) and explicit imports (``imports`` / ``importers``). There are no callers, callees,
  bases or inferred edges; finding callers is ``contract_search``'s job.
* **Q14.** ``code_find`` ranks four deterministic tiers: exact name, qualified suffix
  (``Agent::run``, ``agent.run``, ``core/engine.py``), case-insensitive name, subtoken run
  (``run_child`` finds ``_run_child_session``). Ties sort by path distance from the caller's active
  directory, then by canonical id.
* **Q1/Q2.** Every opened target passes :func:`scigent.workspace.authority.authorize` (``read``);
  related nodes and find hits the caller may not read are left out and counted.
* **TL-1.** A target in a protected secret location (:mod:`scigent.kernel.secret_paths`) is refused
  ``SECRET_DENIED`` before authority; secret files count as unreadable for hits, and the reader
  never serves their text.

Two layers:

* :class:`GraphReader` - the pure core over a :class:`~scigent.code_dev.graph.service.GraphService`
  and a :class:`~scigent.code_dev.graph.model.TextSource`, for one active directory. No session,
  no authority, no I/O besides the text source; the stdio MCP server (GR9) reuses it with a disk
  source. Output is byte-identical for the same text state, whatever order files were listed in.
* the tools - resolve the calling session through :class:`GraphToolsBackend` (Wave 5 wires the
  runtime's ``graph_for`` and the buffer; until then the tools refuse ``WORKSPACE_UNAVAILABLE``),
  authorize the target, then call the reader on a worker thread.

Every model-facing answer text comes from :mod:`scigent.code_dev.graph.render`; refusal hints
shared with the file tools come from :mod:`scigent.tools.workspace.file_tools`.

Result shapes (pinned)::

    success  -> str (header line with ``scope:``, then the body, outline, tree or list)
    refusal  -> {"ok": False, "error": "<CODE>", "hint": "...", "id": "<id as given>"}
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from scigent.code_dev.graph import render
from scigent.code_dev.graph.model import FileRecord, Kind, Node, Rel, TextSource
from scigent.code_dev.graph.render import DEFAULT_CAPS, Caps, DirEntry, FindHit, RelHit, Speller
from scigent.code_dev.graph.service import GraphService, ServiceSnapshot, subtokens
from scigent.code_dev.interfaces import CODE_OPEN, CODE_REL
from scigent.kernel.secret_paths import SecretPaths
from scigent.tools.workspace.file_tools import _HINTS as _FILE_HINTS
from scigent.tools.workspace.file_tools import WORKSPACE_UNAVAILABLE, _run_sync, _split_denial, secret_refusal
from scigent.tools.wrap import wrap_tool
from scigent.workspace import authority
from scigent.workspace.active_dir import make_active_dir
from scigent.workspace.buffer import ids
from scigent.workspace.buffer.ids import IdError, IdKind
from scigent.workspace.buffer.types import FileSnapshot
from scigent.workspace.context import active_dir_or_none
from scigent.workspace.errors import (
    ACCESS_CONTRACT_REQUIRED,
    ACTIVE_DIR_MISSING,
    BROKER_DENIED,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
)

__all__ = [
    "FIND_KINDS",
    "INVALID_ARGUMENT",
    "RELS",
    "VIEWS",
    "GraphReader",
    "GraphToolsBackend",
    "Target",
    "code_find",
    "code_find_async",
    "code_open",
    "code_open_async",
    "code_rel",
    "code_rel_async",
    "install",
    "is_stubbed",
    "reset",
]

View = Literal["auto", "body", "outline", "signature"]
Relation = Literal["parent", "children", "siblings", "imports", "importers"]
FindKind = Literal["any", "file", "class", "function", "method"]
VIEWS: tuple[str, ...] = ("auto", "body", "outline", "signature")
RELS: tuple[str, ...] = ("parent", "children", "siblings", "imports", "importers")
FIND_KINDS: tuple[str, ...] = ("any", "file", "class", "function", "method")

INVALID_ARGUMENT = "INVALID_ARGUMENT"
"""An enum or integer argument outside its range. Not yet in ``interfaces.ERROR_CODES`` (K0's
file); Wave 5 moves it there."""

MAX_LINES_CAP = 2000
MAX_DEPTH = 3
FIND_TOTAL = 200  # ranked hits kept before paging (20 per page)
_WAIT_S = 10.0  # cold build: answer partially after this long (plan 04 3.5)


# --------------------------------------------------------------------------------------------
# The pure core
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Target:
    """A located id: canonical form, optional ``path:line`` line, and the absolute path the
    authority check judges (``None`` for ``ext:`` ids, which name no file)."""

    canon: str
    line: int | None
    path: str | None


def _flag_value(flags: Iterable[str], prefix: str) -> str | None:
    for f in sorted(flags):
        if f.startswith(prefix):
            return f[len(prefix) :]
    return None


class GraphReader:
    """Answers ``code_open`` / ``code_rel`` / ``code_find`` for one active directory.

    ``readable(path)`` (absolute path) filters related nodes and find hits; ``None`` shows all.
    Raises :class:`~scigent.workspace.buffer.ids.IdError` for an id that does not parse and
    ``ValueError`` for an out-of-range enum; every other outcome is an answer string."""

    def __init__(
        self,
        graph: GraphService,
        source: TextSource,
        active_dir: str | os.PathLike[str],
        *,
        readable: Callable[[str], bool] | None = None,
        caps: Caps = DEFAULT_CAPS,
        windows: bool | None = None,
        wait_s: float | None = _WAIT_S,
    ) -> None:
        self.graph = graph
        self.source = source
        self.active_dir = os.fspath(active_dir)
        self.root = graph.root
        self.windows = windows
        self.caps = caps
        self.wait_s = wait_s
        self.speller = Speller(self.active_dir, self.root, windows)
        self._readable = readable
        self._memo: dict[str, bool] = {}

    # -- addressing ----------------------------------------------------------------------------
    def locate(self, raw: object, *, allow_line: bool = False) -> Target:
        """Parse a model-supplied id (relative to the active dir, ``//`` root-relative, absolute,
        and ``path:line`` when ``allow_line``) into a :class:`Target`."""
        if not isinstance(raw, str):
            raise IdError("id must be a string")
        if allow_line:
            canon, line = ids.to_canonical_with_line(raw, self.active_dir, self.root, windows=self.windows)
        else:
            canon, line = ids.to_canonical(raw, self.active_dir, self.root, windows=self.windows), None
        pid = ids.parse(canon)
        if pid.ext is None and not pid.is_absolute:
            snap = self.graph.snapshot(wait_s=self.wait_s)  # build first: canonical() folds against it
            canon = self.graph.canonical(canon)
            if pid.kind is IdKind.FILE and canon not in snap.nodes:
                as_dir = self.graph.canonical(canon + "/")  # a bare name may be a directory
                if as_dir in snap.nodes:
                    canon = as_dir
        return Target(canon, line, self.path_of(canon))

    def path_of(self, canon: str) -> str | None:
        """The absolute OS path of the file or directory an id lives in (``None`` for ``ext:``)."""
        pid = ids.parse(canon)
        if pid.ext is not None:
            return None
        if pid.is_absolute:
            return os.path.normpath(pid.path)
        return os.path.normpath(self.root + "/" + pid.path) if pid.path else os.path.normpath(self.root)

    def _snap(self, canon: str) -> ServiceSnapshot:
        pid = ids.parse(canon)
        heal = [pid.path] if pid.ext is None and not pid.is_absolute and pid.kind is not IdKind.DIR else []
        return self.graph.snapshot(wait_s=self.wait_s, heal=heal)

    def _prefix(self, snap: ServiceSnapshot) -> list[str]:
        return [render.render_partial(*snap.partial)] if snap.partial is not None else []

    def _lookup(self, snap: ServiceSnapshot, canon: str) -> tuple[Node | None, FileRecord | None, str | None]:
        """``(node, its file record, the stale id when an alias was followed)``."""
        pid = ids.parse(canon)
        if pid.is_absolute:
            if pid.is_dir:
                return None, None, None
            rec = self.graph.detached(pid.path)
            if "unparsed:missing" in rec.flags:
                return None, None, None
            return rec.node(canon), rec, None
        renamed = None
        node = snap.nodes.get(canon)
        if node is None:
            alias = snap.follow_alias(canon)
            node = snap.nodes.get(alias) if alias else None
            renamed = canon if node is not None else None
        if node is None or node.kind is Kind.DIR:
            return node, None, renamed
        return node, snap.files.get(node.id.partition(ids.SEP)[0]), renamed

    def _no_match(self, snap: ServiceSnapshot, raw: str, canon: str) -> str:
        pid = ids.parse(canon)
        rec = None
        if pid.ext is None and pid.path and not pid.is_dir:
            rec = self.graph.detached(pid.path) if pid.is_absolute else snap.files.get(pid.path)
        if rec is not None and "unparsed:missing" not in rec.flags:
            candidates: Iterable[str] = [n.id for n in rec.nodes]
        else:
            candidates = [*snap.files, *snap.dir_children]
        return render.render_no_match(raw, candidates, self.speller, canon=canon)

    # -- containment helpers -------------------------------------------------------------------
    def _record_of(self, snap: ServiceSnapshot, node_id: str) -> FileRecord | None:
        fid = node_id.partition(ids.SEP)[0]
        if fid.endswith("/"):
            return None
        try:
            absolute = ids.parse(fid).is_absolute
        except IdError:
            return None
        return self.graph.detached(fid) if absolute else snap.files.get(fid)

    def _children(self, snap: ServiceSnapshot, node_id: str) -> tuple[str, ...]:
        if node_id.endswith("/"):
            return snap.dir_children.get(node_id, ())
        rec = self._record_of(snap, node_id)
        if rec is None:
            return ()
        return tuple(e.dst for e in rec.out_edges if e.rel is Rel.CONTAINS and e.src == node_id)

    def _parent(self, snap: ServiceSnapshot, node_id: str) -> str | None:
        fid, sep, _ = node_id.partition(ids.SEP)
        if sep:
            rec = self._record_of(snap, node_id)
            for e in rec.out_edges if rec is not None else ():
                if e.rel is Rel.CONTAINS and e.dst == node_id:
                    return e.src
            return None
        pid = ids.parse(node_id)
        if pid.is_absolute:
            return None  # outside the graph root: the scope is that file only
        up = pid.parent
        return str(up) if up is not None else None

    def _top_symbols(self, snap: ServiceSnapshot, file_id: str) -> tuple[str, ...]:
        glob = f"{file_id}{ids.SEP}{ids.GLOBAL_SEGMENT}"
        return tuple(c for c in self._children(snap, file_id) if c != glob)

    # -- text ----------------------------------------------------------------------------------
    def _file_snapshot(self, rec: FileRecord) -> FileSnapshot | None:
        path = self.graph.path_of(rec.file_id)
        if SecretPaths.current().matches(path):  # TL-1: never serve a secret's text, whatever the caller
            return None
        got = self.source.snapshot(path)
        return got if isinstance(got, FileSnapshot) else None

    def _node_text(self, fs: FileSnapshot, rec: FileRecord, node: Node) -> tuple[str, tuple[int, ...]]:
        """The node's exact text with original indentation and the file line of each line."""
        content = fs.content.splitlines()
        a, b = node.span
        numbers: tuple[int, ...] = tuple(range(max(a, 1), b + 1)) if a > 0 else ()
        if node.kind in (Kind.GLOBAL, Kind.SHELL) and "section" not in node.flags:
            info = rec.facts.get(node.id)
            lines = getattr(info, "lines", None)
            if lines:
                numbers = tuple(lines)
            else:  # no line map (non-Python or a cut the map disagrees with): the region text
                for r in fs.regions:
                    try:
                        if ids.from_region_id(r.id, self.root, windows=self.windows) == node.id:
                            return r.text, tuple(range(max(a, 1), max(a, 1) + len(r.text.splitlines())))
                    except IdError:
                        continue
        rows = [content[n - 1] for n in numbers if 1 <= n <= len(content)]
        return "\n".join(rows), tuple(n for n in numbers if 1 <= n <= len(content))

    # -- code_open -----------------------------------------------------------------------------
    def open(self, raw: str, view: str = "auto", max_lines: int = 400, page: int = 0) -> str:
        return self.open_target(raw, self.locate(raw, allow_line=True), view, max_lines, page)

    def open_target(self, raw: str, target: Target, view: str = "auto", max_lines: int = 400, page: int = 0) -> str:
        if view not in VIEWS:
            raise ValueError(f"view must be one of {', '.join(VIEWS)}")
        snap = self._snap(target.canon)
        pre = self._prefix(snap)
        canon = target.canon
        if ids.parse(canon).ext is not None:
            return "\n".join([*pre, render.render_not_openable(canon, self.speller)])
        if target.line is not None:
            inner = self.graph.innermost(canon, target.line)
            if inner is None:
                return "\n".join([*pre, self._no_match(snap, raw, canon)])
            canon = inner
        node, rec, renamed = self._lookup(snap, canon)
        if node is None:
            return "\n".join([*pre, self._no_match(snap, raw, canon)])
        if renamed is not None:
            pre.append(render.render_renamed(renamed, node.id, self.speller, gen=node.gen or None))
        return "\n".join([*pre, self._open_node(snap, node, rec, view, max_lines, page)])

    def _open_node(
        self, snap: ServiceSnapshot, node: Node, rec: FileRecord | None, view: str, max_lines: int, page: int
    ) -> str:
        caps, sp = self.caps, self.speller
        if node.kind is Kind.DIR:
            entries = [
                DirEntry(c, () if c.endswith("/") else self._top_symbols(snap, c)) for c in snap.children(node.id)
            ]
            return render.render_dir_tree(node.id, entries, sp, page=page, caps=caps)
        if rec is None:
            return render.render_header(node, sp)
        reason = _flag_value(rec.flags, "unparsed:")
        fs = None if reason else self._file_snapshot(rec)
        if fs is None:
            return render.render_unparsed(node, sp, reason or "unreadable")
        state = render.UNFLUSHED if fs.dirty else None
        if node.kind is Kind.FILE:
            if view == "body":
                return render.render_body(
                    node, fs.content, sp, first_line=1, max_lines=max_lines,
                    child_ids=self._top_symbols(snap, node.id), state=state, caps=caps,
                )  # fmt: skip
            glob = rec.node(f"{node.id}{ids.SEP}{ids.GLOBAL_SEGMENT}")
            gtext, gnums = self._node_text(fs, rec, glob) if glob is not None and view != "signature" else ("", ())
            return render.render_outline(
                node, rec.nodes[1:], sp, global_text=gtext or None, global_first_line=gnums[0] if gnums else 1,
                state=state, caps=caps, global_lines=gnums,
            )  # fmt: skip
        if view == "signature":
            return render.render_signature(node, sp, state=state)
        if view == "outline":
            below = [n for n in rec.nodes if n.id.startswith((node.id + ids.SEP, node.id + ids.NESTED_SEP))]
            return render.render_outline(node, below, sp, state=state, caps=caps)
        text, nums = self._node_text(fs, rec, node)
        return render.render_body(
            node, text, sp, first_line=nums[0] if nums else None, max_lines=max_lines,
            child_ids=self._children(snap, node.id), state=state, caps=caps, line_numbers=nums,
        )  # fmt: skip

    # -- code_rel ------------------------------------------------------------------------------
    def rel(self, raw: str, rel: str, depth: int = 1, page: int = 0) -> str:
        return self.rel_target(raw, self.locate(raw), rel, depth, page)

    def rel_target(self, raw: str, target: Target, rel: str, depth: int = 1, page: int = 0) -> str:
        if rel not in RELS:
            raise ValueError(f"rel must be one of {', '.join(RELS)}")
        depth = max(1, min(MAX_DEPTH, depth))
        snap = self._snap(target.canon)
        pre = self._prefix(snap)
        canon = target.canon
        pid = ids.parse(canon)
        detached = pid.is_absolute
        if pid.ext is not None:
            if rel != "importers":
                return "\n".join([*pre, render.render_rel(rel, canon, (), self.speller, depth=depth, page=page)])
            subject = canon
        else:
            node, _rec, renamed = self._lookup(snap, canon)
            if node is None:
                return "\n".join([*pre, self._no_match(snap, raw, canon)])
            if renamed is not None:
                pre.append(render.render_renamed(renamed, node.id, self.speller, gen=node.gen or None))
            subject = node.id
        hits: Sequence[RelHit]
        shown_depth = depth
        if rel == "children":
            hits = self._down(snap, subject, depth)
        elif rel == "parent":
            hits, cur = [], subject
            for _ in range(depth):
                up = self._parent(snap, cur)
                if up is None:
                    break
                hits.append(RelHit(up))
                cur = up
        elif rel == "siblings":
            shown_depth = 1
            up = self._parent(snap, subject)
            hits = [RelHit(c) for c in self._children(snap, up) if c != subject] if up is not None else []
        else:
            if pid.ext is None and not subject.endswith("/"):
                subject = subject.partition(ids.SEP)[0]  # imports are file-level
            if detached:
                hits = []
            elif rel == "imports":
                hits = self._imports(snap, subject, depth, frozenset({subject}))
            else:
                hits = self._importers(snap, subject, depth, frozenset({subject}))
        hits, hidden = self._filter(hits)
        out = render.render_rel(
            rel, subject, hits, self.speller, depth=shown_depth, page=page, detached=detached, caps=self.caps
        )
        lines = [*pre, out]
        if hidden:
            lines.append(render.render_hidden(hidden))
        return "\n".join(lines)

    def _down(self, snap: ServiceSnapshot, node_id: str, depth: int) -> list[RelHit]:
        return [
            RelHit(c, children=tuple(self._down(snap, c, depth - 1)) if depth > 1 else ())
            for c in self._children(snap, node_id)
        ]

    def _imports(self, snap: ServiceSnapshot, fid: str, depth: int, seen: frozenset[str]) -> list[RelHit]:
        out = []
        for e in snap.imports(fid):
            more = depth > 1 and e.dst in snap.files and e.dst not in seen
            kids = tuple(self._imports(snap, e.dst, depth - 1, seen | {e.dst})) if more else ()
            out.append(RelHit(e.dst, lines=e.lines, children=kids))
        return out

    def _importers(self, snap: ServiceSnapshot, target: str, depth: int, seen: frozenset[str]) -> list[RelHit]:
        out = []
        for f in snap.imported_by(target):
            lines = next((e.lines for e in snap.imports(f) if e.dst == target), ())
            more = depth > 1 and f not in seen
            kids = tuple(self._importers(snap, f, depth - 1, seen | {f})) if more else ()
            out.append(RelHit(f, lines=lines, children=kids))
        return out

    # -- access filtering ----------------------------------------------------------------------
    def _may_read(self, canon: str) -> bool:
        if self._readable is None or canon.startswith(ids.EXT_PREFIX):
            return True
        path = self.path_of(canon.partition(ids.SEP)[0])
        if path is None:
            return True
        hit = self._memo.get(path)
        if hit is None:
            try:
                hit = bool(self._readable(path))
            except Exception:  # noqa: BLE001 - a failing check hides, never crashes
                hit = False
            self._memo[path] = hit
        return hit

    def _filter(self, hits: Sequence[RelHit]) -> tuple[list[RelHit], int]:
        kept: list[RelHit] = []
        hidden = 0
        for h in hits:
            if not self._may_read(h.id):
                hidden += 1
                continue
            kids, n = self._filter(h.children)
            hidden += n
            kept.append(RelHit(h.id, h.lines, h.note, tuple(kids)) if n else h)
        return kept, hidden

    # -- code_find -----------------------------------------------------------------------------
    def find(self, name: str, kind: str = "any", page: int = 0) -> str:
        if kind not in FIND_KINDS:
            raise ValueError(f"kind must be one of {', '.join(FIND_KINDS)}")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        q = name.strip()
        snap = self.graph.snapshot(wait_s=self.wait_s)
        pre = self._prefix(snap)
        tiers: list[list[str]] = [[], [], [], []]
        if kind in ("any", "file"):
            self._find_files(snap, q, tiers)
        if kind != "file":
            self._find_symbols(snap, q, kind, tiers)
        here = self._here_parts()
        seen: set[str] = set()
        ranked: list[str] = []
        for tier in tiers:
            for cid in sorted(set(tier) - seen, key=lambda c: (self._distance(here, c), ids.id_key(c))):
                seen.add(cid)
                ranked.append(cid)
        visible = [c for c in ranked if self._may_read(c)]
        hidden = len(ranked) - len(visible)
        hits = [self._find_hit(snap, c) for c in visible[:FIND_TOTAL]]
        lines = [*pre, render.render_find(q, hits, self.speller, kind=kind, page=page, caps=self.caps)]
        if hidden:
            lines.append(render.render_hidden(hidden))
        return "\n".join(lines)

    @staticmethod
    def _find_files(snap: ServiceSnapshot, q: str, tiers: list[list[str]]) -> None:
        qf = q.casefold()
        qpath = q.replace("\\", "/").strip("/")
        qmod = q.replace(".", "/") if "/" not in q else None
        want = subtokens(q)
        for fid in snap.files:
            leaf = fid.rpartition("/")[2]
            stem = leaf.rpartition(".")[0] or leaf
            if q in (leaf, stem, fid):
                tiers[0].append(fid)
            elif fid.endswith("/" + qpath) or (
                qmod and (fid.rpartition(".")[0] == qmod or fid.rpartition(".")[0].endswith("/" + qmod))
            ):
                tiers[1].append(fid)
            elif qf in (leaf.casefold(), stem.casefold()):
                tiers[2].append(fid)
            elif want and _run_in(subtokens(stem), want):
                tiers[3].append(fid)

    @staticmethod
    def _chain(node_id: str) -> list[str]:
        """Name chain of a symbol id: file path parts without extension, then symbol names."""
        path, _, sym = node_id.partition(ids.SEP)
        parts = path.rpartition(".")[0].split("/") if "." in path.rpartition("/")[2] else path.split("/")
        names = [s.partition("#")[0] for seg in sym.split(ids.SEP) for s in seg.split(ids.NESTED_SEP)]
        return [p for p in parts if p] + [n for n in names if n and not n.startswith("@")]

    def _find_symbols(self, snap: ServiceSnapshot, q: str, kind: str, tiers: list[list[str]]) -> None:
        names = snap.defs_by_name
        parts = [p for p in re.split(r"::|\.|/", q) if p]
        if not parts:
            return

        def ok(cid: str) -> bool:
            node = snap.nodes.get(cid)
            return node is not None and (kind == "any" or _find_kind(node) == kind)

        if len(parts) > 1:  # qualified: tier 2 exact, tier 3 case-insensitive
            bare, quals = parts[-1], parts[:-1]
            fquals = [p.casefold() for p in quals]
            for key, cids in names.items():
                if key == bare:
                    tiers[1].extend(c for c in cids if ok(c) and _in_order(self._chain(c)[:-1], quals))
                elif key.casefold() == bare.casefold():
                    tiers[2].extend(
                        c for c in cids if ok(c) and _in_order([x.casefold() for x in self._chain(c)[:-1]], fquals)
                    )
            return
        tiers[0].extend(c for c in names.get(q, ()) if ok(c))
        qf, want = q.casefold(), subtokens(q)
        for key, cids in names.items():
            if key == q:
                continue
            if key.casefold() == qf:
                tiers[2].extend(c for c in cids if ok(c))
            elif want and _run_in(subtokens(key), want):
                tiers[3].extend(c for c in cids if ok(c))

    def _here_parts(self) -> list[str] | None:
        try:
            here = ids.to_canonical(".", self.active_dir, self.root, windows=self.windows)
        except IdError:
            return None
        if ids.parse(here).is_absolute:
            return None
        return [] if here == ids.ROOT_DIR_ID else here.rstrip("/").split("/")

    @staticmethod
    def _distance(here: list[str] | None, cid: str) -> int:
        dparts = cid.partition(ids.SEP)[0].split("/")[:-1]
        if here is None:
            return len(dparts)
        k = 0
        for a, b in zip(here, dparts, strict=False):
            if a != b:
                break
            k += 1
        return (len(here) - k) + (len(dparts) - k)

    @staticmethod
    def _find_hit(snap: ServiceSnapshot, cid: str) -> FindHit:
        node = snap.nodes.get(cid)
        if node is None:
            return FindHit(cid, "file")
        return FindHit(cid, str(node.kind), node.sig)


def _run_in(hay: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    n = len(needle)
    return 0 < n <= len(hay) and any(hay[i : i + n] == needle for i in range(len(hay) - n + 1))


def _in_order(chain: Sequence[str], quals: Sequence[str]) -> bool:
    """``quals`` appear in ``chain`` in order (``Derived::value``, ``models.value`` and
    ``minipkg.models.Derived.value`` all qualify ``minipkg/models.py::Derived::value``)."""
    it = iter(chain)
    return bool(quals) and all(any(q == c for c in it) for q in quals)


def _find_kind(node: Node) -> str:
    if node.kind is Kind.NESTED:
        return "class" if node.sig.startswith("class ") else "function"
    return str(node.kind)


# --------------------------------------------------------------------------------------------
# Seams
# --------------------------------------------------------------------------------------------


@runtime_checkable
class GraphToolsBackend(Protocol):
    """What the graph read tools need from the runtime (Wave 5 wires the real one)."""

    def access_view(self, session_id: str) -> authority.AccessView | None:
        """The session's directory and reach (``workspace.authority.view``); ``None`` = no workspace."""
        ...

    def graph(self, session_id: str) -> GraphService | None:
        """The graph of the session's owning root (RT2 ``WorkspaceRuntime.graph_for``), built lazily."""
        ...

    def source(self, session_id: str) -> TextSource:
        """The text source that graph reads (the buffer registry inside scigent)."""
        ...


class _UnwiredBackend:
    def access_view(self, session_id: str) -> authority.AccessView | None:
        return None

    def graph(self, session_id: str) -> GraphService | None:
        return None

    def source(self, session_id: str) -> TextSource:
        raise RuntimeError("graph tools backend is not wired")


def _kernel_session_id() -> str:
    from scigent.kernel.session_context import get_active_session_id  # lazy: scigent.kernel is heavy

    return get_active_session_id()


_STUB_BACKEND = _UnwiredBackend()
_LOCK = threading.Lock()
_backend: GraphToolsBackend = _STUB_BACKEND
_session_id_fn: Callable[[], str] = _kernel_session_id


def install(*, backend: GraphToolsBackend | None = None, session_id: Callable[[], str] | None = None) -> None:
    """Wire the real backend (or a test fake). Arguments left ``None`` keep their binding."""
    global _backend, _session_id_fn
    with _LOCK:
        if backend is not None:
            _backend = backend
        if session_id is not None:
            _session_id_fn = session_id


def reset() -> None:
    """Restore the unwired stubs (test hook)."""
    global _backend, _session_id_fn
    with _LOCK:
        _backend, _session_id_fn = _STUB_BACKEND, _kernel_session_id


def is_stubbed() -> bool:
    return _backend is _STUB_BACKEND


# --------------------------------------------------------------------------------------------
# Refusal wording: graph-specific hints here, shared ones from the file tools (one home each)
# --------------------------------------------------------------------------------------------

_HINTS: dict[str, str] = {
    WORKSPACE_UNAVAILABLE: "the code graph tools work only in a session with a workspace (an active directory or a scratchpad)",
    INVALID_PATH: (
        "not a usable id ({detail}); pass path, path::Class::method or path/ relative to your active "
        "directory (.. allowed), //path from the graph root, or an absolute path"
    ),
    INVALID_ARGUMENT: "{detail}",
}
for _code in (ACTIVE_DIR_MISSING, ACCESS_CONTRACT_REQUIRED, OUTSIDE_PARENT_SCOPE, BROKER_DENIED):
    _HINTS[_code] = _FILE_HINTS[_code]


def _refuse(code: str, raw: object, detail: str = "") -> dict[str, Any]:
    hint = _HINTS.get(code, "refused").format(detail=detail)
    return {"ok": False, "error": code, "hint": hint, "id": raw if isinstance(raw, str) else ""}


@dataclass(frozen=True, slots=True)
class _Ctx:
    view: authority.AccessView
    reader: GraphReader


def _context(sid: str | None, backend: GraphToolsBackend | None, raw: object) -> _Ctx | dict[str, Any]:
    be = backend if backend is not None else _backend
    sid = sid if sid is not None else _session_id_fn()
    view = be.access_view(sid) if sid else None
    graph = be.graph(sid) if view is not None else None
    if view is None or graph is None:
        return _refuse(WORKSPACE_UNAVAILABLE, raw)
    cur = active_dir_or_none()
    if cur is None:
        try:
            cur = make_active_dir(view.active_dir)
        except ValueError:
            return _refuse(ACTIVE_DIR_MISSING, raw)

    secrets = SecretPaths.current()

    def readable(path: str) -> bool:
        if secrets.matches(path):  # TL-1: secret files are hidden from hits like unreadable ones
            return False
        return authority.check("read", path, view, None).verdict == "allow"

    return _Ctx(view, GraphReader(graph, be.source(sid), cur.logical, readable=readable))


async def _authorize(ctx: _Ctx, target: Target, tool: str, raw: object) -> dict[str, Any] | None:
    if target.path is None:
        return None
    refused = secret_refusal(SecretPaths.current(), tool, target.path, raw if isinstance(raw, str) else "", key="id")
    if refused is not None:
        return refused
    decision = await authority.authorize("read", target.path, ctx.view, tool_name=tool)
    if decision.allow:
        return None
    code, _ = _split_denial(decision.reason)
    return _refuse(code, raw)


def _int(value: object, name: str, lo: int, hi: int) -> int | str:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            return f"{name} must be an integer"
    if not lo <= value <= hi:
        return f"{name} must be between {lo} and {hi}"
    return value


def _enum(value: object, name: str, allowed: tuple[str, ...]) -> str | None:
    return None if value in allowed else f"{name} must be one of: {', '.join(allowed)}"


# --------------------------------------------------------------------------------------------
# The tools
# --------------------------------------------------------------------------------------------


async def code_open_async(
    id: str,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    view: str = "auto",
    max_lines: int = 400,
    page: int = 0,
    *,
    session_id: str | None = None,
    backend: GraphToolsBackend | None = None,
) -> str | dict[str, Any]:
    """The tool body. ``session_id``/``backend`` default to the installed seams."""
    bad = _enum(view, "view", VIEWS)
    lines = _int(max_lines, "max_lines", 1, MAX_LINES_CAP)
    pg = _int(page, "page", 0, 10_000)
    for problem in (bad, lines if isinstance(lines, str) else None, pg if isinstance(pg, str) else None):
        if problem:
            return _refuse(INVALID_ARGUMENT, id, problem)
    ctx = _context(session_id, backend, id)
    if isinstance(ctx, dict):
        return ctx
    try:
        target = await asyncio.to_thread(ctx.reader.locate, id, allow_line=True)
    except IdError as exc:
        return _refuse(INVALID_PATH, id, str(exc))
    denied = await _authorize(ctx, target, CODE_OPEN, id)
    if denied is not None:
        return denied
    return await asyncio.to_thread(ctx.reader.open_target, id, target, view, lines, pg)  # type: ignore[arg-type]


async def code_rel_async(
    id: str,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    rel: str,
    depth: int = 1,
    page: int = 0,
    *,
    session_id: str | None = None,
    backend: GraphToolsBackend | None = None,
) -> str | dict[str, Any]:
    """The tool body. ``session_id``/``backend`` default to the installed seams."""
    bad = _enum(rel, "rel", RELS)
    d = _int(depth, "depth", 1, MAX_DEPTH)
    pg = _int(page, "page", 0, 10_000)
    for problem in (bad, d if isinstance(d, str) else None, pg if isinstance(pg, str) else None):
        if problem:
            return _refuse(INVALID_ARGUMENT, id, problem)
    ctx = _context(session_id, backend, id)
    if isinstance(ctx, dict):
        return ctx
    try:
        target = await asyncio.to_thread(ctx.reader.locate, id)
    except IdError as exc:
        return _refuse(INVALID_PATH, id, str(exc))
    denied = await _authorize(ctx, target, CODE_REL, id)
    if denied is not None:
        return denied
    return await asyncio.to_thread(ctx.reader.rel_target, id, target, rel, d, pg)  # type: ignore[arg-type]


async def code_find_async(
    name: str,
    kind: str = "any",
    page: int = 0,
    *,
    session_id: str | None = None,
    backend: GraphToolsBackend | None = None,
) -> str | dict[str, Any]:
    """The tool body. ``session_id``/``backend`` default to the installed seams."""
    bad = _enum(kind, "kind", FIND_KINDS)
    pg = _int(page, "page", 0, 10_000)
    if not isinstance(name, str) or not name.strip():
        bad = "name must be a non-empty identifier, qualified name or file name"
    for problem in (bad, pg if isinstance(pg, str) else None):
        if problem:
            return _refuse(INVALID_ARGUMENT, name, problem)
    ctx = _context(session_id, backend, name)
    if isinstance(ctx, dict):
        return ctx
    return await asyncio.to_thread(ctx.reader.find, name, kind, pg)  # type: ignore[arg-type]


@wrap_tool()
def code_open(
    id: str,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    view: View = "auto",
    max_lines: int = 400,
    page: int = 0,
) -> str | dict[str, Any]:
    """Open a directory, file, class, function or method by id (buffered view)."""
    return _run_sync(lambda: code_open_async(id, view, max_lines, page))


@wrap_tool()
def code_rel(
    id: str,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    rel: Relation,
    depth: int = 1,
    page: int = 0,
) -> str | dict[str, Any]:
    """List the nodes related to an id: containment or imports."""
    return _run_sync(lambda: code_rel_async(id, rel, depth, page))


@wrap_tool()
def code_find(name: str, kind: FindKind = "any", page: int = 0) -> str | dict[str, Any]:
    """Find files and definitions by name (exact, qualified, case-insensitive, subtoken)."""
    return _run_sync(lambda: code_find_async(name, kind, page))
