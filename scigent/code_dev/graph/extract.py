"""Per-region facts for the addressable graph (plan 04 section 3.3, build item GR2).

Owner decisions that shape this module (``docs/plans/DECISIONS_2026-12-24.md``):

* **Parser-free (option A).** No ``ast``, no ``tokenize``, no tree-sitter. One regex pass masks
  string literals and comments (length-preserving), a line scanner joins physical lines by
  bracket depth into logical lines, and indentation gives the block structure. Only header-shaped
  lines are looked at closely: ``def``/``class`` headers (a tokenless fast path for the common
  shape), decorators, ``import``/``from`` (parenthesised, multi-line and relative forms),
  ``global``/``nonlocal``, and compound headers. It never raises: broken source (mid-edit) yields
  best-effort facts plus the ``syntax_error`` flag.
* **Q12 graph scope.** The graph is addressing plus explicit imports, so this extracts only
  **defs, imports, bases and the bindings the resolver needs**. No call shapes, no loads, no
  inferred anything. Finding callers is ``code_search``'s job. A function region whose body has
  no def/class/import/global/nonlocal/decorator line stops after its header and docstring.

Input is one region's text as the buffer stores it (:class:`RegionView.text`, dedented; raw
indented text works too) and the region's kind. Output is an immutable :class:`RegionFacts`:

* ``owner``: the region's own ``def``/``class`` header (a function region's def, a shell's class),
  with signature, first docstring line, decorators, bases and flags; ``None`` for ``@global``.
* ``defs``: every other def/class inside the region (nested defs, conditional defs kept in
  ``@global`` or a shell, a nested class's methods inside its shell), addressed by a nested path
  below the region (``inner``, ``inner/deeper``, ``f#2``: the ``/`` part of the id grammar,
  :mod:`scigent.code_dev.graph.ids`), with ordinals per enclosing scope in source order.
* ``imports``: ``import`` / ``from ... import`` with level, module, names, aliases and scope.
* ``scopes``: names bound per scope and the ``global`` / ``nonlocal`` declarations. Module and
  class scopes record every binding (assignments, ``for`` / ``with`` / ``except`` targets, walrus,
  imports, def/class names): the resolver's namespace. Function scopes record only params,
  imports and nested def/class names (no tool needs body-local assignments).
* ``all_names``: a literal ``__all__`` (module scope), for star-import resolution.

Lines are 1-based and relative to the region text; ``slice`` values are character offsets into
it (what :class:`~scigent.code_dev.graph.model.RegionRef.slice` carries for nested nodes).
Mapping to file lines is the service's job. Everything is in source order or sorted, so the same
text always gives equal facts.
"""

from __future__ import annotations

import bisect
import keyword
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from scigent.code_dev.buffer.types import FileSnapshot, RegionId, RegionKind, RegionView, Segment
from scigent.code_dev.graph.ids import NESTED_SEP
from scigent.code_dev.graph.model import content_gen

__all__ = [
    "PY_SUFFIXES",
    "SIG_MAX",
    "DefFact",
    "ImportFact",
    "RegionFacts",
    "ScopeFacts",
    "empty_facts",
    "extract",
    "extract_region",
    "extract_snapshot",
    "is_python_path",
]

SIG_MAX = 160
PY_SUFFIXES = (".py", ".pyi", ".pyw")

DefKind = Literal["function", "class"]
ScopeKind = Literal["module", "class", "function"]
Path = tuple[Segment, ...]


# --------------------------------------------------------------------------------------------
# Facts
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DefFact:
    """One ``def`` / ``async def`` / ``class``. ``path == ()`` is the region's own header."""

    path: Path
    name: str
    kind: DefKind
    span: tuple[int, int]  # 1-based inclusive region-text lines, first decorator through suite
    slice: tuple[int, int]  # [start, end) char offsets in the region text (line start .. last code)
    sig: str  # "async def f(a, b=1) -> int" / "class C(Base, metaclass=M)", <= SIG_MAX chars
    doc1: str = ""
    decorators: tuple[str, ...] = ()
    bases: tuple[str, ...] = ()  # class only: positional base expressions as written
    keywords: tuple[tuple[str, str], ...] = ()  # class only: (name, value), e.g. ("metaclass", "ABCMeta")
    flags: frozenset[str] = frozenset()  # async decorated property staticmethod classmethod overload
    #                                      conditional type_checking syntax_error

    @property
    def nested(self) -> str:
        """The nested-path suffix of the id grammar (``"inner/deeper#2"``); ``""`` for the owner."""
        return NESTED_SEP.join(s.render() for s in self.path)


@dataclass(frozen=True, slots=True)
class ImportFact:
    """One imported module clause. ``import a.b as c, d`` gives two facts; ``from`` gives one."""

    module: str  # dotted; "" for ``from . import x``
    level: int  # leading dots of a relative import
    names: tuple[tuple[str, str | None], ...]  # from-import (name, alias); () for a plain import
    alias: str | None  # plain ``import a.b as c``
    line: int  # 1-based, region-relative
    scope: Path  # () = the region's top scope; else the enclosing def's nested path
    flags: frozenset[str] = frozenset()  # star from conditional type_checking local

    @property
    def is_from(self) -> bool:
        return bool(self.names) or "star" in self.flags or self.level > 0

    @property
    def bound_names(self) -> tuple[str, ...]:
        """Names this import binds in its scope (``import a.b`` binds ``a``; star binds none known)."""
        if self.is_from:
            return tuple(alias or name for name, alias in self.names)
        if self.alias:
            return (self.alias,)
        return (self.module.partition(".")[0],)


