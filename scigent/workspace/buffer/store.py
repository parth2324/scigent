"""The region-buffer store: file buffers, snapshots and every write op (plan 02 3.3-3.6, BUF6).

A :class:`FileBuffer` holds one file as an immutable :class:`_State` (physical lines, per-line
EOLs, the segmented region tree, region uids, per-region edit logs, a file-level edit log). A
write builds a new state and swaps it in under the per-file mutex (layer L0), so readers never
lock and every snapshot is consistent. :class:`BufferStore` owns the buffers and the lease
manager (layer L1) and runs ops, alone (:meth:`BufferStore.apply`) or all-or-nothing across files
(:meth:`BufferStore.write_batch`).

**Storage.** Lines are kept physically (bytes-exact after encoding), and the dedented, trailing-
whitespace-free *view* each region shows is derived with ``textcodec.trim_lines`` (prefix = the
region's indent; string-interior lines raw). New text arrives in the view; only the lines a write
really changes are rebuilt (``anchors.diff_splice``), new lines get the region prefix (string
interiors and blank lines verbatim), the file's dominant EOL and the agent's own trailing
whitespace. Untouched lines keep their bytes and EOL, so R1 (byte-exact round trip) holds by
construction and an edit changes exactly the lines it rewrites.

**Ops** (``types.WriteOp``): ``Edit`` / ``EditGlobal`` / ``EditShell`` (text, region-line or
file-line anchor), ``ReplaceRegion`` (optional ``base_version``), ``InsertRegion`` (``start`` /
``end`` / ``before:`` / ``after:``; Python separators: 2 blank lines at top level, 1 in a class),
``DeleteRegion``, ``RenameRegion`` (the def/class name token only), ``MoveRegion`` (re-prefixed),
``WriteFile`` (whole text, line-diffed so unchanged lines keep their EOLs; a missing file is
created) and ``CreateFile``.

**Commit pipeline** (every op, every file): rebuild lines -> re-segment the whole file (the
owner's parser-free cutters, ``segment_py`` / ``segment_text``) -> match regions to the old tree
by key, plus ``segment_py.diff_structure`` renames and explicit rename/move carries (uids, edit
logs and leases follow) -> diff region views (changed regions log a splice and bump their
version) -> validate the smallest top-level unit that changed (the whole file when ``@global``
or the top-level structure changed). A syntax error is refused (``SYNTAX``) unless
``allow_invalid``, or unless the unit was already invalid before the op (an agent can fix a
broken file step by step) -> encode with the file's encoding (an unencodable character is
refused as ``SYNTAX``).

**Locks follow the diff.** The leases an op needs are derived from what it really changes:
``X`` on every changed text region; for a structural change (a region added, removed or
renamed) also ``X`` on the container's membership node (the class ``@shell``, or ``@global`` at
top level) and ``X`` on removed / renamed regions; for non-Python files a structural change
takes ``X`` on the FILE node. Ancestors get intention locks from the lock manager. An op is
first computed against the current immutable state *outside* the mutex (a dry run), its leases
are acquired (wait-die may wait; the mutex is never held while waiting), then the mutex is taken
and, if the state moved meanwhile, the op is recomputed and any extra leases are tried without
waiting; if they are not free the mutex is released and the full set requested again (bounded).
A conflict on the op's own addressed nodes is ``BUSY``; on an escalation node ``NEEDS_LOCK``.

**Flush and reconcile seams.** Each buffer implements ``flush.FlushSource`` (BUF7's flusher
writes its encoded bytes) and ``reconcile.ReconcileTarget`` (clean reload, dirty three-way merge,
drop). The store's ``on_commit(path, file_version) -> FlushTicket | None`` hook (the devd ledger
in BUF8) is called after each commit outside the mutex; ``on_event(ChangeEvent)`` is called under
the mutex, in commit order, and must only enqueue (BUF8's dispatcher runs callbacks).

Owner notices: a buffered change that lost a both-sides conflict to disk (Q8) and leases lost to
a deleted file are reported on the owner's next result (``detail["lost_to_external"]`` /
``detail["file_gone"]``).
"""

from __future__ import annotations

import copy
import difflib
import itertools
import keyword
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from scigent.workspace.buffer import segment_py, segment_text, textcodec
from scigent.workspace.buffer.anchors import (
    AnchorError,
    EditLog,
    diff_splice,
    resolve_file_lines,
    resolve_lines,
    resolve_text,
)
from scigent.workspace.buffer.flush import FlushPayload, read_fingerprinted
from scigent.workspace.buffer.locks import LockManager, file_node
from scigent.workspace.buffer.reconcile import PY_SUFFIXES, ReconcileState
from scigent.workspace.buffer.textcodec import TrimmedLine
from scigent.workspace.buffer.types import (
    GLOBAL_SEGMENT,
    REQUIRED_DETAIL,
    SHELL_SEGMENT,
    BufferErrorCode,
    BufferLimits,
    BufferRefError,
    ChangeEvent,
    CreateFile,
    DeleteRegion,
    DiskFingerprint,
    Edit,
    EditGlobal,
    EditShell,
    FileLineAnchor,
    FileSnapshot,
    InsertRegion,
    LeaseMode,
    LeaseResult,
    LineAnchor,
    LostEdit,
    MoveRegion,
    Position,
    RegionChange,
    RegionId,
    RegionKind,
    RegionView,
    RenameRegion,
    ReplaceRegion,
    Segment,
    TextAnchor,
    Unbufferable,
    WriteFile,
    WriteOp,
    WriteResult,
    parse_region_id,
    region_id,
)
from scigent.workspace.interfaces import FlushTicket, Owner

__all__ = [
    "MAX_LOCK_ATTEMPTS",
    "BufferStore",
    "FileBuffer",
    "op_path",
]

logger = logging.getLogger(__name__)

Key = tuple[Segment, ...]
Span = tuple[int, int]
GKEY: Key = (Segment(GLOBAL_SEGMENT),)
MAX_LOCK_ATTEMPTS = 3  # mutex-phase recomputes that may need re-acquiring leases
_HEADER_NAME = re.compile(r"([ \t\f]*(?:async[ \t\f]+)?(?:def|class)[ \t\f]+)([^\W\d]\w*)")
_EOL_ANY = re.compile(r"\r\n|\r|\n")
_UIDS = itertools.count(1)


class _OpError(Exception):
    """An op that cannot be applied; becomes ``WriteResult.fail(code, **detail)``."""

    def __init__(self, code: BufferErrorCode | str, **detail: Any) -> None:
        self.code = BufferErrorCode(code)
        missing = REQUIRED_DETAIL[self.code] - detail.keys()
        if missing:  # pragma: no cover - programming error
            raise ValueError(f"{self.code} missing detail {sorted(missing)}")
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


def _not_found(reason: str, **detail: Any) -> _OpError:
    return _OpError(BufferErrorCode.NOT_FOUND, reason=reason, **detail)


# --------------------------------------------------------------------------------------------
# Region tree (normalized over the Python and text segmenters)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Node:
    key: Key
    kind: RegionKind
    spans: tuple[Span, ...]  # owned lines (text-bearing kinds); () for a class node
    prefix: str
    extent: Span | None  # whole statement (function/class/section); None for @global/@shell
    header: int | None
    parent: Key | None
    children: tuple[Key, ...]  # direct member regions (not shells)

    @property
    def text_bearing(self) -> bool:
        return self.kind != "class"

    def owned(self) -> list[int]:
        if self.kind == "class":
            assert self.extent is not None
            return list(range(*self.extent))
        return [i for a, b in self.spans for i in range(a, b)]


class _Tree:
    """Normalized region tree. ``parsed``: the parser-free Python lexer covered the whole text, so line
    classes are exact and a unit can be re-cut in isolation. ``raw`` (the ``segment_py`` tree,
    for ``diff_structure``) is computed on first use from ``text``."""

    __slots__ = ("_raw", "_text", "by_key", "nodes", "parsed", "python")

    def __init__(
        self,
        nodes: tuple[_Node, ...],
        python: bool,
        *,
        parsed: bool = True,
        raw: segment_py.RegionTree | None = None,
        text: str | Callable[[], str] | None = None,
    ) -> None:
        self.nodes = nodes
        self.python = python
        self.parsed = parsed
        self._raw = raw
        self._text = text
        self.by_key = {n.key: n for n in nodes}

    @property
    def raw(self) -> segment_py.RegionTree | None:
        if self._raw is None and self.python and self._text is not None:
            text = self._text if isinstance(self._text, str) else self._text()
            self._raw = segment_py.segment(text)
        return self._raw

    def get(self, key: Key) -> _Node | None:
        return self.by_key.get(key)

    def members(self, container: Key) -> list[_Node]:
        node = self.by_key.get(container)
        if node is None:
            return []
        return [self.by_key[k] for k in node.children if k in self.by_key]


def _py_nodes(t: segment_py.RegionTree) -> tuple[_Node, ...]:
    return tuple(
        _Node(
            r.key,
            r.kind,
            r.spans,
            r.prefix,
            r.extent,
            r.header,
            r.parent,
            tuple(c for c in r.children if c[-1].name != SHELL_SEGMENT),
        )
        for r in t.regions
    )


