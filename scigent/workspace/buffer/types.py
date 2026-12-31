"""Pinned types and protocols for the region buffer (plan 02 section 3.14, id grammar per plan 3.0).

This module is the contract between the buffer implementation (textcodec, segmenters, anchors,
locks, store, flush, reconcile, registry) and its consumers (devd writer/reader handlers, graph,
file tools, the runtime benchmark). It holds data shapes, stable error codes, default limits, the
lock compatibility matrix and the absolute region-id helpers. It has no I/O and no behaviour
beyond validation.

Region ids, absolute form (the buffer's key; the graph's root-relative canonical form and the
caller-relative rendering live in ``scigent.workspace.buffer.ids``)::

    <abs path>::@global                 the file's module-level region
    <abs path>::f                       a top-level def
    <abs path>::C                       a class (lock node; its text lives in its shell and children)
    <abs path>::C::@shell               class header, docstring and non-method body
    <abs path>::C::m                    a method
    <abs path>::C::prop#2               second same-named def in one scope (first has no suffix)
    <abs path>::C::Inner::m             nested class method

The path part uses forward slashes. ``::`` separates segments; ``@global`` and ``@shell`` are
reserved and cannot collide with identifiers.
"""

from __future__ import annotations

import functools
import ntpath
import posixpath
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, NamedTuple, NewType, Protocol, runtime_checkable

from scigent.workspace import errors as _errors
from scigent.workspace.interfaces import FlushTicket, Owner

__all__ = [
    "GLOBAL_SEGMENT",
    "LOCK_COMPAT",
    "REQUIRED_DETAIL",
    "SEP",
    "SHELL_SEGMENT",
    "Anchor",
    "BufferErrorCode",
    "BufferFlushSide",
    "BufferLimits",
    "BufferRefError",
    "BufferRegistry",
    "ChangeCause",
    "ChangeEvent",
    "CreateFile",
    "DeleteRegion",
    "DiskFingerprint",
    "Edit",
    "EditGlobal",
    "EditShell",
    "FileBuffer",
    "FileLineAnchor",
    "FileSnapshot",
    "FlushOutcome",
    "FlushStatus",
    "FlushTicket",
    "InsertRegion",
    "LeaseHolder",
    "LeaseMode",
    "LeaseResult",
    "LineAnchor",
    "LostEdit",
    "MoveRegion",
    "Position",
    "ReconcileAction",
    "ReconcileReport",
    "RegionChange",
    "RegionId",
    "RegionIdParts",
    "RegionKind",
    "RegionView",
    "RenameRegion",
    "ReplaceRegion",
    "Segment",
    "TextAnchor",
    "Unbufferable",
    "Unsubscribe",
    "WriteFile",
    "WriteOp",
    "WriteResult",
    "compatible",
    "format_region_id",
    "get_registry",
    "is_region_id",
    "parse_region_id",
    "region_id",
    "set_registry",
]

# --------------------------------------------------------------------------------------------
# Region ids (absolute form)
# --------------------------------------------------------------------------------------------

RegionId = NewType("RegionId", str)

SEP = "::"
GLOBAL_SEGMENT = "@global"
SHELL_SEGMENT = "@shell"
_RESERVED = frozenset({GLOBAL_SEGMENT, SHELL_SEGMENT})
# Segment names are Python identifiers, or (Markdown) heading slugs; these never appear in one.
_FORBIDDEN_IN_NAME = frozenset("#:<>/\\\n\r\t\x00")


@dataclass(frozen=True, slots=True)
class Segment:
    """One ``::`` segment: a name with an optional 1-based ordinal (``#k``, k >= 2)."""

    name: str
    ordinal: int = 1

    def __post_init__(self) -> None:
        if not self.name or self.name != self.name.strip() or not _FORBIDDEN_IN_NAME.isdisjoint(self.name):
            raise ValueError(f"bad segment name: {self.name!r}")
        if self.name.startswith("@") and self.name not in _RESERVED:
            raise ValueError(f"unknown reserved segment: {self.name!r}")
        if self.name in _RESERVED and self.ordinal != 1:
            raise ValueError(f"reserved segment takes no ordinal: {self.name!r}")
        if self.ordinal < 1:
            raise ValueError(f"ordinal must be >= 1: {self.ordinal}")

    def render(self) -> str:
        return self.name if self.ordinal == 1 else f"{self.name}#{self.ordinal}"