@dataclass(frozen=True, slots=True)
class ScopeFacts:
    """Names bound in one scope. ``bound`` excludes names declared ``global`` / ``nonlocal``."""

    path: Path  # () = the region's top scope (module, the shell's class body, the region's def)
    kind: ScopeKind
    params: tuple[str, ...] = ()  # in declaration order
    bound: tuple[str, ...] = ()  # sorted
    globals: tuple[str, ...] = ()  # sorted
    nonlocals: tuple[str, ...] = ()  # sorted

    def shadows(self, module_names: Iterable[str]) -> tuple[str, ...]:
        """Locals of a function scope that shadow the given module-level names (sorted)."""
        if self.kind != "function":
            return ()
        return tuple(sorted(set(self.bound) & set(module_names)))


@dataclass(frozen=True, slots=True)
class RegionFacts:
    kind: RegionKind
    owner: DefFact | None = None
    defs: tuple[DefFact, ...] = ()
    imports: tuple[ImportFact, ...] = ()
    scopes: tuple[ScopeFacts, ...] = ()
    all_names: tuple[str, ...] | None = None  # literal __all__, module scope only
    flags: frozenset[str] = frozenset()  # syntax_error dynamic_all no_header
    gen: str = ""
    lines: int = 0
    _scope_index: Mapping[Path, int] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._scope_index.update({s.path: i for i, s in enumerate(self.scopes)})

    def scope(self, path: Path = ()) -> ScopeFacts | None:
        i = self._scope_index.get(path)
        return None if i is None else self.scopes[i]

    def def_at(self, nested: str) -> DefFact | None:
        """The def with this nested-path suffix (``""`` = owner)."""
        if not nested:
            return self.owner
        for d in self.defs:
            if d.nested == nested:
                return d
        return None

    @property
    def bases(self) -> tuple[tuple[Path, str], ...]:
        """Every base-class expression in the region as ``(class path, expr)``, source order."""
        out = [((), b) for b in self.owner.bases] if self.owner else []
        out += [(d.path, b) for d in self.defs for b in d.bases]
        return tuple(out)

    @property
    def syntax_error(self) -> bool:
        return "syntax_error" in self.flags


def empty_facts(kind: RegionKind, text: str = "") -> RegionFacts:
    return RegionFacts(kind=kind, gen=content_gen(text), lines=_count_lines(text))


# --------------------------------------------------------------------------------------------
# Lexer: tokens and logical lines
# --------------------------------------------------------------------------------------------

# Tokens of a masked logical line: a string literal is its \x01 run plus any prefix letters,
# comments and line breaks are whitespace already.
_TOKEN_RE = re.compile(
    r"""
     [ \t\f\r\n]+
    |(?P<str>(?:[rRbBuUfFtT]{1,2})?\x01+)
    |(?P<name>[^\W\d]\w*)
    |(?P<num>\.?\d(?:[\w.]|(?<=[eE])[+-])*)
    |(?P<op>->|\*\*=|//=|>>=|<<=|:=|==|!=|<=|>=|\.\.\.|\*\*|//|<<|>>|[-+*/%@&|^]=
        |[()\[\]{}:;,.=@<>~+\-*/%&|^!])
    |(?P<other>.)
    """,
    re.X | re.S,
)
_EOL_RE = re.compile(r"\r\n|\r|\n")
_HEADER_LINE_RE = re.compile(r"[ \t\f]*(?:async[ \t\f]+)?(?:def|class)[ \t\f]+[^\W\d]")
_OPEN, _CLOSE = "([{", ")]}"
_AUG = frozenset({"+=", "-=", "*=", "/=", "//=", "%=", "@=", "&=", "|=", "^=", ">>=", "<<=", "**="})
_COMPOUND = frozenset({"if", "elif", "else", "for", "while", "try", "except", "finally", "with"})
_PROPERTY_DECOS = frozenset({"property", "cached_property", "functools.cached_property"})
_PREFIX_CHARS = "rRbBuUfFtT"
# Compound headers whose header part binds nothing (no targets): with no inline body, no tokens.
_BARE_HEADERS = frozenset({"if", "elif", "else", "while", "try", "finally", "match", "case"})
# Logical lines that always go through the tokenizer, in every scope (cheap: headers and imports).
_HEADER_WORDS = frozenset({"def", "class", "async", "import", "from", "global", "nonlocal"})
_FIRST_WORD_RE = re.compile(r"[^\W\d]\w*")
_LINE_RE = re.compile(r"[^\r\n]+")
# A masked line that can yield a fact inside a function body (see ``_Walker.run``'s early stop).
_INNER_RE = re.compile(
    r"^[ \t\f]*(?:@|(?:def|class|async|import|from|global|nonlocal)\b)"  # a line that starts with one
    r"|[;:][ \t\f]*(?:import|from|global|nonlocal)\b",  # or carries one after ";" / an inline-body ":"
    re.M,
)
# Depth-0 "=" / ":" candidates of a module- or class-level statement (where its targets end).
_BIND_SCAN_RE = re.compile(r"[()\[\]{}=:]")

# Masking: string literals (single or triple quoted, from the opening quote; a prefix such as ``rb``
# stays as letters) become \x01 runs, comments and backslash continuations become spaces.
# Length-preserving, so every offset into the masked text is an offset into the original, and a
# multi-line string or a continuation joins its physical lines. Every alternative starts with a
# rare character (quote, ``#``, backslash), so the regex engine skips ordinary code quickly.
_MASK_RE = re.compile(
    r"""
     (?P<s>
        (?:'''[^'\\]*(?:(?:\\.|'(?!''))[^'\\]*)*(?:'''|(?P<u3>\Z))
          |\"\"\"[^"\\]*(?:(?:\\.|"(?!""))[^"\\]*)*(?:\"\"\"|(?P<u4>\Z))
          |'[^'\\\r\n]*(?:\\(?:\r\n|.)[^'\\\r\n]*)*(?:'|(?P<u1>))
          |"[^"\\\r\n]*(?:\\(?:\r\n|.)[^"\\\r\n]*)*(?:"|(?P<u2>))
        )
     )
    |(?P<c>\#[^\r\n]*)
    |(?P<k>\\(?:\r\n|\r|\n))
    """,
    re.X | re.S,
)
_STR_MARK = "\x01"
_MASK_STRIP = _STR_MARK + " \t\f" + _PREFIX_CHARS


