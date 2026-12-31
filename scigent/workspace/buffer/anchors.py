"""Anchors and edit logs for the region buffer (plan 02 section 3.5, build item BUF4).

Three anchor forms locate the lines an ``Edit`` rewrites (the pinned shapes live in ``types``):

* :class:`~scigent.workspace.buffer.types.TextAnchor` - a unique match of ``old`` inside one
  region's dedented text. It never goes stale: it matches, or fails ``NOT_FOUND`` /
  ``AMBIGUOUS{count}``. See :func:`resolve_text`.
* :class:`~scigent.workspace.buffer.types.LineAnchor` - region-relative 1-based inclusive lines as of
  region version ``at_version``. They are rebased to the current version through the region's
  :class:`EditLog`. See :func:`resolve_lines`.
* :class:`~scigent.workspace.buffer.types.FileLineAnchor` - file-absolute lines as of
  ``file_version``. They are rebased through the file-level log, then mapped to
  ``(region, region-relative lines)`` by line ownership. See :func:`resolve_file_lines`.

Structural :class:`~scigent.workspace.buffer.types.Position` anchors are by id and never move;
the store handles them directly.

**Edit logs.** An :class:`EditLog` is a bounded ring (default ``BufferLimits.edit_log_ring`` = 256)
of :class:`Splice` records. Coordinates are 0-based, half-open line indices: a splice replaced the
lines ``[start, end)`` of the previous version with ``new_len`` lines, producing ``version``. One
version may carry several splices (the file-level log records one per touched chunk); they apply in
order, each in the coordinates left by the previous one. A range ``[a, b)`` rebases across a splice
as follows (plan 02 3.5)::

    end <= a        the splice is wholly before the range: shift by new_len - (end - start)
    start >= b      the splice is wholly after the range: unchanged
    otherwise       the splice overlaps the range (or inserts strictly inside it): ANCHOR_CONFLICT

A pure insertion at ``a`` shifts the range; one at ``b`` (right after it) leaves it alone.

**Fallback.** When the anchor's version is older than the ring (or newer than the log, or the log
was reset by an external reload), or when ``expect`` does not match the rebased lines, the anchor
falls back to an ``expect`` content search: every window of the anchor's length whose
:func:`line_digest` starts with ``expect``. Exactly one hit resolves the anchor; none or several
give ``STALE{current_text}``. ``ANCHOR_CONFLICT`` is final: an overlapping rewrite is refused even
when ``expect`` is given.

Failures raise :class:`AnchorError`, whose ``code`` and ``detail`` satisfy
``types.REQUIRED_DETAIL`` so the store can turn them into ``WriteResult.fail(code, **detail)``.
The module is pure: no I/O and no locks (the caller holds the per-file mutex).
"""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from scigent.workspace.buffer.textcodec import split_lines
from scigent.workspace.buffer.types import (
    REQUIRED_DETAIL,
    BufferErrorCode,
    BufferLimits,
    FileLineAnchor,
    LineAnchor,
    RegionId,
    RegionView,
    TextAnchor,
)

__all__ = [
    "EXPECT_LEN",
    "MIN_EXPECT_LEN",
    "AnchorError",
    "EditLog",
    "FileResolved",
    "LinesResolved",
    "Span",
    "Splice",
    "TextResolved",
    "diff_splice",
    "expect_of",
    "line_digest",
    "matches_expect",
    "normalize_expect",
    "owned_spans_from_views",
    "rebase_range",
    "resolve_file_lines",
    "resolve_lines",
    "resolve_text",
    "search_expect",
    "text_lines",
]

Span = tuple[int, int]

EXPECT_LEN = 8  # hex digits readers attach to line anchors
MIN_EXPECT_LEN = 6  # shorter prefixes match too many windows to be a safety check
_HEX = frozenset("0123456789abcdef")

Via = Literal["direct", "rebased", "expect"]


# --------------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------------