def _shift(node: _Node, d: int, key0: Segment | None = None, base: int = 0) -> _Node:
    """``node`` with line numbers offset by ``d`` (and, for a re-cut unit, its top segment
    replaced by ``key0`` so ordinals match the full file)."""

    def rk(k: Key | None) -> Key | None:
        if k is None or key0 is None or k == GKEY:
            return k
        return (key0, *k[1:])

    return _Node(
        rk(node.key),  # type: ignore[arg-type]
        node.kind,
        tuple((a + d, b + d) for a, b in node.spans),
        node.prefix,
        None if node.extent is None else (node.extent[0] + d, node.extent[1] + d),
        None if node.header is None else node.header + d,
        rk(node.parent),
        tuple(rk(c) for c in node.children),  # type: ignore[misc]
    )


def _recut(old: _Tree, lines: Sequence[str], eols: Sequence[str], splice: tuple[int, int, int]) -> _Tree | None:
    """Incremental Python segmentation: when the changed lines ``[s, e) -> n`` lie inside one
    top-level statement, re-cut only that statement and shift the rest. Sound only when the old
    tree was fully lexed and the re-cut statement lexes fully on its own and still forms
    exactly one same-kind, same-name top-level region covering all of its lines (so nothing
    outside it can be absorbed or released). Returns ``None`` to fall back to a full cut."""
    if not (old.python and old.parsed):
        return None
    s, e, n = splice
    unit = next(
        (
            x
            for x in old.nodes
            if len(x.key) == 1 and x.extent is not None and x.extent[0] <= s and e <= x.extent[1] and s < x.extent[1]
        ),
        None,
    )
    if unit is None:
        return None
    a, b = unit.extent  # type: ignore[misc]
    d = n - (e - s)
    sub = segment_py.segment(textcodec.assemble(lines[a : b + d], eols[a : b + d]))
    tops = sub.children_of(None)
    if not sub.parsed or len(tops) != 1 or sub.global_region.spans:
        return None
    top = tops[0]
    if (top.kind, top.name, top.prefix, top.extent) != (unit.kind, unit.key[0].name, unit.prefix, (0, b + d - a)):
        return None
    key0 = unit.key[0]
    fresh = [_shift(x, a, key0) for x in _py_nodes(sub) if x.key != GKEY]
    out: list[_Node] = []
    for x in old.nodes:
        if x.key == GKEY:
            out.append(_Node(x.key, x.kind, tuple((p + d, q + d) if p >= b else (p, q) for p, q in x.spans),
                             x.prefix, None, None, None, x.children))  # fmt: skip
        elif x.key[0] == key0:
            if x.key == unit.key:
                out.extend(fresh)
        elif x.extent is not None and x.extent[0] >= b or x.extent is None and x.spans and x.spans[0][0] >= b:
            out.append(_shift(x, d))
        else:
            out.append(x)
    frozen_l, frozen_e = tuple(lines), tuple(eols)
    return _Tree(tuple(out), True, parsed=True, text=lambda: textcodec.assemble(frozen_l, frozen_e))


def _segment(path: str, text: str) -> _Tree:
    if _is_py(path):
        t = segment_py.segment(text)
        return _Tree(_py_nodes(t), True, parsed=t.parsed, raw=t, text=text)
    tree = segment_text.segmenter_for(path).segment(text)
    kids: dict[Key, list[Key]] = {}
    for r in tree.regions:
        if r.segments != GKEY and r.kind != "shell":  # members, not shells (as for Python)
            kids.setdefault(r.parent or GKEY, []).append(r.segments)
    nodes = []
    for r in tree.regions:
        is_global = r.segments == GKEY
        extent = r.extent
        if extent is None and not is_global and r.kind != "shell" and r.spans:
            extent = (r.spans[0][0], r.spans[-1][1])
        header = r.header if r.header is not None else (None if extent is None else extent[0])
        nodes.append(
            _Node(
                r.segments,
                r.kind,
                r.spans,
                "",
                extent,
                header,
                None if is_global else (r.parent or GKEY),
                tuple(kids.get(r.segments, ())),
            )
        )
    return _Tree(tuple(nodes), False, parsed=False)


