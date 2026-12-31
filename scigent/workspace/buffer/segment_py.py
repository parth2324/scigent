"""Python region segmenter (plan 02 section 3.1, build item BUF2; owner decisions Q13, Q15, and the
2026-12-24 "Region cutting and names, all languages" decision).

Cuts decoded Python source into the buffer's region tree::

    @global            every line not owned by a top-level region
    f                  a top-level def / async def
    C                  a class: a lock node with no text of its own
      C::@shell        class header, decorators, docstring, class-level statements, separators
      C::m             a method (Q13: per-method regions)
      C::Inner         a class one level inside a class (no deeper regions, depth 1)
        C::Inner::@shell   all of Inner's text, its methods included

**Parser-free (owner decision 2026-12-24, option A): no ``ast``, no ``tokenize``.** Regions come
from the indentation cutter :mod:`scigent.tool_cache.stubbers.code`, used structurally (not
budget-driven): its header detection (``_is_header_keyword`` / ``_header_colon_end``) and its suite
spans (``_suite_spans``) decide where a ``def`` body ends; a ``class`` extent is the same suite
rule (the cutter descends into classes instead of eliding them). Region cutting is capped at depth
1: module-level defs/classes, and the defs/classes directly inside a top-level class. Names come
from the header lines (``def name(``, ``async def name(``, ``class Name``).

The cutter's own quote scan does not model triple-quoted strings, comments or continuation lines,
so it runs over a *skeleton* of the source built by a small lexer state machine
(:func:`_lex`: string literals including f-string replacement fields, comments, brackets and
backslash joins). The skeleton has one line per physical line: a logical line's code, with strings
collapsed to ``""`` and comments dropped, sits on its first physical line; continuation lines,
string-interior lines, comment-only lines and blank lines are empty there, so they never start or
end a suite. When the lexer meets an unterminated bracket or string at end of file, the lines from
that logical line onward are classified one by one, so broken source still cuts (the buffer's
``allow_invalid`` path). The finished cut is sanity-checked (every physical line owned exactly once,
so the tiles reassemble byte-exactly); a failed check or any unexpected error gives one whole-file
``@global`` region. Never raises.

Ownership rules (plan 02 section 3.1):

1. A ``def``/``async def``/``class`` is a region only as a direct child of the module body or of
   a top-level class body. Conditional defs (under ``if``/``try``/...) stay in the parent's text.
   Inner functions belong to the enclosing function.
2. Decorators belong to the decorated region.
3. A contiguous block of comment-only lines directly above the first decorator or the header, at
   exactly the region's indent string, with no blank line between, belongs to the region.
4. After the last code line, comment-only lines indented deeper than the header belong to the
   region, up to the first code line or comment at or below the header's indent. Blank lines are
   never region-owned at either end.
5. Regions are whole physical lines. Lines split only on ``\\r\\n``, ``\\r`` and ``\\n`` (never
   ``str.splitlines``, which also splits on ``\\x0c``, ``\\x85``, ``\\u2028`` and others).

Every physical line is owned by exactly one text-bearing region (``@global``, a shell or a
function); a class node owns no lines. Same-named siblings get ordinals ``#2``, ``#3`` ... in
source order (property/setter pairs, ``@overload`` stacks, redefinitions).

:func:`validate` is a cheap structural check on the same lexer, not a compiler: unterminated
strings, unbalanced or mismatched brackets, a compound header without its ``:``, a block opener
with no indented block, unexpected indents and inconsistent dedents.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal

from scigent.tool_cache.segment import _indent_width
from scigent.tool_cache.stubbers.code import _header_colon_end, _is_header_keyword, _suite_spans
from scigent.workspace.buffer.types import (
    GLOBAL_SEGMENT,
    SHELL_SEGMENT,
    RegionId,
    RegionKind,
    Segment,
    region_id,
)

__all__ = [
    "MAX_REGION_DEPTH",
    "LineClass",
    "PyRegion",
    "PythonSegmenter",
    "RegionTree",
    "StructuralDiff",
    "SyntaxProblem",
    "diff_structure",
    "segment",
    "split_physical_lines",
    "string_interior_lines",
    "validate",
]

# Q15: module-level regions plus one level inside top-level classes.
MAX_REGION_DEPTH = 1

LineClass = Literal["blank", "comment", "code", "cont"]

_EOL_RE = re.compile(r"\r\n|\r|\n")
# Python whitespace before a token: space, tab, form feed.
_WS = " \t\x0c"
_HEADER_RE = re.compile(r"(?:async[ \t\x0c]+)?(def|class)[ \t\x0c]+([^\W\d]\w*)")

Key = tuple[Segment, ...]


# --------------------------------------------------------------------------------------------
# Physical lines
# --------------------------------------------------------------------------------------------


def split_physical_lines(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split on ``\\r\\n`` / ``\\r`` / ``\\n`` only. Returns ``(lines, eols)``; ``eols[i]`` is the
    ending of line ``i`` and is ``""`` only for a last line with no final EOL. ``""`` -> no lines.
    ``"".join(l + e for l, e in zip(lines, eols)) == text`` always holds."""
    if "\r" not in text:  # LF-only fast path (the common case): one C-level split
        if not text:
            return (), ()
        parts = text.split("\n")
        if parts[-1] == "":
            parts.pop()
            return tuple(parts), ("\n",) * len(parts)
        return tuple(parts), ("\n",) * (len(parts) - 1) + ("",)
    lines: list[str] = []
    eols: list[str] = []
    pos = 0
    for m in _EOL_RE.finditer(text):
        lines.append(text[pos : m.start()])
        eols.append(m.group())
        pos = m.end()
    if pos < len(text):
        lines.append(text[pos:])
        eols.append("")
    return tuple(lines), tuple(eols)


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(_WS))]


