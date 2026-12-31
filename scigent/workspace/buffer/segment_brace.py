"""Parser-free brace-depth region cutter (BUF3; owner decision "Region cutting and names").

Languages, by family: JS/TS (``js``), C/C++ (``c``), Java (``java``), C# (``csharp``), Go (``go``),
Rust (``rust``), Kotlin (``kotlin``), Swift (``swift``), PHP (``php``). Region tree, same shape
as :mod:`segment_py`::

    @global            every line not owned by a top-level region
    f                  a top-level function (``fn``, ``func``, ``function``, ``Type f(...)``...)
    C                  a container (class/struct/union/enum/interface/trait/impl/object/...):
                       a lock node with no text of its own
      C::@shell        header, closing brace, fields and every line not owned by a member
      C::m             a member with a body, one level inside (depth 1)
      C::Inner         a container one level inside: lock node plus ``C::Inner::@shell``
                       holding all of its text (no deeper regions)

Namespaces (C++/C#/PHP ``namespace``, C++ ``extern "C"``, TS ``namespace``/``module``/
``declare global``) are transparent: their members are cut as top-level regions and the
namespace's own header and closing lines stay in ``@global``. A Rust ``mod`` is a container.

**Lexing.** A small per-family state machine (one compiled token regex plus a few hand loops)
finds string and char literals, template strings with ``${...}`` nesting (JS), regex literals
where the previous token makes one possible (JS), line and block comments (nested for Rust,
Kotlin and Swift), raw strings (Rust ``r#"..."#``, C++ ``R"d(...)d"``, C# ``\"\"\"``, Swift
``#"..."#``, Go backquotes), PHP heredocs and C/C# preprocessor lines. It produces a *masked*
copy of the text of the same length (comments -> spaces, literals -> ``\\x01``, preprocessor
lines -> ``;``; line breaks kept), so every brace left in the mask is a code brace and header
patterns never match inside a literal. Nothing here parses: no ``ast``, no ``tokenize``, no
tree-sitter.

**Ownership** (whole physical lines, byte-exact tiling):

1. A block is a region only when its header names a declaration (or is an anonymous function /
   class at the top level: ``#anon`` below). Control flow, initializers and bare blocks stay in
   the parent's text.
2. The header runs back from the ``{`` line over lines that continue it (open punctuation at
   the end, a continuation token at the start of the next line, an attribute / decorator /
   annotation line, or in semicolon languages any line not ending in ``;``/``{``/``}``).
3. Contiguous comment-only lines directly above the header (no blank line) belong to the region.
4. The region ends with the line holding the matching ``}``. A block that opens on a line the
   previous region already owns (``} else {``, a C++ ``a_{x} {`` initializer, ``void a(){} void
   b(){}``) extends that region instead of starting one.
5. A member may not share the container's opening or closing line (it would own the brace).

**Names** come from the header only: ``function name``, ``class Name``, ``fn name``,
``impl X for Y`` -> ``impl X for Y``, ``func (r T) name`` -> ``T.name``, ``ReturnType name(``,
``Foo::bar(`` -> ``Foo.bar``, Kotlin ``fun name`` / ``fun Recv.name``, Swift ``extension T`` ->
``extension T``. Generic arguments are dropped and characters the id grammar forbids become
``_``. A region whose header cannot be named gets the positional name ``~anon`` with the
usual ordinal: the k-th anonymous region of a scope is ``~anon#k`` (``#`` and ``<>`` are not
allowed inside a segment name, so this is the id-grammar spelling of ``#anon<k>``).
Same-named siblings get ordinals ``#2``, ``#3``... in source order.

**Fallback.** Unbalanced braces, an unterminated block comment or template, or any internal
error give one whole-file ``@global`` region with ``unparsed=True``. Never raises.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field

from scigent.workspace.buffer.segment_text import RegionNode, RegionTree, count_lines
from scigent.workspace.buffer.types import GLOBAL_SEGMENT, SHELL_SEGMENT, Segment

__all__ = [
    "ANON_SEGMENT",
    "BRACE_FAMILIES",
    "BraceSegmenter",
    "brace_segmenters",
    "mask",
    "segment",
]

ANON_SEGMENT = "~anon"
MAX_REGION_DEPTH = 1
_HEADER_LOOKBACK = 64  # lines a header may span upwards
_NAME_MAX = 120

Span = tuple[int, int]
Key = tuple[Segment, ...]

# --------------------------------------------------------------------------------------------
# Families and their token patterns
# --------------------------------------------------------------------------------------------

BRACE_FAMILIES: dict[str, tuple[str, ...]] = {
    "js": (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts"),
    "c": (".c", ".h", ".cc", ".cpp", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h++", ".ipp", ".inl", ".tpp",
          ".cu", ".cuh"),
    "java": (".java",),
    "csharp": (".cs",),
    "go": (".go",),
    "rust": (".rs",),
    "kotlin": (".kt", ".kts"),
    "swift": (".swift",),
    "php": (".php",),
}  # fmt: skip

# Trigger characters: the lexer jumps between them with one character-class search (re's fast
# path) and decides at each one by hand, so the cost is per token, not per character.
_TRIGGERS: dict[str, str] = {
    "js": "/\"'`",
    "c": "/\"'#",
    "java": "/\"'",
    "csharp": "/\"'#",
    "go": "/\"'`",
    "rust": "/\"'",
    "kotlin": "/\"'`",
    "swift": '/"#`',
    "php": "/\"'#<",
}
_INTERPOLATING = frozenset({"js", "kotlin", "swift"})
_NESTED_COMMENTS = frozenset({"rust", "kotlin", "swift"})
_SEMICOLON = frozenset({"c", "java", "csharp", "rust", "php"})

_FILL_COMMENT = " "
_FILL_STRING = "\x01"
_FILL_PP = ";"
_NON_EOL = re.compile(r"[^\r\n]")
_EOL = re.compile(r"\r\n|\r|\n")
_LINE_REST = re.compile(r"[^\r\n]*")
_DQ1 = re.compile(r'"(?:\\(?:\r\n|[\s\S])|[^"\\\r\n])*"?')  # single-line "..."
_DQM = re.compile(r'"(?:\\[\s\S]|[^"\\])*"?')  # multi-line "..." (Rust, PHP)
_SQ1 = re.compile(r"'(?:\\(?:\r\n|[\s\S])|[^'\\\r\n])*'?")
_SQM = re.compile(r"'(?:\\[\s\S]|[^'\\])*'?")
_RCH = re.compile(r"'(?:\\(?:u\{[0-9A-Fa-f_]{1,8}\}|x[0-9A-Fa-f]{2}|[\s\S])|[^\\'\r\n])'")  # else a lifetime
_TQ3 = re.compile(r'"""[\s\S]*?"""(?!")')  # Java text block
_TQN = re.compile(r'(?P<q>"{3,})[\s\S]*?(?P=q)(?!")')  # C# raw string
_VERB = re.compile(r'"(?:[^"]|"")*"?')  # C# verbatim, from its quote
_CRAW = re.compile(r'"(?P<d>[^()\\\s"]{0,16})\([\s\S]*?\)(?P=d)"')  # C++ raw, from its quote
_SWRAW = re.compile(r'(?P<h>\#+)(?P<q>"""|")[\s\S]*?(?P=q)(?P=h)')
_GOBT = re.compile(r"`[^`]*`?")
_BTID = re.compile(r"`[^`\r\n]*`?")
_HERE = re.compile(
    r"<<<[ \t]*(?P<q>[\"']?)(?P<d>[A-Za-z_]\w*)(?P=q)[^\r\n]*(?:\r\n|\r|\n)[\s\S]*?^[ \t]*(?P=d)(?!\w)", re.M
)
_PP = re.compile(r"\#(?:\\(?:\r\n|\r|\n)|[^\r\n])*")
_JS_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\r\n])*\]|[^/\\\[\r\n])+/[A-Za-z]*")
_NEST_COMMENT = re.compile(r"/\*|\*/")
_JS_REGEX_PREV = frozenset("(,=:[!&|?{};+-*%<>~^")
_JS_REGEX_WORDS = frozenset(
    {"return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "throw", "case", "do", "else", "yield",
     "await"}
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class _IStr:
    """An interpolating string kind: body scanner, closing delimiter, expression opener and the
    character closing the expression; ``eol_ends``: an unterminated literal stops at the line end."""

    body: re.Pattern[str]
    close: str
    opener: str
    closer: str
    eol_ends: bool


_ISTR: dict[str, _IStr] = {
    "tpl": _IStr(re.compile(r"(?:\\[\s\S]|[^`\\$]|\$(?!\{))*"), "`", "${", "}", False),  # JS template
    "kdq": _IStr(re.compile(r'(?:\\[\s\S]|[^"\\$\r\n]|\$(?!\{))*'), '"', "${", "}", True),  # Kotlin "..."
    "ktq": _IStr(re.compile(r'(?:[^"$]|"(?!"")|\$(?!\{))*'), '"""', "${", "}", False),  # Kotlin """..."""
    "sdq": _IStr(re.compile(r'(?:\\[^(]|[^"\\\r\n])*'), '"', "\\(", ")", True),  # Swift "..."
    "stq": _IStr(re.compile(r'(?:\\[^(]|[^"\\]|"(?!""))*'), '"""', "\\(", ")", False),  # Swift """..."""
}


@dataclass(frozen=True, slots=True)
class _Lexer:
    family: str
    trig: re.Pattern[str]
    trig_expr: re.Pattern[str]  # inside an interpolation brackets are tokens too


def _charset(chars: str) -> re.Pattern[str]:
    return re.compile("[" + re.escape(chars) + "]")


_LEXERS: dict[str, _Lexer] = {
    fam: _Lexer(fam, _charset(chars), _charset(chars + "{}()")) for fam, chars in _TRIGGERS.items()
}


class _LexError(Exception):
    pass


def _word(c: str) -> bool:
    return c.isalnum() or c == "_"


def _block_comment_end(text: str, start: int, nested: bool) -> int:
    """End offset of the block comment opening at ``start`` (``/*``)."""
    if not nested:
        i = text.find("*/", start + 2)
        if i < 0:
            raise _LexError("unterminated block comment")
        return i + 2
    depth = 1
    pos = start + 2
    while depth:
        m = _NEST_COMMENT.search(text, pos)
        if m is None:
            raise _LexError("unterminated block comment")
        depth += 1 if m.group() == "/*" else -1
        pos = m.end()
    return pos


def _js_regex_allowed(text: str, pos: int) -> bool:
    i = pos - 1
    while i >= 0 and text[i] in " \t\r\n":
        i -= 1
    if i < 0:
        return True
    c = text[i]
    if c in _JS_REGEX_PREV:
        return True
    if c.isalnum() or c in "_$":
        j = i
        while j >= 0 and (text[j].isalnum() or text[j] in "_$"):
            j -= 1
        return text[j + 1 : i + 1] in _JS_REGEX_WORDS
    return False


def _end(rx: re.Pattern[str], text: str, pos: int) -> int:
    m = rx.match(text, pos)
    if m is None:
        raise _LexError("unterminated literal")
    return m.end()


def _token(text: str, a: int, c: str, fam: str, last: int) -> tuple[int, int, str] | None:
    """The token at trigger ``c`` (offset ``a``): ``(start, end, fill)``; ``fill`` is a fill
    character, or an ``_ISTR`` kind with ``end`` just past its opening delimiter. ``None``: not a
    token (division, lifetime, ``#if`` in Swift, ...)."""
    if c == "/":
        nxt = text[a + 1 : a + 2]
        if nxt == "/":
            return a, _LINE_REST.match(text, a).end(), _FILL_COMMENT  # type: ignore[union-attr]
        if nxt == "*":
            return a, _block_comment_end(text, a, fam in _NESTED_COMMENTS), _FILL_COMMENT
        if fam == "js" and _js_regex_allowed(text, a):
            m = _JS_REGEX.match(text, a)
            if m is not None:
                return a, m.end(), _FILL_STRING
        return None
    if c == '"':
        if fam in ("js", "go"):
            return a, _end(_DQ1, text, a), _FILL_STRING
        triple = text.startswith('"""', a)
        if fam == "kotlin":
            return (a, a + 3, "ktq") if triple else (a, a + 1, "kdq")
        if fam == "swift":
            return (a, a + 3, "stq") if triple else (a, a + 1, "sdq")
        if fam == "java":
            return a, _end(_TQ3 if triple else _DQ1, text, a), _FILL_STRING
        if fam == "php":
            return a, _end(_DQM, text, a), _FILL_STRING
        if fam == "csharp":
            k = a
            while k > last and text[k - 1] in "$@":
                k -= 1
            if triple:
                return k, _end(_TQN, text, a), _FILL_STRING
            return k, _end(_VERB if "@" in text[k:a] else _DQ1, text, a), _FILL_STRING
        if fam == "rust":
            k = a
            while k > last and text[k - 1] == "#":
                k -= 1
            hashes = a - k
            if k > last and text[k - 1] == "r":
                k -= 1
                if k > last and text[k - 1] in "bc":
                    k -= 1
                if k == 0 or not _word(text[k - 1]):
                    close = '"' + "#" * hashes
                    e = text.find(close, a + 1)
                    if e < 0:
                        raise _LexError("unterminated raw string")
                    return k, e + len(close), _FILL_STRING
            return a, _end(_DQM, text, a), _FILL_STRING
        # C / C++: raw strings R"d(...)d" with an optional encoding prefix.
        if a > last and text[a - 1] == "R":
            k = a - 1
            if k >= 2 and text[k - 2 : k] == "u8":
                k -= 2
            elif k >= 1 and text[k - 1] in "uUL":
                k -= 1
            if (k == 0 or not _word(text[k - 1])) and k >= last:
                return k, _end(_CRAW, text, a), _FILL_STRING
        return a, _end(_DQ1, text, a), _FILL_STRING
    if c == "'":
        if fam == "rust":
            m = _RCH.match(text, a)
            return None if m is None else (a, m.end(), _FILL_STRING)
        if fam == "php":
            return a, _end(_SQM, text, a), _FILL_STRING
        if fam == "c" and a > 0 and _word(text[a - 1]):
            # 1'000 is a digit separator; u8'x' / L'x' are prefixed chars.
            if text[a - 2 : a] == "u8" and (a == 2 or not _word(text[a - 3])):
                pass
            elif not (text[a - 1] in "uUL" and (a == 1 or not _word(text[a - 2]))):
                return None
        return a, _end(_SQ1, text, a), _FILL_STRING
    if c == "`":
        if fam == "js":
            return a, a + 1, "tpl"
        return a, _end(_GOBT if fam == "go" else _BTID, text, a), _FILL_STRING
    if c == "#":
        if fam == "php":
            if text.startswith("#[", a):
                return None
            return a, _LINE_REST.match(text, a).end(), _FILL_COMMENT  # type: ignore[union-attr]
        if fam == "swift":
            m = _SWRAW.match(text, a)
            return None if m is None else (a, m.end(), _FILL_STRING)
        # C / C#: a preprocessor line when only blanks precede the '#'.
        ls = text.rfind("\n", 0, a) + 1
        r = text.rfind("\r", ls, a)
        if r >= 0:
            ls = r + 1
        if text[ls:a].strip(" \t"):
            return None
        return a, _PP.match(text, a).end(), _FILL_PP  # type: ignore[union-attr]
    if c == "<":
        if text.startswith("<<<", a):
            m = _HERE.match(text, a)
            if m is not None:
                return a, m.end(), _FILL_STRING
        return None
    return None


def mask(text: str, family: str) -> str:
    """Masked copy of ``text`` (same length; comments -> spaces, literals -> ``\\x01``,
    preprocessor lines -> ``;``; ``\\r`` and ``\\n`` kept). Raises ``ValueError`` when a block
    comment, raw string or interpolation never ends."""
    try:
        return _mask(text, _LEXERS[family])
    except _LexError as exc:
        raise ValueError(str(exc)) from None


def _mask(text: str, lx: _Lexer) -> str:
    fam = lx.family
    pieces: list[str] = []
    last = pos = 0
    if fam == "js" and text.startswith("#!"):
        m = _EOL.search(text)
        last = pos = m.start() if m else len(text)
        pieces.append(_FILL_COMMENT * pos)
    # Open interpolations, innermost last: [string kind, bracket depth inside the expression].
    tstack: list[list] = []
    tstart = 0  # start of the outermost open interpolating literal

    def string_from(kind: str, p: int) -> int:
        """Scan an interpolating literal's text from ``p``. Returns the literal's end, or
        ``-(expr_start) - 1`` when an interpolation opened (``tstack`` grows)."""
        ist = _ISTR[kind]
        e = ist.body.match(text, p).end()  # type: ignore[union-attr]
        if text.startswith(ist.close, e):
            e += len(ist.close)
            if kind == "ktq":
                while text.startswith('"', e):  # Kotlin: the closing quotes are the last three
                    e += 1
            return e
        if text.startswith(ist.opener, e):
            tstack.append([kind, 0])
            return -(e + len(ist.opener)) - 1
        if ist.eol_ends:
            return e  # unterminated single-line literal: ends at the line end
        raise _LexError("unterminated string")

    trig, trig_expr = lx.trig, lx.trig_expr
    while True:
        m = (trig_expr if tstack else trig).search(text, pos)
        if m is None:
            break
        a = m.start()
        c = text[a]
        kind: str | None = None
        if c in "{(" and tstack:
            tstack[-1][1] += 1
            pos = a + 1
            continue
        if c in "})" and tstack:
            top = tstack[-1]
            if top[1]:
                top[1] -= 1
                pos = a + 1
                continue
            if c != _ISTR[top[0]].closer:
                pos = a + 1
                continue
            tstack.pop()
            kind, b = top[0], a + 1
        else:
            tok = _token(text, a, c, fam, last)
            if tok is None:
                pos = a + 1
                continue
            start, b, fill = tok
            if len(fill) == 1:
                pos = b
                if not tstack:
                    pieces.append(text[last:start])
                    pieces.append(_NON_EOL.sub(fill, text[start:b]))
                    last = b
                continue
            kind = fill
            if not tstack:
                tstart = start
        r = string_from(kind, b)
        if r < 0:  # an interpolation opened: keep lexing code inside it
            pos = -r - 1
            continue
        pos = r
        if not tstack:
            pieces.append(text[last:tstart])
            pieces.append(_NON_EOL.sub(_FILL_STRING, text[tstart:r]))
            last = r
    if tstack:
        raise _LexError("unterminated string interpolation")
    pieces.append(text[last:])
    return "".join(pieces)


# --------------------------------------------------------------------------------------------
# Header classification and names
# --------------------------------------------------------------------------------------------

_FORBIDDEN = frozenset("#:<>/\\\n\r\t\x00")
_ANGLES = re.compile(r"<[^<>(){};=]*>")
_WS = re.compile(r"\s+")
_IDENT = r"[A-Za-z_][\w]*"

_CONTROL = frozenset(
    {"if", "else", "for", "while", "do", "switch", "try", "catch", "finally", "return", "throw", "case", "goto",
     "new", "await", "yield", "static", "using", "unsafe"}
)  # fmt: skip
_CONTROL_BY_FAMILY: dict[str, frozenset[str]] = {
    "js": frozenset({"with"}),
    "java": frozenset({"synchronized"}),
    "csharp": frozenset({"foreach", "lock", "fixed", "checked", "unchecked"}),
    "go": frozenset({"select", "defer", "go"}),
    "rust": frozenset({"loop", "match"}),
    "kotlin": frozenset({"when"}),
    "swift": frozenset({"guard", "repeat", "defer"}),
    "php": frozenset({"foreach", "elseif", "declare"}),
}
# Words that are control only when they are the whole header or followed by '(' / '{'.
_SOFT_CONTROL = frozenset({"using", "unsafe", "static"})


def _strip_angles(s: str) -> str:
    for _ in range(16):
        t = _ANGLES.sub("", s)
        if t == s:
            return t
        s = t
    return s


def _clean(name: str | None) -> str | None:
    if not name:
        return None
    if name.isidentifier() and len(name) <= _NAME_MAX:
        return name
    s = _strip_angles(name.replace("\x01", "")).replace("::", ".")
    s = "".join("_" if c in _FORBIDDEN else c for c in s)
    s = _WS.sub(" ", s).strip()
    if s.startswith("@"):
        s = "_" + s[1:]
    s = s[:_NAME_MAX].strip()
    return s or None


def _balanced_end(s: str, i: int) -> int:
    """Index just past the bracket group opening at ``s[i]`` (``(``, ``[`` or ``<``); -1 if open."""
    pairs = {"(": ")", "[": "]", "<": ">"}
    stack: list[str] = []
    for j in range(i, len(s)):
        c = s[j]
        if c in pairs and (c != "<" or not stack or stack[-1] == ">"):
            stack.append(pairs[c])
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return j + 1
    return -1


_ATTR_AT = re.compile(r"@(?!interface\b)[\w$.]+(?::[\w$.]+)?\s*")


def _strip_attrs(h: str, family: str) -> str:
    """Drop leading decorators / annotations / attributes."""
    for _ in range(32):
        h = h.lstrip()
        if h.startswith("@") and family in ("js", "java", "kotlin", "swift", "csharp"):
            m = _ATTR_AT.match(h)
            if m is None:
                return h
            j = m.end()
            if h.startswith("(", j):
                e = _balanced_end(h, j)
                j = e if e > 0 else len(h)
            h = h[j:]
            continue
        if h.startswith("#[") and family in ("rust", "php"):
            e = _balanced_end(h, 1)
            h = h[e:] if e > 0 else ""
            continue
        if h.startswith("[") and (family == "csharp" or (family == "c" and h.startswith("[["))):
            e = _balanced_end(h, 0)
            h = h[e:] if e > 0 else ""
            continue
        return h
    return h


_MOD_RX: dict[str, re.Pattern[str]] = {}
_LEAD_WORD = re.compile(r"[A-Za-z_]\w*")


def _strip_words(h: str, words: frozenset[str], follow: str = r"[\w$#*\[`\x01@(<&~]") -> str:
    """Drop leading modifier words, each only when another token follows it."""
    rx = _MOD_RX.get(follow)
    if rx is None:
        rx = _MOD_RX[follow] = re.compile(r"(\w+)\s+(?=" + follow + ")")
    for _ in range(32):
        m = rx.match(h)
        if m is None or m.group(1) not in words:
            return h
        h = h[m.end() :]
    return h


def _is_control(h: str, family: str) -> bool:
    m = _LEAD_WORD.match(h)
    if m is None:
        return not h  # an empty header is a bare block
    w = m.group()
    if w not in _CONTROL and w not in _CONTROL_BY_FAMILY.get(family, ()):
        return False
    if w in _SOFT_CONTROL:
        rest = h[m.end() :].lstrip()
        return not rest or rest[0] in "({"
    return True


# Result of classification: (kind, name) with kind "func" | "class" | "ns"; name None = anonymous.
_Info = tuple[str, str | None]


# ---- C-like function headers: ``ReturnType name(params) trailer`` ----

_C_NAME = re.compile(r"(?:[A-Za-z_]\w*\s*::\s*)*(?:operator\b\s*\S+|~?[A-Za-z_]\w*)\s*$")
_TRAILER_TOK = re.compile(
    r"(?:(?:const|volatile|noexcept|override|final|mutable|sealed|async|unsafe)\b(?:\s*\([^)]*\))?|&&|&"
    r"|[A-Z_][A-Z0-9_]*\b(?:\s*\([^)]*\))?)\s*"
)


def _trailer_ok(t: str) -> bool:
    t = t.strip()
    for _ in range(16):
        if not t:
            return True
        if t[0] == ":" or t.startswith(("->", "where ", "throws ", "requires ", "try")):
            return True
        m = _TRAILER_TOK.match(t)
        if m is None or not m.end():
            return False
        t = t[m.end() :]
    return False


def _c_func_name(h: str) -> str | None:
    i = h.find("(")
    if i <= 0:
        return None
    before = h[:i].rstrip()
    if before.endswith("operator") and h.startswith("()", i):
        i = h.find("(", i + 2)
        if i < 0:
            return None
        before = h[:i].rstrip()
    e = _balanced_end(h, i)
    if e < 0 or not _trailer_ok(h[e:]):
        return None
    b = _strip_angles(before)
    if "=" in re.sub(r"operator\b\s*\S+", "", b):
        return None
    m = _C_NAME.search(b)
    if m is None:
        return None
    name = _WS.sub("", m.group()) if "operator" not in m.group() else m.group().strip()
    first = re.match(r"\w+", name)
    if first and first.group() in _CONTROL:
        return None
    return name


_C_CONT = re.compile(
    r"(?:typedef\s+)?(?:enum\s+(?:class|struct)|class|struct|union|enum|interface|@interface"
    r"|record(?:\s+(?:struct|class))?)\b\s*"
)
_C_CONT_JUNK = re.compile(
    r"(?:\[\[.*?\]\]|__attribute__\s*\(\(.*?\)\)|alignas\s*\(.*?\)|__declspec\s*\(.*?\)|[A-Z][A-Z0-9_]*_(?:API|EXPORT)"
    r"|partial|abstract|sealed|static|final|readonly|ref)\s*"
)
_C_CONT_TAIL = re.compile(r"(?:$|final\b|sealed\b|:|extends\b|implements\b|where\b|permits\b|\(|<|\{)")
_C_MODS = frozenset(
    {"public", "private", "protected", "internal", "static", "final", "abstract", "sealed", "partial", "virtual",
     "override", "extern", "inline", "constexpr", "consteval", "constinit", "explicit", "friend", "unsafe",
     "readonly", "async", "new", "volatile", "synchronized", "native", "strictfp", "transient", "export",
     "non-sealed", "file", "required", "ref", "typedef"}
)  # fmt: skip


def _c_container(h: str) -> _Info | None:
    m = _C_CONT.match(h)
    if m is None:
        return None
    rest = h[m.end() :]
    for _ in range(8):
        j = _C_CONT_JUNK.match(rest)
        if j is None or not j.end():
            break
        rest = rest[j.end() :]
    nm = re.match(_IDENT, rest)
    if nm is None:
        return ("class", None) if not rest or rest[0] in ":{" else None
    tail = rest[nm.end() :].lstrip()
    if not _C_CONT_TAIL.match(tail):
        return None  # ``struct S *f(...)``: a declaration using the type
    if "=" in _strip_angles(tail).split("where", 1)[0].replace("=>", ""):
        return None
    return ("class", nm.group())


def _classify_c(h: str, in_container: bool, family: str) -> _Info | None:
    if family in ("c", "csharp"):
        if re.match(r"(?:inline\s+)?namespace\b", h) or re.match(r"extern\s+\x01+\s*$", h):
            return ("ns", None)
    body = _strip_words(h, _C_MODS)
    if family == "c":
        body = re.sub(r"^template\s*<", "<", body)
        if body.startswith("<"):
            e = _balanced_end(body, 0)
            body = body[e:].lstrip() if e > 0 else body
        body = _strip_words(body, _C_MODS)
    info = _c_container(body)
    if info is not None:
        return info
    name = _c_func_name(body)
    if name is not None:
        return ("func", name)
    if in_container and family in ("csharp", "java"):
        # C# property / event / indexer bodies, Java enum constant bodies: ``... Name {``.
        if "=" not in body and "(" not in body:
            pm = re.search(r"(?:^|[\s>\]?*])(" + _IDENT + r")\s*$", body)
            if pm:
                return ("func", pm.group(1))
            if re.search(r"\bthis\s*\[.*\]\s*$", body):
                return ("func", "this")
    return None


# ---- JS / TS ----

_JS_TOP_MODS = frozenset({"export", "default", "declare", "abstract", "async"})
_JS_MEMBER_MODS = frozenset(
    {"static", "async", "get", "set", "public", "private", "protected", "readonly", "override", "abstract",
     "declare", "accessor"}
)  # fmt: skip
_JS_FUNC = re.compile(r"function\b\s*\*?\s*(?P<n>[\w$]+)?\s*(?:<.*?>)?\s*\(")
_JS_ANON_FUNC = re.compile(r"\bfunction\b\s*\*?\s*[\w$]*\s*\(")
_JS_ASSIGN = re.compile(r"(?:(?:const|let|var)\s+)?(?P<n>[\w$.]+)\s*(?::[^=]*)?=(?![=>])\s*(?P<rhs>.*)$")
_JS_METHOD = re.compile(r"\*?\s*(?P<n>\#?[\w$]+|\[[^\]]*\]|\x01+)\s*[?!]?\s*(?:<.*?>)?\s*\(")
_JS_FIELD_FN = re.compile(r"(?P<n>\#?[\w$]+)\s*[?!]?\s*(?::[^=]*)?=(?![=>])\s*(?:async\s+)?(?:function\b|.*=>\s*$)")


def _js_rhs(name: str, rhs: str) -> _Info | None:
    rhs = re.sub(r"^async\s+", "", rhs.strip())
    if re.match(r"class\b", rhs):
        return ("class", name)
    if rhs.startswith("function") or rhs.endswith("=>"):
        return ("func", name)
    return None


def _classify_js(h: str, in_container: bool) -> _Info | None:
    if in_container:
        b = _strip_words(h, _JS_MEMBER_MODS, r"[\w$#*\[\x01]")
        m = _JS_METHOD.match(b)
        if m:
            n = m.group("n")
            return ("func", None if n.startswith("\x01") else n)
        m = _JS_FIELD_FN.match(b)
        if m:
            return ("func", m.group("n"))
        return None
    b = _strip_words(h, _JS_TOP_MODS, r"[\w$#*\[\x01{(]")
    if re.match(r"(?:namespace|module)\s+[\w$.\x01]+\s*$", b) or re.match(r"global\s*$", b):
        return ("ns", None)
    m = re.match(r"class\b(?!\s*[(=.:,;])\s*(?P<n>[\w$]+)?", b)
    if m:
        n = m.group("n")
        return ("class", None if n in (None, "extends", "implements") else n)
    m = re.match(r"(?:const\s+)?(?:interface|enum)\s+(?P<n>[\w$]+)", b)
    if m:
        return ("class", m.group("n"))
    m = _JS_FUNC.match(b)
    if m:
        return ("func", m.group("n"))
    m = _JS_ASSIGN.match(b)
    if m:
        info = _js_rhs(m.group("n").replace(".prototype.", "."), m.group("rhs"))
        if info is not None:
            return info
    if b.rstrip().endswith("=>") or _JS_ANON_FUNC.search(b):
        return ("func", None)
    return None


# ---- Go ----

_GO_METHOD = re.compile(r"func\s*\(\s*(?:\w+\s+)?\*?\s*(?P<r>\w+)\s*(?:\[[^\]]*\])?\s*\)\s*(?P<n>\w+)")
_GO_FUNC = re.compile(r"func\s+(?P<n>\w+)")
_GO_TYPE = re.compile(r"type\s+(?P<n>\w+)\s*(?:\[.*\])?\s*(?:struct|interface)\s*$")


def _classify_go(h: str, in_container: bool) -> _Info | None:
    m = _GO_METHOD.match(h)
    if m:
        return ("func", f"{m.group('r')}.{m.group('n')}")
    m = _GO_FUNC.match(h)
    if m:
        return ("func", m.group("n"))
    m = _GO_TYPE.match(h)
    if m:
        return ("class", m.group("n"))
    return None


# ---- Rust ----

_RUST_MODS = re.compile(r"(?:pub(?:\s*\([^)]*\))?|unsafe|async|const|default|extern(?:\s+\x01+)?)\s+")


def _rust_impl_name(rest: str) -> str:
    rest = rest.strip()
    if rest.startswith("<"):
        e = _balanced_end(rest, 0)
        rest = rest[e:] if e > 0 else rest
    rest = re.split(r"\bwhere\b", rest, maxsplit=1)[0]
    return "impl " + _WS.sub(" ", _strip_angles(rest)).strip()


def _classify_rust(h: str, in_container: bool) -> _Info | None:
    b = h
    for _ in range(8):
        m = _RUST_MODS.match(b)
        if m is None:
            break
        b = b[m.end() :]
    m = re.match(r"fn\s+(?P<n>\w+)", b)
    if m:
        return ("func", m.group("n"))
    m = re.match(r"(?:struct|enum|union|trait|mod)\s+(?P<n>\w+)", b)
    if m:
        return ("class", m.group("n"))
    if re.match(r"impl\b", b):
        return ("class", _rust_impl_name(b[4:]))
    m = re.match(r"macro_rules!\s*(?P<n>\w+)", b)
    if m:
        return ("func", m.group("n"))
    return None


# ---- Kotlin ----

_KT_MODS = frozenset(
    {"public", "private", "protected", "internal", "open", "final", "abstract", "sealed", "data", "inner",
     "enum", "annotation", "value", "inline", "override", "suspend", "tailrec", "operator", "infix",
     "external", "const", "lateinit", "expect", "actual", "companion", "noinline", "crossinline", "reified"}
)  # fmt: skip
_KT_FUN = re.compile(r"fun\s+(?:<.*?>\s*)?(?P<x>[^(=]*?)\s*\(")


def _classify_kotlin(h: str, in_container: bool) -> _Info | None:
    companion = re.match(r"(?:\w+\s+)*companion\s+object\b", h) is not None
    b = _strip_words(h, _KT_MODS)
    m = re.match(r"(?:fun\s+)?(?:class|interface|object)\b\s*(?P<n>`[^`]*`|\w+)?", b)
    if m:
        n = m.group("n")
        if n is None and companion:
            n = "Companion"
        return ("class", n.strip("`") if n else None)
    m = _KT_FUN.match(b)
    if m:
        x = _strip_angles(m.group("x")).strip()
        parts = [p.strip("`") for p in re.split(r"\.(?![^`]*`)", x) if p]
        if not parts:
            return ("func", None)
        return ("func", ".".join(parts[-2:]) if len(parts) > 1 else parts[0])
    m = re.match(r"(?P<n>init|constructor|get|set)\b", b)
    if m and in_container:
        return ("func", m.group("n"))
    m = re.match(r"(?:val|var)\s+(?:<.*?>\s*)?(?:[\w.]+\.)?(?P<n>\w+)", b)
    if m and in_container and "=" not in b:
        return ("func", m.group("n"))
    return None


# ---- Swift ----

_SW_MODS = frozenset(
    {"public", "private", "fileprivate", "internal", "open", "final", "static", "override", "mutating",
     "nonmutating", "convenience", "required", "lazy", "weak", "unowned", "dynamic", "optional", "indirect",
     "prefix", "postfix", "infix", "nonisolated", "isolated", "distributed", "package", "consuming",
     "borrowing"}
)  # fmt: skip


def _classify_swift(h: str, in_container: bool) -> _Info | None:
    b = _strip_words(h, _SW_MODS)
    b = re.sub(r"^class\s+(?=(?:func|var|let|subscript)\b)", "", b)
    b = _strip_words(b, _SW_MODS)
    m = re.match(r"(?:class|struct|enum|protocol|actor)\s+(?P<n>\w+|`[^`]+`)", b)
    if m:
        return ("class", m.group("n").strip("`"))
    m = re.match(r"extension\s+(?P<n>[\w.]+)", b)
    if m:
        return ("class", "extension " + m.group("n"))
    m = re.match(r"func\s+(?P<n>\w+|`[^`]+`|[^\s(<\w]+)", b)
    if m:
        return ("func", m.group("n").strip("`"))
    m = re.match(r"(?P<n>init|deinit|subscript)\b", b)
    if m:
        return ("func", m.group("n"))
    m = re.match(r"(?:var|let)\s+(?P<n>\w+)", b)
    if m and "=" not in b:
        return ("func", m.group("n"))
    return None


# ---- PHP ----

_PHP_MODS = frozenset({"abstract", "final", "readonly", "public", "private", "protected", "static"})


def _classify_php(h: str, in_container: bool) -> _Info | None:
    if re.match(r"namespace\b", h):
        return ("ns", None)
    b = _strip_words(h, _PHP_MODS)
    m = re.match(r"(?:class|interface|trait|enum)\s+(?P<n>\w+)", b)
    if m:
        return ("class", m.group("n"))
    m = re.match(r"function\s*&?\s*(?P<n>\w+)\s*\(", b)
    if m:
        return ("func", m.group("n"))
    m = re.match(r"\$(?P<n>\w+)\s*=\s*(?:static\s+)?(?:function|fn)\b", b)
    if m:
        return ("func", m.group("n"))
    if not in_container and re.search(r"\bfunction\s*\(", b):
        return ("func", None)
    return None


_CLASSIFIERS: dict[str, Callable[[str, bool], _Info | None]] = {
    "js": _classify_js,
    "c": lambda h, c: _classify_c(h, c, "c"),
    "java": lambda h, c: _classify_c(h, c, "java"),
    "csharp": lambda h, c: _classify_c(h, c, "csharp"),
    "go": _classify_go,
    "rust": _classify_rust,
    "kotlin": _classify_kotlin,
    "swift": _classify_swift,
    "php": _classify_php,
}


def classify_header(header: str, family: str, in_container: bool = False) -> tuple[str, str | None] | None:
    """``(kind, name)`` for a block header (masked text before ``{``): kind ``"func"``,
    ``"class"`` or ``"ns"`` (transparent namespace); name ``None`` = anonymous. ``None`` when the
    block is not a declaration (control flow, initializer, bare block)."""
    h = _strip_attrs(_WS.sub(" ", header).strip(), family)  # decorators may hold braces
    k = max(h.rfind(";"), h.rfind("}"))
    if k >= 0:
        h = _strip_attrs(h[k + 1 :], family)
    if _is_control(h, family):
        return None
    info = _CLASSIFIERS[family](h, in_container)
    if info is None:
        return None
    kind, name = info
    return kind, _clean(name)


# --------------------------------------------------------------------------------------------
# Cutting
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Blk:
    ol: int  # line of '{'
    op: int  # offset of '{'
    cl: int = -1  # line of the matching '}'
    kids: list[_Blk] = field(default_factory=list)


@dataclass(slots=True)
class _Cut:
    kind: str  # "function" | "class"
    name: str | None
    start: int
    end: int
    header: int
    kids: list[_Cut] = field(default_factory=list)


_ACCESS_LABEL = re.compile(r"(?:public|private|protected|internal|signals|slots|default|case\b.*)(?:\s+\w+)?\s*:")


_KT_ACCESSOR = re.compile(r"(?:get|set)\s*\(")
_NEXT_CONT = re.compile(r"(?:where|throws|extends|implements|with|requires)\b|->|=>|&&|\|\|")
_BRACE = re.compile(r"[{}]")
# Blocks deeper than this are counted, not materialized: regions live at depth <= 1 plus the
# brace levels of transparent namespaces around them.
_MAX_BLOCK_DEPTH = 8


class _Doc:
    """Line and brace bookkeeping over one masked text."""

    def __init__(self, text: str, masked: str, family: str) -> None:
        self.text = text
        self.masked = masked
        self.family = family
        eols = list(_EOL.finditer(text))
        starts = [0, *(m.end() for m in eols)]
        ends = [m.start() for m in eols]
        if starts[-1] == len(text):
            starts.pop()
        else:
            ends.append(len(text))
        self.starts = starts
        self.ends = ends
        self.n = len(starts)

    def braces(self) -> _Blk | None:
        """Block tree (to ``_MAX_BLOCK_DEPTH``) under a virtual root, or ``None`` when braces do
        not balance."""
        root = _Blk(-1, -1)
        stack = [root]
        starts = self.starts
        depth = 0
        for m in _BRACE.finditer(self.masked):
            p = m.start()
            if m.group() == "{":
                if depth < _MAX_BLOCK_DEPTH:
                    b = _Blk(bisect_right(starts, p) - 1, p)
                    stack[-1].kids.append(b)
                    stack.append(b)
                depth += 1
            else:
                if depth == 0:
                    return None
                depth -= 1
                if depth < _MAX_BLOCK_DEPTH:
                    stack.pop().cl = bisect_right(starts, p) - 1
        return root if depth == 0 else None

    def mline(self, i: int) -> str:
        return self.masked[self.starts[i] : self.ends[i]]

    def blank(self, i: int) -> bool:
        return not self.text[self.starts[i] : self.ends[i]].strip()

    def comment(self, i: int) -> bool:
        return not self.blank(i) and not self.mline(i).strip()

    def joins(self, p: int) -> bool:
        """Does line ``p`` continue into the header on line ``p + 1``?"""
        cur = self.mline(p).strip()
        nxt = self.mline(p + 1).lstrip()
        last = cur[-1:]
        if not last or last == ";" or last == "{" or cur.startswith(("#!", "<?", "?>")):
            return False
        if last == ":" and _ACCESS_LABEL.fullmatch(cur):
            return False
        if last == "}":
            return nxt[:1] in (",", ":", "{")
        if last in "(,[<=+-*/%&|!?.:" or cur.endswith(("=>", "->")):
            return True
        if cur.startswith("@") or cur.startswith("#[") or (cur.startswith("[") and self.family in ("csharp", "c")):
            return True
        if self.family == "kotlin" and _KT_ACCESSOR.match(nxt):
            return True  # a property line flows into its accessor
        if nxt[:1] in (")", "]", ",", ".", ":", "?", "{", "=") or _NEXT_CONT.match(nxt):
            return True
        return self.family in _SEMICOLON and (last.isalnum() or last in "_>)]*&$\x01")

    def header_start(self, ol: int, stop: int) -> int:
        """First line of the header of the block opening on line ``ol``; never above ``stop``
        (lines from ``stop`` to ``ol`` hold no brace of an enclosing or sibling block)."""
        j = ol
        stop = max(stop, ol - _HEADER_LOOKBACK)
        while j - 1 >= stop:
            p = j - 1
            if self.blank(p) or self.comment(p) or not self.joins(p):
                break
            j = p
        return j

    def comments_start(self, hs: int, floor: int) -> int:
        j = hs
        while j - 1 >= floor and self.comment(j - 1):
            j -= 1
        return j


def _cut_scope(doc: _Doc, blocks: list[_Blk], floor: int, limit: int, level: int) -> list[_Cut]:
    """Regions among sibling ``blocks``. ``floor``: first line a header or leading comment may
    use; ``limit``: a region's closing line must be below it; ``level``: region depth (0 top
    level, 1 container members)."""
    cuts: list[_Cut] = []
    in_container = level > 0
    gap = floor  # first line after the previous sibling block (a one-line block keeps its line)
    for b in blocks:
        prev_gap = gap
        gap = b.cl if b.ol == b.cl else b.cl + 1
        if b.ol < floor:
            if cuts and cuts[-1].end > b.ol and b.cl < limit:
                cuts[-1].end = floor = max(cuts[-1].end, b.cl + 1)
            continue
        # A header may start on the previous region's last line only when that line flows into
        # it (a C++ ``: a_{x},`` initializer): then the block belongs to the previous region.
        lo = floor - 1 if cuts and cuts[-1].end == floor else floor
        hs = doc.header_start(b.ol, max(lo, prev_gap))
        if hs < floor:
            if b.cl < limit:
                cuts[-1].end = floor = max(cuts[-1].end, b.cl + 1)
            continue
        info = classify_header(doc.masked[doc.starts[hs] : b.op], doc.family, in_container)
        if info is None:
            continue
        kind, name = info
        if kind == "ns":
            if level == 0:
                sub = _cut_scope(doc, b.kids, b.ol + 1, b.cl, 0)
                cuts.extend(sub)
                if sub:
                    floor = max(floor, sub[-1].end)
            continue
        if b.cl >= limit:
            continue
        start = doc.comments_start(hs, floor)
        cut = _Cut("class" if kind == "class" else "function", name, start, b.cl + 1, b.ol)
        if kind == "class" and level < MAX_REGION_DEPTH:
            cut.kids = _cut_scope(doc, b.kids, b.ol + 1, b.cl, level + 1)
        cuts.append(cut)
        floor = cut.end
    return cuts


def _subtract(span: Span, holes: list[Span]) -> tuple[Span, ...]:
    out: list[Span] = []
    a, b = span
    cur = a
    for ha, hb in holes:
        if ha > cur:
            out.append((cur, ha))
        cur = max(cur, hb)
    if cur < b:
        out.append((cur, b))
    return tuple(out)


def _keyed(cuts: list[_Cut], parent: Key) -> list[tuple[Key, _Cut]]:
    seen: dict[str, int] = {}
    out: list[tuple[Key, _Cut]] = []
    for c in cuts:
        name = c.name or ANON_SEGMENT
        k = seen.get(name, 0) + 1
        seen[name] = k
        out.append(((*parent, Segment(name, k)), c))
    return out


def _emit(key: Key, cut: _Cut, parent: Key | None, out: list[RegionNode]) -> None:
    extent = (cut.start, cut.end)
    if cut.kind == "function":
        out.append(RegionNode(key, "function", (extent,), parent=parent, extent=extent, header=cut.header))
        return
    out.append(RegionNode(key, "class", (), parent=parent, extent=extent, header=cut.header))
    kids = _keyed(cut.kids, key)
    shell = _subtract(extent, [(c.start, c.end) for _, c in kids])
    out.append(RegionNode((*key, Segment(SHELL_SEGMENT)), "shell", shell, parent=key))
    for k, c in kids:
        _emit(k, c, key, out)


_GKEY: Key = (Segment(GLOBAL_SEGMENT),)


def _whole(name: str, text: str) -> RegionTree:
    n = count_lines(text)
    return RegionTree(name, n, (RegionNode(_GKEY, "global", ((0, n),)),), unparsed=True)


def segment(text: str, family: str, name: str | None = None) -> RegionTree:
    """Cut ``text`` of language ``family`` into a region tree. Never raises."""
    seg_name = name or f"brace-{family}"
    try:
        masked = _mask(text, _LEXERS[family])
        doc = _Doc(text, masked, family)
        root = doc.braces()
        if root is None:
            return _whole(seg_name, text)
        top = _cut_scope(doc, root.kids, 0, doc.n + 1, 0)
        keyed = _keyed(top, ())
        regions = [RegionNode(_GKEY, "global", _subtract((0, doc.n), [(c.start, c.end) for _, c in keyed]))]
        for k, c in keyed:
            _emit(k, c, None, regions)
        return RegionTree(seg_name, doc.n, tuple(regions))
    except Exception:  # noqa: BLE001 - the contract is "never raise": fall back to whole-file
        return _whole(seg_name, text)


def brace_balance_error(text: str, family: str) -> str | None:
    """``None`` when the code braces of ``text`` balance, else a short message."""
    try:
        masked = _mask(text, _LEXERS[family])
    except _LexError as exc:
        return str(exc)
    except Exception:  # noqa: BLE001
        return None
    depth = 0
    line = 1
    for m in re.finditer(r"[{}]|\r\n|\r|\n", masked):
        c = m.group()
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth < 0:
                return f"line {line}: unmatched '}}'"
        else:
            line += 1
    return None if depth == 0 else f"{depth} unclosed '{{'"


class BraceSegmenter:
    """The ``Segmenter`` for one brace-language family (``segment_text.Segmenter`` protocol)."""

    def __init__(self, family: str) -> None:
        if family not in BRACE_FAMILIES:
            raise ValueError(f"unknown brace family: {family!r}")
        self.family = family
        self.name = f"brace-{family}"
        self.extensions = BRACE_FAMILIES[family]

    def segment(self, text: str) -> RegionTree:
        return segment(text, self.family, self.name)

    def validate(self, unit_text: str) -> str | None:
        return brace_balance_error(unit_text, self.family)

    def __repr__(self) -> str:
        return f"BraceSegmenter({self.family!r})"


def brace_segmenters() -> dict[str, BraceSegmenter]:
    """``{suffix: segmenter}`` for every brace family (one instance per family)."""
    out: dict[str, BraceSegmenter] = {}
    for fam, exts in BRACE_FAMILIES.items():
        seg = BraceSegmenter(fam)
        out.update(dict.fromkeys(exts, seg))
    return out