def _is_py(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in PY_SUFFIXES


def _container_shell(key: Key) -> Key:
    return GKEY if len(key) == 1 else (*key[:-1], Segment(SHELL_SEGMENT))


# --------------------------------------------------------------------------------------------
# Immutable file state
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Enc:
    encoding: str
    bom: bytes
    dominant: str
    python: bool


class _State:
    """One version of a file. Never mutated after publication (logs are cloned on write); the
    view cache is filled lazily and deterministically, so concurrent fills are harmless."""

    __slots__ = (
        "_data",
        "_interior",
        "_views",
        "enc",
        "eols",
        "file_log",
        "file_version",
        "lines",
        "logs",
        "tree",
        "uids",
        "unparsed",
    )

    def __init__(
        self,
        *,
        lines: tuple[str, ...],
        eols: tuple[str, ...],
        enc: _Enc,
        tree: _Tree,
        uids: dict[Key, int],
        logs: dict[int, EditLog],
        file_version: int,
        file_log: EditLog,
        unparsed: bool,
        data: bytes | None,
    ) -> None:
        self.lines = lines
        self.eols = eols
        self.enc = enc
        self.tree = tree
        self.uids = uids
        self.logs = logs
        self.file_version = file_version
        self.file_log = file_log
        self.unparsed = unparsed
        self._data = data
        self._interior: frozenset[int] | None = None
        self._views: dict[Key, tuple[tuple[TrimmedLine, ...], frozenset[int]]] = {}

    @property
    def text(self) -> str:
        return textcodec.assemble(self.lines, self.eols)

    @property
    def data(self) -> bytes:
        """The encoded file (encoded on first use; encodability was checked at commit)."""
        if self._data is None:
            self._data = textcodec.encode_text(self.text, self.enc.encoding, self.enc.bom)
        return self._data

    @property
    def final_eol(self) -> bool:
        return not self.eols or self.eols[-1] != ""

    def version(self, key: Key) -> int:
        return self.logs[self.uids[key]].version

    def phys(self, node: _Node) -> tuple[str, ...]:
        return tuple(self.lines[i] for i in node.owned())

    def view(self, node: _Node) -> tuple[tuple[TrimmedLine, ...], frozenset[int]]:
        """``(trimmed lines, region-local string-interior indices)`` of a region (a class node's
        view is its dedented extent)."""
        got = self._views.get(node.key)
        if got is None:
            contents, interior = self._contents(node)
            got = (textcodec.trim_lines(contents, node.prefix, interior), interior)
            self._views[node.key] = got
        return got

    def _contents(self, node: _Node) -> tuple[tuple[str, ...], frozenset[int]]:
        """A region's physical lines and its region-local string-interior indices (empty unless
        Python with a prefix: with an empty prefix raw-ness changes neither the view nor the bytes)."""
        contents = self.phys(node)
        if not (self.enc.python and node.prefix):
            return contents, frozenset()
        if self.tree.python and self.tree.parsed:
            # A fully lexed file: regions start on statement boundaries, so the file-level
            # interiors restricted to the region are what region-local lexing would find (one
            # lex per file version instead of one per region).
            if self._interior is None:
                self._interior = textcodec.string_interior_lines(self.lines)
            fi = self._interior
            if not fi:
                return contents, frozenset()
            return contents, frozenset(k for k, i in enumerate(node.owned()) if i in fi)
        return contents, textcodec.string_interior_lines(contents)

    def bodies(self, node: _Node) -> list[str]:
        return [t.text for t in self.view(node)[0]]

    def view_text(self, node: _Node) -> str:
        """``"\\n".join(self.bodies(node))`` without materialising the stored lines when the view
        is not cached yet (snapshots of freshly loaded files read every region exactly once)."""
        got = self._views.get(node.key)
        if got is not None:
            return "\n".join([t.text for t in got[0]])
        contents, interior = self._contents(node)
        prefix, ws = node.prefix, textcodec.TRAIL_WS
        if not prefix:
            return "\n".join([c.rstrip(ws) for c in contents])
        plen = len(prefix)
        return "\n".join(
            [(c if k in interior or not c.startswith(prefix) else c[plen:]).rstrip(ws) for k, c in enumerate(contents)]
        )


def _trim(contents: Sequence[str], prefix: str, python: bool) -> tuple[tuple[TrimmedLine, ...], frozenset[int]]:
    # Regions never start inside a string, so region-local lexing finds the same interiors;
    # with an empty prefix raw-ness changes neither the view nor the bytes, so it is skipped.
    interior = textcodec.string_interior_lines(contents) if python and prefix else frozenset()
    return textcodec.trim_lines(contents, prefix, interior), interior


def _same_error(old: _State, new: _State, p: segment_py.SyntaxProblem) -> bool:
    """Whether a whole-file error is the one the file already had (same message on the same
    line text), so an edit elsewhere in a broken file is not refused for it."""
    q = segment_py.validate(old.text)
    if q is None or q.msg != p.msg:
        return False

    def line_text(st: _State, n: int) -> str | None:
        return st.lines[n - 1] if 1 <= n <= len(st.lines) else None

    return line_text(old, q.line) == line_text(new, p.line)


def _same_lines(old: _Node, new: _Node, splice: tuple[int, int, int] | None) -> bool:
    """True when every owned span of ``new`` is the matching span of ``old`` left untouched by
    the file splice (wholly before it, or wholly after it and shifted). False means "compare"."""
    if splice is None or len(old.spans) != len(new.spans) or not old.spans:
        return False
    s, e, n = splice
    d = n - (e - s)
    for (oa, ob), (na, nb) in zip(old.spans, new.spans, strict=True):
        if ob <= s and (na, nb) == (oa, ob):
            continue
        if oa >= e and (na, nb) == (oa + d, ob + d):
            continue
        return False
    return True


def _clone_log(log: EditLog) -> EditLog:
    """An independent copy (published states never share a mutable log). Copies the ring
    directly: re-recording up to 256 splices per commit was the hottest path."""
    new = copy.copy(log)
    new._ring = deque(log._ring)  # noqa: SLF001 - EditLog is this package's own type
    return new


def _normalize_eols(eols: list[str], dominant: str, final_eol: bool) -> list[str]:
    n = len(eols)
    for i in range(n - 1):
        if not eols[i]:
            eols[i] = dominant
    if n:
        if not final_eol:
            eols[-1] = ""
        elif not eols[-1]:
            eols[-1] = dominant
    return eols


def _split_new(text: str) -> list[str]:
    """Agent text as lines: any EOL splits, one trailing EOL adds no line, ``""`` is no lines."""
    if not text:
        return []
    norm = _EOL_ANY.sub("\n", text)
    if norm.endswith("\n"):
        norm = norm[:-1]
    return norm.split("\n")


# --------------------------------------------------------------------------------------------
# Deltas
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Delta:
    """What one op changed in one file, and the leases that requires."""

    path: str
    changes: list[RegionChange] = field(default_factory=list)
    required: dict[RegionId, LeaseMode] = field(default_factory=dict)
    carried: dict[RegionId, RegionId] = field(default_factory=dict)  # old id -> new id (uid kept)
    removed: list[RegionId] = field(default_factory=list)
    versions: dict[RegionId, int] = field(default_factory=dict)
    created: bool = False

    @property
    def empty(self) -> bool:
        return not self.changes and not self.created


# --------------------------------------------------------------------------------------------
# File buffer
# --------------------------------------------------------------------------------------------


class FileBuffer:
    """One buffered file. Implements ``types.FileBuffer``, ``flush.FlushSource`` and
    ``reconcile.ReconcileTarget``. Created by :class:`BufferStore`; ``path`` is absolute."""

    def __init__(self, store: BufferStore, path: str, state: _State, *, exists: bool, base_text: str,
                 stamp: DiskFingerprint | None) -> None:  # fmt: skip
        self._store = store
        self._path = path
        self.id_path = path.replace("\\", "/")
        self.mutex = threading.Lock()
        self.state = state
        self.exists = exists  # False: an absent file a CreateFile / WriteFile may create
        self.is_new = not exists
        self.gone = False
        self.evicted = False  # gone because the LRU dropped it (the file is still there)
        self._flushed_version = state.file_version
        self._stamp = stamp
        self._base_text = base_text
        self.flush_error: tuple[int, str] | None = None
        self._writers: dict[Key, tuple[int, Owner]] = {}
        self._tombstones: dict[Key, tuple[Key, float]] = {}
        self.last_used = time.monotonic()
        self._rids: dict[Key, RegionId] = {}

    # ---- read side -------------------------------------------------------------------------

    @property
    def path(self) -> str:
        return self._path

    @property
    def file_version(self) -> int:
        return self.state.file_version

    @property
    def flushed_version(self) -> int:
        return self._flushed_version

    @property
    def dirty(self) -> bool:
        return self.state.file_version != self._flushed_version

    def rid(self, key: Key) -> RegionId:
        got = self._rids.get(key)
        if got is None:
            got = self._rids[key] = region_id(self.id_path, *key)
        return got

    def snapshot(self) -> FileSnapshot:
        st = self.state
        return FileSnapshot(
            path=self._path,
            file_version=st.file_version,
            flushed_version=self._flushed_version,
            regions=tuple(self._view_of(st, n) for n in st.tree.nodes),
            content=st.text,
            encoding=st.enc.encoding,
            unparsed=st.unparsed,
        )

    def _view_of(self, st: _State, node: _Node) -> RegionView:
        if node.kind == "class":
            assert node.extent is not None
            a, b = node.extent
            text = ""
        else:
            owned = [i for s, e in node.spans for i in range(s, e)]
            a, b = (owned[0], owned[-1] + 1) if owned else (-1, -1)
            text = st.view_text(node)
        return RegionView(
            id=self.rid(node.key),
            uid=st.uids[node.key],
            kind=node.kind,
            parent=None if node.parent is None else self.rid(node.parent),
            version=st.version(node.key),
            start_line=a + 1,
            end_line=b,
            text=text,
        )

    def view(self, key: Key) -> RegionView | None:
        st = self.state
        node = st.tree.get(key)
        return None if node is None else self._view_of(st, node)

    def alias(self, key: Key, now: float) -> Key | None:
        hit = self._tombstones.get(key)
        if hit is None:
            return None
        if hit[1] <= now:
            self._tombstones.pop(key, None)
            return None
        return hit[0]

    # ---- publication (caller holds ``mutex``) ----------------------------------------------

    def publish(self, new: _State, deltas: Sequence[_Delta], owner: Owner | None, now: float) -> None:
        self.state = new
        self.exists = True
        ttl = self._store.limits.tombstone_ttl_s
        lm = self._store.locks
        for d in deltas:
            for old_id, new_id in d.carried.items():
                ok, nk = parse_region_id(old_id).segments, parse_region_id(new_id).segments
                self._tombstones[ok] = (nk, now + ttl)
                self._tombstones.pop(nk, None)
            if d.carried:
                lm.rekey(d.carried)
            if d.removed:
                lm.drop_nodes(d.removed)
            if owner is not None:
                for ch in d.changes:
                    key = parse_region_id(ch.id).segments
                    self._writers[key] = (new.file_version, owner)

    # ---- FlushSource ------------------------------------------------------------------------

    @property
    def disk_stamp(self) -> DiskFingerprint | None:
        return self._stamp

    def flush_payload(self) -> FlushPayload:
        with self.mutex:
            st = self.state
            return FlushPayload(
                file_version=st.file_version,
                flushed_version=self._flushed_version,
                data=st.data,
                text=st.text,
                stamp=self._stamp,
                is_new=self.is_new,
                regions=sum(1 for _, (v, _o) in self._writers.items() if v > self._flushed_version),
            )

    def mark_flushed(self, file_version: int, fingerprint: DiskFingerprint, text: str) -> None:
        with self.mutex:
            if file_version <= self._flushed_version:
                return
            self._flushed_version = file_version
            self._stamp = fingerprint
            self._base_text = text
            self.is_new = False
            self.flush_error = None
            self._writers = {k: v for k, v in self._writers.items() if v[0] > file_version}

    def mark_flush_failed(self, file_version: int, error: str) -> None:
        with self.mutex:
            self.flush_error = (file_version, error)

    # ---- ReconcileTarget --------------------------------------------------------------------

    def reconcile_state(self) -> ReconcileState:
        with self.mutex:
            st = self.state
            return ReconcileState(
                path=self._path,
                file_version=st.file_version,
                dirty=self.dirty,
                base_text=self._base_text,
                ours_text=st.text,
                stamp=self._stamp,
            )

    def last_writer(self, rid: RegionId) -> Owner | None:
        try:
            key = parse_region_id(rid).segments
        except ValueError:
            return None
        hit = self._writers.get(key)
        if hit is None or hit[0] <= self._flushed_version:
            return None
        return hit[1]

    def apply_stamp(self, *, expect_version: int, fingerprint: DiskFingerprint) -> bool:
        with self.mutex:
            if self.gone or self.state.file_version != expect_version:
                return False
            self._stamp = fingerprint
            return True

    def apply_reload(
        self,
        *,
        expect_version: int,
        decoded: textcodec.DecodedFile,
        fingerprint: DiskFingerprint,
        changed: tuple[RegionId, ...],
    ) -> bool:
        lines = decoded.lines
        eols = tuple(decoded.eol.eols(len(lines)))
        return self._apply_external(expect_version, lines, eols, decoded, fingerprint, (), clean=True)

    def apply_merge(
        self,
        *,
        expect_version: int,
        merged_text: str,
        decoded: textcodec.DecodedFile,
        fingerprint: DiskFingerprint,
        lost: tuple[LostEdit, ...],
        changed: tuple[RegionId, ...],
    ) -> bool:
        pairs = textcodec.split_lines(merged_text)
        lines = tuple(c for c, _ in pairs)
        eols = tuple(e for _, e in pairs)
        return self._apply_external(
            expect_version, lines, eols, decoded, fingerprint, lost, clean=merged_text == decoded.text
        )

    def _apply_external(
        self,
        expect_version: int,
        lines: tuple[str, ...],
        eols: tuple[str, ...],
        decoded: textcodec.DecodedFile,
        fingerprint: DiskFingerprint,
        lost: tuple[LostEdit, ...],
        *,
        clean: bool,
    ) -> bool:
        store = self._store
        enc = _Enc(decoded.encoding, decoded.bom, decoded.eol.dominant, _is_py(self._path))
        with self.mutex:
            old = self.state
            if self.gone or old.file_version != expect_version:
                return False
            try:
                new, delta = store._rebuild(self, old, list(lines), list(eols), enc, reset_logs=True)
            except _OpError:  # unencodable merged text cannot happen (decoded from disk + ours)
                logger.exception("workspace.buffer: external apply failed for %s", self._path)
                return False
            unparsed = store._whole_invalid(self._path, new.text) is not None
            new = store._with_unparsed(new, unparsed)
            self.publish(new, [delta], None, store.clock())
            self._stamp = fingerprint
            self._base_text = decoded.text
            self.is_new = False
            if clean:
                self._flushed_version = new.file_version
                self._writers.clear()
            store._emit(self, new, [delta], "external")
            for le in lost:
                store._notice(le.owner, "lost_to_external", {"region": le.region, "our_text": le.our_text})
        if not clean:
            store._enqueue(self._path, new.file_version)
        return True

    def drop(self, *, reason: Literal["gone", "unbufferable"], detail: str) -> None:
        store = self._store
        with self.mutex:
            if self.gone:
                return
            self.gone = True
            st = self.state
            holders = store.locks.drop_nodes([file_node(self.id_path)])
            changes = [RegionChange(self.rid(n.key), st.uids[n.key], "removed") for n in st.tree.nodes]
            store._discard(self)
            if changes:
                store._emit_event(ChangeEvent(self._path, st.file_version, tuple(changes), "external"))
            for h in holders:
                store._notice(h.owner, "file_gone", {"path": self._path, "reason": reason, "detail": detail})


# --------------------------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------------------------


def op_path(op: WriteOp) -> str:
    """The absolute file path an op addresses."""
    if isinstance(op, (EditGlobal, WriteFile, CreateFile)):
        return op.path
    if isinstance(op, InsertRegion):
        return parse_region_id(op.container).path
    if isinstance(op, EditShell):
        return parse_region_id(op.class_region).path
    return parse_region_id(op.region).path  # Edit, ReplaceRegion, Delete, Rename, Move


def _pkey(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


@dataclass(slots=True)
class _Plan:
    """A dry or committed run of ops: per-file base and final states plus deltas."""

    bases: dict[str, _State]
    finals: dict[str, _State]
    deltas: dict[str, list[_Delta]]
    primary: dict[RegionId, LeaseMode]
    required: dict[RegionId, LeaseMode]
    last: str  # store key of the last op's file


class BufferStore:
    """Thread-safe owner of :class:`FileBuffer` objects and the lease manager.

    ``on_commit(path, file_version)`` is called after each committed file version, outside the
    file mutex (BUF8 wires the devd ledger and returns its ticket). ``on_event`` is called under
    the file mutex in commit order and must only enqueue. ``clock`` drives tombstone expiry."""

    def __init__(
        self,
        limits: BufferLimits | None = None,
        *,
        locks: LockManager | None = None,
        on_commit: Callable[[str, int], FlushTicket | None] | None = None,
        on_event: Callable[[ChangeEvent], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limits = limits or BufferLimits()
        self.locks = locks or LockManager(self.limits)
        self.on_commit = on_commit
        self.on_event = on_event
        self.clock = clock
        self._lock = threading.Lock()
        self._buffers: dict[str, FileBuffer] = {}
        self._notices: dict[Owner, dict[str, list[dict[str, Any]]]] = {}
        # Version floor of each discarded (evicted / dropped) file: the highest file version it
        # reached. A reload starts every version above it, so a ``base_version`` handed out
        # before the discard can never match a reloaded region (versions are never reused).
        self._floors: dict[str, int] = {}

    # ---- buffers ---------------------------------------------------------------------------

    def get(self, path: str) -> FileBuffer | None:
        """The resident, present buffer for ``path`` (no load)."""
        with self._lock:
            buf = self._buffers.get(_pkey(path))
        return buf if buf is not None and buf.exists and not buf.gone else None

    def resident(self) -> list[str]:
        with self._lock:
            return [b.path for b in self._buffers.values() if b.exists and not b.gone]

    def open(self, path: str) -> FileBuffer | Unbufferable:
        """The buffer for ``path``, loading it from disk on first use."""
        got = self._open(path, create=False)
        return got

    def discard_if_idle(self, path: str) -> bool:
        """Evict a clean, unleased buffer (BUF8's LRU). Returns whether it was removed."""
        buf = self.get(path)
        if buf is None:
            return False
        with buf.mutex:
            if buf.dirty or buf.is_new or self.locks.has_leases(buf.id_path):
                return False
            buf.gone = True
            buf.evicted = True
            self._discard(buf)
        return True

    def _discard(self, buf: FileBuffer) -> None:
        key = _pkey(buf.path)
        with self._lock:
            if self._buffers.get(key) is buf:
                del self._buffers[key]
                # Every region version is <= its file's version (see ``_rebuild``).
                self._floors[key] = max(self._floors.get(key, 0), buf.state.file_version)

    def _open(self, path: str, *, create: bool) -> FileBuffer | Unbufferable:
        if not os.path.isabs(path):
            raise ValueError(f"buffer paths must be absolute: {path!r}")
        key = _pkey(path)
        with self._lock:
            buf = self._buffers.get(key)
            start = self._floors.get(key, 0) + 1
        if buf is not None and not buf.gone:
            buf.last_used = time.monotonic()
            if buf.exists or create:
                return buf
            return Unbufferable(path=buf.path, reason="missing")
        apath = os.path.abspath(path)
        if os.path.splitext(apath)[1].lower() in segment_text.NOTEBOOK_SUFFIXES | segment_text.BINARY_SUFFIXES:
            why = segment_text.classify(apath, b"")  # decided by the suffix alone; no read
            if why is not None:
                return why
        got = read_fingerprinted(apath, max_bytes=self.limits.max_file_bytes)
        if got is None:
            if not create:
                return Unbufferable(path=apath, reason="missing")
            new = self._absent(apath, start)
        else:
            fp, data = got
            if data is None:
                return Unbufferable(path=apath, reason="too_large")
            why = segment_text.classify(apath, data, limits=self.limits)
            if why is not None:
                return why
            try:
                decoded = textcodec.decode_bytes(data, python=_is_py(apath), limits=self.limits)
            except textcodec.UnbufferableText as exc:
                return Unbufferable(path=apath, reason=exc.reason)
            new = self._loaded(apath, decoded, fp, data, start)
        with self._lock:
            cur = self._buffers.get(key)
            if cur is not None and not cur.gone:
                return cur if (cur.exists or create) else Unbufferable(path=cur.path, reason="missing")
            self._buffers[key] = new
            self._floors.pop(key, None)  # the live buffer carries the floor from here on
        return new if (new.exists or create) else Unbufferable(path=apath, reason="missing")

    def _initial_state(
        self,
        path: str,
        lines: tuple[str, ...],
        eols: tuple[str, ...],
        enc: _Enc,
        data: bytes | None = None,
        start: int = 1,
    ) -> _State:
        """A freshly loaded state: every version is ``start`` (1, or above a discarded
        buffer's floor so versions stay monotonic across eviction / reload)."""
        text = textcodec.assemble(lines, eols)
        tree = _segment(path, text)
        uids = {n.key: next(_UIDS) for n in tree.nodes}
        return _State(
            lines=lines,
            eols=eols,
            enc=enc,
            tree=tree,
            uids=uids,
            logs={u: EditLog(start, self.limits.edit_log_ring) for u in uids.values()},
            file_version=start,
            file_log=EditLog(start, self.limits.edit_log_ring),
            unparsed=self._whole_invalid(path, text) is not None if lines else False,
            # The bytes just read are this text's encoding (decode_bytes verified the round trip).
            data=textcodec.encode_text(text, enc.encoding, enc.bom) if data is None else data,
        )

    def _loaded(
        self,
        path: str,
        decoded: textcodec.DecodedFile,
        fp: DiskFingerprint,
        data: bytes | None = None,
        start: int = 1,
    ) -> FileBuffer:
        enc = _Enc(decoded.encoding, decoded.bom, decoded.eol.dominant, _is_py(path))
        eols = tuple(decoded.eol.eols(len(decoded.lines)))
        st = self._initial_state(path, decoded.lines, eols, enc, data, start)
        return FileBuffer(self, path, st, exists=True, base_text=decoded.text, stamp=fp)

    def _absent(self, path: str, start: int = 1) -> FileBuffer:
        enc = _Enc("utf-8", b"", textcodec.DEFAULT_EOL, _is_py(path))
        st = self._initial_state(path, (), (), enc, start=start)
        return FileBuffer(self, path, st, exists=False, base_text="", stamp=None)

    # ---- reads -----------------------------------------------------------------------------

    def snapshot(self, path: str) -> FileSnapshot:
        return self._require(path).snapshot()

    def _require(self, path: str) -> FileBuffer:
        got = self._open(path, create=False)
        if isinstance(got, Unbufferable):
            if got.reason == "missing":
                raise BufferRefError(BufferErrorCode.FILE_GONE, f"no such file: {path}", path=path)
            raise BufferRefError(BufferErrorCode.UNBUFFERABLE, path, path=path, reason=got.reason)
        return got

    def resolve(self, ref: str) -> RegionView:
        """A region by absolute id, tombstone alias (followed), or ``path::Dotted.qualname``."""
        try:
            parts = parse_region_id(ref)
        except ValueError:
            raise BufferRefError(BufferErrorCode.NOT_FOUND, f"not a region id: {ref!r}") from None
        buf = self._require(parts.path)
        key = parts.segments
        view = buf.view(key)
        if view is None:
            alias = buf.alias(key, self.clock())
            if alias is not None:
                view = buf.view(alias)
        if view is None and len(key) == 1 and "." in key[0].name:
            try:
                dotted = tuple(Segment(s) for s in key[0].name.split("."))
            except ValueError:
                dotted = ()
            view = buf.view(dotted) if dotted else None
        if view is None:
            raise BufferRefError(BufferErrorCode.NOT_FOUND, f"no region {ref!r}")
        return view

    # ---- leases ----------------------------------------------------------------------------

    def _lock_node(self, rid: str) -> str:
        """Canonical lock node for a caller's id or path (the buffer's spelling of the path)."""
        if "::" in rid:
            parts = parse_region_id(rid)
            buf = self.get(parts.path)
            return region_id(buf.id_path, *parts.segments) if buf is not None else parts.render()
        buf = self.get(rid)
        return file_node(buf.id_path if buf is not None else rid)

    def claim(
        self, ids: Iterable[RegionId], owner: Owner, mode: LeaseMode = "X", ttl_s: float | None = None
    ) -> LeaseResult:
        return self.locks.claim([self._lock_node(i) for i in ids], owner, mode, ttl_s)

    def hold(self, ids: Iterable[RegionId], owner: Owner, mode: LeaseMode = "X") -> LeaseResult:
        """Implicit (sticky, Q6) leases: kept while used, dropped after ``idle_release_s`` idle or
        at the owner's turn end (:meth:`release_owner`). The tools' read-then-write lock."""
        return self.locks.acquire(owner, [self._lock_node(i) for i in ids], mode)

    def holds(self, rid: RegionId, owner: Owner) -> bool:
        """Whether ``owner`` already holds a live lease on exactly ``rid``."""
        node = self._lock_node(rid)
        return any(h.node == node for h in self.locks.leases_of(owner))

    def release(self, ids: Iterable[RegionId], owner: Owner) -> None:
        self.locks.release([self._lock_node(i) for i in ids], owner)

    def release_owner(self, owner: Owner) -> None:
        self.locks.release_owner(owner)

    # ---- notices ---------------------------------------------------------------------------

    def _notice(self, owner: Owner | None, kind: str, item: dict[str, Any]) -> None:
        if owner is None:
            return
        with self._lock:
            self._notices.setdefault(owner, {}).setdefault(kind, []).append(item)

    def _take_notices(self, owner: Owner) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            return self._notices.pop(owner, {})

    # ---- hooks -----------------------------------------------------------------------------

    def _emit_event(self, ev: ChangeEvent) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(ev)
        except Exception:  # noqa: BLE001 - a subscriber must never break a commit
            logger.exception("workspace.buffer: change-event hook failed")

    def _emit(self, buf: FileBuffer, new: _State, deltas: Sequence[_Delta], cause: Literal["op", "external"]) -> None:
        changes = tuple(c for d in deltas for c in d.changes)
        if changes:
            self._emit_event(ChangeEvent(buf.path, new.file_version, changes, cause))

    def _enqueue(self, path: str, version: int) -> FlushTicket | None:
        if self.on_commit is None:
            return None
        try:
            return self.on_commit(path, version)
        except Exception:  # noqa: BLE001 - the commit stands; the flush retry path recovers
            logger.exception("workspace.buffer: flush enqueue failed for %s", path)
            return None

    # ---- write entry points -----------------------------------------------------------------

    def apply(self, op: WriteOp, owner: Owner) -> WriteResult:
        return self.write_batch([op], owner)

    def write_batch(self, ops: Sequence[WriteOp], owner: Owner) -> WriteResult:
        """Apply ``ops`` in order, all or nothing (ops on one file see the earlier ones)."""
        notices = self._take_notices(owner)
        res = self._run(list(ops), owner)
        if notices:
            res = WriteResult(
                ok=res.ok,
                code=res.code,
                changed=res.changed,
                file_version=res.file_version,
                flush_ticket=res.flush_ticket,
                region_versions=res.region_versions,
                detail={**res.detail, **notices},
            )
        return res

    def _run(self, ops: list[WriteOp], owner: Owner, _restarts: int = 2) -> WriteResult:
        if not ops:
            return WriteResult(ok=True, code=BufferErrorCode.OK)
        try:
            bufs = self._buffers_for(ops)
            # Dry run against the current immutable states, outside every mutex.
            plan = self._plan(ops, bufs, {k: b.state for k, b in bufs.items()})
        except _OpError as e:
            return WriteResult.fail(e.code, **e.detail)
        if not plan.required:
            return self._result(plan, bufs, {})
        lease = self._acquire(owner, plan)
        if lease is not None:
            return lease
        ordered = [bufs[k] for k in sorted(bufs)]
        for _attempt in range(MAX_LOCK_ATTEMPTS):
            need_wait = False
            committed: dict[str, int] = {}
            for b in ordered:
                b.mutex.acquire()
            try:
                gone = next((b for b in ordered if b.gone), None)
                if gone is not None:
                    if gone.evicted and _restarts > 0:
                        restart = True
                    else:
                        return WriteResult.fail(BufferErrorCode.FILE_GONE, path=gone.path)
                else:
                    restart = False
                    if any(plan.bases[k] is not bufs[k].state for k in bufs):
                        try:
                            plan = self._plan(ops, bufs, {k: b.state for k, b in bufs.items()})
                        except _OpError as e:
                            return WriteResult.fail(e.code, **e.detail)
                        if plan.required:
                            need_wait = not self.locks.acquire(owner, plan.required, wait_s=0.0).ok
                    if not need_wait:
                        committed = self._commit(plan, bufs, owner)
            finally:
                for b in reversed(ordered):
                    b.mutex.release()
            if restart:  # a buffer was evicted under us: reload it and start over
                return self._run(ops, owner, _restarts - 1)
            if need_wait:  # mutexes released; request the recomputed set with wait-die
                lease = self._acquire(owner, plan)
                if lease is not None:
                    return lease
                continue
            return self._result(plan, bufs, {k: self._enqueue(bufs[k].path, v) for k, v in committed.items()})
        return WriteResult.fail(
            BufferErrorCode.BUSY, holders=[], held_since=self.clock(), idle_for=0.0, reason="contended"
        )

    def _acquire(self, owner: Owner, plan: _Plan) -> WriteResult | None:
        """Request the plan's leases with wait-die (primary first, then escalation)."""
        primary = {n: m for n, m in plan.required.items() if n in plan.primary}
        extra = {n: m for n, m in plan.required.items() if n not in plan.primary}
        if primary:
            res = self.locks.acquire(owner, primary)
            if not res.ok:
                return WriteResult.fail(BufferErrorCode.BUSY, **dict(res.detail))
        if extra:
            res = self.locks.acquire(owner, extra)
            if not res.ok:
                return WriteResult.fail(
                    BufferErrorCode.NEEDS_LOCK,
                    shell=sorted(extra)[0],
                    holders=res.detail.get("holders", []),
                    nodes=sorted(extra),
                    reason=res.detail.get("reason"),
                )
        return None

    def _buffers_for(self, ops: Sequence[WriteOp]) -> dict[str, FileBuffer]:
        out: dict[str, FileBuffer] = {}
        for op in ops:
            try:
                path = op_path(op)
            except ValueError as e:
                raise _not_found("bad_ref", message=str(e)) from None
            key = _pkey(path)
            if key in out:
                continue
            got = self._open(path, create=isinstance(op, (CreateFile, WriteFile)))
            if isinstance(got, Unbufferable):
                if got.reason == "missing":
                    raise _OpError(BufferErrorCode.FILE_GONE, path=path)
                raise _OpError(BufferErrorCode.UNBUFFERABLE, path=path, reason=got.reason)
            out[key] = got
        return out

    def _commit(self, plan: _Plan, bufs: dict[str, FileBuffer], owner: Owner) -> dict[str, int]:
        """Publish every changed file (caller holds all mutexes). Returns path key -> version."""
        now = self.clock()
        out: dict[str, int] = {}
        for k, deltas in plan.deltas.items():
            if all(d.empty for d in deltas):
                continue
            buf = bufs[k]
            new = plan.finals[k]
            buf.publish(new, deltas, owner, now)
            self._emit(buf, new, deltas, "op")
            out[k] = new.file_version
        return out

    def _result(self, plan: _Plan, bufs: dict[str, FileBuffer], tickets: dict[str, FlushTicket | None]) -> WriteResult:
        changed: list[RegionId] = []
        versions: dict[RegionId, int] = {}
        for deltas in plan.deltas.values():
            for d in deltas:
                for c in d.changes:
                    if c.id not in changed:
                        changed.append(c.id)
                versions.update(d.versions)
        files = {bufs[k].path: st.file_version for k, st in plan.finals.items()}
        fv = plan.finals[plan.last].file_version if plan.last in plan.finals else 0
        live = [t for t in tickets.values() if t is not None]
        ticket = max(live, key=lambda t: t.seq) if live else None
        return WriteResult(
            ok=True,
            code=BufferErrorCode.OK,
            changed=tuple(changed),
            file_version=fv,
            flush_ticket=ticket,
            region_versions=versions,
            # Every file's flush seq (``flush_ticket`` is only the newest): a per-write ack of a
            # multi-file write waits on each, scoped to that file's own failures (Q7).
            detail={"files": files, "flush_seqs": tuple(sorted(t.seq for t in live))},
        )

    # ---- planning --------------------------------------------------------------------------

    def _plan(self, ops: Sequence[WriteOp], bufs: dict[str, FileBuffer], states: dict[str, _State]) -> _Plan:
        work = dict(states)
        last = ""
        deltas: dict[str, list[_Delta]] = {}
        primary: dict[RegionId, LeaseMode] = {}
        required: dict[RegionId, LeaseMode] = {}
        for i, op in enumerate(ops):
            k = _pkey(op_path(op))
            buf = bufs[k]
            try:
                new, delta, prim = self._apply_op(buf, work[k], op)
            except _OpError as e:
                if len(ops) > 1:
                    e.detail.setdefault("op_index", i)
                raise
            except AnchorError as e:
                err = _OpError(e.code, **e.detail)
                if len(ops) > 1:
                    err.detail.setdefault("op_index", i)
                raise err from None
            work[k] = new
            deltas.setdefault(k, []).append(delta)
            last = k
            if not delta.empty:
                primary.update(prim)
                required.update(delta.required)
        return _Plan(dict(states), {k: work[k] for k in states}, deltas, primary, required, last)

    def _apply_op(self, buf: FileBuffer, st: _State, op: WriteOp) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        if isinstance(op, CreateFile):
            return self._op_create(buf, st, op)
        if isinstance(op, WriteFile):
            return self._op_write_file(buf, st, op)
        if not buf.exists and st is buf.state:
            raise _OpError(BufferErrorCode.FILE_GONE, path=buf.path)
        if isinstance(op, Edit):
            return self._op_edit(buf, st, op.region, op.anchor, op.new_text, op.allow_invalid)
        if isinstance(op, EditGlobal):
            return self._op_edit(buf, st, buf.rid(GKEY), op.anchor, op.new_text, op.allow_invalid)
        if isinstance(op, EditShell):
            node = self._lookup(buf, st, op.class_region)
            if node.kind != "class":
                raise _not_found("not_a_class", region=op.class_region)
            shell = buf.rid((*node.key, Segment(SHELL_SEGMENT)))
            return self._op_edit(buf, st, shell, op.anchor, op.new_text, op.allow_invalid)
        if isinstance(op, ReplaceRegion):
            return self._op_replace(buf, st, op)
        if isinstance(op, InsertRegion):
            return self._op_insert(buf, st, op)
        if isinstance(op, DeleteRegion):
            return self._op_delete(buf, st, op)
        if isinstance(op, RenameRegion):
            return self._op_rename(buf, st, op)
        if isinstance(op, MoveRegion):
            return self._op_move(buf, st, op)
        raise TypeError(f"unknown op: {op!r}")  # pragma: no cover

    def _lookup(self, buf: FileBuffer, st: _State, rid: str) -> _Node:
        try:
            parts = parse_region_id(rid)
        except ValueError as e:
            raise _not_found("bad_ref", message=str(e)) from None
        if _pkey(parts.path) != _pkey(buf.path):
            raise _not_found("other_file", region=rid)
        node = st.tree.get(parts.segments)
        if node is not None:
            return node
        alias = buf.alias(parts.segments, self.clock())
        if alias is not None:
            raise _OpError(BufferErrorCode.RENAMED, new_id=buf.rid(alias))
        raise _not_found("no_region", region=rid)

    # ---- ops -------------------------------------------------------------------------------

    def _op_edit(
        self,
        buf: FileBuffer,
        st: _State,
        rid: str,
        anchor: TextAnchor | LineAnchor | FileLineAnchor,
        new_text: str,
        allow_invalid: bool,
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        node = self._lookup(buf, st, rid)
        if not node.text_bearing:
            raise _not_found("class_has_no_text", region=rid, hint="edit its @shell or a member, or replace the class")
        trimmed, _ = st.view(node)
        old = [(t.text, t.trail) for t in trimmed]
        bodies = [t.text for t in trimmed]
        if isinstance(anchor, TextAnchor):
            res = resolve_text(bodies, anchor)
            offs = 0
            for i in range(res.line_start):
                offs += len(bodies[i]) + 1
            col_s = res.start - offs
            last_off = offs + sum(len(bodies[i]) + 1 for i in range(res.line_start, res.line_end - 1))
            col_e = res.end - last_off
            first, last = bodies[res.line_start], bodies[res.line_end - 1]
            mid = first[:col_s] + _EOL_ANY.sub("\n", new_text) + last[col_e:] + old[res.line_end - 1][1]
            new_view = old[: res.line_start] + [textcodec.split_trail(x) for x in mid.split("\n")] + old[res.line_end :]
        else:
            if isinstance(anchor, LineAnchor):
                lr = resolve_lines(bodies, anchor, st.logs[st.uids[node.key]])
                s, e = lr.start, lr.end
            else:
                if _pkey(anchor.path) != _pkey(buf.path):
                    raise _not_found("other_file", path=anchor.path)
                owners = {
                    buf.rid(n.key): n.spans for n in sorted(
                        (n for n in st.tree.nodes if n.text_bearing and n.spans), key=lambda n: n.spans[0][0]
                    )
                }  # fmt: skip
                fr = resolve_file_lines(st.lines, anchor, st.file_log, owners)
                if parse_region_id(fr.region).segments != node.key:
                    raise _not_found("anchor_in_other_region", region=fr.region)
                s, e = fr.start, fr.end
            new_view = old[:s] + [textcodec.split_trail(x) for x in _split_new(new_text)] + old[e:]
        lines, eols = self._rewrite(st, node, new_view)
        new, delta = self._derive(buf, st, lines, eols, allow_invalid=allow_invalid)
        return new, delta, {buf.rid(node.key): "X"}

    def _op_replace(
        self, buf: FileBuffer, st: _State, op: ReplaceRegion
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        node = self._lookup(buf, st, op.region)
        if op.base_version is not None and op.base_version != st.version(node.key):
            raise _OpError(
                BufferErrorCode.STALE,
                current_text="\n".join(st.bodies(node)),
                version=st.version(node.key),
                reason="base_version",
            )
        new_view = [textcodec.split_trail(x) for x in _split_new(op.new_text)]
        lines, eols = self._rewrite(st, node, new_view)
        new, delta = self._derive(buf, st, lines, eols, allow_invalid=op.allow_invalid)
        return new, delta, {buf.rid(node.key): "X"}

    def _rewrite(
        self,
        st: _State,
        node: _Node,
        new_view: list[tuple[str, str]],
    ) -> tuple[list[str], list[str]]:
        """New file lines after a region's view becomes ``new_view`` (only changed lines rebuilt)."""
        trimmed, old_interior = st.view(node)
        old_bodies = [t.text for t in trimmed]
        new_bodies = [b for b, _ in new_view]
        lines, eols = list(st.lines), list(st.eols)
        d = diff_splice(old_bodies, new_bodies)
        if d is None:
            return lines, eols
        s, e, n = d
        owned = node.owned()
        interior_new = textcodec.string_interior_lines(new_bodies) if st.enc.python and node.prefix else frozenset()
        phys: list[str] = []
        new_eols: list[str] = []
        for j in range(n):
            idx = s + j
            body, trail = new_view[idx]
            if idx < e and old_bodies[idx] == body:
                phys.append(textcodec.restore_line(trimmed[idx], node.prefix))
                new_eols.append(st.eols[owned[idx]])
                continue
            raw = idx in interior_new or not body
            if not raw and idx < e and trimmed[idx].raw and idx not in old_interior:
                raw = True  # a hanging line kept below the region indent stays where it was
            phys.append((body if raw else node.prefix + body) + trail)
            new_eols.append(st.enc.dominant)
        if e > s:
            gone = owned[s:e]
            pos = gone[0]
            if gone[-1] - pos == len(gone) - 1:  # contiguous (always, except across chunks)
                out_l = [*lines[:pos], *phys, *lines[gone[-1] + 1 :]]
                out_e = [*eols[:pos], *new_eols, *eols[gone[-1] + 1 :]]
                return out_l, _normalize_eols(out_e, st.enc.dominant, st.final_eol)
            drop = set(gone)
        else:
            pos = owned[s] if s < len(owned) else (owned[-1] + 1 if owned else 0)
            out_l = [*lines[:pos], *phys, *lines[pos:]]
            out_e = [*eols[:pos], *new_eols, *eols[pos:]]
            return out_l, _normalize_eols(out_e, st.enc.dominant, st.final_eol)
        out_l = []
        out_e = []
        for i in range(len(lines) + 1):
            if i == pos:
                out_l.extend(phys)
                out_e.extend(new_eols)
            if i < len(lines) and i not in drop:
                out_l.append(lines[i])
                out_e.append(eols[i])
        return out_l, _normalize_eols(out_e, st.enc.dominant, st.final_eol)

    def _child_prefix(self, st: _State, container: _Node) -> str:
        if container.key == GKEY:
            return ""
        members = st.tree.members(container.key)
        if members:
            return members[0].prefix
        assert container.header is not None and container.extent is not None
        for i in range(container.header + 1, container.extent[1]):
            line = st.lines[i]
            if line.strip(" \t\f"):
                ws = textcodec.leading_ws(line)
                if len(ws) > len(container.prefix):
                    return ws
                break
        return container.prefix + "    "

    def _insert_lines(
        self, buf: FileBuffer, st: _State, container: _Node, position: Position, new_phys: list[str]
    ) -> tuple[list[str], list[str]]:
        members = st.tree.members(container.key)
        sep = (2 if container.key == GKEY else 1) if st.enc.python else 1
        lines, eols = list(st.lines), list(st.eols)
        if position.where in ("before", "after"):
            ref = self._lookup(buf, st, str(position.ref))
            if ref.key not in container.children:
                raise _not_found("ref_not_in_container", ref=str(position.ref), container=buf.rid(container.key))
            assert ref.extent is not None
            before = position.where == "before"
            idx = ref.extent[0] if before else ref.extent[1]
        elif position.where == "start" and members:
            before, idx = True, members[0].extent[0]  # type: ignore[index]
        else:
            before = False
            idx = len(lines) if container.key == GKEY else container.extent[1]  # type: ignore[index]
            if container.key != GKEY and not st.tree.python and container.header is not None:
                # A brace container ends with its closing-brace line: append above it.
                idx = max(container.header + 1, idx - 1)
        blanks = [""] * sep
        if before:
            block = new_phys + blanks
        else:
            have = 0
            while have < sep and idx - have - 1 >= 0 and not lines[idx - have - 1].strip(" \t\f"):
                have += 1
            block = ([""] * (sep - have) if lines else []) + new_phys
        out_l = lines[:idx] + block + lines[idx:]
        out_e = eols[:idx] + [st.enc.dominant] * len(block) + eols[idx:]
        return out_l, _normalize_eols(out_e, st.enc.dominant, st.final_eol or not lines)

    def _container(self, buf: FileBuffer, st: _State, rid: str) -> _Node:
        node = self._lookup(buf, st, rid)
        if node.key != GKEY and node.kind != "class":
            raise _not_found("not_a_container", region=rid)
        return node

    def _op_insert(
        self, buf: FileBuffer, st: _State, op: InsertRegion
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        container = self._container(buf, st, op.container)
        prefix = self._child_prefix(st, container)
        new_phys = [textcodec.restore_line(t, prefix) for t in textcodec.lines_from_view(op.text, python=st.enc.python)]
        if not new_phys:
            raise _not_found("empty_insert")
        lines, eols = self._insert_lines(buf, st, container, op.position, new_phys)
        new, delta = self._derive(buf, st, lines, eols, allow_invalid=op.allow_invalid)
        shell = GKEY if container.key == GKEY else (*container.key, Segment(SHELL_SEGMENT))
        return new, delta, {buf.rid(shell): "X"}

    def _member(self, buf: FileBuffer, st: _State, rid: str, *, python_only: bool) -> _Node:
        node = self._lookup(buf, st, rid)
        ok = node.kind in ("function", "class") or (node.kind == "section" and not python_only)
        if not ok or node.extent is None:
            raise _not_found("not_a_member_region", region=rid)
        return node

    def _remove_extent(self, lines: list[str], eols: list[str], a: int, b: int) -> tuple[list[str], list[str]]:
        def blank(i: int) -> bool:
            return not lines[i].strip(" \t\f")

        lo, hi = a, b
        if hi < len(lines) and a > 0 and blank(a - 1) and blank(hi):
            while hi < len(lines) and blank(hi):
                hi += 1
        elif hi >= len(lines):
            while lo > 0 and blank(lo - 1):
                lo -= 1
        return lines[:lo] + lines[hi:], eols[:lo] + eols[hi:]

    def _op_delete(
        self, buf: FileBuffer, st: _State, op: DeleteRegion
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        node = self._member(buf, st, op.region, python_only=False)
        assert node.extent is not None
        lines, eols = self._remove_extent(list(st.lines), list(st.eols), *node.extent)
        eols = _normalize_eols(eols, st.enc.dominant, st.final_eol)
        new, delta = self._derive(buf, st, lines, eols, allow_invalid=False)
        return new, delta, {buf.rid(node.key): "X", buf.rid(_container_shell(node.key)): "X"}

    def _op_rename(
        self, buf: FileBuffer, st: _State, op: RenameRegion
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        node = self._member(buf, st, op.region, python_only=True)
        if not st.enc.python:
            raise _not_found("rename_unsupported", region=op.region)
        if not op.new_name.isidentifier() or keyword.iskeyword(op.new_name):
            raise _not_found("bad_name", name=op.new_name)
        assert node.header is not None
        line = st.lines[node.header]
        m = _HEADER_NAME.match(line)
        if m is None:  # pragma: no cover - the cutter only cuts at such headers
            raise _not_found("no_header", region=op.region)
        lines = list(st.lines)
        lines[node.header] = m.group(1) + op.new_name + line[m.end(2) :]
        probe = _segment(buf.path, textcodec.assemble(lines, st.eols))
        carry = {node.key: n.key for n in probe.nodes if n.header == node.header and n.kind == node.kind}
        new, delta = self._derive(buf, st, lines, list(st.eols), allow_invalid=False, carry=carry, tree=probe)
        return new, delta, {buf.rid(node.key): "X", buf.rid(_container_shell(node.key)): "X"}

    def _op_move(self, buf: FileBuffer, st: _State, op: MoveRegion) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        node = self._member(buf, st, op.region, python_only=True)
        if not st.enc.python:
            raise _not_found("move_unsupported", region=op.region)
        target = self._container(buf, st, op.new_container)
        if target.key[: len(node.key)] == node.key:
            raise _not_found("move_into_self", region=op.region)
        assert node.extent is not None
        trimmed, _ = _trim(st.lines[node.extent[0] : node.extent[1]], node.prefix, True)
        # Stage 1: cut the region out; re-segment so positions are by the remaining tree.
        lines, eols = self._remove_extent(list(st.lines), list(st.eols), *node.extent)
        eols = _normalize_eols(eols, st.enc.dominant, st.final_eol)
        mid_text = textcodec.assemble(lines, eols)
        mid = _State(
            lines=tuple(lines), eols=tuple(eols), enc=st.enc, tree=_segment(buf.path, mid_text), uids={}, logs={},
            file_version=st.file_version, file_log=st.file_log, unparsed=True, data=b"",
        )  # fmt: skip
        tnode = mid.tree.get(target.key)
        if tnode is None:
            raise _not_found("container_vanished", region=op.new_container)
        prefix = self._child_prefix(mid, tnode)
        new_phys = textcodec.restore_lines(trimmed, prefix)
        lines2, eols2 = self._insert_lines(buf, mid, tnode, op.position, new_phys)
        probe = _segment(buf.path, textcodec.assemble(lines2, eols2))
        want = tuple(new_phys)
        name = node.key[-1].name
        cands = [n for n in probe.members(target.key) if n.key[-1].name == name]
        exact = [n for n in cands if tuple(lines2[i] for i in range(*n.extent)) == want]  # type: ignore[misc]
        carry = {node.key: (exact or cands)[0].key} if (exact or cands) else {}
        new, delta = self._derive(buf, st, lines2, eols2, allow_invalid=False, carry=carry, tree=probe)
        shells = {buf.rid(_container_shell(node.key)): "X"}
        tshell = GKEY if target.key == GKEY else (*target.key, Segment(SHELL_SEGMENT))
        shells[buf.rid(tshell)] = "X"
        return new, delta, {buf.rid(node.key): "X", **shells}  # type: ignore[dict-item]

    def _op_create(
        self, buf: FileBuffer, st: _State, op: CreateFile
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        if buf.exists or st is not buf.state:
            raise _OpError(BufferErrorCode.STALE, current_text=st.text, reason="exists")
        pairs = textcodec.split_lines(op.text)
        lines = [c for c, _ in pairs]
        eols = [e for _, e in pairs]
        prof = textcodec.eol_profile(eols)
        st2 = st if prof.dominant == st.enc.dominant else self._with_enc(st, prof.dominant)
        new, delta = self._derive(buf, st2, lines, eols, allow_invalid=op.allow_invalid, created=True)
        fnode = file_node(buf.id_path)
        delta.created = True
        delta.required[RegionId(fnode)] = "X"
        return new, delta, {RegionId(fnode): "X"}

    def _with_enc(self, st: _State, dominant: str) -> _State:
        enc = _Enc(st.enc.encoding, st.enc.bom, dominant, st.enc.python)
        return _State(
            lines=st.lines, eols=st.eols, enc=enc, tree=st.tree, uids=st.uids, logs=st.logs,
            file_version=st.file_version, file_log=st.file_log, unparsed=st.unparsed, data=st._data,
        )  # fmt: skip

    def _op_write_file(
        self, buf: FileBuffer, st: _State, op: WriteFile
    ) -> tuple[_State, _Delta, dict[RegionId, LeaseMode]]:
        if not buf.exists and st is buf.state:
            new, delta, prim = self._op_create(buf, st, CreateFile(op.path, op.full_text, op.allow_invalid))
            return new, delta, prim
        pairs = textcodec.split_lines(op.full_text)
        new_lines = [c for c, _ in pairs]
        final = bool(pairs) and pairs[-1][1] != ""
        eols = [st.enc.dominant] * len(new_lines)
        sm = difflib.SequenceMatcher(None, st.lines, new_lines, autojunk=False)
        for tag, i1, i2, j1, _j2 in sm.get_opcodes():
            if tag == "equal":
                for d in range(i2 - i1):
                    eols[j1 + d] = st.eols[i1 + d] or st.enc.dominant
        eols = _normalize_eols(eols, st.enc.dominant, final)
        new, delta = self._derive(buf, st, new_lines, eols, allow_invalid=op.allow_invalid)
        if op.base_versions and not op.force:
            touched = {c.old_id or c.id for c in delta.changes if c.change != "added"}
            for rid_raw, base in op.base_versions.items():
                try:
                    key = parse_region_id(rid_raw).segments
                except ValueError:
                    continue
                if buf.rid(key) in touched and key in st.uids and st.version(key) != base:
                    node = st.tree.get(key)
                    assert node is not None
                    raise _OpError(
                        BufferErrorCode.STALE,
                        current_text="\n".join(st.bodies(node)),
                        region=buf.rid(key),
                        version=st.version(key),
                        reason="base_version",
                    )
        prim = {r: m for r, m in delta.required.items() if any(c.id == r or c.old_id == r for c in delta.changes)}
        return new, delta, prim

    # ---- derive: re-segment, match, diff, lock set, validate, encode ------------------------

    def _derive(
        self,
        buf: FileBuffer,
        old: _State,
        lines: list[str],
        eols: list[str],
        *,
        allow_invalid: bool,
        carry: dict[Key, Key] | None = None,
        tree: _Tree | None = None,
        created: bool = False,
    ) -> tuple[_State, _Delta]:
        if not created and tuple(lines) == old.lines and tuple(eols) == old.eols:
            return old, _Delta(buf.path)
        new, delta = self._rebuild(buf, old, lines, eols, old.enc, carry=carry, tree=tree)
        unparsed = self._validate(buf, old, new, delta, allow_invalid)
        return self._with_unparsed(new, unparsed), delta

    def _with_unparsed(self, st: _State, unparsed: bool) -> _State:
        if st.unparsed == unparsed:
            return st
        return _State(
            lines=st.lines, eols=st.eols, enc=st.enc, tree=st.tree, uids=st.uids, logs=st.logs,
            file_version=st.file_version, file_log=st.file_log, unparsed=unparsed, data=st._data,
        )  # fmt: skip

    def _rebuild(
        self,
        buf: FileBuffer,
        old: _State,
        lines: list[str],
        eols: list[str],
        enc: _Enc,
        *,
        carry: dict[Key, Key] | None = None,
        tree: _Tree | None = None,
        reset_logs: bool = False,
    ) -> tuple[_State, _Delta]:
        splice = None if reset_logs else diff_splice(old.lines, lines)
        lo, hi = (0, len(lines)) if splice is None else (splice[0], splice[0] + splice[2])
        try:  # only new lines can be unencodable; the whole file is encoded lazily at flush
            textcodec.encode_text(textcodec.assemble(lines[lo:hi], eols[lo:hi]), enc.encoding)
        except textcodec.TextEncodeError as e:
            raise _OpError(BufferErrorCode.SYNTAX, line=lo + e.line, msg=str(e), reason="encoding") from None
        new_tree = tree or (_recut(old.tree, lines, eols, splice) if splice else None)
        if new_tree is None:
            new_tree = _segment(buf.path, textcodec.assemble(lines, eols))
        old_tree = old.tree
        # new key -> old key (uid carried): explicit carries, then structural renames, then same key.
        rev: dict[Key, Key] = {}
        used_old: set[Key] = set()
        pairs: list[tuple[Key, Key]] = list((carry or {}).items())
        if old_tree.python and new_tree.python and old_tree.by_key.keys() != new_tree.by_key.keys():
            o_raw, n_raw = old_tree.raw, new_tree.raw
            if o_raw is not None and n_raw is not None:
                pairs += list(segment_py.diff_structure(o_raw, n_raw).renamed)
        for ok, nk in pairs:
            if ok in old.uids and nk in new_tree.by_key and nk not in rev and ok not in used_old:
                rev[nk] = ok
                used_old.add(ok)
        for n in new_tree.nodes:
            if n.key not in rev and n.key in old.uids and n.key not in used_old:
                rev[n.key] = n.key
                used_old.add(n.key)
        nv = old.file_version + 1
        new_state = _State(
            lines=tuple(lines), eols=tuple(eols), enc=enc, tree=new_tree, uids={}, logs={},
            file_version=nv, file_log=_clone_log(old.file_log), unparsed=old.unparsed, data=None,
        )  # fmt: skip
        if reset_logs:
            new_state.file_log.reset(nv)
        else:
            new_state.file_log.record(*(splice or (0, 0, 0)), version=nv)
        delta = _Delta(buf.path)
        python = new_tree.python
        fnode = RegionId(file_node(buf.id_path))
        for n in new_tree.nodes:
            ok = rev.get(n.key)
            nid = buf.rid(n.key)
            if ok is None:
                uid = next(_UIDS)
                # A new region starts at the new file version, so its versions never repeat one a
                # removed region of the same key handed out (region version <= file version).
                log = EditLog(nv, self.limits.edit_log_ring)
                new_state.uids[n.key] = uid
                new_state.logs[uid] = log
                text_v = "\n".join(new_state.bodies(n)) if n.text_bearing else None
                delta.changes.append(RegionChange(nid, uid, "added", text_v))
                delta.versions[nid] = log.version
                if n.key != GKEY:
                    delta.required[fnode if not python else buf.rid(_container_shell(n.key))] = "X"
                continue
            uid = old.uids[ok]
            onode = old_tree.by_key[ok]
            log = old.logs[uid]
            # A class node has no text of its own (its shell and members carry it): it changes
            # only when it is renamed or re-indented, never because a member was edited.
            changed = onode.prefix != n.prefix or (
                n.text_bearing and not _same_lines(onode, n, splice) and old.phys(onode) != new_state.phys(n)
            )
            renamed = ok != n.key
            if changed or renamed:
                log = _clone_log(log)
                if reset_logs:
                    log.reset(log.version + 1)
                elif changed:
                    log.record_diff(old.bodies(onode), new_state.bodies(n))
                else:
                    log.advance()
            new_state.uids[n.key] = uid
            new_state.logs[uid] = log
            if not (changed or renamed):
                continue
            text_v = "\n".join(new_state.bodies(n)) if n.text_bearing else None
            oid = buf.rid(ok)
            if renamed:
                delta.changes.append(RegionChange(nid, uid, "renamed", text_v, old_id=oid))
                delta.carried[oid] = nid
                delta.required[oid] = "X"
                delta.required[fnode if not python else buf.rid(_container_shell(ok))] = "X"
            elif n.text_bearing:
                delta.changes.append(RegionChange(nid, uid, "modified", text_v))
                delta.required[nid] = "X"
            else:
                delta.changes.append(RegionChange(nid, uid, "modified", None))
            delta.versions[nid] = log.version
        for ok, uid in old.uids.items():
            if ok in used_old:
                continue
            oid = buf.rid(ok)
            delta.changes.append(RegionChange(oid, uid, "removed"))
            delta.removed.append(oid)
            if ok != GKEY:
                delta.required[oid] = "X"
                delta.required[fnode if not python else buf.rid(_container_shell(ok))] = "X"
        return new_state, delta

    def _whole_invalid(self, path: str, text: str) -> str | None:
        if _is_py(path):
            p = segment_py.validate(text)
            return None if p is None else f"line {p.line}: {p.msg}"
        return segment_text.segmenter_for(path).validate(text)

    def _validate(self, buf: FileBuffer, old: _State, new: _State, delta: _Delta, allow_invalid: bool) -> bool:
        """Validate the smallest changed top-level unit; returns the new ``unparsed`` flag."""
        if delta.empty:
            return old.unparsed
        path = buf.path
        if not new.tree.python:
            err = segment_text.segmenter_for(path).validate(new.text)
            if err is not None and not allow_invalid and not old.unparsed:
                raise _OpError(BufferErrorCode.SYNTAX, line=0, msg=err)
            return err is not None
        tops: set[Key] = set()
        whole = False
        for c in delta.changes:
            for rid in (c.id, c.old_id):
                if rid is None:
                    continue
                key = parse_region_id(rid).segments
                if key == GKEY or (len(key) == 1 and c.change != "modified"):
                    whole = True
                tops.add(key[:1])
        if whole or GKEY in tops:
            p = segment_py.validate(new.text)
            if p is not None and not allow_invalid and not (old.unparsed and _same_error(old, new, p)):
                raise _OpError(BufferErrorCode.SYNTAX, line=p.line, msg=p.msg, unit="file")
            return p is not None
        bad = False
        for top in sorted(tops, key=lambda k: k[0].render()):
            node = new.tree.get(top)
            if node is None or node.extent is None:
                continue
            a, b = node.extent
            p = segment_py.validate("\n".join(new.lines[a:b]))
            if p is None:
                continue
            onode = old.tree.get(top)
            was_bad = old.unparsed and (
                onode is None or onode.extent is None
                or segment_py.validate("\n".join(old.lines[onode.extent[0] : onode.extent[1]])) is not None
            )  # fmt: skip
            if not allow_invalid and not was_bad:
                raise _OpError(BufferErrorCode.SYNTAX, line=a + p.line, msg=p.msg, unit=buf.rid(top))
            bad = True
        if bad:
            return True
        if old.unparsed:  # the op may have fixed the last problem elsewhere in the file
            return segment_py.validate(new.text) is not None
        return False