class _Tok(NamedTuple):
    kind: str  # name str num op other
    text: str
    start: int
    end: int


def _indent_width(ws: str) -> int:
    return len(ws.replace("\f", "").expandtabs(8)) if "\t" in ws or "\f" in ws else len(ws)


# The characters every ``_MASK_RE`` alternative starts with: the scan jumps between them in C.
_MASK_START_RE = re.compile(r"['\"#\\]")


def _mask(text: str) -> tuple[str, list[int], list[int], bool]:
    """``text`` with strings, comments and continuations masked (see ``_MASK_RE``), plus the
    string literals' start and end offsets (sorted) and whether one was unterminated. One left-to-
    right pass, the same as ``_MASK_RE.sub``: every alternative starts with a quote, ``#`` or a
    backslash, so only those positions are tried (a failed try moves one character on). Nested
    quotes inside an f-string replacement field are best-effort. Never raises."""
    starts: list[int] = []
    ends: list[int] = []
    error = False
    pieces: list[str] = []
    seg = pos = 0
    search, match = _MASK_START_RE.search, _MASK_RE.match
    while True:
        m = search(text, pos)
        if m is None:
            break
        p = m.start()
        mm = match(text, p)
        if mm is None:  # e.g. a backslash that does not end a line
            pos = p + 1
            continue
        e = mm.end()
        pieces.append(text[seg:p])
        if mm.lastgroup == "s":
            starts.append(p)
            ends.append(e)
            if mm.group("u1", "u2", "u3", "u4") != (None, None, None, None):
                error = True
            pieces.append(_STR_MARK * (e - p))
        else:
            pieces.append(" " * (e - p))
        seg = pos = e
    if not pieces:
        return text, starts, ends, error
    pieces.append(text[seg:])
    return "".join(pieces), starts, ends, error


def _lone_cr(masked: str) -> bool:
    return "\r" in masked and masked.count("\r") != masked.count("\r\n")


def _physical(masked: str) -> Iterator[tuple[int, str]]:
    if _lone_cr(masked):
        for m in _LINE_RE.finditer(masked):
            yield m.start(), m.group()
        return
    ls = 0
    for line in masked.split("\n"):
        yield ls, line
        ls += len(line) + 1


def _logical_lines(masked: str, error_out: list[bool]) -> Iterator[tuple[int, int, int]]:
    """Logical lines of masked text as ``(start, end, indent)``: ``start`` is the first code
    character, ``end`` just past the last, ``indent`` the expanded width of the leading whitespace.
    Bracket depth joins physical lines; an unclosed bracket never swallows a following def/class
    header at or left of the open line's indent (that resets the depth and reports an error).
    Lazy, so a caller may stop early; once exhausted, ``error_out[0]`` says whether a bracket was
    left open or recovered from."""
    depth = 0
    error = False
    cur_start = cur_end = cur_indent = -1
    for ls, line in _physical(masked):
        body = line.lstrip(" \t\f")
        if not body or body == "\r":
            continue
        s = ls + len(line) - len(body)
        e = ls + len(line.rstrip(" \t\f\r"))
        if depth == 0:
            if cur_start >= 0:
                yield cur_start, cur_end, cur_indent
            cur_start, cur_end, cur_indent = s, e, _indent_width(line[: s - ls])
        elif _HEADER_LINE_RE.match(line) and _indent_width(line[: s - ls]) <= cur_indent:
            yield cur_start, cur_end, cur_indent
            cur_start, cur_end, cur_indent = s, e, _indent_width(line[: s - ls])
            depth, error = 0, True
        else:
            cur_end = e
        c = body.count
        net = c("(") - c(")") + c("[") - c("]") + c("{") - c("}")
        if net:
            depth += net
            if depth < 0:
                depth = 0
    if cur_start >= 0:
        yield cur_start, cur_end, cur_indent
    error_out[0] = error or depth > 0


def _balanced(masked: str) -> bool:
    c = masked.count
    return c("(") == c(")") and c("[") == c("]") and c("{") == c("}")


def _bind_end(masked: str, start: int, end: int) -> int:
    """Just past the last depth-0 ``=`` / ``:`` of a statement (binding targets all lie before
    it); ``-1`` if it has none."""
    depth = 0
    last = -1
    for m in _BIND_SCAN_RE.finditer(masked, start, end):
        c = m.group()
        if c in _OPEN:
            depth += 1
        elif c in _CLOSE:
            depth = depth - 1 if depth else 0
        elif depth == 0:
            last = m.end()
    return last


def _tokens(text: str, masked: str, start: int, end: int) -> list[_Tok]:
    """Tokens of one logical line ``text[start:end]``, read off its masked twin (so strings,
    comments and continuations are already resolved); token texts come from ``text``."""
    toks: list[_Tok] = []
    for m in _TOKEN_RE.finditer(masked, start, end):
        kind = m.lastgroup
        if kind is not None:
            s, e = m.span()
            toks.append(_Tok(kind, text[s:e], s, e))
    return toks


# --------------------------------------------------------------------------------------------
# Token helpers
# --------------------------------------------------------------------------------------------


def _is(t: _Tok | None, text: str) -> bool:
    return t is not None and t.kind in ("op", "name") and t.text == text


def _depth0(toks: Sequence[_Tok]) -> list[int]:
    """Bracket depth before each token."""
    out = []
    d = 0
    for t in toks:
        if t.kind == "op" and t.text in _CLOSE:
            d = max(0, d - 1)
        out.append(d)
        if t.kind == "op" and t.text in _OPEN:
            d += 1
    return out


def _split(toks: Sequence[_Tok], sep: str) -> list[list[_Tok]]:
    if not any(t.text == sep for t in toks):
        return [list(toks)] if toks else []
    parts: list[list[_Tok]] = [[]]
    for t, d in zip(toks, _depth0(toks), strict=True):
        if d == 0 and t.kind == "op" and t.text == sep:
            parts.append([])
        else:
            parts[-1].append(t)
    return [p for p in parts if p]