# --------------------------------------------------------------------------------------------
# Lexer: line classes and the skeleton (parser-free state machine)
# --------------------------------------------------------------------------------------------

# Characters that can change lexer state outside a string.
_SPECIAL = re.compile(r"[#'\"()\[\]{}\\\n]")
_LINE_SPECIAL = re.compile(r"[#'\"()\[\]{}\\]")
_PREFIX = frozenset("rRbBuUfFtT")
_CLOSE = {"(": ")", "[": "]", "{": "}"}
# Ends of non-f string bodies: an escape (any char, newline included) or the closing quote; single-
# quoted bodies also stop at a bare newline (unterminated).
_BODY_END = {
    '"""': re.compile(r'\\.|"""', re.S),
    "'''": re.compile(r"\\.|'''", re.S),
    '"': re.compile(r'\\.|"|\n', re.S),
    "'": re.compile(r"\\.|'|\n", re.S),
}


@dataclass(frozen=True, slots=True)
class _Lines:
    cls: tuple[LineClass, ...]
    # For each "code" line (a logical-line start), the index of its last physical line.
    logical_end: dict[int, int]
    string_interior: frozenset[int]
    # ``string_interior`` before the broken-tail filter: also the lines of a string left open at end
    # of text (the conservative answer for raw-ness, see :func:`interior_of_lines`).
    interior_all: frozenset[int]
    # One skeleton line per physical line (see the module docstring).
    skeleton: tuple[str, ...]
    # ``_indent_width`` of each skeleton line (``None`` = empty), shared by the cut and validation.
    indents: tuple[int | None, ...]
    lexed_fully: bool
    # First lexical problem: (0-based line, message).
    error: tuple[int, str] | None


def _string_prefix(text: str, q: int, floor: int) -> str:
    """The string prefix (``r``, ``b``, ``f``, ``rb``, ...) right before the quote at ``q``; ``""``
    when the letters are the tail of a longer identifier."""
    a = q
    while a > floor and q - a < 2 and text[a - 1] in _PREFIX:
        a -= 1
    if a < q and a > floor and (text[a - 1].isalnum() or text[a - 1] == "_"):
        return ""
    return text[a:q]


def _scan_string(text: str, q: int, fstring: bool) -> tuple[int, bool]:
    """End (exclusive) of the string literal whose opening quote is at ``q``, and whether it was
    terminated. An unterminated single-quoted string ends at its newline; an unterminated
    triple-quoted one at end of text."""
    c = text[q]
    quote = c * 3 if text.startswith(c * 3, q) else c
    j = q + len(quote)
    if not fstring:
        pat = _BODY_END[quote]
        while True:
            m = pat.search(text, j)
            if m is None:
                return len(text), False
            g = m.group()
            if g == quote:
                return m.end(), True
            if g == "\n":
                return m.start(), False
            j = m.end()
    return _scan_fstring_body(text, j, quote)


