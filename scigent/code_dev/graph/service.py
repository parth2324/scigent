"""The graph service: one addressable graph per daemon root (plan 04 sections 3.5, 3.6, 3.9; GR6).

Owner decision Q12 (``docs/plans/DECISIONS_2026-12-24.md``): the graph is ADDRESSING. It keeps
a unique, deterministic id per region, the containment tree (directory -> file -> region ->
nested node), name lookup (exact and subtoken, Q14) and explicit IMPORT edges. No call edges,
nothing inferred.

What the service does:

* **Lazy cold build** on the first read (reactive only: nothing pre-emptive). Concurrent first
  calls share one build; :meth:`GraphService.snapshot` waits up to ``wait_s`` and otherwise
  returns the partial view (``partial=(built, total)``, nodes without import edges).
* **Incremental updates** (:meth:`~GraphService.on_change`, :meth:`~GraphService.refresh`): a
  changed file is re-read through the text source; only regions whose text changed are
  re-extracted; only that file is re-resolved unless its module-level interface (``@global``
  facts or its region list) changed, in which case the files whose resolutions consulted it are
  re-resolved too. File additions and removals rebuild the module map and re-resolve the files
  that probed the affected module stems.
* **Snapshot isolation.** Every :class:`~scigent.code_dev.graph.model.FileRecord` is immutable;
  an update builds new records and new index dicts (copy on write) and swaps one reference.
  Readers hold a :class:`ServiceSnapshot` and never block on the writer.
* **Generation self-heal.** Reads that name files (:meth:`~GraphService.resolve`,
  :meth:`~GraphService.innermost`, ``snapshot(heal=...)``) compare the source's
  ``version(path)`` with the record's ``buffer_gen`` and re-read the file first when a change
  event was missed.
* **Sweep** (:meth:`~GraphService.sweep`, after Bash and other opaque operations): re-enumerate
  for added or deleted files, then compare each file's source version and disk stamp
  ``(mtime_ns, size)``.
* **Alias table**: ids that disappear in a rename, a ``#k`` renumbering or a move map to their new
  id (bounded LRU, session lifetime) so stale ids still resolve and tools can say "renamed to".
* **Detached files** (outside the graph root; how far ``..`` may reach is the authority check's
  job, owner decision Q2): one file parsed on demand, nodes flagged ``detached``, no import
  edges, cached by source version.

Text comes only from the :class:`~scigent.code_dev.graph.model.TextSource` (the buffer inside
scigent, the disk for the stdio server), so writes are visible before they flush. Nothing here
raises on content: unreadable files become ``FILE`` nodes flagged ``unparsed``; a resolver
failure keeps a defs-only record flagged ``resolve_error``.
"""

from __future__ import annotations

import contextlib
import functools
import gc
import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from scigent.code_dev.buffer.types import (
    GLOBAL_SEGMENT,
    SEP,
    ChangeEvent,
    FileSnapshot,
    Unbufferable,
    region_id,
)
from scigent.code_dev.graph.extract import RegionFacts, extract_region, is_python_path
from scigent.code_dev.graph.ids import NESTED_SEP, ROOT_DIR_ID, IdError, IdKind, from_region_id, parse
from scigent.code_dev.graph.model import (
    Edge,
    FileRecord,
    GraphSnapshot,
    Kind,
    Node,
    RegionRef,
    Rel,
    TextSource,
    content_gen,
)
from scigent.code_dev.graph.resolve import (
    FileFacts,
    FileResolution,
    ModuleMap,
    RegionInfo,
    Resolver,
    affected_files,
    region_lines,
)

__all__ = [
    "DEFAULT_EXCLUDES",
    "GraphRefError",
    "GraphService",
    "ServiceSnapshot",
    "SweepReport",
    "disk_stamp",
    "subtokens",
    "walk_files",
]

log = logging.getLogger(__name__)

DEFAULT_EXCLUDES = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", ".mypy_cache", ".pytest_cache", ".tox"}
)
_WINDOWS = os.name == "nt"
_NAMED_KINDS = frozenset({Kind.CLASS, Kind.FUNCTION, Kind.METHOD, Kind.NESTED})
# Region kind -> node kind. Markdown "section" has no Kind member (model.py, GR0): it maps to
# GLOBAL with a "section" flag until model.Kind grows a SECTION member.
_KIND_OF = {"global": Kind.GLOBAL, "shell": Kind.SHELL, "class": Kind.CLASS, "function": Kind.FUNCTION}
_EMPTY: Mapping = MappingProxyType({})
_SUBTOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_ALIAS_HOPS = 16
# Minimum interval between progress (partial) snapshots during a cold build.
_PARTIAL_EVERY_S = 1.0


@contextlib.contextmanager
def _gc_paused():
    """Pause the cyclic collector for a cold build. The build allocates on the order of a million
    long-lived, acyclic objects; with the collector on, every few thousand allocations trigger a
    collection and the older generations rescan the growing graph (several percent of the build).
    Reference counting still frees everything as usual. Re-enabled only if it was on before."""
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


# --------------------------------------------------------------------------------------------
# Public helpers and results
# --------------------------------------------------------------------------------------------