def _header_colon(toks: Sequence[_Tok]) -> int | None:
    """Index of a compound header's colon (depth 0, skipping lambda colons)."""
    lambdas = 0
    for i, (t, d) in enumerate(zip(toks, _depth0(toks), strict=True)):
        if d:
            continue
        if t.kind == "name" and t.text == "lambda":
            lambdas += 1
        elif t.kind == "op" and t.text == ":":
            if lambdas:
                lambdas -= 1
            else:
                return i
    return None


def _render(toks: Sequence[_Tok]) -> str:
    """Tokens as one line: original spacing collapsed to single spaces, none inside brackets' edges."""
    parts: list[str] = []
    prev: _Tok | None = None
    for t in toks:
        if prev is not None and t.start > prev.end and prev.text not in _OPEN and t.text not in _CLOSE + ",":
            parts.append(" ")
        parts.append(" ".join(t.text.split()) if t.kind == "str" and "\n" in t.text else t.text)
        prev = t
    return "".join(parts)


def _truncate(s: str) -> str:
    return s if len(s) <= SIG_MAX else s[: SIG_MAX - 3] + "..."


def _string_value(tok_text: str) -> str | None:
    """Contents of a simple string literal (escape sequences left as written)."""
    body = tok_text.lstrip("rRbBuUfFtT")
    for q in ('"""', "'''", '"', "'"):
        if body.startswith(q) and body.endswith(q) and len(body) >= 2 * len(q):
            return body[len(q) : -len(q)]
    return None


def _target_names(toks: Sequence[_Tok]) -> list[str]:
    """Names bound by an assignment target (tuple/list/star unpacking); attribute and subscript
    targets bind nothing."""
    names: list[str] = []
    skip = 0
    prev: _Tok | None = None
    for i, t in enumerate(toks):
        if skip:
            if t.kind == "op" and t.text in _OPEN:
                skip += 1
            elif t.kind == "op" and t.text in _CLOSE:
                skip -= 1
            prev = t
            continue
        if t.kind == "op" and t.text in _OPEN:
            trailer = prev is not None and (
                (prev.kind in ("name", "str", "num") and not keyword.iskeyword(prev.text)) or prev.text in _CLOSE
            )
            if trailer:
                skip = 1
        elif t.kind == "name" and not keyword.iskeyword(t.text):
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if not _is(prev, ".") and not (nxt is not None and nxt.kind == "op" and nxt.text in (".", "(", "[")):
                names.append(t.text)
        prev = t
    return names


def _dotted(toks: Sequence[_Tok]) -> str:
    return "".join(t.text for t in toks if t.kind == "name" or _is(t, "."))


def _name_alias(toks: Sequence[_Tok]) -> tuple[str, str | None]:
    for i, t in enumerate(toks):
        if _is(t, "as"):
            alias = toks[i + 1].text if i + 1 < len(toks) and toks[i + 1].kind == "name" else None
            return _dotted(toks[:i]), alias
    return _dotted(toks), None


def _literal_names(toks: Sequence[_Tok]) -> list[str] | None:
    """``["a", "b"]`` / ``("a",)`` / ``"a"`` as names; ``None`` if not a literal of strings."""
    inner = list(toks)
    if inner and (_is(inner[0], "(") or _is(inner[0], "[")):
        if not (inner[-1].kind == "op" and inner[-1].text in ")]"):
            return None
        inner = inner[1:-1]
    out: list[str] = []
    for part in _split(inner, ","):
        if len(part) != 1 or part[0].kind != "str":
            return None
        v = _string_value(part[0].text)
        if v is None:
            return None
        out.append(v)
    return out


class _Header(NamedTuple):
    """A parsed ``def`` / ``class`` header (``name`` is never a keyword)."""

    kind: DefKind
    name: str
    is_async: bool
    start: int  # offset of ``async`` / ``def`` / ``class``
    colon_end: int  # just past the header's colon (or its last token when the colon is missing)
    has_colon: bool
    sig: str  # rendered header without the colon, untruncated
    params: tuple[str, ...]
    bases: tuple[str, ...]
    keywords: tuple[tuple[str, str], ...]


def _header_from_tokens(header: Sequence[_Tok], kw: str) -> _Header | None:
    kind: DefKind = "class" if kw == "class" else "function"
    kw_i = 1 if header[0].text == "async" else 0
    name_tok = header[kw_i + 1] if kw_i + 1 < len(header) else None
    if name_tok is None or name_tok.kind != "name" or keyword.iskeyword(name_tok.text):
        return None
    has_colon = _is(header[-1], ":")
    sig_toks = header[:-1] if has_colon else header
    # Parenthesised part right after the name: params for a def, bases for a class.
    args: Sequence[_Tok] = ()
    j = kw_i + 2
    if j < len(header) and _is(header[j], "("):
        d = _depth0(header)
        k = j + 1
        while k < len(header) and not (d[k] == d[j] and _is(header[k], ")")):
            k += 1
        args = header[j + 1 : k]
    bases: list[str] = []
    keywords: list[tuple[str, str]] = []
    params: list[str] = []
    for part in _split(args, ","):
        if kind == "class":
            if len(part) >= 3 and part[0].kind == "name" and _is(part[1], "="):
                keywords.append((part[0].text, _render(part[2:])))
            elif not _is(part[0], "**"):
                bases.append(_render(part))
        else:
            p = part[1:] if part[0].kind == "op" and part[0].text in ("*", "**") else part
            if p and p[0].kind == "name" and not keyword.iskeyword(p[0].text):
                params.append(p[0].text)
    return _Header(
        kind,
        name_tok.text,
        bool(kw_i),
        header[0].start,
        header[-1].end,
        has_colon,
        _render(sig_toks),
        tuple(params),
        tuple(bases),
        tuple(keywords),
    )


