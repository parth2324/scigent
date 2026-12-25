"""General stubber — line- and markdown-aware one-level splitter (epic k / k2, SOFT-1719).

The fallback kind for arbitrary text (prose, logs, markdown — anything not JSON or code). It cuts on
**line boundaries**, and has these modes (tried in order, first that applies wins):

**Markdown mode** — when the text contains a heading line (``^[ \\t]*#{1,6}[ \\t]``) it treats the
document like code: the **heading outline is a literal skeleton and each section body elides into a
:class:`Hole`**. It splits at the *minimum* heading level present (if both ``#`` and ``##`` occur it
cuts at ``#``; the ``##`` subsections ride inside their ``#`` section's body and surface via
recursion). The parts are: an optional **preamble** (text before the first top-level heading), then
for each top-level section its **heading line kept literal** followed by its **body** (until the next
top-level heading). A preamble / body stays literal if it fits ``budget``, else it becomes one
:class:`Hole` of that exact span. Heading lines are ALWAYS literal — they are the skeleton the reader
scans before drilling into a section. Adjacent literals merge. If no body was large enough to elide
(all sections tiny), it falls through so it never emits a no-op split.

**List mode** (no top-level heading, but most non-blank lines are list items) — members are list
*items*: a top-level marker line (``^[ \\t]*([-*+]|\\d+[.)])[ \\t]+``) plus its following
continuation / nested lines up to the next top-level marker. Keep the **first-few + last-few items**
literal (markers visible) and merge the **MIDDLE items into ONE** :class:`Hole`. A kept-but-large
item becomes its own :class:`Hole`; small kept items stay literal.

**Table mode** (no heading / not list-dominant, but most non-blank lines are markdown table rows
containing ``|``) — members are *rows*: keep the **header row(s)** (the first 1-2 rows, including the
``|---|`` separator) and the **last-few data rows** literal, merging the **MIDDLE rows into ONE**
:class:`Hole`.

**Plain mode** (none of the above) — keep a literal ``head`` run + ``tail`` run of WHOLE lines within
the budget (head ≈ ``budget // 2``, tail ≈ the rest, rounded to line boundaries) and elide the middle
lines into ONE :class:`Hole`::

    (head_literal, Hole(middle), tail_literal)

A single line longer than the budget has no interior newline to round on, so it is windowed at
character width instead.

Every mode tiles ``text`` contiguously, so ``untile(split(text, budget)) == text`` byte-exact, and
every hole is a strict sub-span (never the whole text) so the driver's recursion terminates. Pure /
stateless / deterministic; never raises — degrades to a leaf. See the Stubber contract in
:mod:`scigent.tool_cache._base`.
"""

from __future__ import annotations

import re

from scigent.tool_cache._base import Hole, Part, register_stubber

# A heading line: optional leading spaces/tabs, 1-6 ``#``, then a space/tab (ATX headings). The
# capture group is the run of ``#`` so we can read the heading LEVEL from its length.
_HEADING_RE = re.compile(r"^[ \t]*(#{1,6})[ \t]")

# A list-item marker line: optional leading indent, then a bullet (``-`` / ``*`` / ``+``) or an
# ordered marker (digits followed by ``.`` or ``)``), then at least one space/tab before the content.
# The leading-indent capture lets us tell a TOP-LEVEL item from an indented (nested) sub-item.
_LIST_ITEM_RE = re.compile(r"^([ \t]*)([-*+]|\d+[.)])[ \t]+")

# A markdown table row: any line that contains a pipe. (We only enter table mode when MOST non-blank
# lines match, so a stray pipe in prose won't trip it.)
_TABLE_ROW_RE = re.compile(r"\|")


