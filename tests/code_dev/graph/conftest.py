"""GR4: graph test doubles and the ``mini_repo`` fixture (plan 04 section 7; plan section 6 GR4).

* :class:`FakeTextSource` - an in-memory ``TextSource`` (graph/model.py) over a dict of bytes.
  Snapshots are cut by the real buffer segmenters (``segment_py`` / ``segment_text``) and decoded
  by the real ``textcodec``, so the region partition is the one the buffer will hand the graph.
* :class:`FakeBuffer` - a ``FakeTextSource`` plus the slice of ``BufferRegistry`` the graph edit
  path uses: ``resolve``, ``apply`` (Edit / ReplaceRegion / DeleteRegion), ``claim`` / ``release``
  / ``release_owner`` (exclusive per region, conflicting along ancestors and descendants) and
  ``subscribe`` (one ``ChangeEvent`` per commit, delivered outside the lock). Chunked regions
  (``@global``, ``@shell``) are rewritten with :meth:`FakeTextSource.set_text`, not ``apply``.
* :class:`DiskTextSource` - reads the disk on every call (the stdio-server side, plan 04 3.9).

Tests use the factory fixtures (``make_text_source``, ``make_fake_buffer``); conftest modules are
not importable under ``--import-mode=importlib``.
"""

from __future__ import annotations

import os
import random
import shutil
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import pytest

from scigent.workspace.buffer import segment_py, segment_text, textcodec
from scigent.workspace.buffer.types import (
    GLOBAL_SEGMENT,
    SEP,
    BufferErrorCode,
    BufferRefError,
    ChangeEvent,
    DeleteRegion,
    Edit,
    FileSnapshot,
    LeaseHolder,
    LeaseResult,
    RegionChange,
    RegionId,
    RegionView,
    ReplaceRegion,
    Segment,
    TextAnchor,
    Unbufferable,
    WriteResult,
    region_id,
)
from scigent.workspace.interfaces import Owner

MINI_REPO = Path(__file__).parent / "fixtures" / "mini_repo"
PY_SUFFIXES = (".py", ".pyi")


def _norm(path: str | os.PathLike[str]) -> str:
    return os.fspath(path).replace("\\", "/")


def _is_py(path: str) -> bool:
    return path.lower().endswith(PY_SUFFIXES)


def repo_files(root: str | os.PathLike[str]) -> dict[str, bytes]:
    """``{absolute forward-slash path: bytes}`` for every non-hidden file under ``root``."""
    out: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "__pycache__")))
        for name in sorted(filenames):
            if not name.startswith("."):
                p = os.path.join(dirpath, name)
                out[_norm(os.path.abspath(p))] = Path(p).read_bytes()
    return out


# --------------------------------------------------------------------------------------------
# Snapshot construction (shared by every source)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Cut:
    """One text-bearing or lock region: key, kind, parent key, owned 0-based half-open spans,
    full extent (for line display of class nodes) and indent prefix."""

    key: tuple
    kind: str
    parent: tuple | None
    spans: tuple[tuple[int, int], ...]
    extent: tuple[int, int] | None
    prefix: str


def _cuts(path: str, text: str) -> tuple[list[_Cut], bool]:
    if _is_py(path):
        tree = segment_py.segment(text)
        cuts = [_Cut(r.key, r.kind, r.parent, r.spans, r.extent, r.prefix) for r in tree.regions]
        return cuts, segment_py.validate(text) is not None
    tree = segment_text.segmenter_for(path).segment(text)
    top = (Segment(GLOBAL_SEGMENT),)  # same parent convention as segment_py: top level -> @global
    cuts = [
        _Cut(n.segments, n.kind, None if n.kind == "global" else (n.parent or top), n.spans, None, "")
        for n in tree.regions
    ]
    return cuts, tree.unparsed