_FAST_HEADER_RE = re.compile(r"(async[ \t\f]+)?(def|class)[ \t\f\r\n]+([^\W\d]\w*)[ \t\f\r\n]*")
_ARG_SCAN_RE = re.compile(r"[()\[\]{},]")
_LEAD_NAME_RE = re.compile(r"[^\W\d]\w*")
_KEYWORD_ARG_RE = re.compile(r"([^\W\d]\w*)[ \t\f\r\n]*=(?!=)")
_OPEN_SPACE_RE = re.compile(r"([(\[{]) ")
_SPACE_CLOSE_RE = re.compile(r" ([)\]},])")


def _render_plain(s: str) -> str:
    """:func:`_render` for code without string literals: whitespace runs become one space, none
    just inside brackets or before a comma."""
    out = " ".join(s.split())
    if " " in out:
        out = _SPACE_CLOSE_RE.sub(r"\1", _OPEN_SPACE_RE.sub(r"\1", out))
    return out


def _header_fast(masked: str, start: int, end: int) -> _Header | None:
    """The common header shape without tokens: ``[async] def|class name[(...)][-> ...]:`` with no
    string literal, walrus or inline body. ``None`` means "use the token path" (never a verdict)."""
    if masked[end - 1] != ":":
        return None
    h = masked[start : end - 1]
    if _STR_MARK in h or ":=" in h:
        return None
    m = _FAST_HEADER_RE.match(h)
    if m is None or keyword.iskeyword(m.group(3)):
        return None
    kind: DefKind = "class" if m.group(2) == "class" else "function"
    parts: list[str] = []
    pos = m.end()
    if kind == "function" and not h.startswith("(", pos):
        return None
    if pos < len(h) and h[pos] == "(":
        depth = 0
        last = pos + 1
        close = -1
        for b in _ARG_SCAN_RE.finditer(h, pos):
            c = b.group()
            if c in _OPEN:
                depth += 1
            elif c in _CLOSE:
                depth -= 1
                if depth == 0:
                    close = b.start()
                    break
            elif depth == 1:
                parts.append(h[last : b.start()])
                last = b.end()
        if close < 0:
            return None
        parts.append(h[last:close])
        rest = h[close + 1 :].strip()
    else:
        rest = h[pos:].strip()
    if rest and (kind == "class" or not rest.startswith("->")):
        return None  # only "-> annotation" may follow a def's parameters; nothing a class's bases
    params: list[str] = []
    bases: list[str] = []
    keywords: list[tuple[str, str]] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if kind == "class":
            kw = _KEYWORD_ARG_RE.match(part)
            if kw is not None and part[kw.end() :].strip():
                keywords.append((kw.group(1), _render_plain(part[kw.end() :])))
            elif not part.startswith("**"):
                bases.append(_render_plain(part))
        else:
            p = part[2:] if part.startswith("**") else part[1:] if part.startswith("*") else part
            n = _LEAD_NAME_RE.match(p.lstrip())
            if n is not None and not keyword.iskeyword(n.group()):
                params.append(n.group())
    return _Header(
        kind,
        m.group(3),
        m.group(1) is not None,
        start,
        end,
        True,
        _render_plain(h),
        tuple(params),
        tuple(bases),
        tuple(keywords),
    )


# --------------------------------------------------------------------------------------------
# Block walker
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Scope:
    path: Path
    kind: ScopeKind
    params: list[str] = field(default_factory=list)
    bound: set[str] = field(default_factory=set)
    globals: set[str] = field(default_factory=set)
    nonlocals: set[str] = field(default_factory=set)
    child_counts: dict[str, int] = field(default_factory=dict)

    def freeze(self) -> ScopeFacts:
        decl = self.globals | self.nonlocals
        return ScopeFacts(
            self.path,
            self.kind,
            tuple(self.params),
            tuple(sorted(self.bound - decl)),
            tuple(sorted(self.globals)),
            tuple(sorted(self.nonlocals)),
        )


@dataclass(slots=True)
class _Block:
    level: int  # 2 * indent (inline bodies sit at 2 * indent + 1)
    kind: Literal["def", "other"]
    type_checking: bool = False
    scope: _Scope | None = None
    fact: dict | None = None  # DefFact fields under construction
    expect_doc: bool = False
    last_end: int = 0


