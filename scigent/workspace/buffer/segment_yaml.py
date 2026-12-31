"""Parser-free YAML region cutter (BUF3; owner decision "Region cutting and names").

Regions are the **top-level keys** of block mappings::

    @global     directives, document markers (``---`` / ``...``), top-level sequences and flow
                collections, blank lines between regions, anything before the first key
    key         a top-level key: its line, its (indented) value lines, and the comment lines
                directly above it (comments attach to the following key)

Rules (whole physical lines, byte-exact tiling, split on ``\\r\\n`` / ``\\r`` / ``\\n`` only):

1. A top-level key is a line at column 0 that is not a comment, a list item (``- ``), a document
   marker, a directive (``%``), an explicit key (``? ``) or a flow collection, and that has a
   ``:`` followed by a space or the end of the line outside quotes.
2. A key's region runs to the next top-level key, document marker or other column-0 content,
   minus trailing blank and column-0 comment lines; the column-0 comment lines (and the blank
   lines between them) directly above a key belong to that key. Indented comments stay with the
   value above them. Blank lines never start or end a region.
3. Documents are separated by ``---``; keys from every document share one namespace, repeated
   names getting ordinals (``apiVersion``, ``apiVersion#2``...).
4. Names are the key text, unquoted; characters the id grammar forbids become ``_``.

No YAML parser is involved and :meth:`YamlSegmenter.validate` accepts everything. Never raises:
on an internal error the file is one ``@global`` region.
"""

from __future__ import annotations

import re

from scigent.workspace.buffer.segment_text import RegionNode, RegionTree, count_lines, split_lines
from scigent.workspace.buffer.types import GLOBAL_SEGMENT, Segment

__all__ = ["YAML_SUFFIXES", "YamlSegmenter", "key_name", "segment"]

YAML_SUFFIXES = frozenset({".yaml", ".yml"})

_FORBIDDEN = frozenset("#:<>/\\\n\r\t\x00")
_NAME_MAX = 120
_MARKER = re.compile(r"(?:---|\.\.\.)(?:[ \t]|$)")
_DQ_KEY = re.compile(r'"((?:[^"\\]|\\.)*)"[ \t]*:(?:[ \t]|$)')
_SQ_KEY = re.compile(r"'((?:[^']|'')*)'[ \t]*:(?:[ \t]|$)")
_PLAIN_KEY = re.compile(r"([^ \t#][^\r\n]*?)[ \t]*:(?:[ \t]|$)")
_NOT_KEY_START = frozenset("#%[{|>!&*@`,]}\"' \t")
_GKEY = (Segment(GLOBAL_SEGMENT),)

Span = tuple[int, int]


def key_name(line: str) -> str | None:
    """The raw key of a top-level mapping line, or ``None`` when ``line`` is not one."""
    if not line or line[0] in " \t" or _MARKER.match(line):
        return None
    c = line[0]
    if c == '"':
        m = _DQ_KEY.match(line)
        return m.group(1) if m else None
    if c == "'":
        m = _SQ_KEY.match(line)
        return m.group(1).replace("''", "'") if m else None
    if c in _NOT_KEY_START:
        return None
    if c in "-?" and (len(line) == 1 or line[1] in " \t"):
        return None  # a sequence item or an explicit key
    m = _PLAIN_KEY.match(line)
    if m is None:
        return None
    key = m.group(1)
    if " #" in key or "\t#" in key:
        return None  # the ':' is inside a comment
    return key


def _segment_name(raw: str) -> str:
    s = "".join("_" if c in _FORBIDDEN else c for c in raw)
    s = " ".join(s.split())[:_NAME_MAX].strip()
    if s.startswith("@"):
        s = "_" + s[1:]
    return s or "~anon"


def _comment(line: str) -> bool:
    """A column-0 comment line. Indented comments belong to the value above them (they may even
    be block-scalar text)."""
    return line.startswith("#")


def _blank(line: str) -> bool:
    return not line.strip(" \t")


def _subtract(n: int, holes: list[Span]) -> tuple[Span, ...]:
    out: list[Span] = []
    cur = 0
    for a, b in holes:
        if a > cur:
            out.append((cur, a))
        cur = max(cur, b)
    if cur < n:
        out.append((cur, n))
    return tuple(out)


def segment(text: str, name: str = "yaml") -> RegionTree:
    """Cut YAML ``text`` into ``@global`` plus one ``section`` region per top-level key."""
    try:
        return _segment(text, name)
    except Exception:  # noqa: BLE001 - never raise: whole-file fallback
        n = count_lines(text)
        return RegionTree(name, n, (RegionNode(_GKEY, "global", ((0, n),)),), unparsed=True)


def _segment(text: str, name: str) -> RegionTree:
    lines = split_lines(text)
    n = len(lines)
    # Column-0 content lines (comments excluded): keys and region boundaries.
    tops: list[tuple[int, str | None]] = []
    for i, line in enumerate(lines):
        if line and line[0] not in " \t#":
            tops.append((i, key_name(line)))
    spans: list[tuple[str, int, Span]] = []
    floor = 0
    for k, (i, key) in enumerate(tops):
        nxt = tops[k + 1][0] if k + 1 < len(tops) else n
        if key is None:
            floor = i + 1
            continue
        # Leading comments: walk up over comment and blank lines, then drop leading blanks.
        start = i
        j = i - 1
        while j >= floor and (_comment(lines[j]) or _blank(lines[j])):
            j -= 1
        for t in range(j + 1, i):
            if _comment(lines[t]):
                start = t
                break
        # Trailing: up to the next column-0 line, minus trailing blank and comment lines (a
        # trailing comment block belongs to whatever follows).
        end = nxt
        while end - 1 > i and (_blank(lines[end - 1]) or _comment(lines[end - 1])):
            end -= 1
        spans.append((key, i, (start, end)))
        floor = end
    seen: dict[str, int] = {}
    regions = [RegionNode(_GKEY, "global", _subtract(n, [s for _, _, s in spans]))]
    for key, line, span in spans:
        seg = _segment_name(key)
        o = seen.get(seg, 0) + 1
        seen[seg] = o
        regions.append(RegionNode((Segment(seg, o),), "section", (span,), title=key, extent=span, header=line))
    return RegionTree(name, n, tuple(regions))


class YamlSegmenter:
    """The ``Segmenter`` for ``.yaml`` / ``.yml``."""

    name = "yaml"
    extensions = tuple(sorted(YAML_SUFFIXES))

    def segment(self, text: str) -> RegionTree:
        return segment(text, self.name)

    def validate(self, unit_text: str) -> str | None:
        return None

    def __repr__(self) -> str:
        return "YamlSegmenter()"