def build_snapshot(
    path: str,
    data: bytes,
    file_version: int,
    flushed_version: int | None = None,
    uids: dict[str, int] | None = None,
    versions: dict[str, int] | None = None,
) -> FileSnapshot | Unbufferable:
    """Decode ``data`` and cut it the way the buffer does. Never raises on content.

    ``uids`` is this file's ``{region id: uid}`` table (first seen gets the next number), so uids
    do not depend on the order files are enumerated in."""
    why = segment_text.classify(path, data)
    if why is not None:
        return why
    try:
        decoded = textcodec.decode_bytes(data, python=_is_py(path))
    except textcodec.UnbufferableText as exc:
        return Unbufferable(path, exc.reason)
    text = decoded.text
    contents = decoded.lines
    interior = textcodec.string_interior_lines(contents) if _is_py(path) else frozenset()
    cuts, unparsed = _cuts(path, text)
    uids = {} if uids is None else uids
    versions = versions or {}
    views: list[RegionView] = []
    for c in cuts:
        rid = region_id(path, *c.key)
        uid = uids.setdefault(rid, len(uids) + 1)
        if c.spans:
            lo, hi = c.spans[0][0], c.spans[-1][1]
            trimmed: list[textcodec.TrimmedLine] = []
            for a, b in c.spans:
                trimmed.extend(textcodec.trim_lines(contents[a:b], c.prefix, interior, a))
            body = textcodec.view_text(trimmed)
        else:
            lo, hi = c.extent if c.extent else (0, 0)
            body = ""
        parent = region_id(path, *c.parent) if c.parent else None
        views.append(RegionView(rid, uid, c.kind, parent, versions.get(rid, 1), lo + 1, max(hi, lo + 1), body))  # type: ignore[arg-type]
    return FileSnapshot(
        path=path,
        file_version=file_version,
        flushed_version=file_version if flushed_version is None else flushed_version,
        regions=tuple(views),
        content=text,
        encoding=decoded.encoding,
        unparsed=unparsed,
    )


# --------------------------------------------------------------------------------------------
# Text sources
# --------------------------------------------------------------------------------------------


class FakeTextSource:
    """In-memory ``TextSource``. Thread-safe. ``calls`` logs ``("snapshot"|"version", path)``."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self._lock = threading.RLock()
        self._bytes: dict[str, bytes] = {}
        self._version: dict[str, int] = {}
        self._flushed: dict[str, int] = {}
        self._uids: dict[str, dict[str, int]] = {}  # path -> {region id: uid}
        self._region_versions: dict[str, int] = {}
        self._cache: dict[str, tuple[int, FileSnapshot | Unbufferable]] = {}
        self.calls: list[tuple[str, str]] = []
        for p, b in (files or {}).items():
            self.set_bytes(p, b)

    @classmethod
    def from_dir(cls, root: str | os.PathLike[str]) -> FakeTextSource:
        return cls(repo_files(root))

    # -- TextSource -----------------------------------------------------------------------
    def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
        path = _norm(path)
        with self._lock:
            self.calls.append(("snapshot", path))
            if path not in self._bytes:
                return Unbufferable(path, "missing")
            v = self._version[path]
            hit = self._cache.get(path)
            if hit is None or hit[0] != v:
                snap = build_snapshot(
                    path,
                    self._bytes[path],
                    v,
                    self._flushed[path],
                    self._uids.setdefault(path, {}),
                    self._region_versions,
                )
                hit = self._cache[path] = (v, snap)
            return hit[1]

    def version(self, path: str) -> int | None:
        path = _norm(path)
        with self._lock:
            self.calls.append(("version", path))
            return self._version.get(path)

    # -- test controls ---------------------------------------------------------------------
    def paths(self, seed: int | None = None) -> list[str]:
        """Known paths, sorted; shuffled deterministically when ``seed`` is given."""
        with self._lock:
            out = sorted(self._bytes)
        if seed is not None:
            random.Random(seed).shuffle(out)
        return out

    def bytes_of(self, path: str) -> bytes:
        with self._lock:
            return self._bytes[_norm(path)]

    def set_bytes(self, path: str, data: bytes, *, flushed: bool = True) -> int:
        """Replace a file's bytes (a disk-side change when ``flushed``). Returns the new version."""
        path = _norm(path)
        with self._lock:
            before = self._text_or_none(path)
            self._bytes[path] = data
            v = self._version[path] = self._version.get(path, 0) + 1
            if flushed or path not in self._flushed:
                self._flushed[path] = v if flushed else 0
            self._bump_regions(path, before, self._text_or_none(path))
            return v

    def set_text(self, path: str, text: str, *, flushed: bool = True) -> int:
        """Replace a file's text, keeping its encoding, BOM and line-ending profile."""
        path = _norm(path)
        with self._lock:
            old = self._bytes.get(path)
            enc, bom = "utf-8", b""
            if old is not None:
                try:
                    d = textcodec.decode_bytes(old, python=_is_py(path))
                    enc, bom = d.encoding, d.bom
                except textcodec.UnbufferableText:
                    pass
            return self.set_bytes(path, textcodec.encode_text(text, enc, bom), flushed=flushed)

    def delete(self, path: str) -> None:
        path = _norm(path)
        with self._lock:
            for d in (self._bytes, self._version, self._flushed, self._cache):
                d.pop(path, None)

    def mark_flushed(self, path: str | None = None) -> None:
        with self._lock:
            for p in [_norm(path)] if path else list(self._bytes):
                self._flushed[p] = self._version[p]
                self._cache.pop(p, None)  # the snapshot carries flushed_version

    # -- internals -------------------------------------------------------------------------
    def _text_or_none(self, path: str) -> str | None:
        data = self._bytes.get(path)
        if data is None:
            return None
        try:
            return textcodec.decode_bytes(data, python=_is_py(path)).text
        except textcodec.UnbufferableText:
            return None

    def _bump_regions(self, path: str, before: str | None, after: str | None) -> tuple[RegionId, ...]:
        if after is None:
            return ()
        from scigent.workspace.buffer.reconcile import changed_regions

        changed = changed_regions(path, before or "", after) if before is not None else ()
        for rid in changed:
            self._region_versions[rid] = self._region_versions.get(rid, 1) + 1
        return changed