class _Walker:
    def __init__(self, text: str, region_kind: RegionKind) -> None:
        self.text = text
        self.region_kind = region_kind
        root_kind: ScopeKind = {"function": "function", "shell": "class"}.get(region_kind, "module")  # type: ignore[assignment]
        self.root = _Scope((), root_kind)
        self.scopes: list[_Scope] = [self.root]
        self.stack: list[_Block] = []
        self.defs: list[dict] = []
        self.owner: dict | None = None
        self.imports: list[ImportFact] = []
        self.all_names: list[str] | None = None
        self.dynamic_all = False
        self.bad_header = False
        self.decos: list[tuple[str, int]] = []  # (text, start offset)
        self._line_starts: list[int] | None = None
        self.lf = "\r" not in text  # LF-only text: line numbers by counting, no table

    # -- positions --------------------------------------------------------------------------
    @property
    def line_starts(self) -> list[int]:
        if self._line_starts is None:  # built on first use: most lines never need a number
            self._line_starts = [0] + [m.end() for m in _EOL_RE.finditer(self.text)]
        return self._line_starts

    def line_of(self, off: int) -> int:
        if self.lf:
            return self.text.count("\n", 0, off) + 1
        return bisect.bisect_right(self.line_starts, off)

    def line_start(self, off: int) -> int:
        if self.lf:
            return self.text.rfind("\n", 0, off) + 1
        return self.line_starts[self.line_of(off) - 1]

    # -- scope context ----------------------------------------------------------------------
    def scope(self) -> _Scope:
        for b in reversed(self.stack):
            if b.scope is not None:
                return b.scope
        return self.root

    def guarded(self) -> tuple[bool, bool]:
        """(conditional, type_checking) for a statement at the current position."""
        cond = False
        for b in reversed(self.stack):
            if b.kind == "def":
                break
            cond = True
        return cond, any(b.type_checking for b in self.stack)

    # -- driver -----------------------------------------------------------------------------
    def run(self) -> None:
        """One pass over the masked logical lines. Only header-shaped lines (decorators,
        ``def``/``class``, imports, ``global``/``nonlocal``, compound headers with targets or an
        inline body) and, outside function scopes, binding statements are tokenized; every other
        line costs a first-word match and the block bookkeeping."""
        text = self.text
        masked, self.str_starts, self.str_ends, str_error = _mask(text)
        self.masked = masked
        line_error = [False]
        match_word = _FIRST_WORD_RE.match
        stack = self.stack
        # Function regions whose body holds no def/class/import/global/nonlocal/decorator line
        # (most of them) stop after the header and its docstring: nothing else yields a fact.
        probe = self.region_kind == "function" and _balanced(masked) and not _lone_cr(masked)
        for start, end, indent in _logical_lines(masked, line_error):
            level = indent * 2
            if probe and self.owner is not None:
                probe = False
                if _INNER_RE.search(masked, masked.rfind("\n", 0, start) + 1) is None:
                    self.enter(start, end, level)
                    self.touch(len(masked.rstrip(" \t\f\r\n")))
                    break
            self.enter(start, end, level)
            if masked[start] == "@":
                toks = _tokens(text, masked, start, end)
                self.decos.append((_render(toks[1:]), start))
                continue
            w = match_word(masked, start)
            word = w.group() if w is not None else ""
            if word in _HEADER_WORDS:
                if word in ("def", "class", "async"):
                    h = _header_fast(masked, start, end)
                    if h is not None:
                        self.add_def(h, level)
                        continue
                self.tokenized(start, end, level)
                continue
            scope = self.scope()
            fn = scope.kind == "function"
            if word in _COMPOUND or word in _BARE_HEADERS:
                if masked[end - 1] == ":":
                    if word in _BARE_HEADERS or fn:
                        if fn or ":=" not in masked[start:end]:
                            # A header with no inline body whose targets (if any) are not wanted.
                            self.decos.clear()
                            tc = word != "else" and "TYPE_CHECKING" in masked[start:end]
                            stack.append(_Block(level, "other", type_checking=tc))
                            continue
                    self.tokenized(start, end, level)
                    continue
                if word not in ("match", "case"):
                    self.tokenized(start, end, level)  # inline body: it may import or define
                    continue
            self.decos.clear()
            if fn:
                # Function bodies: only imports and defs matter (no local-binding facts). A
                # semicolon may hide an import after a simple statement.
                if ";" in masked[start:end]:
                    self.tokenized(start, end, level)
                continue
            if word == "__all__" or ";" in masked[start:end] or ":=" in masked[start:end]:
                self.tokenized(start, end, level)
                continue
            stop = _bind_end(masked, start, end)
            if stop > 0:
                self.tokenized(start, stop, level, end)  # only the targets matter, not the value
        self.lex_error = str_error or line_error[0]
        while stack:
            self.pop()

    def enter(self, start: int, end: int, level: int) -> None:
        """Block bookkeeping for a logical line: close finished blocks, take a pending docstring,
        extend the open blocks to ``end``."""
        stack = self.stack
        while stack and stack[-1].level >= level:
            self.pop()
        if stack:
            top = stack[-1]
            if top.expect_doc:
                top.expect_doc = False
                if top.fact is not None and not self.masked[start:end].strip(_MASK_STRIP):
                    # Only string literals (and their prefix letters): a docstring candidate.
                    i = bisect.bisect_left(self.str_starts, start)
                    if i < len(self.str_starts) and self.str_starts[i] - start <= 2:
                        top.fact["doc1"] = _doc1(self.text[start : self.str_ends[i]])
            for b in stack:
                if end > b.last_end:
                    b.last_end = end

    def tokenized(self, start: int, stop: int, level: int, end: int | None = None) -> None:
        toks = _tokens(self.text, self.masked, start, stop)
        if toks:
            self.logical(toks, level, stop if end is None else end)

    def pop(self) -> None:
        b = self.stack.pop()
        if b.fact is not None:
            b.fact["end"] = max(b.last_end, b.fact["end"])

    def touch(self, end: int) -> None:
        for b in self.stack:
            b.last_end = max(b.last_end, end)

    def logical(self, toks: list[_Tok], level: int, end: int | None = None) -> None:
        while self.stack and self.stack[-1].level >= level:
            self.pop()
        top = self.stack[-1] if self.stack else None
        if top is not None and top.expect_doc:
            top.expect_doc = False
            if top.fact is not None and all(t.kind == "str" for t in toks):
                top.fact["doc1"] = _doc1(toks[0].text)
        self.touch(toks[-1].end if end is None else end)
        first = toks[0]
        if _is(first, "@"):
            self.decos.append((_render(toks[1:]), first.start))
            return
        head = first
        if head.kind == "name" and head.text == "async" and len(toks) > 1:
            head = toks[1]
        is_def = head.kind == "name" and head.text in ("def", "class")
        soft = head.kind == "name" and head.text in ("match", "case") and _is(toks[-1], ":") and len(toks) > 2
        if is_def or soft or (head.kind == "name" and head.text in _COMPOUND):
            colon = _header_colon(toks)
            if colon is not None or is_def:
                self.compound(toks, toks if colon is None else toks[: colon + 1], level, is_def)
                body = [] if colon is None else toks[colon + 1 :]
                for part in _split(body, ";"):
                    self.logical(part, level + 1)
                return
        self.decos.clear()
        for part in _split(toks, ";"):
            self.simple(part)

    # -- compound headers -------------------------------------------------------------------
    def compound(self, toks: list[_Tok], header: list[_Tok], level: int, is_def: bool) -> None:
        kw = header[1].text if header[0].text == "async" and len(header) > 1 else header[0].text
        self.walrus(header)
        if is_def:
            self.define(toks, header, level, kw)
            return
        self.decos.clear()
        tc = kw in ("if", "elif") and any(t.kind == "name" and t.text == "TYPE_CHECKING" for t in header)
        scope = self.scope()
        body = header[1:-1] if _is(header[-1], ":") else header[1:]
        if header[0].text == "async":
            body = body[1:]
        if scope.kind == "function":
            pass  # no local-binding facts for function bodies (only params, imports, defs)
        elif kw == "for":
            d = _depth0(body)
            stop = next((i for i, t in enumerate(body) if d[i] == 0 and _is(t, "in")), len(body))
            scope.bound.update(_target_names(body[:stop]))
        elif kw in ("with", "except"):
            items = body
            if kw == "with" and items and _is(items[0], "(") and _is(items[-1], ")"):
                items = items[1:-1]
            for item in _split(items, ","):
                d = _depth0(item)
                for i, t in enumerate(item):
                    if d[i] == 0 and _is(t, "as"):
                        scope.bound.update(_target_names(item[i + 1 :]))
                        break
        self.stack.append(_Block(level, "other", type_checking=tc))

    def define(self, toks: list[_Tok], header: list[_Tok], level: int, kw: str) -> None:
        self.add_def(_header_from_tokens(header, kw), level)

    def add_def(self, h: _Header | None, level: int) -> None:
        decos, self.decos = self.decos, []
        if h is None:
            self.bad_header = True
            self.stack.append(_Block(level, "other"))
            return
        kind, name = h.kind, h.name
        parent = self.scope()
        cond, tc = self.guarded()
        enclosing_def = any(b.kind == "def" for b in self.stack)
        wants_owner = (self.region_kind == "function" and kind == "function") or (
            self.region_kind == "shell" and kind == "class"
        )
        is_owner = wants_owner and self.owner is None and not enclosing_def and not cond
        start = decos[0][1] if decos else h.start
        flags = set()
        if h.is_async:
            flags.add("async")
        if decos:
            flags.add("decorated")
        for d, _ in decos:
            bare = d.split("(", 1)[0]
            if bare in _PROPERTY_DECOS or bare.endswith((".setter", ".getter", ".deleter")):
                flags.add("property")
            elif bare in ("staticmethod", "classmethod"):
                flags.add(bare)
            elif bare in ("overload", "typing.overload", "typing_extensions.overload"):
                flags.add("overload")
        if cond and not is_owner:
            flags.add("conditional")
        if tc:
            flags.add("type_checking")
        if not h.has_colon:
            flags.add("syntax_error")
        if is_owner:
            path: Path = ()
        else:
            k = parent.child_counts.get(name, 0) + 1
            parent.child_counts[name] = k
            path = (*parent.path, Segment(name, k))
            parent.bound.add(name)
        params = list(h.params)
        scope = _Scope(path, "class" if kind == "class" else "function", params=params, bound=set(params))
        fact = {
            "path": path,
            "name": name,
            "kind": kind,
            "start": self.line_start(start),
            "end": h.colon_end,
            "sig": _truncate(h.sig),
            "doc1": "",
            "decorators": tuple(d for d, _ in decos),
            "bases": h.bases,
            "keywords": h.keywords,
            "flags": flags,
        }
        if is_owner:
            self.owner = fact
            # The owner's scope is the region's top scope.
            self.root.params, self.root.bound = scope.params, scope.bound
            scope = self.root
        else:
            self.scopes.append(scope)
            self.defs.append(fact)
        self.stack.append(_Block(level, "def", type_checking=tc, scope=scope, fact=fact, expect_doc=True))

    # -- simple statements ------------------------------------------------------------------
    def walrus(self, toks: Sequence[_Tok]) -> None:
        scope = self.scope()
        if scope.kind == "function":
            return
        for i, t in enumerate(toks):
            if t.kind == "op" and t.text == ":=" and i and toks[i - 1].kind == "name":
                scope.bound.add(toks[i - 1].text)

    def simple(self, toks: list[_Tok]) -> None:
        first = toks[0]
        scope = self.scope()
        if first.kind == "name":
            if first.text == "import":
                self.do_import(toks)
                return
            if first.text == "from" and any(_is(t, "import") for t in toks):
                self.do_from(toks)
                return
            if first.text in ("global", "nonlocal"):
                names = {t.text for t in toks[1:] if t.kind == "name"}
                (scope.globals if first.text == "global" else scope.nonlocals).update(names)
                return
            if first.text in ("del", "pass", "break", "continue", "return", "raise", "assert", "yield"):
                self.walrus(toks)
                return
        if scope.kind == "function":
            return  # no local-binding facts for function bodies
        self.walrus(toks)
        d = _depth0(toks)
        lam = next((i for i, t in enumerate(toks) if d[i] == 0 and _is(t, "lambda")), len(toks))
        eqs = [i for i in range(lam) if d[i] == 0 and toks[i].kind == "op" and toks[i].text == "="]
        colon = next((i for i in range(lam) if d[i] == 0 and toks[i].kind == "op" and toks[i].text == ":"), None)
        aug = next((i for i in range(lam) if d[i] == 0 and toks[i].kind == "op" and toks[i].text in _AUG), None)
        if colon is not None and (not eqs or colon < eqs[0]):
            target = toks[:colon]
            if len(target) == 1 and target[0].kind == "name":
                scope.bound.add(target[0].text)
            if eqs and self.is_module_scope() and len(target) == 1 and target[0].text == "__all__":
                self.set_all(toks[eqs[0] + 1 :], extend=False)
            return
        if aug is not None:
            scope.bound.update(_target_names(toks[:aug]))
            if self.is_module_scope() and len(toks[:aug]) == 1 and toks[0].text == "__all__":
                self.set_all(toks[aug + 1 :], extend=toks[aug].text == "+=")
            return
        if eqs:
            prev = 0
            for i in eqs:
                target = toks[prev:i]
                scope.bound.update(_target_names(target))
                if self.is_module_scope() and len(target) == 1 and target[0].text == "__all__":
                    self.set_all(toks[eqs[-1] + 1 :], extend=False)
                prev = i + 1
            return
        if (
            self.is_module_scope()
            and len(toks) >= 4
            and toks[0].text == "__all__"
            and _is(toks[1], ".")
            and toks[2].text in ("extend", "append")
            and _is(toks[3], "(")
            and _is(toks[-1], ")")
        ):
            inner = toks[4:-1]
            self.set_all(inner, extend=True)

    def is_module_scope(self) -> bool:
        return self.region_kind == "global" and self.scope() is self.root

    def set_all(self, value: Sequence[_Tok], *, extend: bool) -> None:
        names = _literal_names(value)
        if names is None:
            self.dynamic_all = True
            return
        if extend and self.all_names is not None:
            self.all_names.extend(names)
        else:
            self.all_names = names

    def import_flags(self, extra: Iterable[str] = ()) -> frozenset[str]:
        cond, tc = self.guarded()
        flags = set(extra)
        if cond:
            flags.add("conditional")
        if tc:
            flags.add("type_checking")
        if self.scope().kind == "function":
            flags.add("local")
        return frozenset(flags)

    def do_import(self, toks: list[_Tok]) -> None:
        line = self.line_of(toks[0].start)
        scope = self.scope()
        for part in _split(toks[1:], ","):
            module, alias = _name_alias(part)
            if not module:
                continue
            fact = ImportFact(module, 0, (), alias, line, scope.path, self.import_flags())
            self.imports.append(fact)
            scope.bound.update(fact.bound_names)

    def do_from(self, toks: list[_Tok]) -> None:
        line = self.line_of(toks[0].start)
        scope = self.scope()
        imp = next(i for i, t in enumerate(toks) if _is(t, "import"))
        level = 0
        mod_toks = toks[1:imp]
        while mod_toks and mod_toks[0].kind == "op" and mod_toks[0].text in (".", "..."):
            level += len(mod_toks[0].text)
            mod_toks = mod_toks[1:]
        rest = toks[imp + 1 :]
        if rest and _is(rest[0], "(") and _is(rest[-1], ")"):
            rest = rest[1:-1]
        if len(rest) == 1 and _is(rest[0], "*"):
            fact = ImportFact(_dotted(mod_toks), level, (), None, line, scope.path, self.import_flags({"star"}))
        else:
            names = tuple(na for na in (_name_alias(p) for p in _split(rest, ",")) if na[0])
            fact = ImportFact(_dotted(mod_toks), level, names, None, line, scope.path, self.import_flags())
        self.imports.append(fact)
        scope.bound.update(fact.bound_names)

    # -- result -----------------------------------------------------------------------------
    def facts(self) -> RegionFacts:
        flags = set()
        if self.lex_error or self.bad_header:
            flags.add("syntax_error")
        if self.dynamic_all:
            flags.add("dynamic_all")
        if self.region_kind in ("function", "shell") and self.owner is None:
            flags.add("no_header")
        return RegionFacts(
            kind=self.region_kind,
            owner=self.build(self.owner) if self.owner else None,
            defs=tuple(self.build(d) for d in self.defs),
            imports=tuple(self.imports),
            scopes=tuple(s.freeze() for s in self.scopes),
            all_names=tuple(self.all_names) if self.all_names is not None and not self.dynamic_all else None,
            flags=frozenset(flags),
            gen=content_gen(self.text),
            lines=_count_lines(self.text),
        )

    def build(self, f: dict) -> DefFact:
        flags = set(f["flags"])
        if self.lex_error:
            flags.add("syntax_error")
        return DefFact(
            path=f["path"],
            name=f["name"],
            kind=f["kind"],
            span=(self.line_of(f["start"]), self.line_of(max(f["start"], f["end"] - 1))),
            slice=(f["start"], f["end"]),
            sig=f["sig"],
            doc1=f["doc1"],
            decorators=f["decorators"],
            bases=f["bases"],
            keywords=f["keywords"],
            flags=frozenset(flags),
        )