class AnchorError(Exception):
    """An anchor that cannot be resolved. ``detail`` carries ``REQUIRED_DETAIL[code]``."""

    def __init__(self, code: BufferErrorCode | str, message: str = "", **detail: Any) -> None:
        self.code = BufferErrorCode(code)
        missing = REQUIRED_DETAIL[self.code] - detail.keys()
        if missing:
            raise ValueError(f"{self.code} anchor error missing detail keys: {sorted(missing)}")
        self.detail = detail
        super().__init__(f"{self.code}: {message}" if message else str(self.code))


# --------------------------------------------------------------------------------------------
# Lines and digests
# --------------------------------------------------------------------------------------------


def text_lines(text: str) -> list[str]:
    """A region's dedented view text as lines (``\\r\\n``/``\\r``/``\\n`` only; ``""`` -> ``[]``)."""
    return [c for c, _ in split_lines(text)]


def line_digest(lines: Sequence[str]) -> str:
    """Full sha1 hex of ``lines`` joined with ``\\n`` (UTF-8, surrogates escaped)."""
    data = "\n".join(lines).encode("utf-8", "surrogatepass")
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def expect_of(lines: Sequence[str], a: int, b: int, length: int = EXPECT_LEN) -> str:
    """The ``expect`` value a reader attaches to 1-based inclusive lines ``[a, b]``."""
    if a < 1 or b < a or b > len(lines):
        raise ValueError(f"lines [{a}, {b}] outside 1..{len(lines)}")
    return line_digest(lines[a - 1 : b])[:length]


def normalize_expect(expect: str) -> str:
    """Lower-case hex prefix of ``MIN_EXPECT_LEN``..40 digits, else ``ValueError``."""
    e = expect.strip().lower()
    if not (MIN_EXPECT_LEN <= len(e) <= 40) or not set(e) <= _HEX:
        raise ValueError(f"expect must be {MIN_EXPECT_LEN}-40 hex digits of a sha1: {expect!r}")
    return e


def matches_expect(lines: Sequence[str], expect: str) -> bool:
    return line_digest(lines).startswith(normalize_expect(expect))


def search_expect(lines: Sequence[str], length: int, expect: str) -> list[int]:
    """0-based start indices of every ``length``-line window whose digest starts with ``expect``."""
    e = normalize_expect(expect)
    if length < 1:
        return []
    return [i for i in range(len(lines) - length + 1) if line_digest(lines[i : i + length]).startswith(e)]


# --------------------------------------------------------------------------------------------
# Splices and the edit log
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Splice:
    """Lines ``[start, end)`` of the previous version became ``new_len`` lines at ``version``."""

    version: int
    start: int
    end: int
    new_len: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start or self.new_len < 0:
            raise ValueError(f"bad splice: {self!r}")

    @property
    def delta(self) -> int:
        return self.new_len - (self.end - self.start)

    def as_detail(self) -> dict[str, int]:
        """The ``splice`` detail of ``ANCHOR_CONFLICT`` (0-based, half-open)."""
        return {"version": self.version, "start": self.start, "end": self.end, "new_len": self.new_len}


def diff_splice(old: Sequence[str], new: Sequence[str]) -> tuple[int, int, int] | None:
    """The minimal single splice ``(start, end, new_len)`` turning ``old`` into ``new``, found by
    trimming the common leading and trailing lines; ``None`` when they are equal.

    Stores use it to log any region rewrite (an edit, a whole-region replace, a ``write_file``
    diff) so that line anchors outside the changed lines keep working."""
    n_old, n_new = len(old), len(new)
    p = 0
    lim = min(n_old, n_new)
    while p < lim and old[p] == new[p]:
        p += 1
    if p == n_old == n_new:
        return None
    s = 0
    lim -= p
    while s < lim and old[n_old - 1 - s] == new[n_new - 1 - s]:
        s += 1
    return p, n_old - s, n_new - s - p