def _scan_fstring_body(text: str, j: int, quote: str) -> tuple[int, bool]:
    n = len(text)
    single = len(quote) == 1
    while j < n:
        ch = text[j]
        if ch == "\\":
            j += 2
        elif ch == quote[0] and text.startswith(quote, j):
            return j + len(quote), True
        elif ch == "\n" and single:
            return j, False
        elif ch == "{":
            if text.startswith("{", j + 1):
                j += 2
            else:
                j = _scan_field(text, j + 1)
        else:
            j += 1
    return n, False


def _scan_field(text: str, j: int) -> int:
    """Skip an f-string replacement field starting after its ``{``; return the index after its
    ``}``. Nested strings, brackets and a ``:`` format spec (with nested fields) are honoured."""
    n = len(text)
    depth = 0
    while j < n:
        ch = text[j]
        if ch in "'\"":
            pre = _string_prefix(text, j, 0).lower()
            j, _ = _scan_string(text, j, "f" in pre or "t" in pre)
        elif ch in "([{":
            depth += 1
            j += 1
        elif ch in ")]}":
            if depth == 0:
                return j + 1  # "}" closes the field (a stray ")" / "]" ends it too)
            depth -= 1
            j += 1
        elif ch == ":" and depth == 0:
            j += 1  # format spec: literal text with nested fields, up to the field's "}"
            while j < n:
                ch = text[j]
                if ch == "{":
                    j = _scan_field(text, j + 1)
                elif ch == "}":
                    return j + 1
                elif ch == "\\":
                    j += 2
                else:
                    j += 1
            return n
        else:
            j += 1
    return n


def _fallback_class(line: str) -> LineClass:
    s = line.lstrip(_WS)
    if not s:
        return "blank"
    return "comment" if s.startswith("#") else "code"


def _skeleton_line(code: str) -> str:
    """Normalise a skeleton line's indent: a form feed resets the indentation count."""
    lw = _leading_ws(code)
    if "\x0c" in lw:
        return lw.rpartition("\x0c")[2] + code[len(lw) :]
    return code