@dataclass(frozen=True, slots=True)
class RegionIdParts:
    """A parsed absolute region id."""

    path: str
    segments: tuple[Segment, ...]

    @property
    def is_global(self) -> bool:
        return len(self.segments) == 1 and self.segments[0].name == GLOBAL_SEGMENT

    @property
    def is_shell(self) -> bool:
        return self.segments[-1].name == SHELL_SEGMENT

    @property
    def container(self) -> RegionIdParts | None:
        """The enclosing class for a method, nested class or shell; ``None`` at top level."""
        if self.is_global or len(self.segments) == 1:
            return None
        return RegionIdParts(self.path, self.segments[:-1])

    @property
    def qualname(self) -> str:
        """Dotted qualname without ordinals or reserved segments (``C.m``); ``""`` for @global."""
        return ".".join(s.name for s in self.segments if s.name not in _RESERVED)

    def render(self) -> RegionId:
        return RegionId(self.path + SEP + SEP.join(s.render() for s in self.segments))


@functools.lru_cache(maxsize=4096)  # pure; every region id of a file repeats its path
def _norm_abs_path(path: str) -> str:
    if not path or SEP in path or any(c in path for c in ("\n", "\r", "\x00")):
        raise ValueError(f"bad region path: {path!r}")
    if not (posixpath.isabs(path) or ntpath.isabs(path)):
        raise ValueError(f"region path must be absolute: {path!r}")
    return path.replace("\\", "/")


def _parse_segment(raw: str) -> Segment:
    name, hash_, ordinal = raw.partition("#")
    if not hash_:
        return Segment(name)
    if not ordinal.isdigit() or ordinal.startswith("0"):
        raise ValueError(f"bad ordinal in segment: {raw!r}")
    k = int(ordinal)
    if k < 2:
        raise ValueError(f"ordinal #1 is spelled without a suffix: {raw!r}")
    return Segment(name, k)


def _check_structure(segments: tuple[Segment, ...]) -> None:
    if not segments:
        raise ValueError("region id needs at least one segment")
    names = [s.name for s in segments]
    if GLOBAL_SEGMENT in names and names != [GLOBAL_SEGMENT]:
        raise ValueError("@global must be the only segment")
    if SHELL_SEGMENT in names[:-1]:
        raise ValueError("@shell must be the last segment")
    if names[-1] == SHELL_SEGMENT and len(names) < 2:
        raise ValueError("@shell needs a class segment before it")


def region_id(path: str, *segments: str | Segment) -> RegionId:
    """Build an absolute region id; string segments may carry ``#k``."""
    segs = tuple(s if isinstance(s, Segment) else _parse_segment(s) for s in segments)
    _check_structure(segs)
    return RegionIdParts(_norm_abs_path(path), segs).render()


def parse_region_id(rid: str) -> RegionIdParts:
    """Parse an absolute region id; raises ``ValueError`` on anything outside the grammar."""
    path, sep, rest = rid.partition(SEP)
    if not sep:
        raise ValueError(f"not a region id (no '::'): {rid!r}")
    segs = tuple(_parse_segment(p) for p in rest.split(SEP))
    _check_structure(segs)
    return RegionIdParts(_norm_abs_path(path), segs)


def format_region_id(parts: RegionIdParts) -> RegionId:
    _check_structure(parts.segments)
    return RegionIdParts(_norm_abs_path(parts.path), parts.segments).render()


def is_region_id(rid: str) -> bool:
    try:
        parse_region_id(rid)
    except ValueError:
        return False
    return True


# --------------------------------------------------------------------------------------------
# Error codes
# --------------------------------------------------------------------------------------------