class FakeBuffer(FakeTextSource):
    """``FakeTextSource`` plus the graph-facing write and lock slice of ``BufferRegistry``."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        super().__init__(files)
        self._held: dict[RegionId, tuple[Owner, float]] = {}
        self._subs: list[Callable[[ChangeEvent], None]] = []
        self.ops: list[tuple[Owner, object]] = []  # committed ops, in commit order
        self.clock: Callable[[], float] = lambda: 0.0

    # -- reads -----------------------------------------------------------------------------
    def resolve(self, ref: str) -> RegionView:
        """A region id, or ``path::qualname`` (dotted or ``::``-joined, no ordinal = first)."""
        path, _, rest = _norm(ref).partition(SEP)
        snap = self.snapshot(path)
        if isinstance(snap, Unbufferable):
            raise BufferRefError(BufferErrorCode.UNBUFFERABLE, ref, path=path, reason=snap.reason)
        exact = snap.region(_norm(ref))
        if exact is not None:
            return exact
        want = rest.replace(".", SEP)
        for r in snap.regions:
            if r.id.partition(SEP)[2] == want:
                return r
        raise BufferRefError(BufferErrorCode.NOT_FOUND, ref)

    # -- locks -----------------------------------------------------------------------------
    @staticmethod
    def _related(a: str, b: str) -> bool:
        return a == b or a.startswith(b + SEP) or b.startswith(a + SEP)

    def _blockers(self, ids: Iterable[str], owner: Owner) -> tuple[LeaseHolder, ...]:
        now = self.clock()
        return tuple(
            LeaseHolder(o, h, "X", since, now - since)
            for h, (o, since) in sorted(self._held.items())
            if o != owner and any(self._related(h, i) for i in ids)
        )

    def _busy(self, holders: tuple[LeaseHolder, ...]) -> dict[str, object]:
        return {
            "holders": holders,
            "held_since": min(h.held_since for h in holders),
            "idle_for": min(h.idle_for for h in holders),
        }

    def claim(self, ids: Iterable[RegionId], owner: Owner, mode: str = "X", ttl_s: float | None = None) -> LeaseResult:
        ids = tuple(ids)
        with self._lock:
            holders = self._blockers(ids, owner)
            if holders:
                return LeaseResult(False, BufferErrorCode.BUSY, holders=holders, detail=self._busy(holders))
            for i in ids:
                self._held.setdefault(i, (owner, self.clock()))
            return LeaseResult(True, BufferErrorCode.OK, granted=ids)

    def release(self, ids: Iterable[RegionId], owner: Owner) -> None:
        with self._lock:
            for i in ids:
                if self._held.get(i, (None,))[0] == owner:
                    del self._held[i]

    def release_owner(self, owner: Owner) -> None:
        with self._lock:
            for i in [i for i, (o, _) in self._held.items() if o == owner]:
                del self._held[i]

    # -- writes ----------------------------------------------------------------------------
    def subscribe(self, cb: Callable[[ChangeEvent], None]) -> Callable[[], None]:
        with self._lock:
            self._subs.append(cb)
        return lambda: self._subs.remove(cb) if cb in self._subs else None

    def apply(self, op: object, owner: Owner) -> WriteResult:
        with self._lock:
            result, event = self._apply_locked(op, owner)
            subs = list(self._subs)
        if event is not None:
            for cb in subs:
                cb(event)
        return result

    def _apply_locked(self, op: object, owner: Owner) -> tuple[WriteResult, ChangeEvent | None]:
        if not isinstance(op, (Edit, ReplaceRegion, DeleteRegion)):
            raise NotImplementedError(f"FakeBuffer.apply: {type(op).__name__}")
        try:
            view = self.resolve(op.region)
        except BufferRefError as exc:
            return WriteResult.fail(exc.code, **exc.detail), None
        holders = self._blockers([view.id], owner)
        if holders:
            return WriteResult.fail(BufferErrorCode.BUSY, **self._busy(holders)), None
        if isinstance(op, ReplaceRegion) and op.base_version is not None and op.base_version != view.version:
            return WriteResult.fail(BufferErrorCode.STALE, current_text=view.text, version=view.version), None
        if isinstance(op, Edit):
            if not isinstance(op.anchor, TextAnchor):
                raise NotImplementedError("FakeBuffer.apply: Edit supports TextAnchor only")
            count = view.text.count(op.anchor.old)
            if count == 0:
                return WriteResult.fail(BufferErrorCode.NOT_FOUND, region=view.id), None
            if count > 1 and op.anchor.occurrence is None:
                return WriteResult.fail(BufferErrorCode.AMBIGUOUS, count=count), None
            k, start = op.anchor.occurrence or 1, -1
            for _ in range(k):
                start = view.text.find(op.anchor.old, start + 1)
                if start < 0:
                    return WriteResult.fail(BufferErrorCode.NOT_FOUND, region=view.id), None
            new_view = view.text[:start] + op.new_text + view.text[start + len(op.anchor.old) :]
        else:
            new_view = "" if isinstance(op, DeleteRegion) else op.new_text
        return self._splice(view, new_view, op, owner)

    def _splice(self, view: RegionView, new_view: str, op: object, owner: Owner) -> tuple[WriteResult, ChangeEvent]:
        path = view.id.partition(SEP)[0]
        if not getattr(op, "allow_invalid", True) and _is_py(path) and new_view:
            problem = segment_py.validate(new_view)
            if problem is not None:
                return WriteResult.fail(BufferErrorCode.SYNTAX, **problem.detail()), None  # type: ignore[return-value]
        old_bytes = self._bytes[path]
        decoded = textcodec.decode_bytes(old_bytes, python=_is_py(path))
        cuts = {region_id(path, *c.key): c for c in _cuts(path, decoded.text)[0]}
        cut = cuts[view.id]
        if len(cut.spans) != 1:
            raise NotImplementedError("FakeBuffer.apply: chunked regions; use set_text")
        a, b = cut.spans[0]
        new_lines: list[str] = []
        if new_view:
            stored = textcodec.lines_from_view(new_view, python=_is_py(path))
            new_lines = textcodec.restore_lines(stored, cut.prefix)
        lines = list(decoded.lines)
        eols = decoded.eol.eols(len(lines))
        dom = decoded.eol.dominant
        new_eols = [dom] * len(new_lines)
        if b == len(lines) and new_lines and eols and eols[-1] == "":
            new_eols[-1] = ""
        lines[a:b], eols[a:b] = new_lines, new_eols
        text = textcodec.assemble(lines, eols)
        before = decoded.text
        before_regions = set(cuts)
        v = self.set_bytes(path, textcodec.encode_text(text, decoded.encoding, decoded.bom), flushed=False)
        after = {region_id(path, *c.key) for c in _cuts(path, text)[0]}
        from scigent.workspace.buffer.reconcile import changed_regions

        changed = changed_regions(path, before, text)
        snap = self.snapshot(path)
        assert isinstance(snap, FileSnapshot)
        changes = tuple(
            RegionChange(
                rid,
                self._uids.get(path, {}).get(rid, 0),
                "added" if rid not in before_regions else "removed" if rid not in after else "modified",
                None if rid not in after else (snap.region(rid).text if snap.region(rid) else None),
            )
            for rid in changed
        )
        self.ops.append((owner, op))
        versions = {rid: self._region_versions.get(rid, 1) for rid in changed if rid in after}
        result = WriteResult(True, BufferErrorCode.OK, changed=changed, file_version=v, region_versions=versions)
        return result, ChangeEvent(path, v, changes, "op")


class DiskTextSource:
    """Reads the disk on every call; ``version`` bumps whenever ``(mtime_ns, size, bytes)`` move."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, tuple[bytes, int]] = {}

    def _read(self, path: str) -> tuple[bytes, int] | None:
        try:
            data = Path(path).read_bytes()
        except OSError:
            return None
        with self._lock:
            prev = self._seen.get(path)
            if prev is None or prev[0] != data:
                prev = self._seen[path] = (data, (prev[1] + 1) if prev else 1)
            return prev

    def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
        path = _norm(path)
        got = self._read(path)
        if got is None:
            return Unbufferable(path, "missing")
        return build_snapshot(path, got[0], got[1])

    def version(self, path: str) -> int | None:
        got = self._read(_norm(path))
        return None if got is None else got[1]