def _lex(lines: Sequence[str]) -> _Lines:
    n = len(lines)
    cls: list[LineClass] = ["blank"] * n
    logical_end: dict[int, int] = {}
    interior: set[int] = set()
    skel: list[str] = [""] * n
    text = "\n".join(lines)
    size = len(text)
    starts: list[int] = []
    off = 0
    for line in lines:
        starts.append(off)
        off += len(line) + 1
    error: tuple[int, str] | None = None
    broken_from: int | None = None  # first line of an unterminated logical line at EOF

    i = 0
    while i < n:
        line = lines[i]
        s = line.lstrip(_WS)
        if not s:
            i += 1
            continue
        if s[0] == "#":
            cls[i] = "comment"
            i += 1
            continue
        first = i
        cls[i] = "code"
        if _LINE_SPECIAL.search(line) is None:  # fast path: a plain one-line statement
            logical_end[i] = i
            skel[i] = _skeleton_line(line) if "\x0c" in line else line
            i += 1
            continue
        row = i
        seg = pos = starts[i]
        pieces: list[str] = []
        stack: list[tuple[str, int]] = []
        unterminated = False
        while True:
            m = _SPECIAL.search(text, pos)
            if m is None:
                pieces.append(text[seg:])
                if stack:
                    unterminated = True
                    if error is None:
                        error = (stack[-1][1], f"'{stack[-1][0]}' was never closed")
                break
            p = m.start()
            ch = text[p]
            if ch in "([{":
                stack.append((ch, row))
                pos = p + 1
                continue
            if ch in ")]}":
                if stack and _CLOSE[stack[-1][0]] == ch:
                    stack.pop()
                else:
                    if error is None:
                        if stack:
                            error = (
                                row,
                                f"closing parenthesis '{ch}' does not match opening parenthesis '{stack[-1][0]}'",
                            )
                        else:
                            error = (row, f"unmatched '{ch}'")
                    if stack:
                        stack.pop()
                pos = p + 1
                continue
            if ch == "\n":
                pieces.append(text[seg:p])
                row += 1
                seg = pos = p + 1
                if stack:
                    pieces.append(" ")
                    continue
                row -= 1
                break
            if ch == "\\":
                if text.startswith("\n", p + 1):
                    pieces.append(text[seg:p])
                    pieces.append(" ")
                    row += 1
                    seg = pos = p + 2
                    if pos >= size:  # a backslash join at end of text
                        unterminated = True
                        if error is None:
                            error = (row - 1, "unexpected EOF after line continuation")
                        break
                else:
                    if p + 1 >= size and error is None:  # a backslash ending the text
                        error = (row, "unexpected EOF after line continuation")
                    pos = p + 1
                continue
            if ch == "#":
                pieces.append(text[seg:p])
                nl = text.find("\n", p)
                seg = pos = size if nl == -1 else nl
                continue
            # a quote: a string literal, possibly multi-line
            pre = _string_prefix(text, p, starts[first])
            low = pre.lower()
            end, ok = _scan_string(text, p, "f" in low or "t" in low)
            if not ok and error is None:
                triple = text.startswith(ch * 3, p)
                msg = "unterminated triple-quoted string literal" if triple else "unterminated string literal"
                error = (row, msg)
            nls = text.count("\n", p, end)
            if nls:
                interior.update(range(row + 1, row + nls + 1))
                row += nls
            pieces.append(text[seg : p - len(pre)])
            pieces.append('""')
            seg = pos = end
            if end >= size and not ok:
                unterminated = True
                break
        if unterminated:
            broken_from = first
            break
        last = min(row, n - 1)
        for r in range(first + 1, last + 1):
            cls[r] = "cont"
        logical_end[first] = last
        skel[first] = _skeleton_line("".join(pieces))
        i = last + 1

    interior_all = frozenset(interior)
    if broken_from is not None:  # classify the rest line by line (tolerant of broken source)
        interior = {r for r in interior if r < broken_from}
        for r in range(broken_from, n):
            c = _fallback_class(lines[r])
            cls[r] = c
            if c == "code":
                logical_end[r] = r
                skel[r] = _skeleton_line(lines[r])
            else:
                skel[r] = ""
    return _Lines(
        tuple(cls),
        logical_end,
        frozenset(interior),
        interior_all,
        tuple(skel),
        tuple(_indents(skel)),
        broken_from is None and error is None,
        error,
    )


# One-slot memo: loading a file segments and then validates the same text, and the buffer trims
# the same region lines more than once; the lexer is the dominant cost of both. ``_Lines`` is
# immutable, so a shared result is safe; a racing thread at worst recomputes.
_LEX_MEMO: tuple[tuple[str, ...], _Lines] | None = None


def _lex_cached(lines: tuple[str, ...]) -> _Lines:
    global _LEX_MEMO
    memo = _LEX_MEMO
    if memo is not None and (memo[0] is lines or memo[0] == lines):
        return memo[1]
    got = _lex(lines)
    _LEX_MEMO = (lines, got)
    return got


def string_interior_lines(text: str) -> frozenset[int]:
    """0-based indices of physical lines that continue a multi-line string literal (their bytes
    are string contents, so the buffer stores them raw and never re-indents them)."""
    lines, _ = split_physical_lines(text)
    return _lex_cached(lines).string_interior


def interior_of_lines(lines: tuple[str, ...]) -> frozenset[int]:
    """String-interior line indices of ``lines`` (contents without endings), counting the lines
    of a string left open at end of text as interior (conservative). Backs
    :func:`scigent.workspace.buffer.textcodec.string_interior_lines`."""
    if len(lines) < 2:
        return frozenset()
    return _lex_cached(lines).interior_all


# --------------------------------------------------------------------------------------------
# Region tree
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PyRegion:
    """One region. Line indices are 0-based; spans are half-open ``[a, b)``.

    ``spans`` are the lines this region owns as text (chunked for ``@global`` and shells, one span
    for a function, none for a class node). ``extent`` is the whole statement including leading
    comments, decorators and trailing comments (``None`` for ``@global`` and shells).
    ``header`` is the ``def``/``class`` keyword line; ``code_end`` is one past the last code line
    (the last line of its logical line), before trailing comments. ``prefix`` is the exact leading
    whitespace of the first code line (decorator or header); ``""`` for ``@global``.
    """

    key: Key
    kind: RegionKind
    name: str
    spans: tuple[tuple[int, int], ...]
    prefix: str
    extent: tuple[int, int] | None = None
    header: int | None = None
    code_end: int | None = None
    children: tuple[Key, ...] = ()

    @property
    def qualname(self) -> str:
        return ".".join(s.name for s in self.key if s.name not in (GLOBAL_SEGMENT, SHELL_SEGMENT))

    @property
    def parent(self) -> Key | None:
        if self.kind == "global":
            return None
        return self.key[:-1] if len(self.key) > 1 else (Segment(GLOBAL_SEGMENT),)

    def owned_lines(self) -> Iterator[int]:
        for a, b in self.spans:
            yield from range(a, b)