def _line_boundary_le(text: str, limit: int) -> int:
    """Largest index ``i`` such that ``i <= limit`` and ``text[:i]`` ends on a line boundary (after a
    ``\\n``), accumulating whole ``splitlines(keepends=True)`` slices. Returns the raw ``limit`` (a
    mid-line cut) when not even the first line fits, so the caller still makes progress on a giant
    line with no usable newline below ``limit``. Line-aware: keeps CRLF / trailing newlines attached
    to their line, so slicing at the returned index is always byte-exact."""
    pos = 0
    for line in text.splitlines(keepends=True):
        nxt = pos + len(line)
        if nxt > limit:
            break
        pos = nxt
    # ``pos`` is a clean line boundary <= limit. If no whole line fit, fall back to the raw char limit
    # (clamped into range) so a single over-long line is still windowed rather than kept whole.
    return pos if pos > 0 else min(max(limit, 0), len(text))


# The exact set of line boundaries ``str.splitlines`` recognizes: ``\r\n`` (one boundary) plus every
# single universal-newline char. A slice-start is 0 or the index just after such a sequence.
_UNIV_NL = re.compile("\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")


def _line_boundary_ge(text: str, limit: int) -> int:
    """Smallest index ``i`` such that ``i >= limit`` and ``text[i:]`` begins on a line boundary (the
    start of a ``splitlines(keepends=True)`` slice — after a newline sequence, or ``0``). Returns
    ``len(text)`` when no such boundary exists before EOF. Used to round the tail's start up to a line
    edge. (Finds the boundary near ``limit`` directly via the universal-newline regex — byte-identical
    to iterating ``splitlines`` from 0, but without materializing every leading line.)"""
    n = len(text)
    if limit <= 0:
        return 0
    if limit >= n:
        return n
    # A newline sequence ending at >= limit starts at >= limit-2 (the longest sequence, ``\r\n``, is 2
    # chars). Its end is a slice-start; the first one >= limit (scanning left-to-right) is the answer.
    pos = limit - 2 if limit >= 2 else 0
    while True:
        m = _UNIV_NL.search(text, pos)
        if m is None:
            return n  # no boundary before EOF -> EOF is the last slice-start
        if m.end() >= limit:
            return m.end()
        pos = m.end()


def _heading_line_end(text: str, start: int) -> int:
    """End offset of the heading line that begins at ``start`` — the index just past its newline
    SEQUENCE (or ``len(text)`` for a final heading with no trailing newline). Everything in
    ``text[start:end]`` is the literal heading line; the section body is whatever follows until the
    next top-level heading.

    Recognizes the FULL universal-newline set via :data:`_UNIV_NL` (``\\r\\n`` plus every single
    universal-newline char), NOT just ``\\n`` — because ``_markdown_split`` enumerates heading offsets
    with ``splitlines(keepends=True)``, which is universal-newline aware. Bounding a heading line with
    ``find("\\n")`` (LF only) let a heading terminated by ``\\r`` / U+2028 / U+2029 / VT / FF / … overshoot
    into the next section, duplicating bytes and breaking ``untile(split(t)) == t`` (LOSS-1)."""
    m = _UNIV_NL.search(text, start)
    return m.end() if m is not None else len(text)


def _merge_literals(parts: list[Part]) -> tuple[Part, ...]:
    """Coalesce runs of adjacent literal ``str`` parts into one, dropping empty literals. Holes pass
    through untouched and in order, so the merged parts still tile ``text`` byte-exact."""
    merged: list[Part] = []
    for part in parts:
        if isinstance(part, Hole):
            merged.append(part)
        elif part:  # non-empty literal
            if merged and isinstance(merged[-1], str):
                merged[-1] = merged[-1] + part
            else:
                merged.append(part)
    return tuple(merged)


def _span_part(text: str, start: int, end: int, *, budget: int) -> Part:
    """A preamble / section-body span: keep it literal when it fits ``budget``, else elide it into one
    :class:`Hole` of that exact span. (Heading lines never go through here — they are always literal.)
    ``start == end`` is impossible here: callers only pass non-empty spans."""
    span = text[start:end]
    return span if len(span) <= budget else Hole(span)