# --------------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def mini_repo_path() -> Path:
    """The checked-in fixture repository. Read-only: copy it (``mini_repo``) before writing."""
    return MINI_REPO


@pytest.fixture
def mini_repo(tmp_path: Path) -> Path:
    """A writable byte-exact copy of ``mini_repo`` under ``tmp_path``."""
    dst = tmp_path / "mini_repo"
    shutil.copytree(MINI_REPO, dst, ignore=shutil.ignore_patterns("__pycache__", ".*"))
    return dst


@pytest.fixture
def make_text_source() -> Callable[..., FakeTextSource]:
    """``make_text_source(root=MINI_REPO)`` or ``make_text_source(files={path: bytes})``."""

    def make(root: str | os.PathLike[str] | None = MINI_REPO, files: dict[str, bytes] | None = None):
        return FakeTextSource(files) if files is not None else FakeTextSource.from_dir(root or MINI_REPO)

    return make


@pytest.fixture
def make_fake_buffer() -> Callable[..., FakeBuffer]:
    def make(root: str | os.PathLike[str] | None = MINI_REPO, files: dict[str, bytes] | None = None):
        return FakeBuffer(files) if files is not None else FakeBuffer(repo_files(root or MINI_REPO))

    return make


@pytest.fixture
def text_source(make_text_source) -> FakeTextSource:
    return make_text_source()


@pytest.fixture
def fake_buffer(make_fake_buffer) -> FakeBuffer:
    return make_fake_buffer()


@pytest.fixture
def disk_source() -> DiskTextSource:
    return DiskTextSource()