def _doc1(tok_text: str) -> str:
    body = _string_value(tok_text)
    if body is None:
        return ""
    for line in _EOL_RE.split(body):
        s = line.strip()
        if s:
            return s[:SIG_MAX]
    return ""


def _count_lines(text: str) -> int:
    if not text:
        return 0
    eols = text.count("\n") if "\r" not in text else len(_EOL_RE.findall(text))
    return eols + (0 if text.endswith(("\n", "\r")) else 1)


# --------------------------------------------------------------------------------------------
# Public entry points
# --------------------------------------------------------------------------------------------


def extract(text: str, kind: RegionKind = "global") -> RegionFacts:
    """Facts for one Python region's text. ``kind`` is the region's kind (``global``, ``shell``,
    ``function``); ``class`` nodes carry no text and ``section`` is Markdown, so both give empty
    facts. Never raises."""
    if kind not in ("global", "shell", "function"):
        return empty_facts(kind, text)
    w = _Walker(text, kind)
    w.run()
    return w.facts()


def is_python_path(path: str) -> bool:
    return path.lower().endswith(PY_SUFFIXES)


def extract_region(view: RegionView, *, python: bool = True) -> RegionFacts:
    """Facts for a buffer region view; non-Python files give empty facts (imports for other
    languages are a later item)."""
    if not python:
        return empty_facts(view.kind, view.text)
    return extract(view.text, view.kind)


def extract_snapshot(snap: FileSnapshot) -> dict[RegionId, RegionFacts]:
    """Facts for every region of a file snapshot, keyed by the buffer's region id, in snapshot
    order."""
    py = is_python_path(snap.path) and not snap.unparsed
    return {r.id: extract_region(r, python=py) for r in snap.regions}