def _markdown_split(text: str, *, budget: int) -> tuple[Part, ...] | None:
    """Skeleton split for markdown: heading lines literal, each preamble / section body kept literal
    if small else elided into one :class:`Hole`. Returns ``None`` (defer to plain mode) when the text
    has no heading or when no body was big enough to elide (an all-literal split would be a no-op)."""
    # One pass over the lines: record every heading's (offset, level) and the minimum level present
    # (avoids a second full splitlines + regex pass). Split at the minimum (top) level; deeper ``##``
    # subsections ride inside their ``#`` section body and surface on recursion.
    headings: list[tuple[int, int]] = []
    min_level: int | None = None
    pos = 0
    for line in text.splitlines(keepends=True):
        m = _HEADING_RE.match(line)
        if m is not None:
            lvl = len(m.group(1))
            headings.append((pos, lvl))
            if min_level is None or lvl < min_level:
                min_level = lvl
        pos += len(line)
    if min_level is None:
        return None
    starts = [off for off, lvl in headings if lvl == min_level]

    parts: list[Part] = []

    # Preamble: everything before the first top-level heading (may be empty).
    if starts[0] > 0:
        parts.append(_span_part(text, 0, starts[0], budget=budget))

    # Each top-level section: heading line (always literal) + its body (until the next top heading).
    for i, hstart in enumerate(starts):
        hend = _heading_line_end(text, hstart)
        section_end = starts[i + 1] if i + 1 < len(starts) else len(text)
        parts.append(text[hstart:hend])  # heading line — literal skeleton
        if section_end > hend:  # non-empty body
            parts.append(_span_part(text, hend, section_end, budget=budget))

    merged = _merge_literals(parts)
    # No-op guard: if nothing elided (every body tiny) there's no hole -> let plain mode / leaf decide
    # so we never return a leaf-shaped "interior". A body hole is always a strict sub-span (the
    # skeleton heading lines are outside every hole), so termination holds when we DO return holes.
    if not any(isinstance(p, Hole) for p in merged):
        return None
    return merged