class BufferErrorCode(StrEnum):
    """Stable result codes; the strings are authored once in ``interfaces`` (K0) and reused here."""

    OK = "OK"
    SYNTAX = _errors.SYNTAX
    NOT_FOUND = _errors.NOT_FOUND
    AMBIGUOUS = _errors.AMBIGUOUS
    ANCHOR_CONFLICT = _errors.ANCHOR_CONFLICT
    STALE = _errors.STALE
    BUSY = _errors.BUSY
    NEEDS_LOCK = _errors.NEEDS_LOCK
    RENAMED = _errors.RENAMED
    LOST_TO_EXTERNAL = _errors.LOST_TO_EXTERNAL
    FILE_GONE = _errors.FILE_GONE
    UNBUFFERABLE = _errors.UNBUFFERABLE
    FLUSH_FAILED = _errors.FLUSH_FAILED
    TIMEOUT = _errors.TIMEOUT


# Detail keys each failure code must carry (02 sections 3.4-3.10). Extra keys are allowed.
REQUIRED_DETAIL: Mapping[BufferErrorCode, frozenset[str]] = {
    BufferErrorCode.OK: frozenset(),
    BufferErrorCode.SYNTAX: frozenset({"line", "msg"}),
    BufferErrorCode.NOT_FOUND: frozenset(),
    BufferErrorCode.AMBIGUOUS: frozenset({"count"}),
    BufferErrorCode.ANCHOR_CONFLICT: frozenset({"splice"}),
    BufferErrorCode.STALE: frozenset({"current_text"}),
    BufferErrorCode.BUSY: frozenset({"holders", "held_since", "idle_for"}),
    BufferErrorCode.NEEDS_LOCK: frozenset({"shell", "holders"}),
    BufferErrorCode.RENAMED: frozenset({"new_id"}),
    BufferErrorCode.LOST_TO_EXTERNAL: frozenset({"region", "our_text"}),
    BufferErrorCode.FILE_GONE: frozenset({"path"}),
    BufferErrorCode.UNBUFFERABLE: frozenset({"path", "reason"}),
    BufferErrorCode.FLUSH_FAILED: frozenset({"path", "error"}),
    BufferErrorCode.TIMEOUT: frozenset({"paths"}),
}


def _check_detail(code: BufferErrorCode, detail: Mapping[str, Any]) -> None:
    missing = REQUIRED_DETAIL[code] - detail.keys()
    if missing:
        raise ValueError(f"{code} result missing detail keys: {sorted(missing)}")


class BufferRefError(LookupError):
    """Raised by ``resolve`` / ``snapshot`` / ``open`` when a ref cannot be served."""

    def __init__(self, code: BufferErrorCode | str, message: str = "", **detail: Any) -> None:
        self.code = BufferErrorCode(code)
        _check_detail(self.code, detail)
        self.detail = detail
        super().__init__(f"{self.code}: {message}" if message else str(self.code))


# --------------------------------------------------------------------------------------------
# Limits and defaults
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BufferLimits:
    """Defaults from plan 02 (sections 3.5-3.8, 3.11) and owner decision Q6."""

    idle_release_s: float = 20.0  # sticky lease idle release (Q6)
    lock_wait_s: float = 15.0  # wait-die: older requester's max wait
    hold_cap_s: float = 600.0  # hard cap per hold, renewed by activity
    edit_log_ring: int = 256  # per-region splice ring
    tombstone_ttl_s: float = 600.0  # renamed-id alias lifetime
    stat_throttle_s: float = 0.25  # on-read external stat compare
    max_file_bytes: int = 4 * 1024 * 1024  # larger files are unbufferable
    max_file_lines: int = 50_000
    max_files: int = 4_000  # LRU cap on resident files
    max_text_bytes: int = 256 * 1024 * 1024  # LRU cap on resident decoded text
    idle_evict_s: float = 1800.0  # clean, unleased files idle this long are evicted
    flush_retry_s: float = 2.0  # retry timer for a failed flush
    fsync: bool = False


# --------------------------------------------------------------------------------------------
# Locks
# --------------------------------------------------------------------------------------------

LeaseMode = Literal["IS", "IX", "S", "X"]

# held -> requested modes it tolerates (02 section 3.6 matrix).
LOCK_COMPAT: Mapping[str, frozenset[str]] = {
    "IS": frozenset({"IS", "IX", "S"}),
    "IX": frozenset({"IS", "IX"}),
    "S": frozenset({"IS", "S"}),
    "X": frozenset(),
}