class EditLog:
    """Ring of the last ``capacity`` splices of one region (or one file, for form-3 anchors).

    ``version`` is the current version; ``floor`` the oldest version anchors can be rebased from.
    Not thread-safe: the store mutates it under the per-file mutex."""

    __slots__ = ("_floor", "_ring", "_version", "capacity")

    def __init__(self, version: int = 0, capacity: int | None = None) -> None:
        cap = BufferLimits().edit_log_ring if capacity is None else capacity
        if cap < 1:
            raise ValueError("edit log capacity must be >= 1")
        self.capacity = cap
        self._ring: deque[Splice] = deque()
        self._version = version
        self._floor = version

    @property
    def version(self) -> int:
        return self._version

    @property
    def floor(self) -> int:
        return self._floor

    def __len__(self) -> int:
        return len(self._ring)

    def splices(self) -> tuple[Splice, ...]:
        return tuple(self._ring)

    def record(self, start: int, end: int, new_len: int, *, version: int | None = None) -> Splice | None:
        """Log one splice. ``version`` defaults to ``self.version + 1``. Passing the current
        version adds another part to the latest version (only right after a splice of it).
        A no-op splice (``start == end`` and ``new_len == 0``) only advances the version."""
        v = self._version + 1 if version is None else version
        if v < self._version:
            raise ValueError(f"version {v} is older than the log's {self._version}")
        if v == self._version and not (self._ring and self._ring[-1].version == v):
            raise ValueError(f"version {v} already closed; splices need a new version")
        splice = Splice(v, start, end, new_len)
        self._version = v
        if start == end and new_len == 0:
            return None
        if len(self._ring) == self.capacity:
            evicted = self._ring.popleft()
            self._floor = max(self._floor, evicted.version)
        self._ring.append(splice)
        return splice

    def record_diff(self, old: Sequence[str], new: Sequence[str], *, version: int | None = None) -> Splice | None:
        """Log the :func:`diff_splice` of a rewrite (advancing the version even when equal)."""
        d = diff_splice(old, new)
        if d is None:
            return self.record(0, 0, 0, version=version)
        return self.record(*d, version=version)

    def advance(self, version: int | None = None) -> None:
        """A version bump with no line movement (for example a rename)."""
        v = self._version + 1 if version is None else version
        if v <= self._version:
            raise ValueError(f"advance needs a newer version than {self._version}: {v}")
        self._version = v

    def reset(self, version: int) -> None:
        """Forget all history (external reload): line anchors older than ``version`` go STALE."""
        if version < self._version:
            raise ValueError(f"reset to {version} would move the log back from {self._version}")
        self._ring.clear()
        self._version = version
        self._floor = version

    def since(self, version: int) -> tuple[Splice, ...] | None:
        """Splices after ``version``, in order; ``None`` when ``version`` is outside
        ``[floor, version]`` (too old for the ring, reset away, or from the future)."""
        if version < self._floor or version > self._version:
            return None
        return tuple(s for s in self._ring if s.version > version)


def rebase_range(span: Span, splices: Iterable[Splice]) -> Span:
    """Rebase 0-based half-open ``[a, b)`` across ``splices`` (see the module docstring).
    Raises ``AnchorError(ANCHOR_CONFLICT)`` on the first overlapping splice."""
    a, b = span
    for s in splices:
        if s.end <= a:
            a += s.delta
            b += s.delta
        elif s.start >= b:
            continue
        else:
            raise AnchorError(
                BufferErrorCode.ANCHOR_CONFLICT,
                f"lines were rewritten at version {s.version}",
                splice=s.as_detail(),
                lines=[a + 1, b],
            )
    return a, b


# --------------------------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TextResolved:
    """A text anchor's match: character offsets into ``"\\n".join(lines)``, and the 0-based
    half-open line span ``[line_start, line_end)`` holding those characters."""

    start: int
    end: int
    line_start: int
    line_end: int