def _plain_split(text: str, *, budget: int) -> tuple[Part, ...]:
    """Head run + middle Hole + tail run on WHOLE-line boundaries (a giant single line is windowed at
    char width). ``(head_literal, Hole(middle), tail_literal)`` tiling text byte-exact, or a leaf when
    line rounding would leave no strict middle."""
    n = len(text)
    # Split the budget between a literal head and a literal tail; elide everything between.
    head_budget = max(budget // 2, 0)
    tail_budget = max(budget - head_budget, 0)

    # Round the head end DOWN and the tail start UP to clean line boundaries (CRLF / trailing newlines
    # stay attached, so the slices are byte-exact). ``t`` is measured from the end.
    h = _line_boundary_le(text, head_budget)
    t = _line_boundary_ge(text, n - tail_budget)

    # Termination guard: the middle hole must be NON-EMPTY and a STRICT sub-span (0 < h < t < n).
    # Line rounding can over-cover (head+tail span everything) — when it does, retry with a raw
    # character split that mathematically guarantees a 1+ char middle (the giant-single-line window).
    if not (0 < h < t < n):
        h = min(head_budget, n - 1)  # keep >=0 and leave room for a 1-char middle + tail
        t = max(h + 1, n - tail_budget)
        if not (0 < h < t < n):
            # Budget too small to keep any head/tail and still elide a strict sub-span: degrade to a
            # leaf rather than emit an empty or whole-text hole (which would loop the driver).
            return (text,)

    return (text[:h], Hole(text[h:t]), text[t:])


# --- list / table member detection + splitting -------------------------------------------------
# How many members to keep literal at the head and at the tail of a list / table. The middle members
# between them collapse into ONE hole (matching the plain-mode "head + middle + tail" shape).
_KEEP_HEAD = 2
_KEEP_TAIL = 1


def _nonblank_lines(text: str) -> list[str]:
    """The non-blank ``splitlines`` of ``text`` (a line is blank iff it is whitespace-only). Used to
    measure how *dominant* a line structure is: we only enter list / table mode when MOST of the
    content lines carry that structure, so a stray bullet / pipe in prose won't trip it."""
    return [ln for ln in text.splitlines() if ln.strip()]


def _is_list_dominant(lines: list[str]) -> bool:
    """True iff the non-blank ``lines`` are a list: MOST are either a list-item marker (bullet or
    ordered) OR an indented continuation / nested line that BELONGS to an item (blank-line-separated
    or indented text following a marker). Requires at least two markers so a single ``- x`` line in
    prose can't qualify. Counting continuation lines as list-ish (rather than against the list) means
    a plain list where every item has a wrapped / nested sub-line still reads as list-dominant.
    (Takes the precomputed non-blank lines so the caller shares one ``_nonblank_lines`` pass.)"""
    if not lines:
        return False
    markers = 0
    listish = 0
    seen_marker = False
    for ln in lines:
        if _LIST_ITEM_RE.match(ln):
            markers += 1
            listish += 1
            seen_marker = True
        elif seen_marker and (ln[:1] in (" ", "\t")):
            # An indented line after a marker is a continuation / nested line of the current item.
            listish += 1
    return markers >= 2 and listish * 2 > len(lines)


def _is_table_dominant(lines: list[str]) -> bool:
    """True iff MOST of the non-blank ``lines`` look like markdown table rows (contain a ``|``). Requires
    at least two such rows so a lone pipe in prose can't qualify. (Takes the precomputed non-blank lines
    so the caller shares one ``_nonblank_lines`` pass.)"""
    if not lines:
        return False
    rows = sum(1 for ln in lines if _TABLE_ROW_RE.search(ln))
    return rows >= 2 and rows * 2 > len(lines)


def _list_item_starts(text: str) -> list[int]:
    """Absolute char offsets where each TOP-LEVEL list item begins, in order. A top-level item is a
    marker line whose leading indent is the *minimum* indent among all marker lines — deeper-indented
    markers are nested sub-items and ride inside their parent item's span. Any leading text before
    the first marker (e.g. a lead-in line) rides with the first item so the spans still tile."""
    marker_offsets: list[tuple[int, int]] = []  # (offset, indent_width)
    pos = 0
    for line in text.splitlines(keepends=True):
        m = _LIST_ITEM_RE.match(line)
        if m is not None:
            marker_offsets.append((pos, len(m.group(1))))
        pos += len(line)
    if not marker_offsets:
        return []
    top_indent = min(indent for _off, indent in marker_offsets)
    return [off for off, indent in marker_offsets if indent == top_indent]


def _members_from_starts(text: str, starts: list[int]) -> list[tuple[int, int]]:
    """Turn a list of member START offsets into contiguous ``(start, end)`` spans that tile
    ``text[starts[0]:]``. Member ``i`` runs from ``starts[i]`` to ``starts[i+1]`` (the last to
    ``len(text)``), so a member owns its own marker line plus every continuation / nested line up to
    the next member. Any preamble before ``starts[0]`` is handled by the caller."""
    ends = starts[1:] + [len(text)]
    return list(zip(starts, ends))


def _member_split(
    text: str, members: list[tuple[int, int]], *, preamble_end: int, budget: int
) -> tuple[Part, ...] | None:
    """Shared list/table body: keep the first ``_KEEP_HEAD`` + last ``_KEEP_TAIL`` members literal
    (a kept member larger than ``budget`` becomes its own :class:`Hole`), and elide the MIDDLE run of
    members into ONE :class:`Hole` (its raw contiguous span). ``preamble_end`` is the offset of the
    first member's start; anything in ``text[:preamble_end]`` (table header rows, a list lead-in) is
    kept literal up front. Returns ``None`` (defer) when there is no strict middle run to elide —
    fewer members than head+tail keep counts — so we never emit a no-op / leaf-shaped split."""
    keep_head = _KEEP_HEAD
    keep_tail = _KEEP_TAIL
    # Need a non-empty MIDDLE run strictly between the kept head and kept tail members.
    if len(members) <= keep_head + keep_tail:
        return None

    parts: list[Part] = []

    # Preamble kept literal (table header rows / list lead-in). Always literal — it is the skeleton.
    if preamble_end > 0:
        parts.append(text[:preamble_end])

    # Head members: literal if small, else each its own hole (still a strict sub-span of text).
    for start, end in members[:keep_head]:
        parts.append(_span_part(text, start, end, budget=budget))

    # Middle members -> ONE hole spanning their raw contiguous run (start of first .. start of tail).
    mid_start = members[keep_head][0]
    mid_end = members[len(members) - keep_tail][0]
    parts.append(Hole(text[mid_start:mid_end]))

    # Tail members: literal if small, else each its own hole.
    for start, end in members[len(members) - keep_tail :]:
        parts.append(_span_part(text, start, end, budget=budget))

    merged = _merge_literals(parts)
    # Termination guard: the middle hole is a strict, non-empty sub-span (there is at least one kept
    # head member before it and one kept tail member after it, so it can never equal the whole text).
    if not any(isinstance(p, Hole) for p in merged):
        return None
    return merged


def _list_split(text: str, *, budget: int) -> tuple[Part, ...] | None:
    """List mode: members are top-level list items; keep head+tail items literal, middle items in one
    hole. Returns ``None`` to defer when the text isn't list-shaped enough to carve a strict middle."""
    starts = _list_item_starts(text)
    if not starts:
        return None
    members = _members_from_starts(text, starts)
    # Preamble = anything before the first item (a lead-in line) stays literal.
    return _member_split(text, members, preamble_end=starts[0], budget=budget)


def _table_split(text: str, *, budget: int) -> tuple[Part, ...] | None:
    """Table mode: keep the header row(s) (first 1-2 rows incl. the ``|---|`` separator) + last-few
    data rows literal, middle rows in one hole. Members = data rows AFTER the header block; the header
    block is the literal preamble. Returns ``None`` to defer when there aren't enough data rows to
    carve a strict middle."""
    # Row start offsets for EVERY non-blank pipe-bearing line, and whether each is a separator row.
    row_starts: list[int] = []
    sep_flags: list[bool] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        if line.strip() and _TABLE_ROW_RE.search(line):
            row_starts.append(pos)
            body = line.strip().strip("|").strip()
            # A separator row is only dashes / colons / pipes / spaces (e.g. ``|---|:--:|``).
            sep_flags.append(bool(body) and all(ch in "-:| \t" for ch in body))
        pos += len(line)
    if not row_starts:
        return None

    # Header block = the first row, plus a second row when it's the ``|---|`` separator. Everything up
    # to the first DATA row (the row after the header block) is the literal preamble/skeleton.
    header_rows = 1
    if len(sep_flags) > 1 and sep_flags[1]:
        header_rows = 2
    if len(row_starts) <= header_rows:
        return None  # header only, no data rows to elide

    data_starts = row_starts[header_rows:]
    preamble_end = data_starts[0]  # start of the first data row (header block ends here)
    members = _members_from_starts(text, data_starts)
    return _member_split(text, members, preamble_end=preamble_end, budget=budget)


class GeneralStubber:
    """``general`` kind: markdown headings → skeleton; else list / table members → head+middle+tail;
    else line-aware head/hole/tail."""

    kind = "general"

    def split(self, text: str, *, budget: int, fmt: str = "") -> tuple[Part, ...]:
        # ``fmt`` is "" for general text; accepted for the uniform Stubber signature, unused.
        # Leaf: nothing to elide (empty) or the whole text already fits the budget.
        if not text or len(text) <= budget:
            return (text,)

        # Markdown mode first: if the text has headings and at least one body is big enough to elide,
        # keep the heading outline as a literal skeleton and hole out the section bodies.
        md = _markdown_split(text, budget=budget)
        if md is not None:
            return md

        # Compute the non-blank lines once and share them across both dominance checks.
        nonblank = _nonblank_lines(text)

        # List mode: list-item-dominant text -> keep head/tail items, middle items in one hole.
        if _is_list_dominant(nonblank):
            lst = _list_split(text, budget=budget)
            if lst is not None:
                return lst

        # Table mode: markdown-table-row-dominant text -> keep header + tail rows, middle in one hole.
        if _is_table_dominant(nonblank):
            tbl = _table_split(text, budget=budget)
            if tbl is not None:
                return tbl

        # Plain mode: head/tail whole-line runs, middle elided into one hole.
        return _plain_split(text, budget=budget)


register_stubber(GeneralStubber())
