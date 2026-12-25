"""Code stubber — indentation-based one-level splitter for Python source (epic k / k2, SOFT-1719).

**Parser-free (no ``ast``).** Our job is *stubbing* — a compact, expandable skeleton — not code
processing, so we don't need a real parse: ``segment`` already recognized this as code, and the
structure we elide is simply "a compound-statement **header** + its indented **suite**". Every header
line stays LITERAL (``def`` / ``async def`` / ``class`` / ``for`` / ``while`` / ``with`` / ``if`` /
``elif`` / ``else`` / ``try`` / ``except`` / ``finally`` and their async peers, plus decorators,
imports, blank lines and simple statements); each suite (the deeper-indented block under a header) is
elided into a :class:`Hole`. ONE level: nested compound statements inside an elided suite ride in that
hole and surface when the driver re-``split``s it. Decorators aren't headers themselves — they stay
literal and the decorated ``def``'s suite elides via the ``def`` header that follows.

Byte-exact (``untile(split(text, budget)) == text``); every suite is a strict sub-span (the header line
is outside it) so no ``Hole`` equals the whole text (termination). Reuses ``segment``'s parser-free
``_indent_width`` and mirrors its bracket-depth-0 colon logic, so the code stubber and ``segment`` agree
on what a header is. Nothing to elide (no compound statement) / a header scaffold that still exceeds the
budget → degrade to a general line-split (never a leaf for over-budget input). Never raises.
"""

from __future__ import annotations

from scigent.tool_cache._base import Hole, Part, get_stubber, register_stubber
from scigent.tool_cache.segment import _indent_width

# Compound-statement header prefixes: their indented suite elides. NOT headers (they stay literal): a
# decorator ``@…`` (the decorated def that follows is the header), imports, assignments, expressions.
_COMPOUND = (
    "async def ",
    "def ",
    "class ",
    "async for ",
    "for ",
    "async with ",
    "with ",
    "while ",
    "if ",
    "elif ",
    "else",
    "try",
    "except",
    "finally",
    "match ",
    "case ",
)

# Max class-body descent before we stop keeping method signatures literal and just elide the whole
# class suite as one hole (re-split surfaces the rest). Bounds the recursion so pathologically-deep
# class nesting can't blow Python's stack — real code nests classes only a few deep, so this never
# bites legit input.
_MAX_CLASS_DESCENT = 50

# Split _COMPOUND by whether the keyword is space-terminated (self-bounding, e.g. ``def ``/``for ``) or
# bare (``else``/``try``/``except``/``finally`` — need an explicit word boundary). The space-terminated
# set is the common case and is tested in one C call via ``startswith(tuple)``.
_SPACE_KW = tuple(kw for kw in _COMPOUND if kw.endswith(" "))
_BARE_KW = tuple(kw for kw in _COMPOUND if not kw.endswith(" "))


def _is_header_keyword(stripped: str) -> bool:
    """Does the stripped line content start with a compound-statement keyword *as a whole word*? The
    space-delimited entries (``def ``/``for ``/…) are self-bounding; the bare ones (``else``/``try``/
    ``except``/``finally``) must be followed by a boundary (``:``/``(``/whitespace/end) so an annotation
    like ``elsewhere: int`` or ``tryobj: dict`` doesn't prefix-match a keyword."""
    if stripped.startswith(_SPACE_KW):  # one C call for all the self-bounding keywords
        return True
    for kw in _BARE_KW:
        if stripped.startswith(kw):
            rest = stripped[len(kw) :]
            if rest == "" or rest[0] in ":( \t":
                return True
    return False


def _physical_lines(text: str) -> list[tuple[int, int]]:
    """``(start, end_excl_newline)`` of each physical line, covering the whole text (the final line has
    no trailing newline)."""
    lines: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i <= n:
        nl = text.find("\n", i)
        if nl == -1:
            lines.append((i, n))
            break
        lines.append((i, nl))
        i = nl + 1
    return lines


def _header_colon_end(text: str, start: int, stop: int) -> int | None:
    """From ``start``, scan (string / escape / bracket aware) for the first ``:`` at bracket-depth 0
    within ``[start, stop)`` — the terminator of a compound-statement header. Handles multi-line /
    wrapped signatures (newlines sit inside the open parens, at depth > 0, so they don't end the
    header). Return the index just after that ``:``, or ``None`` if the logical header line ends (a
    depth-0 newline) or ``stop`` is reached first — i.e. this line isn't really a header."""
    depth = 0
    quote = ""
    i = start
    while i < stop:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "\"'":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            if c == ":":
                return i + 1
            if c == "\n":
                return None  # logical line ended without a depth-0 ':' -> not a header
        i += 1
    return None