@dataclass(frozen=True, slots=True)
class LinesResolved:
    """A line anchor at the current version: 0-based half-open ``[start, end)``."""

    start: int
    end: int
    version: int
    via: Via

    @property
    def lines(self) -> tuple[int, int]:
        """1-based inclusive form."""
        return self.start + 1, self.end


@dataclass(frozen=True, slots=True)
class FileResolved:
    """A file line anchor mapped onto one region: region-relative ``[start, end)`` at the file's
    current version, plus the file-absolute span it came from."""

    region: RegionId
    start: int
    end: int
    file_start: int
    file_end: int
    file_version: int
    via: Via

    @property
    def lines(self) -> tuple[int, int]:
        return self.start + 1, self.end


def _occurrences(hay: str, needle: str) -> list[int]:
    out: list[int] = []
    i = hay.find(needle)
    while i != -1:
        out.append(i)
        i = hay.find(needle, i + 1)  # overlapping hits count: they make a match ambiguous too
    return out


def resolve_text(lines: Sequence[str], anchor: TextAnchor) -> TextResolved:
    """Find ``anchor.old`` in the region's dedented text. Without ``occurrence`` the match must be
    unique; with it, the ``occurrence``-th (1-based, overlapping) match is taken."""
    text = "\n".join(lines)
    old = "\n".join(c for c, _ in split_lines(anchor.old)) if "\r" in anchor.old else anchor.old
    hits = _occurrences(text, old) if old else []
    if not hits:
        raise AnchorError(BufferErrorCode.NOT_FOUND, "text anchor not found in region", count=0)
    if anchor.occurrence is None:
        if len(hits) > 1:
            lines_of = [text.count("\n", 0, h) + 1 for h in hits]
            raise AnchorError(
                BufferErrorCode.AMBIGUOUS, "text anchor matches more than once", count=len(hits), lines=lines_of
            )
        start = hits[0]
    else:
        if anchor.occurrence > len(hits):
            raise AnchorError(
                BufferErrorCode.NOT_FOUND,
                f"occurrence {anchor.occurrence} requested, {len(hits)} found",
                count=len(hits),
            )
        start = hits[anchor.occurrence - 1]
    end = start + len(old)
    line_start = text.count("\n", 0, start)
    line_end = line_start + old.count("\n") + 1
    return TextResolved(start, end, line_start, line_end)


def _stale(current_text: str, message: str, **detail: Any) -> AnchorError:
    return AnchorError(BufferErrorCode.STALE, message, current_text=current_text, **detail)


def _rebase_with_fallback(
    lines: Sequence[str], span: Span, at_version: int, expect: str | None, log: EditLog, what: str
) -> tuple[Span, Via]:
    """Shared core of forms 2 and 3. Returns the current span and how it was found."""
    current = "\n".join(lines)
    expect_n = normalize_expect(expect) if expect is not None else None
    length = span[1] - span[0]
    splices = log.since(at_version)
    reason: str
    if splices is not None:
        a, b = rebase_range(span, splices)  # ANCHOR_CONFLICT propagates: it is final
        via: Via = "rebased" if splices else "direct"
        if b > len(lines):
            if not splices and expect_n is None:
                raise AnchorError(
                    BufferErrorCode.NOT_FOUND,
                    f"{what} lines [{span[0] + 1}, {span[1]}] past the end ({len(lines)} lines)",
                    count=len(lines),
                )
            reason = "out_of_range"
        elif expect_n is None or line_digest(lines[a:b]).startswith(expect_n):
            return (a, b), via
        else:
            reason = "expect_mismatch"
    else:
        reason = "future_version" if at_version > log.version else "version_too_old"
    if expect_n is None:
        raise _stale(
            current,
            f"{what} version {at_version} cannot be rebased ({reason}); re-read and retry",
            reason=reason,
            version=log.version,
        )
    hits = search_expect(lines, length, expect_n)
    if len(hits) == 1:
        return (hits[0], hits[0] + length), "expect"
    raise _stale(
        current,
        f"{what} not found by expect ({reason}, {len(hits)} candidates); re-read and retry",
        reason=reason,
        candidates=len(hits),
        version=log.version,
    )


