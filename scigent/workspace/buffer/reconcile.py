"""External-modification reconciliation and the three-way region merge (plan 02 3.9, BUF7).

A file changed outside the buffer (an editor, git, ``sed -i``, another persona's builtin
``Write``) is detected by a stat compare against the recorded :class:`DiskFingerprint` (before a
flush, on read, after bash / unbuffered tools) and reconciled under the store's file mutex:

=================  ==========================================================================
buffer state       action
=================  ==========================================================================
clean              **reload** from disk (the store re-segments and keeps uids by name)
dirty              **three-way merge by region**: base = last flushed text, ours = buffer,
                   theirs = disk. One-sided changes take that side; a region changed on both
                   sides goes to **theirs** (owner decision Q8: disk wins) and the buffered text
                   is returned to its writer as a :class:`LostEdit` (``LOST_TO_EXTERNAL``)
deleted on disk    **gone**: the store drops the buffer and fails leases with ``FILE_GONE``
undecodable / big  **unbufferable**: dropped like a deletion
=================  ==========================================================================

The merge is region-granular and parser-free: regions come from the buffer's own segmenters
(``segment_py`` for Python, ``segment_text.segmenter_for`` otherwise), matched by id (qualname and
ordinal). Ours-only edits are spliced into theirs where the region's chunk layout is the same on
both sides. Anything the splice cannot express exactly (a region added or removed on our side, a
chunk-count change) falls back to "disk wins" for the whole file, with every buffered change
returned as lost. The result is checked against the invariant "each region is exactly ours or
exactly theirs" and falls back the same way if it is not, so a merge can never invent text.

The store (BUF6) implements :class:`ReconcileTarget`; the registry (BUF8) wires
:class:`FlushSide`, the :class:`~scigent.workspace.buffer.types.BufferFlushSide` the devd writer
pool and ledger call.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from scigent.workspace.buffer import segment_py, segment_text, textcodec
from scigent.workspace.buffer.flush import Flusher, path_key, read_fingerprinted, stat_matches
from scigent.workspace.buffer.types import (
    BufferLimits,
    DiskFingerprint,
    FlushOutcome,
    LostEdit,
    ReconcileReport,
    RegionId,
    Segment,
    region_id,
)
from scigent.workspace.interfaces import Owner

__all__ = [
    "PY_SUFFIXES",
    "FlushSide",
    "MergeResult",
    "ReconcileState",
    "ReconcileTarget",
    "Reconciler",
    "changed_regions",
    "is_under",
    "region_texts",
    "three_way_merge",
]

logger = logging.getLogger(__name__)

PY_SUFFIXES = frozenset({".py", ".pyi"})
_MAX_ATTEMPTS = 3  # re-read and retry when the buffer moves under a reconciliation


def _is_py(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in PY_SUFFIXES


# --------------------------------------------------------------------------------------------
# Region cut (normalized over both segmenter shapes)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Region:
    segments: tuple[Segment, ...]
    spans: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class _Cut:
    lines: tuple[str, ...]  # physical lines, each with its EOL
    regions: dict[str, _Region]  # rendered segment path -> region; text-bearing regions only

    def text(self, key: str) -> str | None:
        r = self.regions.get(key)
        if r is None:
            return None
        return "".join("".join(self.lines[a:b]) for a, b in r.spans)

    def chunks(self, key: str) -> list[str]:
        r = self.regions[key]
        return ["".join(self.lines[a:b]) for a, b in r.spans]


def _key(segments: Sequence[Segment]) -> str:
    return "::".join(s.render() for s in segments)


def _cut(path: str, text: str) -> _Cut:
    lines = tuple(c + e for c, e in textcodec.split_lines(text))
    regions: dict[str, _Region] = {}
    if _is_py(path):
        for r in segment_py.segment(text).regions:
            if r.spans:
                regions[_key(r.key)] = _Region(r.key, r.spans)
    else:
        for n in segment_text.segmenter_for(path).segment(text).regions:
            if n.spans:
                regions[_key(n.segments)] = _Region(n.segments, n.spans)
    return _Cut(lines, regions)


def region_texts(path: str, text: str) -> dict[str, str]:
    """``{rendered segment path: owned text}`` for every text-bearing region of ``text``."""
    cut = _cut(path, text)
    return {k: cut.text(k) or "" for k in cut.regions}


def _rid(path: str, cut: _Cut | None, key: str, fallback: _Cut | None = None) -> RegionId:
    for c in (cut, fallback):
        if c is not None and key in c.regions:
            return region_id(path, *c.regions[key].segments)
    return region_id(path, *key.split("::"))


def changed_regions(path: str, before: str, after: str) -> tuple[RegionId, ...]:
    """Ids of regions whose text differs between two versions (added and removed included)."""
    if before == after:
        return ()
    a, b = _cut(path, before), _cut(path, after)
    keys = list(dict.fromkeys([*a.regions, *b.regions]))
    return tuple(_rid(path, b, k, a) for k in keys if a.text(k) != b.text(k))


# --------------------------------------------------------------------------------------------
# Three-way merge
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MergeResult:
    """``text`` is the merged file. ``lost`` maps each region id whose buffered change did not
    survive to its buffered text (``""`` when our change was a deletion). ``fallback`` is True
    when the whole file went to theirs because the splice could not be expressed exactly."""

    text: str
    lost: dict[RegionId, str]
    took_ours: tuple[RegionId, ...] = ()
    fallback: bool = False


def _dominant_eol(lines: Sequence[str]) -> str:
    for line in lines:
        for eol in textcodec.EOLS:
            if line.endswith(eol):
                return eol
    return textcodec.DEFAULT_EOL


def _ends_with_eol(s: str) -> bool:
    return s.endswith(("\n", "\r"))


def _splice(theirs: _Cut, ours: _Cut, keys: Iterable[str]) -> str | None:
    """Replace each key's chunks in theirs with ours' chunks; ``None`` if layouts differ."""
    edits: list[tuple[int, int, str]] = []
    for k in keys:
        t, o = theirs.regions.get(k), ours.regions.get(k)
        if t is None or o is None or len(t.spans) != len(o.spans):
            return None
        edits.extend((a, b, chunk) for (a, b), chunk in zip(t.spans, ours.chunks(k), strict=True))
    edits.sort()
    eol = _dominant_eol(theirs.lines)
    out: list[str] = []
    pos = 0
    for a, b, chunk in edits:
        if a < pos:
            return None  # overlapping spans: not expressible
        out.extend(theirs.lines[pos:a])
        if chunk and b < len(theirs.lines) and not _ends_with_eol(chunk):
            chunk += eol  # a chunk that ended the file in ours no longer does
        out.append(chunk)
        pos = b
    out.extend(theirs.lines[pos:])
    return "".join(out)


def three_way_merge(path: str, base: str, ours: str, theirs: str) -> MergeResult:
    """Merge region by region; on a both-sides conflict theirs (disk) wins. Never raises."""
    if ours == base or ours == theirs:
        return MergeResult(theirs, {})
    if theirs == base:
        return MergeResult(ours, {})
    b, o, t = _cut(path, base), _cut(path, ours), _cut(path, theirs)
    keys = list(dict.fromkeys([*b.regions, *o.regions, *t.regions]))
    ours_changed = [k for k in keys if o.text(k) != b.text(k)]
    take = [k for k in ours_changed if t.text(k) == b.text(k)]  # ours-only changes
    merged = _splice(t, o, take) if take else theirs
    fallback = False
    if merged is not None and take:
        m = _cut(path, merged)
        exact = all(m.text(k) == (o.text(k) if k in take else t.text(k)) for k in keys)
        if not exact or set(m.regions) != set(t.regions):
            merged = None
    if merged is None:
        merged, take, fallback = theirs, [], True
    m = _cut(path, merged)
    lost = {_rid(path, o, k, b): o.text(k) or "" for k in ours_changed if m.text(k) != o.text(k)}
    return MergeResult(merged, lost, tuple(_rid(path, o, k) for k in take), fallback)


# --------------------------------------------------------------------------------------------
# Reconciliation against a store-provided target
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReconcileState:
    """A consistent read of one buffered file, taken under its mutex."""

    path: str
    file_version: int
    dirty: bool
    base_text: str  # last flushed or loaded text (merge base)
    ours_text: str  # current buffer text
    stamp: DiskFingerprint | None


DropReason = Literal["gone", "unbufferable"]


@runtime_checkable
class ReconcileTarget(Protocol):
    """The store's (BUF6) per-file reconciliation seam. ``apply_*`` take the file mutex and
    return False (changing nothing) when ``file_version`` is no longer ``expect_version``."""

    @property
    def path(self) -> str: ...

    def reconcile_state(self) -> ReconcileState: ...

    def last_writer(self, rid: RegionId) -> Owner | None:
        """Owner of the newest unflushed op on ``rid`` (for ``LostEdit.owner``)."""
        ...

    def apply_stamp(self, *, expect_version: int, fingerprint: DiskFingerprint) -> bool:
        """Disk bytes unchanged (a touch): adopt the new fingerprint only."""
        ...

    def apply_reload(
        self,
        *,
        expect_version: int,
        decoded: textcodec.DecodedFile,
        fingerprint: DiskFingerprint,
        changed: tuple[RegionId, ...],
    ) -> bool:
        """Clean buffer: replace content with disk; keep uids by name; bump changed regions."""
        ...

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
        """Dirty buffer: content becomes ``merged_text`` with disk (``decoded``) as the new merge
        base and CAS stamp; record ``lost`` for the owners' next results; enqueue a flush when
        ``merged_text`` differs from disk."""
        ...

    def drop(self, *, reason: DropReason, detail: str) -> None:
        """Remove the buffer; outstanding leases fail with ``FILE_GONE`` / ``UNBUFFERABLE``."""
        ...


def is_under(path: str, scope: str) -> bool:
    """``path`` equals ``scope`` or lies below it (``normcase(realpath)`` comparison)."""
    p, s = path_key(path), path_key(scope)
    return p == s or p.startswith(s.rstrip(os.sep) + os.sep)


class Reconciler:
    """``reconcile_external`` over resident targets, plus the throttled on-read ``check``."""

    def __init__(
        self,
        targets: Callable[[str], ReconcileTarget | None],
        resident: Callable[[], Iterable[str]],
        *,
        limits: BufferLimits | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._targets = targets
        self._resident = resident
        self._limits = limits or BufferLimits()
        self._clock = clock
        self._lock = threading.Lock()
        self._last_check: dict[str, float] = {}
        self._forced: set[str] = set()

    def reconcile_external(self, paths: Iterable[str] | None) -> list[ReconcileReport]:
        """Reconcile ``paths`` (``None`` = every resident file). Non-resident paths are skipped;
        only reports with an action other than ``unchanged`` are returned. Never raises."""
        todo = list(self._resident()) if paths is None else list(paths)
        reports: list[ReconcileReport] = []
        for p in dict.fromkeys(todo):
            target = self._targets(p)
            if target is None:
                continue
            try:
                rep = self.reconcile_one(target)
            except Exception:  # noqa: BLE001 - one bad file never stops a sweep
                logger.exception("workspace.buffer: reconcile failed for %s", p)
                continue
            if rep.action != "unchanged":
                reports.append(rep)
        return reports

    def sweep(self, scope: str | None) -> list[ReconcileReport]:
        """``sweep_external(scope)``: every resident file under ``scope`` (``None`` = all)."""
        if scope is None:
            return self.reconcile_external(None)
        return self.reconcile_external([p for p in self._resident() if is_under(p, scope)])

    def notify(self, paths: Iterable[str]) -> None:
        """``notify_external``: force the next :meth:`check` of these paths past the throttle."""
        with self._lock:
            self._forced.update(path_key(p) for p in paths)

    def check(self, path: str) -> ReconcileReport | None:
        """On-read stat compare, at most once per ``stat_throttle_s`` per file unless notified."""
        key, now = path_key(path), self._clock()
        with self._lock:
            forced = key in self._forced
            last = self._last_check.get(key)
            if not forced and last is not None and now - last < self._limits.stat_throttle_s:
                return None
            self._forced.discard(key)
            self._last_check[key] = now
        reps = self.reconcile_external([path])
        return reps[0] if reps else None

    def reconcile_one(self, target: ReconcileTarget) -> ReconcileReport:
        path = target.path
        for _ in range(_MAX_ATTEMPTS):
            st = target.reconcile_state()
            try:
                if st.stamp is not None and stat_matches(st.stamp, os.stat(path)):
                    return ReconcileReport(path, "unchanged")  # the cheap common case: no read
            except (FileNotFoundError, NotADirectoryError):
                pass
            got = read_fingerprinted(path, max_bytes=self._limits.max_file_bytes)
            if got is None:
                target.drop(reason="gone", detail="deleted on disk")
                return ReconcileReport(path, "gone")
            fp, data = got
            if st.stamp is not None and fp.digest and fp.digest == st.stamp.digest:
                if target.apply_stamp(expect_version=st.file_version, fingerprint=fp):
                    return ReconcileReport(path, "unchanged")  # a touch: bytes are the same
                continue
            if data is None:
                target.drop(reason="unbufferable", detail="too_large")
                return ReconcileReport(path, "unbufferable")
            why = segment_text.classify(path, data, limits=self._limits)
            if why is not None:
                target.drop(reason="unbufferable", detail=why.reason)
                return ReconcileReport(path, "unbufferable")
            try:
                decoded = textcodec.decode_bytes(data, python=_is_py(path), limits=self._limits)
            except textcodec.UnbufferableText as exc:
                target.drop(reason="unbufferable", detail=exc.reason)
                return ReconcileReport(path, "unbufferable")
            theirs = decoded.text
            if not st.dirty:
                changed = changed_regions(path, st.ours_text, theirs)
                if target.apply_reload(
                    expect_version=st.file_version, decoded=decoded, fingerprint=fp, changed=changed
                ):
                    return ReconcileReport(path, "reloaded", changed)
                continue
            m = three_way_merge(path, st.base_text, st.ours_text, theirs)
            lost = tuple(LostEdit(rid, target.last_writer(rid), text) for rid, text in m.lost.items())
            changed = changed_regions(path, st.ours_text, m.text)
            if target.apply_merge(
                expect_version=st.file_version, merged_text=m.text, decoded=decoded, fingerprint=fp,
                lost=lost, changed=changed,
            ):  # fmt: skip
                return ReconcileReport(path, "merged", changed, lost)
        logger.info("workspace.buffer: %s kept moving during reconcile; deferring", path)
        return ReconcileReport(path, "unchanged")


# --------------------------------------------------------------------------------------------
# The BufferFlushSide facade
# --------------------------------------------------------------------------------------------


class FlushSide:
    """:class:`~scigent.workspace.buffer.types.BufferFlushSide` over one flusher and one
    reconciler: a flush ``conflict`` resolved through :meth:`on_flush_result` reconciles that
    file; :meth:`pause_flush` holds flushes under a scope, then sweeps it."""

    def __init__(self, flusher: Flusher, reconciler: Reconciler) -> None:
        self.flusher = flusher
        self.reconciler = reconciler
        if flusher.conflict_handler is None:
            flusher.conflict_handler = lambda p: reconciler.reconcile_external([p])

    def flush_file(self, path: str) -> FlushOutcome:
        return self.flusher.flush_file(path)

    def disk_fingerprint(self, path: str) -> DiskFingerprint | None:
        return self.flusher.disk_fingerprint(path)

    def on_flush_result(self, path: str, seq: int, outcome: FlushOutcome) -> None:
        self.flusher.on_flush_result(path, seq, outcome)

    def reconcile_external(self, paths: Iterable[str] | None) -> list[ReconcileReport]:
        return self.reconciler.reconcile_external(paths)

    @contextlib.contextmanager
    def pause_flush(self, scope: str) -> Iterator[None]:
        with self.flusher.pause(scope):
            yield
        self.reconciler.sweep(scope)