@dataclass(frozen=True, slots=True)
class RegionTree:
    """The segmentation of one Python text: physical lines plus regions in preorder
    (``@global``, then each top-level region; a class is followed by its shell and children)."""

    lines: tuple[str, ...]
    eols: tuple[str, ...]
    regions: tuple[PyRegion, ...]
    line_owner: tuple[int, ...]  # line index -> index into ``regions``
    parsed: bool  # the lexer covered the whole text with no problem (no fallback classification)
    _by_key: dict[Key, int] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._by_key.update({r.key: i for i, r in enumerate(self.regions)})

    @property
    def global_region(self) -> PyRegion:
        return self.regions[0]

    def get(self, key: Key | Sequence[str]) -> PyRegion | None:
        k = tuple(s if isinstance(s, Segment) else _parse_seg(s) for s in key)
        i = self._by_key.get(k)
        return None if i is None else self.regions[i]

    def children_of(self, key: Key | None = None) -> tuple[PyRegion, ...]:
        """Direct child regions of a class (or of the module when ``key`` is ``None``), excluding
        shells, in source order."""
        if key is None:
            return tuple(r for r in self.regions if len(r.key) == 1 and r.kind in ("function", "class"))
        node = self.get(key)
        if node is None:
            return ()
        return tuple(self.regions[self._by_key[c]] for c in node.children if c[-1].name != SHELL_SEGMENT)

    def signature(self, key: Key | None = None) -> tuple[tuple[str, str], ...]:
        """Direct-child structural signature ``[(kind, name), ...]`` used for escalation checks."""
        return tuple((r.kind, r.name) for r in self.children_of(key))

    def owner(self, line: int) -> PyRegion:
        return self.regions[self.line_owner[line]]

    def region_text(self, region: PyRegion) -> str:
        """The region's owned physical lines, verbatim with their EOLs (not dedented)."""
        return "".join(self.lines[i] + self.eols[i] for i in region.owned_lines())

    def text(self) -> str:
        return "".join(line + eol for line, eol in zip(self.lines, self.eols, strict=True))

    def region_ids(self, path: str) -> dict[RegionId, PyRegion]:
        """Absolute region ids (``types.region_id``) for every region, in preorder."""
        return {region_id(path, *r.key): r for r in self.regions}


def _parse_seg(raw: str) -> Segment:
    name, _, k = raw.partition("#")
    return Segment(name, int(k) if k else 1)


# --------------------------------------------------------------------------------------------
# Cutting
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Cut:
    kind: Literal["function", "class"]
    name: str
    start: int
    header: int
    code_end: int
    end: int
    prefix: str
    children: list[_Cut] = field(default_factory=list)


@dataclass(slots=True)
class _Ctx:
    lines: Sequence[str]
    lc: _Lines
    ind: list[int | None]  # skeleton indent per line (None = empty skeleton line)
    suite_end: dict[int, int]  # header line -> last code line of its suite (from the cutter)


def _suites_by_header(skel: Sequence[str], ind: Sequence[int | None]) -> dict[int, int]:
    """Run the stubber's ``_suite_spans`` over the skeleton and key each suite by its header line
    (the last non-empty skeleton line before the suite) -> the suite's last code line."""
    text = "\n".join(skel)
    starts: list[int] = []
    off = 0
    for line in skel:
        starts.append(off)
        off += len(line) + 1
    out: dict[int, int] = {}
    for a, b in _suite_spans(text):
        first = bisect.bisect_right(starts, a) - 1
        last = bisect.bisect_right(starts, b) - 1
        h = first - 1
        while h >= 0 and ind[h] is None:
            h -= 1
        if h >= 0:
            out[h] = last
    return out