def _suite_spans(text: str) -> list[tuple[int, int]]:
    """Parser-free ``(start, end)`` spans of the SUITES to elide, in order.

    A header is a line whose logical line ends with a depth-0 ``:`` (found by :func:`_header_colon_end`,
    so wrapped signatures work) and starts with a compound keyword; its suite is the following block
    indented deeper (blank lines ride within). Most compound statements elide their whole suite as one
    hole (the header line stays literal). A **``class``** is the exception — we DESCEND into its body so
    each method's *signature* stays literal and only the method *bodies* elide (the class API surface is
    the preview). One level otherwise: nested compound statements inside an elided suite ride in its hole
    and surface on re-split."""
    lines = _physical_lines(text)
    # Precompute each line's indent ONCE (None = blank). Passing this down means the recursive descent
    # into ``class`` bodies never re-scans leading whitespace — the whole pass is O(n) instead of
    # O(depth²) on deeply-nested classes.
    line_indents = [_indent_width(text, s, e) for (s, e) in lines]
    spans: list[tuple[int, int]] = []
    _collect_suites(text, lines, line_indents, 0, len(lines), spans, 0)
    return spans


def _collect_suites(
    text: str,
    lines: list[tuple[int, int]],
    line_indents: list[int | None],
    lo: int,
    hi: int,
    spans: list[tuple[int, int]],
    depth: int,
) -> None:
    """Collect suite spans for the block ``lines[lo:hi]`` at its base indent, appending to ``spans`` in
    source order. Recurses into ``class`` bodies (method signatures stay literal). The base indent is the
    first non-blank line's indent (its statements' level) — O(1), no min-scan; a descent block is only
    ever lines indented deeper than the parent, so its first statement is the shallowest."""
    base: int | None = None
    for idx in range(lo, hi):
        if line_indents[idx] is not None:
            base = line_indents[idx]
            break
    if base is None:
        return
    n = len(text)
    k = lo
    while k < hi:
        ind = line_indents[k]
        if ind is None or ind != base:
            k += 1
            continue
        s, e = lines[k]
        stripped = text[s + ind : e]
        if not _is_header_keyword(stripped):
            k += 1
            continue
        hdr_end = _header_colon_end(text, s + ind, n)
        if hdr_end is None:
            k += 1
            continue
        while k < hi and lines[k][1] < hdr_end:  # header may wrap — advance to the line with its colon
            k += 1
        # Suite block = following lines indented deeper than base (blank lines ride within): [j0, j).
        j0 = k + 1
        j = j0
        suite_start: int | None = None
        last_code_end: int | None = None
        while j < hi:
            wj = line_indents[j]
            if wj is None:  # blank line -> provisional
                j += 1
                continue
            if wj > base:
                if suite_start is None:
                    suite_start = lines[j][0]
                last_code_end = lines[j][1]
                j += 1
                continue
            break  # dedent back to <= base -> the suite ends
        if suite_start is not None:
            if stripped.startswith("class ") and depth < _MAX_CLASS_DESCENT:
                # descend: method sigs literal, bodies elide (pass the precomputed indents — no re-scan)
                _collect_suites(text, lines, line_indents, j0, j, spans, depth + 1)
            elif last_code_end is not None and last_code_end > suite_start:
                # a non-class compound (or a class too deeply nested to descend) -> elide its whole suite
                spans.append((suite_start, last_code_end))
        k = j


def _disjoint(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort by start and drop overlaps so the spans stay a strictly increasing, non-overlapping
    partition (tiling requires that). Source order already holds, but be defensive."""
    out: list[tuple[int, int]] = []
    last_end = -1
    for start, end in sorted(spans):
        if start >= last_end:
            out.append((start, end))
            last_end = end
    return out


def _tile(text: str, spans: list[tuple[int, int]]) -> tuple[Part, ...]:
    """Partition ``text`` into literal + Hole parts by the (sorted, disjoint) elide ``spans``.

    Everything outside a span is a literal; each span becomes ``Hole(text[start:end])``. The parts tile
    ``text`` contiguously with no gaps/overlaps, so ``untile(parts) == text`` byte-exact. Empty literal
    gaps (adjacent spans, or a span touching an edge) are dropped."""
    parts: list[Part] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(text[cursor:start])
        parts.append(Hole(text[start:end]))
        cursor = end
    if cursor < len(text):
        parts.append(text[cursor:])
    return tuple(parts)


class CodeStubber:
    """Indentation-based one-level splitter for Python source: headers literal, every suite elided."""

    kind = "code"

    def split(self, text: str, *, budget: int, fmt: str = "") -> tuple[Part, ...]:
        # ``fmt`` (always "python" for code) is unused — the indentation scan is the authority. Accepted
        # for the uniform Stubber signature.
        # Whole text fits the budget, or nothing worth eliding (empty / whitespace) -> leaf.
        if len(text) <= budget or not text.strip():
            return (text,)
        spans = _disjoint(_suite_spans(text))
        if not spans:
            # No compound statement (bare imports / assignments / expressions, or a mixed-indent
            # re-split fragment): degrade to a general line-split rather than a leaf, so it still drills.
            return get_stubber("general").split(text, budget=budget)
        # Elide every suite (headers stay literal). If the header scaffold alone still exceeds budget
        # (a module of very many tiny statements), that's a known under-stub — a parser-free member-cut
        # is a follow-up; byte-exact tiling keeps it safe.
        return _tile(text, spans)


register_stubber(CodeStubber())