class GraphRefError(LookupError):
    """An id the graph cannot resolve. ``reason``: ``not_found``, ``not_region``, ``bad_id``."""

    def __init__(self, node_id: str, reason: str, message: str = "") -> None:
        super().__init__(message or f"{reason}: {node_id}")
        self.node_id = node_id
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SweepReport:
    changed: tuple[str, ...] = ()  # canonical file ids re-read
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    skipped: bool = False  # debounced, or the graph is not built yet (no pre-emptive work)


def disk_stamp(path: str) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` of a file on disk, ``None`` when it is not there."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def walk_files(root: str, excludes: frozenset[str] = DEFAULT_EXCLUDES) -> list[str]:
    """Every file under ``root`` (forward-slash absolute paths), skipping ``excludes`` dirs.

    The fallback enumeration; inside scigent the runtime injects a ``git ls-files`` lister that
    runs on the Bash daemon (plan 04 section 3.3)."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in excludes)
        base = dirpath.replace("\\", "/")
        out.extend(f"{base}/{n}" for n in sorted(filenames))
    return out


@functools.lru_cache(maxsize=65536)
def subtokens(name: str) -> tuple[str, ...]:
    """Lower-case identifier subtokens: ``_run_child_session`` -> ``run child session``,
    ``HTTPServerError`` -> ``http server error``."""
    return tuple(t.lower() for t in _SUBTOKEN_RE.findall(name))


def _contains_run(hay: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    n = len(needle)
    return 0 < n <= len(hay) and any(hay[i : i + n] == needle for i in range(len(hay) - n + 1))


@dataclass(frozen=True, slots=True)
class ServiceSnapshot(GraphSnapshot):
    """:class:`GraphSnapshot` plus the directory tree and the case-folded file lookup.

    Containment inside a file is the file record's ``CONTAINS`` out-edges; ``dir_children``
    covers ``dir -> dir | file``. ``callers`` stays empty (Q12: no call edges)."""

    dir_children: Mapping[str, tuple[str, ...]] = field(default=_EMPTY)
    folded: Mapping[str, str] = field(default=_EMPTY)  # casefolded file/dir id -> id (Windows)

    def children(self, node_id: str) -> tuple[str, ...]:
        """Direct children in the containment tree, in tree order."""
        if node_id.endswith("/"):
            return self.dir_children.get(node_id, ())
        rec = self.files.get(node_id.partition(SEP)[0])
        if rec is None:
            return ()
        return tuple(e.dst for e in rec.out_edges if e.rel is Rel.CONTAINS and e.src == node_id)

    def parent(self, node_id: str) -> str | None:
        """The containing node (``None`` for the root directory and unknown ids)."""
        if node_id not in self.nodes:
            return None
        file_id, sep, _ = node_id.partition(SEP)
        if sep:
            rec = self.files.get(file_id)
            for e in rec.out_edges if rec is not None else ():
                if e.rel is Rel.CONTAINS and e.dst == node_id:
                    return e.src
            return None
        try:
            up = parse(node_id).parent
        except IdError:
            return None
        return str(up) if up is not None else None

    def imports(self, file_id: str) -> tuple[Edge, ...]:
        rec = self.files.get(file_id)
        return tuple(e for e in rec.out_edges if e.rel is Rel.IMPORTS) if rec is not None else ()

    def imported_by(self, target_id: str) -> tuple[str, ...]:
        return self.importers.get(target_id, ())

    def lookup(self, name: str, *, subtoken: bool = False) -> tuple[str, ...]:
        """Def ids named ``name`` (exact, sorted); with ``subtoken``, then case-insensitive and
        subtoken-run matches (``run_child`` finds ``_run_child_session``), sorted, no repeats."""
        exact = self.defs_by_name.get(name, ())
        if not subtoken:
            return exact
        want, folded = subtokens(name), name.casefold()
        more: set[str] = set()
        for key, ids in self.defs_by_name.items():
            if key != name and (key.casefold() == folded or _contains_run(subtokens(key), want)):
                more.update(ids)
        return exact + tuple(sorted(more - set(exact)))

    def follow_alias(self, node_id: str) -> str | None:
        """Where a vanished id went (chains followed), or ``None``."""
        seen: set[str] = set()
        cur = node_id
        while cur in self.aliases and cur not in seen and len(seen) < _ALIAS_HOPS:
            seen.add(cur)
            cur = self.aliases[cur]
            if cur in self.nodes:
                return cur
        return None


# --------------------------------------------------------------------------------------------
# Per-file build (pure given the snapshot)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Part:
    """Everything one file contributes before import resolution."""

    file_id: str
    path: str
    version: int
    stamp: tuple[int, int] | None
    nodes: tuple[Node, ...]
    contains: tuple[Edge, ...]
    ff: FileFacts | None
    infos: Mapping[str, RegionInfo]
    flags: frozenset[str]
    sig: object  # module-level interface (namespace inputs) for import invalidation
    cache: Mapping[str, tuple[bytes, RegionFacts]]  # buffer region id -> (text key, facts)
    content: str | None = None  # kept for pyproject.toml only


def _text_key(kind: str, py: bool, text: str) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    h.update(f"{kind}:{int(py)}:".encode())
    h.update(text.encode("utf-8", "surrogatepass"))
    return h.digest()


def _line_count(text: str) -> int:
    return max(1, len(text.splitlines())) if text else 0


def _interface(ff: FileFacts | None) -> object:
    """What other files' resolutions read from this file (``Resolver._build_namespace``): the
    ``@global`` facts and the region list. Body edits of defs leave it unchanged."""
    if ff is None:
        return None
    glob = next((r.facts for r in ff.regions if r.kind == "global"), None)
    return (ff.python, glob, tuple((r.id, r.kind) for r in ff.regions))


def _unparsed_part(file_id: str, path: str, snap: Unbufferable, version: int, stamp, extra: frozenset[str]) -> _Part:
    flags = frozenset({"unparsed", f"unparsed:{snap.reason}"}) | extra
    leaf = file_id.rstrip("/").rpartition("/")[2]
    node = Node(file_id, Kind.FILE, leaf, None, (0, 0), flags=flags)
    return _Part(file_id, path, version, stamp, (node,), (), None, _EMPTY, flags, None, _EMPTY)


def _file_facts(
    file_id: str, snap: FileSnapshot, facts: Mapping[str, RegionFacts], canon: Callable[[str], str]
) -> FileFacts | None:
    """:func:`scigent.code_dev.graph.resolve.file_facts` with a cached region-id conversion
    (the hot path re-reads whole files; ``from_region_id`` per region dominated it)."""
    if not snap.regions:
        return None
    py = is_python_path(snap.path) and not snap.unparsed
    lines = region_lines(snap) if py else {}
    regions = tuple(RegionInfo(canon(r.id), r.kind, facts[r.id], lines.get(r.id)) for r in snap.regions)
    return FileFacts(file_id, regions, py)


def _build_part(
    file_id: str,
    path: str,
    snap: FileSnapshot | Unbufferable,
    version: int,
    stamp: tuple[int, int] | None,
    canon: Callable[[str], str],
    old_cache: Mapping[str, tuple[bytes, RegionFacts]],
    extra: frozenset[str] = frozenset(),
) -> _Part:
    if isinstance(snap, Unbufferable):
        return _unparsed_part(file_id, path, snap, version, stamp, extra)
    py = is_python_path(snap.path) and not snap.unparsed
    cache: dict[str, tuple[bytes, RegionFacts]] = {}
    facts: dict[str, RegionFacts] = {}
    for r in snap.regions:  # re-extract only regions whose text (or kind) changed
        key = _text_key(r.kind, py, r.text)
        hit = old_cache.get(r.id)
        f = hit[1] if hit is not None and hit[0] == key else extract_region(r, python=py)
        cache[r.id] = (key, f)
        facts[r.id] = f
    ff = _file_facts(file_id, snap, facts, canon)
    file_flags = set(extra)
    if snap.unparsed and is_python_path(snap.path):
        file_flags.add("syntax_error")
    leaf = file_id.rstrip("/").rpartition("/")[2]
    span = (1, _line_count(snap.content)) if snap.content else (0, 0)
    nodes = [Node(file_id, Kind.FILE, leaf, None, span, flags=frozenset(file_flags), gen=content_gen(snap.content))]
    contains: list[Edge] = []
    infos: dict[str, RegionInfo] = {}
    by_rid = {r.id: r for r in snap.regions}
    info_of = {r.id: info for r, info in zip(snap.regions, ff.regions, strict=True)} if ff else {}
    shell_of = {r.parent: r for r in snap.regions if r.kind == "shell"}
    texts_under: dict[str, list[str]] = {}
    for r in snap.regions:  # a class node's gen hashes every text below it, in buffer order
        p = r.parent
        while p is not None and p in by_rid and by_rid[p].kind == "class":
            texts_under.setdefault(p, []).append(r.text)
            p = by_rid[p].parent
    detached = "detached" in extra
    for r in snap.regions:
        info = info_of.get(r.id)
        if info is None:
            continue
        cid = info.id
        infos[cid] = info
        parent = by_rid.get(r.parent) if r.parent else None
        kind = _KIND_OF.get(r.kind, Kind.GLOBAL)
        if kind is Kind.FUNCTION and parent is not None and parent.kind == "class":
            kind = Kind.METHOD
        flags = set(info.facts.flags)
        if r.kind == "section":
            flags.add("section")
        owner = info.facts.owner
        if r.kind == "class":
            shell = shell_of.get(r.id)
            owner = facts[shell.id].owner if shell is not None else None
            gen = content_gen("\x00".join(texts_under.get(r.id, ())))
        else:
            gen = info.facts.gen or content_gen(r.text)  # extract hashed the same text
        if owner is not None:
            flags |= owner.flags
        if detached:
            flags.add("detached")
        sig, doc1 = (owner.sig, owner.doc1) if owner is not None else ("", "")
        name = cid.rpartition(SEP)[2]
        node = Node(
            cid, kind, name.partition("#")[0], cid, (r.start_line, r.end_line), sig, doc1, frozenset(flags), gen
        )
        nodes.append(node)
        holder = (
            file_id if parent is None or parent.kind == "global" or parent.id not in info_of else info_of[parent.id].id
        )
        contains.append(Edge(holder, cid, Rel.CONTAINS))
        for d in info.facts.defs:
            nid = f"{cid}{NESTED_SEP}{d.nested}"
            up = d.nested.rpartition(NESTED_SEP)[0]
            a, b = d.slice
            nflags = d.flags | ({"detached"} if detached else frozenset())
            nspan = (info.file_line(d.span[0]), info.file_line(d.span[1]))
            nodes.append(
                Node(nid, Kind.NESTED, d.name, cid, nspan, d.sig, d.doc1, frozenset(nflags), content_gen(r.text[a:b]))
            )
            contains.append(Edge(f"{cid}{NESTED_SEP}{up}" if up else cid, nid, Rel.CONTAINS))
    return _Part(
        file_id,
        path,
        version,
        stamp,
        tuple(nodes),
        tuple(contains),
        ff,
        MappingProxyType(infos),
        frozenset(file_flags),
        _interface(ff),
        MappingProxyType(cache),
        snap.content if file_id == "pyproject.toml" else None,
    )


def _record(part: _Part, res: FileResolution | None, error: bool = False) -> FileRecord:
    # CONTAINS edges in buffer order (children read top to bottom), then IMPORTS sorted by target
    return FileRecord(
        file_id=part.file_id,
        buffer_gen=part.version,
        nodes=part.nodes,
        out_edges=part.contains + (res.edges if res is not None else ()),
        facts=part.infos,
        flags=part.flags | ({"resolve_error"} if error else frozenset()),
        stamp=part.stamp,
        unresolved=res.unresolved if res is not None else 0,
    )


def _dir_tree(file_ids: Iterable[str], root_name: str) -> tuple[dict[str, tuple[str, ...]], dict[str, Node]]:
    kids: dict[str, set[str]] = {ROOT_DIR_ID: set()}
    for fid in file_ids:
        parts = fid.split("/")
        parent = ROOT_DIR_ID
        for k in range(1, len(parts)):
            d = "/".join(parts[:k]) + "/"
            kids.setdefault(parent, set()).add(d)
            kids.setdefault(d, set())
            parent = d
        kids[parent].add(fid)
    nodes = {
        d: Node(d, Kind.DIR, root_name if d == ROOT_DIR_ID else d.rstrip("/").rpartition("/")[2], None) for d in kids
    }
    order = {d: tuple(sorted(c, key=lambda x: (not x.endswith("/"), x))) for d, c in sorted(kids.items())}
    return order, nodes


def _merge_index(old: Mapping[str, tuple[str, ...]], touched: Mapping[str, set[str]]) -> dict[str, tuple[str, ...]]:
    """``old`` with the touched keys replaced (sorted ids) or dropped (empty); key order sorted
    only when the key set changed."""
    out = old.copy()  # mappingproxy.copy(): a fast C-level dict copy
    reorder = False
    for key, ids in touched.items():
        if ids:
            reorder |= key not in out
            out[key] = tuple(sorted(ids))
        elif key in out:
            del out[key]
    return {k: out[k] for k in sorted(out)} if reorder else out


def _parent_str(node_id: str) -> str:
    try:
        return str(parse(node_id).parent)
    except IdError:
        return ""


# --------------------------------------------------------------------------------------------
# The service
# --------------------------------------------------------------------------------------------


class GraphService:
    """The addressable graph of one root. Thread-safe: many readers, one serialized writer.

    ``source`` is the :class:`TextSource`; ``lister`` enumerates the root's files as absolute
    paths (default :func:`walk_files`); ``stat`` gives a disk stamp for the sweep (default
    :func:`disk_stamp`); ``on_external(paths)`` runs before a sweep re-reads changed files (the
    runtime points it at ``BufferRegistry.notify_external``).
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        source: TextSource,
        *,
        lister: Callable[[], Iterable[str]] | None = None,
        stat: Callable[[str], tuple[int, int] | None] = disk_stamp,
        on_external: Callable[[list[str]], None] | None = None,
        windows: bool | None = None,
        max_file_bytes: int = 2 * 1024 * 1024,
        sweep_debounce_s: float = 0.25,
        alias_cap: int = 1000,
        detached_cap: int = 64,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = os.path.abspath(os.fspath(root)).replace("\\", "/").rstrip("/")
        self._source = source
        self._lister = lister or (lambda: walk_files(self.root))
        self._stat = stat
        self._on_external = on_external
        self._windows = _WINDOWS if windows is None else windows
        self._max_bytes = max_file_bytes
        self._debounce = sweep_debounce_s
        self._alias_cap = alias_cap
        self._detached_cap = detached_cap
        self._clock = clock
        self._root_name = self.root.rpartition("/")[2] or self.root
        # writer state, guarded by _wlock
        self._wlock = threading.RLock()
        self._parts: dict[str, _Part] = {}
        self._res: dict[str, FileResolution] = {}
        self._errors: set[str] = set()
        self._modmap = ModuleMap(())
        self._resolver = Resolver(self._modmap, self._facts_of)
        self._aliases: OrderedDict[str, str] = OrderedDict()
        self._generation = 0
        self._last_sweep: float | None = None
        self._detached: OrderedDict[str, tuple[int | None, FileRecord]] = OrderedDict()
        self._canon_cache: dict[str, str] = {}
        # build state, guarded by _state
        self._state = threading.Lock()
        self._started = False
        self._built = False
        self._pending: set[str] = set()
        self._done = threading.Event()
        self._snap = ServiceSnapshot(self.root)

    # -- identity ------------------------------------------------------------------------------
    def file_id(self, path: str) -> str | None:
        """Canonical file id of an absolute path (absolute POSIX when outside the root)."""
        try:
            canon = from_region_id(region_id(path.replace("\\", "/"), GLOBAL_SEGMENT), self.root, windows=self._windows)
        except (IdError, ValueError):
            return None
        return canon.partition(SEP)[0]

    def path_of(self, file_id: str) -> str:
        """The source path of a file id (the enumerated spelling when known)."""
        part = self._parts.get(file_id)
        if part is not None:
            return part.path
        return file_id if parse(file_id).is_absolute else f"{self.root}/{file_id}"

    def _canon(self, rid: str) -> str:
        hit = self._canon_cache.get(rid)
        if hit is None:
            if len(self._canon_cache) > 262_144:
                self._canon_cache.clear()
            hit = self._canon_cache[rid] = from_region_id(rid, self.root, windows=self._windows)
        return hit

    def _facts_of(self, file_id: str) -> FileFacts | None:
        part = self._parts.get(file_id)
        return part.ff if part is not None else None

    # -- build ---------------------------------------------------------------------------------
    @property
    def built(self) -> bool:
        return self._built

    def build(self) -> ServiceSnapshot:
        """Build now in the calling thread (or wait for the running build); return the snapshot."""
        self._ensure_build(None, background=False)
        return self._snap

    def snapshot(self, *, wait_s: float | None = 10.0, heal: Iterable[str] = ()) -> ServiceSnapshot:
        """The current snapshot, building lazily. A build still running after ``wait_s`` gives a
        partial snapshot. ``heal`` lists file ids to generation-check first (self-heal)."""
        self._ensure_build(wait_s, background=True)
        heal = tuple(heal)
        if heal and self._built:
            self._heal(heal)
        return self._snap

    def _ensure_build(self, wait_s: float | None, *, background: bool) -> None:
        with self._state:
            start = not self._started
            self._started = True
        if start:
            if background:
                name = f"codegraph-build:{self._root_name}"
                threading.Thread(target=self._run_build, name=name, daemon=True).start()
            else:
                self._run_build()
        self._done.wait(wait_s)

    def _run_build(self) -> None:
        try:
            with self._wlock, _gc_paused():
                self._cold_build()
        except Exception:  # never leave readers waiting; the graph stays as built so far
            log.exception("code graph cold build failed for %s", self.root)
        with self._state:
            self._built = True
            pending, self._pending = self._pending, set()
        try:
            if pending:  # change events that arrived during the build
                self.refresh(pending)
        finally:
            self._done.set()

    def _enumerate(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for p in self._lister():
            p = p.replace("\\", "/")
            fid = self.file_id(p)
            if fid is None or parse(fid).is_absolute:
                continue
            out.setdefault(fid, p)
        return out

    def _cold_build(self) -> None:
        listed = self._enumerate()
        order = list(listed)  # lister order on purpose: results must not depend on it
        total = len(order)
        step = max(64, total // 20)
        self._publish_full(partial=(0, total))
        # Progress snapshots every ``step`` files, but at most every _PARTIAL_EVERY_S: each one
        # re-indexes everything read so far, so on a fast build they are pure overhead.
        last = time.monotonic()
        for i, fid in enumerate(order, 1):
            part = self._read_part(fid, listed[fid], {})
            if "unparsed:missing" not in part.flags:  # listed, then gone: same as a removal
                self._parts[fid] = part
            if i % step == 0 and i < total and time.monotonic() - last >= _PARTIAL_EVERY_S:
                self._publish_full(partial=(i, total))
                last = time.monotonic()
        self._modmap = self._make_modmap()
        self._resolver = Resolver(self._modmap, self._facts_of)
        for fid in order:
            self._resolve(fid)
        self._publish_full()

    def _read_part(self, fid: str, path: str, old_cache: Mapping, extra: frozenset[str] = frozenset()) -> _Part:
        stamp = self._stat(path)
        if stamp is not None and stamp[1] > self._max_bytes:
            big = Unbufferable(path, "too_large")
            return _unparsed_part(fid, path, big, self._source.version(path) or 0, stamp, extra)
        try:
            snap = self._source.snapshot(path)
        except Exception:  # a broken source must not break the graph: an unparsed FILE node
            log.exception("code graph: snapshot failed for %s", path)
            snap = Unbufferable(path, "error")  # type: ignore[arg-type]  # not a buffer reason
        version = snap.file_version if isinstance(snap, FileSnapshot) else (self._source.version(path) or 0)
        return _build_part(fid, path, snap, version, stamp, self._canon, old_cache, extra)

    def _make_modmap(self) -> ModuleMap:
        py = self._parts.get("pyproject.toml")
        return ModuleMap.build(sorted(self._parts), py.content if py is not None else None)

    def _resolve(self, fid: str) -> None:
        try:
            self._res[fid] = self._resolver.resolve_file(fid)
            self._errors.discard(fid)
        except Exception:
            log.exception("code graph: import resolution failed for %s", fid)
            self._res[fid] = FileResolution(fid)
            self._errors.add(fid)

    # -- publishing ----------------------------------------------------------------------------
    def _publish_full(self, partial: tuple[int, int] | None = None) -> None:
        files: dict[str, FileRecord] = {}
        nodes: dict[str, Node] = {}
        names: dict[str, list[str]] = {}
        importers: dict[str, set[str]] = {}
        for fid in sorted(self._parts):
            res = self._res.get(fid) if partial is None else None
            rec = files[fid] = _record(self._parts[fid], res, fid in self._errors)
            for n in rec.nodes:
                nodes[n.id] = n
                if n.kind in _NAMED_KINDS:
                    names.setdefault(n.name, []).append(n.id)
            for e in rec.out_edges:
                if e.rel is Rel.IMPORTS:
                    importers.setdefault(e.dst, set()).add(fid)
        kids, dir_nodes = _dir_tree(files, self._root_name)
        nodes.update(dir_nodes)
        self._swap(
            files,
            nodes,
            {k: tuple(sorted(v)) for k, v in sorted(names.items())},
            {k: tuple(sorted(v)) for k, v in sorted(importers.items())},
            kids,
            partial,
        )

    def _swap(self, files, nodes, names, importers, kids, partial=None, folded=None) -> None:
        self._generation += 1
        if folded is None:
            folded = {k.casefold(): k for k in (*files, *kids)} if self._windows else {}
        self._snap = ServiceSnapshot(
            root=self.root,
            generation=self._generation,
            files=MappingProxyType(files),
            nodes=MappingProxyType(nodes),
            importers=MappingProxyType(importers),
            defs_by_name=MappingProxyType(names),
            aliases=MappingProxyType(dict(self._aliases)),
            partial=partial,
            dir_children=MappingProxyType(kids),
            folded=folded if isinstance(folded, MappingProxyType) else MappingProxyType(folded),
        )

    def _publish_delta(self, touched: set[str], removed: set[str], moved: bool) -> None:
        """Copy on write: new top-level dicts, untouched records and index entries shared."""
        old = self._snap
        files = old.files.copy()
        nodes = old.nodes.copy()
        name_touch: dict[str, set[str]] = {}
        imp_touch: dict[str, set[str]] = {}

        def names_of(name: str) -> set[str]:
            got = name_touch.get(name)
            if got is None:
                got = name_touch[name] = set(old.defs_by_name.get(name, ()))
            return got

        def importers_of(dst: str) -> set[str]:
            got = imp_touch.get(dst)
            if got is None:
                got = imp_touch[dst] = set(old.importers.get(dst, ()))
            return got

        for fid in touched | removed:
            rec = files.get(fid)
            if rec is None:
                continue
            if fid in removed:
                del files[fid]
            for n in rec.nodes:
                nodes.pop(n.id, None)
                if n.kind in _NAMED_KINDS:
                    names_of(n.name).discard(n.id)
            for e in rec.out_edges:
                if e.rel is Rel.IMPORTS:
                    importers_of(e.dst).discard(fid)
        added_keys = False
        for fid in sorted(touched - removed):
            if fid not in self._parts:
                continue
            added_keys |= fid not in files
            rec = files[fid] = _record(self._parts[fid], self._res.get(fid), fid in self._errors)
            for n in rec.nodes:
                nodes[n.id] = n
                if n.kind in _NAMED_KINDS:
                    names_of(n.name).add(n.id)
            for e in rec.out_edges:
                if e.rel is Rel.IMPORTS:
                    importers_of(e.dst).add(fid)
        names = _merge_index(old.defs_by_name, name_touch)
        importers = _merge_index(old.importers, imp_touch)
        kids, folded = old.dir_children, old.folded
        if moved:
            for d in kids:
                nodes.pop(d, None)
            kids, dir_nodes = _dir_tree(files, self._root_name)
            nodes.update(dir_nodes)
            folded = None
        if added_keys:
            files = {k: files[k] for k in sorted(files)}
        self._swap(files, nodes, names, importers, kids, folded=folded)

    # -- incremental ---------------------------------------------------------------------------
    def on_change(self, event: ChangeEvent) -> None:
        """Buffer change callback (op, external, reload). Never raises."""
        try:
            self.refresh([event.path], renamed=self._renames(event))
        except Exception:
            log.exception("code graph: change event failed for %s", event.path)

    def _renames(self, event: ChangeEvent) -> dict[str, str]:
        out: dict[str, str] = {}
        for ch in event.changed:
            if ch.change == "renamed" and ch.old_id:
                try:
                    old = from_region_id(ch.old_id, self.root, windows=self._windows)
                    out[old] = from_region_id(ch.id, self.root, windows=self._windows)
                except IdError:
                    continue
        return out

    def refresh(self, paths: Iterable[str], *, renamed: Mapping[str, str] | None = None) -> None:
        """Re-read these absolute paths (changed, added or deleted) and update the graph."""
        paths = [p.replace("\\", "/") for p in paths]
        with self._state:
            if not self._started:
                return  # nothing built yet: the lazy build reads fresh text anyway
            if not self._built:
                self._pending.update(paths)
                return
        with self._wlock:
            self._refresh_locked(paths, renamed or {})

    def _refresh_locked(self, paths: list[str], renamed: Mapping[str, str], drop: Iterable[str] = ()) -> None:
        """Re-read ``paths``; ``drop`` names file ids to remove even if still readable (no longer
        enumerated). A path the source reports ``missing`` is a removal."""
        changed: set[str] = set()
        iface: set[str] = set()
        added: set[str] = set()
        removed: set[str] = set()
        stamp_only: set[str] = set()
        old_parts: dict[str, _Part] = {}
        for fid in drop:
            if fid in self._parts:
                removed.add(fid)
                old_parts[fid] = self._parts.pop(fid)
        for path in paths:
            fid = self.file_id(path)
            if fid is None or fid in removed:
                continue
            if parse(fid).is_absolute:
                self._detached.pop(fid, None)
                continue
            old = self._parts.get(fid)
            part = self._read_part(fid, old.path if old else path, old.cache if old else {})
            if "unparsed:missing" in part.flags:
                if old is not None:
                    removed.add(fid)
                    old_parts[fid] = self._parts.pop(fid)
                continue
            if old is not None and part.version == old.version and part.nodes == old.nodes:
                if part.stamp != old.stamp:  # the disk moved, the source's text did not
                    stamp_only.add(fid)
                    self._parts[fid] = part
                continue
            self._parts[fid] = part
            if old is None:
                added.add(fid)
                continue
            old_parts[fid] = old
            changed.add(fid)
            if part.sig != old.sig or part.content != old.content:
                iface.add(fid)
        if not (changed or added or removed or stamp_only):
            return
        moved = added | removed
        targets = (changed | added) | (set(affected_files(self._res, iface, moved)) - removed)
        for fid in removed:
            self._res.pop(fid, None)
            self._errors.discard(fid)
        if moved or "pyproject.toml" in iface:
            self._modmap = self._make_modmap()
            self._resolver.set_module_map(self._modmap)  # clears every memo
            if "pyproject.toml" in iface:
                targets |= set(self._parts)
        elif iface:
            self._resolver.invalidate(iface)
        for fid in sorted(targets):
            if fid in self._parts:
                self._resolve(fid)
        self._update_aliases(old_parts, renamed)
        self._publish_delta(targets | stamp_only, removed, bool(moved))

    def _update_aliases(self, old_parts: Mapping[str, _Part], renamed: Mapping[str, str]) -> None:
        for fid, old in old_parts.items():
            new = self._parts.get(fid)
            new_nodes = {n.id: n for n in new.nodes} if new else {}
            gone = [n for n in old.nodes if n.id not in new_nodes and n.kind is not Kind.FILE]
            if not gone:
                continue
            old_ids = {n.id for n in old.nodes}
            fresh = [n for n in new_nodes.values() if n.id not in old_ids]
            for n in gone:
                target = renamed.get(n.id) or self._match(n, fresh, new_nodes, gone)
                if target:
                    self._aliases[n.id] = target
                    self._aliases.move_to_end(n.id)
        for nid in [a for a in self._aliases if a.partition(SEP)[0] in old_parts and self._is_live(a)]:
            del self._aliases[nid]  # the id exists again
        while len(self._aliases) > self._alias_cap:
            self._aliases.popitem(last=False)

    def _is_live(self, node_id: str) -> bool:
        part = self._parts.get(node_id.partition(SEP)[0])
        return part is not None and any(n.id == node_id for n in part.nodes)

    @staticmethod
    def _match(n: Node, fresh: list[Node], new_nodes: Mapping[str, Node], gone: list[Node]) -> str | None:
        """Rename / renumber / move heuristics: the one node elsewhere with the same text (``#k``
        renumbering, moves), else the single new node of the same kind under the same parent
        when it is the single vanished one there (a rename)."""
        same = [m for m in new_nodes.values() if m.gen == n.gen and m.kind == n.kind and m.id != n.id]
        if len(same) == 1:
            return same[0].id
        up = _parent_str(n.id)
        sib_gone = [g for g in gone if g.kind == n.kind and _parent_str(g.id) == up]
        sib_new = [m for m in fresh if m.kind == n.kind and _parent_str(m.id) == up]
        if len(sib_gone) == 1 and len(sib_new) == 1:
            return sib_new[0].id
        return None

    # -- self-heal and sweep -------------------------------------------------------------------
    def _heal(self, file_ids: Iterable[str]) -> None:
        stale = []
        for fid in file_ids:
            rec = self._snap.files.get(fid)
            if rec is None:
                continue
            path = self.path_of(fid)
            if (self._source.version(path) or 0) != rec.buffer_gen:
                stale.append(path)
        if stale:
            self.refresh(stale)

    def sweep(self, *, force: bool = False) -> SweepReport:
        """Catch disk-side changes after opaque operations (Bash, git, editors). Debounced by
        ``sweep_debounce_s`` unless ``force``; a no-op before the lazy build."""
        if not self._built:
            return SweepReport(skipped=True)
        now = self._clock()
        with self._wlock:
            if not force and self._last_sweep is not None and now - self._last_sweep < self._debounce:
                return SweepReport(skipped=True)
            self._last_sweep = now
            known = {fid: p.path for fid, p in self._parts.items()}
        listed = self._enumerate()
        snap = self._snap
        added = sorted(set(listed) - set(known))
        removed = sorted(set(known) - set(listed))
        changed = []
        for fid in sorted(set(known) & set(listed)):
            rec = snap.files.get(fid)
            path = known[fid]
            if rec is None or (self._source.version(path) or 0) != rec.buffer_gen or self._stat(path) != rec.stamp:
                changed.append(fid)
        paths = [known[f] for f in changed] + [listed[f] for f in added]
        if paths or removed:
            if self._on_external is not None:
                try:
                    self._on_external(paths + [known[f] for f in removed])
                except Exception:
                    log.exception("code graph: on_external hook failed")
            with self._wlock:
                self._refresh_locked(paths, {}, drop=removed)
        return SweepReport(tuple(changed), tuple(added), tuple(removed))

    # -- reads ---------------------------------------------------------------------------------
    def canonical(self, node_id: str) -> str:
        """Normalize an id against the snapshot: the file part is case-insensitive on Windows."""
        snap = self._snap
        if node_id in snap.nodes or not self._windows:
            return node_id
        path, sep, rest = node_id.partition(SEP)
        real = snap.folded.get(path.casefold())
        return real + sep + rest if real else node_id

    def resolve(self, node_id: str) -> RegionRef:
        """What the edit path locks and writes for ``node_id`` (aliases followed, self-healed).

        Raises :class:`GraphRefError` for unknown ids and for dirs, files and external ids."""
        self._ensure_build(None, background=True)
        try:
            pid = parse(self.canonical(node_id))
        except IdError as exc:
            raise GraphRefError(node_id, "bad_id", str(exc)) from None
        if pid.kind in (IdKind.DIR, IdKind.FILE, IdKind.EXTERNAL):
            raise GraphRefError(node_id, "not_region", f"not a region or a node inside one: {node_id}")
        canon = str(pid)
        if pid.is_absolute:
            rec: FileRecord | None = self.detached(pid.path)
            node = rec.node(canon) if rec else None
            path = pid.path
        else:
            self._heal([pid.path])
            snap = self._snap
            node = snap.nodes.get(canon)
            if node is None:
                alias = snap.follow_alias(canon)
                node = snap.nodes.get(alias) if alias else None
            rec = snap.files.get(node.id.partition(SEP)[0]) if node else None
            path = self.path_of(rec.file_id) if rec else ""
        if node is None or node.region is None or rec is None:
            raise GraphRefError(node_id, "not_found", f"no node {node_id}")
        rid = region_id(path, *parse(node.region).region)
        piece = None
        if node.kind is Kind.NESTED:
            info = rec.facts.get(node.region)
            d = info.facts.def_at(node.id[len(node.region) + 1 :]) if info else None
            piece = d.slice if d else None
        return RegionRef(node.id, rec.file_id, rid, piece, node.gen)

    def innermost(self, file_id: str, line: int) -> str | None:
        """The deepest node holding file ``line`` (nested > method/function > shell > global),
        else the file id when the line lies in the file, else ``None``. For tracebacks and grep."""
        self._ensure_build(None, background=True)
        fid = self.canonical(file_id)
        try:
            absolute = parse(fid).is_absolute
        except IdError:
            return None
        if absolute:
            rec: FileRecord | None = self.detached(fid)
        else:
            self._heal([fid])
            rec = self._snap.files.get(fid)
        if rec is None:
            return None
        for canon, info in rec.facts.items():
            if info.lines is None or line not in info.lines:
                continue
            best, depth = canon, -1
            for d in info.facts.defs:
                if info.file_line(d.span[0]) <= line <= info.file_line(d.span[1]) and len(d.path) > depth:
                    best, depth = f"{canon}{NESTED_SEP}{d.nested}", len(d.path)
            return best
        rank = {Kind.NESTED: 0, Kind.METHOD: 1, Kind.FUNCTION: 1, Kind.SHELL: 2, Kind.GLOBAL: 3}
        hits = [n for n in rec.nodes if n.kind in rank and n.span[0] <= line <= n.span[1]]
        if hits:
            return min(hits, key=lambda n: (rank[n.kind], n.span[1] - n.span[0], n.id)).id
        head = rec.nodes[0] if rec.nodes else None
        return rec.file_id if head is not None and head.span[0] <= line <= head.span[1] else None

    def detached(self, path: str) -> FileRecord:
        """A file outside the graph root, parsed on demand (nodes flagged ``detached``, no
        import edges: the scope is that file only). Cached by source version."""
        path = path.replace("\\", "/")
        fid = self.file_id(path) or path
        ver = self._source.version(path)
        with self._wlock:
            hit = self._detached.get(fid)
            if hit is not None and ver is not None and hit[0] == ver:
                self._detached.move_to_end(fid)
                return hit[1]
            part = self._read_part(fid, path, {}, frozenset({"detached"}))
            rec = _record(part, None)
            self._detached[fid] = (part.version if ver is not None else None, rec)
            while len(self._detached) > self._detached_cap:
                self._detached.popitem(last=False)
            return rec