def _cut_block(ctx: _Ctx, lo: int, hi: int, depth: int) -> list[_Cut]:
    """Region statements that are direct children of the block ``[lo, hi)``. The block's base
    indent is its first code line's indent (as in the cutter); children are found one level down
    inside classes until ``MAX_REGION_DEPTH``."""
    ind = ctx.ind
    skel = ctx.lc.skeleton
    logical_end = ctx.lc.logical_end
    base: int | None = None
    for i in range(lo, hi):
        if ind[i] is not None:
            base = ind[i]
            break
    if base is None:
        return []
    cuts: list[_Cut] = []
    floor = lo  # leading comments may not reach above this line
    deco_start: int | None = None
    i = lo
    while i < hi:
        if ind[i] != base:
            i += 1
            continue
        stripped = skel[i][base:]
        end_of_logical = logical_end.get(i, i)
        if stripped.startswith("@"):
            if deco_start is None:
                deco_start = i
            i = end_of_logical + 1
            continue
        m = _HEADER_RE.match(stripped)
        if m is None:
            deco_start = None
            i = end_of_logical + 1
            continue
        first = deco_start if deco_start is not None else i
        deco_start = None
        cut = _cut_statement(ctx, first, i, m.group(1), m.group(2), base, floor, hi)
        if cut.kind == "class" and depth < MAX_REGION_DEPTH:
            cut.children = _cut_block(ctx, end_of_logical + 1, cut.end, depth + 1)
        cuts.append(cut)
        floor = cut.end
        i = cut.end
    return cuts


def _cut_statement(
    ctx: _Ctx,
    first: int,
    header: int,
    keyword: str,
    name: str,
    base: int,
    floor: int,
    hi: int,
) -> _Cut:
    lines = ctx.lines
    cls = ctx.lc.cls
    logical_end = ctx.lc.logical_end
    ind = ctx.ind
    prefix = _leading_ws(lines[first])
    code_end = logical_end.get(header, header) + 1
    # A def's suite comes from the cutter (following lines indented deeper than the header; blank,
    # comment, continuation and string-interior lines ride within, being empty in the skeleton).
    last = ctx.suite_end.get(header) if keyword == "def" else None
    if last is not None and last < hi:
        code_end = logical_end.get(last, last) + 1
    else:
        # A class (the cutter descends into classes rather than eliding them), or a def whose header
        # the cutter does not accept (no depth-0 ':' in broken source): the same suite rule.
        j = code_end
        while j < hi:
            w = ind[j]
            if w is not None:
                if w <= base:
                    break
                code_end = logical_end.get(j, j) + 1
                j = code_end
                continue
            j += 1
    # Trailing comments: deeper than the header, blank lines skipped (trimmed afterwards).
    end = code_end
    j = code_end
    while j < hi:
        c = cls[j]
        if c == "blank":
            j += 1
            continue
        if c == "comment" and (_indent_width(lines[j], 0, len(lines[j])) or 0) > base:
            j += 1
            end = j
            continue
        break
    # Leading comments: contiguous, same indent string, no blank line in between.
    start = first
    while start - 1 >= floor and cls[start - 1] == "comment" and _leading_ws(lines[start - 1]) == prefix:
        start -= 1
    kind: Literal["function", "class"] = "class" if keyword == "class" else "function"
    return _Cut(kind, name, start, header, code_end, end, prefix)