def compatible(held: LeaseMode, requested: LeaseMode) -> bool:
    return requested in LOCK_COMPAT[held]


@dataclass(frozen=True, slots=True)
class LeaseHolder:
    owner: Owner
    node: RegionId
    mode: LeaseMode
    held_since: float
    idle_for: float


@dataclass(frozen=True, slots=True)
class LeaseResult:
    ok: bool
    code: BufferErrorCode
    granted: tuple[RegionId, ...] = ()
    holders: tuple[LeaseHolder, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------------------------
# Views and snapshots
# --------------------------------------------------------------------------------------------

# "section" is a Markdown heading region (02 section 3.11); the rest are Python (3.1).
RegionKind = Literal["global", "shell", "function", "class", "section"]


@dataclass(frozen=True, slots=True)
class RegionView:
    """One region as of a snapshot. ``text`` is dedented, trailing whitespace trimmed.

    ``start_line``/``end_line`` are 1-based, inclusive, file-absolute, computed at snapshot
    time. For chunked regions (``@global``, ``@shell``) they span the first to last owned line.
    A class region's ``text`` is empty; its text lives in its shell and children.
    """

    id: RegionId
    uid: int
    kind: RegionKind
    parent: RegionId | None
    version: int
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    """An immutable view of one buffered file. ``content`` is the full decoded text (with EOLs)."""

    path: str
    file_version: int
    flushed_version: int
    regions: tuple[RegionView, ...]
    content: str
    encoding: str = "utf-8"
    unparsed: bool = False

    def text(self) -> str:
        return self.content

    @property
    def dirty(self) -> bool:
        return self.file_version != self.flushed_version

    def region(self, rid: str) -> RegionView | None:
        for r in self.regions:
            if r.id == rid:
                return r
        return None


@dataclass(frozen=True, slots=True)
class Unbufferable:
    """``open`` result for files the buffer writes through (02 section 3.11)."""

    path: str
    reason: Literal["binary", "undecodable", "too_large", "notebook", "missing"]


@runtime_checkable
class FileBuffer(Protocol):
    @property
    def path(self) -> str: ...
    @property
    def file_version(self) -> int: ...
    @property
    def flushed_version(self) -> int: ...
    def snapshot(self) -> FileSnapshot: ...


# --------------------------------------------------------------------------------------------
# Anchors
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TextAnchor:
    """Unique match of ``old`` inside one region's dedented text (``occurrence`` is 1-based)."""

    old: str
    occurrence: int | None = None

    def __post_init__(self) -> None:
        if not self.old:
            raise ValueError("TextAnchor.old must be non-empty")
        if self.occurrence is not None and self.occurrence < 1:
            raise ValueError("TextAnchor.occurrence is 1-based")


def _check_lines(lines: tuple[int, int]) -> None:
    if len(lines) != 2 or lines[0] < 1 or lines[1] < lines[0]:
        raise ValueError(f"line range must be 1-based inclusive (a <= b): {lines!r}")


@dataclass(frozen=True, slots=True)
class LineAnchor:
    """Region-relative 1-based inclusive lines as of region ``at_version``."""

    lines: tuple[int, int]
    at_version: int
    expect: str | None = None  # sha1 hex prefix of those lines

    def __post_init__(self) -> None:
        _check_lines(self.lines)


@dataclass(frozen=True, slots=True)
class FileLineAnchor:
    """File-absolute 1-based inclusive lines as of ``file_version``."""

    path: str
    lines: tuple[int, int]
    file_version: int
    expect: str | None = None

    def __post_init__(self) -> None:
        _check_lines(self.lines)


@dataclass(frozen=True, slots=True)
class Position:
    """Structural insert position: ``start``/``end`` of a container, or ``before``/``after`` an id."""

    where: Literal["start", "end", "before", "after"]
    ref: RegionId | None = None

    def __post_init__(self) -> None:
        if self.where in ("before", "after") and not self.ref:
            raise ValueError(f"Position {self.where!r} needs a ref")
        if self.where in ("start", "end") and self.ref is not None:
            raise ValueError(f"Position {self.where!r} takes no ref")

    @classmethod
    def parse(cls, raw: str) -> Position:
        if raw in ("start", "end"):
            return cls(raw)  # type: ignore[arg-type]
        where, sep, ref = raw.partition(":")
        if sep and where in ("before", "after") and ref:
            return cls(where, RegionId(ref))  # type: ignore[arg-type]
        raise ValueError(f"bad position: {raw!r}")

    def render(self) -> str:
        return self.where if self.ref is None else f"{self.where}:{self.ref}"


Anchor = TextAnchor | LineAnchor | FileLineAnchor | Position


# --------------------------------------------------------------------------------------------
# Write ops (02 section 3.4)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Edit:
    region: RegionId
    anchor: TextAnchor | LineAnchor | FileLineAnchor
    new_text: str
    allow_invalid: bool = False


@dataclass(frozen=True, slots=True)
class ReplaceRegion:
    region: RegionId
    new_text: str
    base_version: int | None = None
    allow_invalid: bool = False


@dataclass(frozen=True, slots=True)
class InsertRegion:
    container: RegionId  # a class region, or the file's @global for top level
    position: Position
    text: str
    allow_invalid: bool = False


@dataclass(frozen=True, slots=True)
class DeleteRegion:
    region: RegionId


@dataclass(frozen=True, slots=True)
class RenameRegion:
    region: RegionId
    new_name: str


@dataclass(frozen=True, slots=True)
class MoveRegion:
    region: RegionId
    new_container: RegionId
    position: Position


@dataclass(frozen=True, slots=True)
class EditGlobal:
    path: str
    anchor: TextAnchor | LineAnchor | FileLineAnchor
    new_text: str
    allow_invalid: bool = False


@dataclass(frozen=True, slots=True)
class EditShell:
    class_region: RegionId
    anchor: TextAnchor | LineAnchor | FileLineAnchor
    new_text: str
    allow_invalid: bool = False


@dataclass(frozen=True, slots=True)
class WriteFile:
    """Whole-file text, diffed into per-region ops. ``base_versions`` gives the region versions
    the writer last read; a mismatch on a changed region is ``STALE`` unless ``force``."""

    path: str
    full_text: str
    base_versions: Mapping[RegionId, int] | None = None
    force: bool = False
    allow_invalid: bool = False


@dataclass(frozen=True, slots=True)
class CreateFile:
    path: str
    text: str
    allow_invalid: bool = False


WriteOp = (
    Edit
    | ReplaceRegion
    | InsertRegion
    | DeleteRegion
    | RenameRegion
    | MoveRegion
    | EditGlobal
    | EditShell
    | WriteFile
    | CreateFile
)


# --------------------------------------------------------------------------------------------
# Results, flush, events, reconcile
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WriteResult:
    """Returned at commit (before flush). Failures leave the buffer unchanged."""

    ok: bool
    code: BufferErrorCode
    changed: tuple[RegionId, ...] = ()
    file_version: int = 0
    flush_ticket: FlushTicket | None = None
    region_versions: Mapping[RegionId, int] = field(default_factory=dict)
    detail: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.ok != (self.code is BufferErrorCode.OK):
            raise ValueError(f"ok={self.ok} inconsistent with code {self.code}")
        _check_detail(self.code, self.detail)

    @classmethod
    def fail(cls, code: BufferErrorCode | str, **detail: Any) -> WriteResult:
        c = BufferErrorCode(code)
        if c is BufferErrorCode.OK:
            raise ValueError("fail() needs a failure code")
        return cls(ok=False, code=c, detail=detail)


class DiskFingerprint(NamedTuple):
    """CAS baseline (02 section 3.2 ``disk_stamp``); ``file_id`` is st_ino / file index, or 0."""

    mtime_ns: int
    size: int
    file_id: int
    digest: str  # hex digest of the bytes last read or written


FlushStatus = Literal["ok", "conflict", "failed", "skipped"]


@dataclass(frozen=True, slots=True)
class FlushOutcome:
    """Result of ``flush_file``. ``conflict`` = pre-stat CAS mismatch (nothing written);
    ``skipped`` = already flushed at this version; ``in_place`` = non-atomic fallback used."""

    path: str
    status: FlushStatus
    file_version: int
    fingerprint: DiskFingerprint | None = None
    error: str | None = None
    in_place: bool = False

    def __post_init__(self) -> None:
        if self.status == "failed" and not self.error:
            raise ValueError("failed FlushOutcome needs an error")


ChangeCause = Literal["op", "external", "reload"]


@dataclass(frozen=True, slots=True)
class RegionChange:
    id: RegionId
    uid: int
    change: Literal["added", "modified", "removed", "renamed"]
    new_text: str | None = None
    old_id: RegionId | None = None  # set for "renamed"


@dataclass(frozen=True, slots=True)
class ChangeEvent:
    path: str
    file_version: int
    changed: tuple[RegionChange, ...]
    cause: ChangeCause


@dataclass(frozen=True, slots=True)
class LostEdit:
    """A buffered change that lost a both-sides conflict to disk (Q8: disk wins)."""

    region: RegionId
    owner: Owner | None
    our_text: str


ReconcileAction = Literal["unchanged", "reloaded", "merged", "gone", "unbufferable"]


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    path: str
    action: ReconcileAction
    changed: tuple[RegionId, ...] = ()
    lost: tuple[LostEdit, ...] = ()


Unsubscribe = Callable[[], None]


# --------------------------------------------------------------------------------------------
# Protocols
# --------------------------------------------------------------------------------------------


@runtime_checkable
class BufferFlushSide(Protocol):
    """What the devd writer pool and ledger call (implemented by flush.py / reconcile.py)."""

    def flush_file(self, path: str) -> FlushOutcome: ...
    def disk_fingerprint(self, path: str) -> DiskFingerprint | None: ...
    def on_flush_result(self, path: str, seq: int, outcome: FlushOutcome) -> None: ...
    def reconcile_external(self, paths: Iterable[str] | None) -> list[ReconcileReport]: ...


@runtime_checkable
class BufferRegistry(BufferFlushSide, Protocol):
    """Process-global, thread-safe registry of file buffers. Paths are absolute; the buffer does
    no containment (authority checks happen before). The barrier is the devd ledger's
    ``fence()``, not a registry method (plan 3.0)."""

    def open(self, path: str) -> FileBuffer | Unbufferable: ...
    def snapshot(self, path: str) -> FileSnapshot: ...
    def resolve(self, ref: str) -> RegionView: ...  # region id, tombstone alias, or "path::qualname"
    def apply(self, op: WriteOp, owner: Owner) -> WriteResult: ...
    def write_batch(self, ops: Sequence[WriteOp], owner: Owner) -> WriteResult: ...
    def claim(
        self, ids: Iterable[RegionId], owner: Owner, mode: LeaseMode = "X", ttl_s: float | None = None
    ) -> LeaseResult: ...
    def hold(self, ids: Iterable[RegionId], owner: Owner, mode: LeaseMode = "X") -> LeaseResult: ...  # sticky (Q6)
    def holds(self, rid: RegionId, owner: Owner) -> bool: ...
    def release(self, ids: Iterable[RegionId], owner: Owner) -> None: ...
    def release_owner(self, owner: Owner) -> None: ...
    def notify_external(self, paths: Iterable[str]) -> None: ...
    def sweep_external(self, scope: str | None) -> list[ReconcileReport]: ...
    def pause_flush(self, scope: str) -> AbstractContextManager[None]: ...
    def subscribe(self, cb: Callable[[ChangeEvent], None]) -> Unsubscribe: ...


# --------------------------------------------------------------------------------------------
# Process singleton slot (the registry module installs the implementation)
# --------------------------------------------------------------------------------------------

_registry_lock = threading.Lock()
_registry: BufferRegistry | None = None


def set_registry(registry: BufferRegistry | None) -> BufferRegistry | None:
    """Install (or clear, with ``None``) the process registry; returns the previous one."""
    global _registry
    with _registry_lock:
        prev, _registry = _registry, registry
    return prev


def get_registry() -> BufferRegistry:
    with _registry_lock:
        reg = _registry
    if reg is None:
        raise LookupError("no buffer registry installed")
    return reg