def resolve_lines(lines: Sequence[str], anchor: LineAnchor, log: EditLog) -> LinesResolved:
    """Rebase a region-relative line anchor to the region's current ``lines`` (form 2)."""
    a, b = anchor.lines
    (s, e), via = _rebase_with_fallback(lines, (a - 1, b), anchor.at_version, anchor.expect, log, "region")
    return LinesResolved(s, e, log.version, via)


def owned_spans_from_views(views: Iterable[RegionView]) -> dict[RegionId, tuple[Span, ...]]:
    """Derive each text-bearing region's owned 0-based spans from snapshot views: a line belongs
    to the innermost (shortest) view span containing it. Class lock nodes own nothing. Stores
    that keep segmenter spans should pass those to :func:`resolve_file_lines` instead."""
    vs = [v for v in views if v.kind != "class" and v.end_line >= v.start_line >= 1]
    if not vs:
        return {}
    n = max(v.end_line for v in vs)
    owner: list[int] = [-1] * n
    width: list[int] = [n + 1] * n
    for idx, v in enumerate(vs):
        w = v.end_line - v.start_line
        for line in range(v.start_line - 1, v.end_line):
            if w < width[line]:
                width[line] = w
                owner[line] = idx
    spans: dict[RegionId, list[Span]] = {}
    for line, idx in enumerate(owner):
        if idx < 0:
            continue
        lst = spans.setdefault(vs[idx].id, [])
        if lst and lst[-1][1] == line:
            lst[-1] = (lst[-1][0], line + 1)
        else:
            lst.append((line, line + 1))
    return {rid: tuple(s) for rid, s in spans.items()}


def _owned_before(spans: Sequence[Span], line: int) -> int:
    """How many of ``spans``' lines lie before file line ``line``."""
    return sum(max(0, min(hi, line) - lo) for lo, hi in spans if lo < line)


def _map_to_region(owners: Mapping[RegionId, Sequence[Span]], a: int, b: int) -> tuple[RegionId, int, int]:
    for rid, spans in owners.items():
        if any(lo <= a < hi for lo, hi in spans):
            rel = _owned_before(spans, a)
            if _owned_before(spans, b) - rel != b - a:
                spanned = sorted({r for r, sp in owners.items() if any(lo < b and hi > a for lo, hi in sp)})
                raise AnchorError(
                    BufferErrorCode.NOT_FOUND,
                    f"file lines [{a + 1}, {b}] span more than one region",
                    reason="spans_regions",
                    regions=spanned,
                )
            return rid, rel, rel + (b - a)
    raise AnchorError(BufferErrorCode.NOT_FOUND, f"file line {a + 1} is owned by no region", reason="unowned")


def resolve_file_lines(
    file_lines: Sequence[str],
    anchor: FileLineAnchor,
    file_log: EditLog,
    owners: Mapping[RegionId, Sequence[Span]],
) -> FileResolved:
    """Form 3: rebase file-absolute lines through ``file_log`` to the file's current
    ``file_lines``, then map them to ``(region, region-relative lines)`` using ``owners``
    (each region's owned 0-based spans, in file order, at the current version). Lines that cross
    a region boundary fail ``NOT_FOUND`` with ``reason="spans_regions"`` and the ``regions``."""
    a, b = anchor.lines
    (s, e), via = _rebase_with_fallback(file_lines, (a - 1, b), anchor.file_version, anchor.expect, file_log, "file")
    rid, rs, re_ = _map_to_region(owners, s, e)
    return FileResolved(rid, rs, re_, s, e, file_log.version, via)