def _subtract(span: tuple[int, int], holes: Sequence[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    a, b = span
    cur = a
    for ha, hb in holes:
        if ha > cur:
            out.append((cur, ha))
        cur = max(cur, hb)
    if cur < b:
        out.append((cur, b))
    return tuple(out)


def _with_ordinals(cuts: Sequence[_Cut], parent: Key) -> list[tuple[Key, _Cut]]:
    seen: dict[str, int] = {}
    out: list[tuple[Key, _Cut]] = []
    for c in cuts:
        k = seen.get(c.name, 0) + 1
        seen[c.name] = k
        out.append(((*parent, Segment(c.name, k)), c))
    return out


def _emit(key: Key, cut: _Cut, out: list[PyRegion]) -> None:
    if cut.kind == "function":
        out.append(
            PyRegion(
                key,
                "function",
                cut.name,
                ((cut.start, cut.end),),
                cut.prefix,
                (cut.start, cut.end),
                cut.header,
                cut.code_end,
            )
        )
        return
    kids = _with_ordinals(cut.children, key)
    shell_key = (*key, Segment(SHELL_SEGMENT))
    out.append(
        PyRegion(
            key,
            "class",
            cut.name,
            (),
            cut.prefix,
            (cut.start, cut.end),
            cut.header,
            cut.code_end,
            (shell_key, *(k for k, _ in kids)),
        )
    )
    shell_spans = _subtract((cut.start, cut.end), [(c.start, c.end) for _, c in kids])
    out.append(PyRegion(shell_key, "shell", SHELL_SEGMENT, shell_spans, cut.prefix))
    for k, c in kids:
        _emit(k, c, out)


def _indents(skel: Sequence[str]) -> list[int | None]:
    """``_indent_width`` of every skeleton line (``None`` = empty), in one C-level pass per line."""
    return [None if (w := len(s) - len(s.lstrip(" \t"))) == len(s) else w for s in skel]


def _whole_file(lines: tuple[str, ...], eols: tuple[str, ...]) -> RegionTree:
    """The fallback: one ``@global`` region owning every line."""
    spans = ((0, len(lines)),) if lines else ()
    g = PyRegion((Segment(GLOBAL_SEGMENT),), "global", GLOBAL_SEGMENT, spans, "")
    return RegionTree(lines, eols, (g,), (0,) * len(lines), False)


def _segment(lines: tuple[str, ...], eols: tuple[str, ...]) -> RegionTree | None:
    lc = _lex_cached(lines)
    ind = lc.indents
    ctx = _Ctx(lines, lc, ind, _suites_by_header(lc.skeleton, ind))
    top = _cut_block(ctx, 0, len(lines), 0)
    keyed = _with_ordinals(top, ())
    gkey: Key = (Segment(GLOBAL_SEGMENT),)
    regions: list[PyRegion] = [
        PyRegion(
            gkey,
            "global",
            GLOBAL_SEGMENT,
            _subtract((0, len(lines)), [(c.start, c.end) for _, c in keyed]),
            "",
            children=tuple(k for k, _ in keyed),
        )
    ]
    for k, c in keyed:
        _emit(k, c, regions)
    # Sanity: every physical line owned by exactly one text-bearing region, so the tiles
    # reassemble the text byte-exactly.
    # Checked on the spans in line order (gaps, overlaps and out-of-range spans all fail).
    n = len(lines)
    owner: list[int] = []
    for a, b, idx in sorted((a, b, idx) for idx, r in enumerate(regions) for a, b in r.spans if b > a):
        if a != len(owner) or b > n:
            return None
        owner.extend([idx] * (b - a))
    if len(owner) != n:
        return None
    return RegionTree(lines, eols, tuple(regions), tuple(owner), lc.lexed_fully)


def segment(text: str) -> RegionTree:
    """Segment decoded Python ``text`` into a :class:`RegionTree`. Never raises; a cut that fails
    its sanity check is one whole-file ``@global`` region."""
    lines, eols = split_physical_lines(text)
    try:
        tree = _segment(lines, eols)
    except Exception:  # never raise: degrade to the whole-file region
        tree = None
    return _whole_file(lines, eols) if tree is None else tree


# --------------------------------------------------------------------------------------------
# Validation and structural diff
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SyntaxProblem:
    line: int
    msg: str

    def detail(self) -> dict[str, object]:
        """Detail for a ``SYNTAX`` result (``types.REQUIRED_DETAIL``)."""
        return {"line": self.line, "msg": self.msg}


def validate(unit_text: str) -> SyntaxProblem | None:
    """``None`` if ``unit_text`` passes the parser-free structural check, else the first problem
    (1-based line). Checks: null bytes, unterminated strings, unbalanced or mismatched brackets, a
    compound header (``def``/``class``/``if``/``for``/...) without its depth-0 ``:``, a block
    opener (a logical line ending in ``:``) with no indented block after it, unexpected indents and
    dedents that match no outer level. Not a compiler: other errors pass. Never raises."""
    try:
        return _validate(unit_text)
    except Exception as e:  # never raise
        return SyntaxProblem(0, f"validation failed: {type(e).__name__}")


def _validate(unit_text: str) -> SyntaxProblem | None:
    nul = unit_text.find("\x00")
    if nul != -1:
        return SyntaxProblem(unit_text.count("\n", 0, nul) + 1, "source code cannot contain null bytes")
    lines, _ = split_physical_lines(unit_text)
    lc = _lex_cached(lines)
    if lc.error is not None:
        return SyntaxProblem(lc.error[0] + 1, lc.error[1])
    levels = [0]
    opener: int | None = None  # line of a block opener still waiting for its indented block
    for i, (code, w) in enumerate(zip(lc.skeleton, lc.indents, strict=True)):
        if w is None:
            continue
        if opener is not None:
            if w <= levels[-1]:
                return SyntaxProblem(i + 1, f"expected an indented block after line {opener + 1}")
            levels.append(w)
            opener = None
        elif w > levels[-1]:
            return SyntaxProblem(i + 1, "unexpected indent")
        elif w < levels[-1]:
            while w < levels[-1]:
                levels.pop()
            if w != levels[-1]:
                return SyntaxProblem(i + 1, "unindent does not match any outer indentation level")
        stripped = code[w:]
        ends_colon = code.rstrip(_WS).endswith(":")
        # Brackets are balanced here (the lexer reported none open), so a trailing ":" is at depth 0.
        if not ends_colon and _is_header_keyword(stripped) and not stripped.startswith(("match ", "case ")):
            if _header_colon_end(code, w, len(code)) is None:
                return SyntaxProblem(i + 1, "expected ':'")
        if ends_colon:
            opener = i
    if opener is not None:
        return SyntaxProblem(max(len(lines), 1), f"expected an indented block after line {opener + 1}")
    return None


@dataclass(frozen=True, slots=True)
class StructuralDiff:
    """Region-level difference between two trees, matched by ``(qualname, ordinal)`` keys.

    ``renamed`` pairs ``(old_key, new_key)``: within one container, exactly one region removed and
    one added at the same position among the container's children (plan 02 section 3.4).
    """

    kept: tuple[Key, ...]
    added: tuple[Key, ...]
    removed: tuple[Key, ...]
    renamed: tuple[tuple[Key, Key], ...]

    @property
    def structural(self) -> bool:
        return bool(self.added or self.removed or self.renamed)


def _containers(tree: RegionTree) -> dict[Key | None, tuple[PyRegion, ...]]:
    out: dict[Key | None, tuple[PyRegion, ...]] = {None: tree.children_of(None)}
    for r in tree.regions:
        if r.kind == "class":
            out[r.key] = tree.children_of(r.key)
    return out


def diff_structure(old: RegionTree, new: RegionTree) -> StructuralDiff:
    old_c, new_c = _containers(old), _containers(new)
    old_keys = {r.key for kids in old_c.values() for r in kids}
    new_keys = {r.key for kids in new_c.values() for r in kids}
    renamed: list[tuple[Key, Key]] = []
    for ck in old_c.keys() & new_c.keys():
        o = [r.key for r in old_c[ck] if r.key not in new_keys]
        a = [r.key for r in new_c[ck] if r.key not in old_keys]
        if len(o) == 1 and len(a) == 1:
            oi = [r.key for r in old_c[ck]].index(o[0])
            ai = [r.key for r in new_c[ck]].index(a[0])
            if oi == ai and old.get(o[0]).kind == new.get(a[0]).kind:  # type: ignore[union-attr]
                renamed.append((o[0], a[0]))
    ren_old = {o for o, _ in renamed}
    ren_new = {a for _, a in renamed}

    def order(keys: set[Key], tree: RegionTree) -> tuple[Key, ...]:
        return tuple(r.key for r in tree.regions if r.key in keys)

    return StructuralDiff(
        kept=order(old_keys & new_keys, old),
        added=order(new_keys - old_keys - ren_new, new),
        removed=order(old_keys - new_keys - ren_old, old),
        renamed=tuple(renamed),
    )


class PythonSegmenter:
    """The ``Segmenter`` for ``.py`` / ``.pyi`` (plan 02 section 3.11)."""

    kind = "python"
    extensions = (".py", ".pyi")

    def segment(self, text: str) -> RegionTree:
        return segment(text)

    def validate(self, unit_text: str) -> SyntaxProblem | None:
        return validate(unit_text)
