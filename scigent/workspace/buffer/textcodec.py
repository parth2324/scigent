"""Byte-exact text codec for the region buffer (plan 02 section 3.2, build item BUF1).

This module turns file bytes into the buffer's storage form and back, without loss:

* **decode** - encoding (PEP 263 cookie / BOM for Python via :func:`detect_source_encoding`; UTF-8,
  else BOM-sniffed UTF-16/32 for other files), BOM bytes, and a classification of files the buffer
  cannot hold (``binary``, ``undecodable``, ``too_large``) as :class:`UnbufferableText`;
* **line split** - only ``\\r\\n``, ``\\r`` and ``\\n`` end a line, matching CPython's tokenizer.
  ``str.splitlines`` is never used (it also splits on ``\\x0b``, ``\\x0c``, ``\\x1c-\\x1e``, ``\\x85``,
  ``\\u2028``, ``\\u2029``);
* **EOL map** - dominant line ending, sparse per-line exceptions, final-newline flag (:class:`EolProfile`);
* **trimming** - a region's indent ``prefix`` is removed from every line that starts with it
  (``raw=False``), other lines are kept verbatim (``raw=True``); trailing ASCII whitespace moves into
  ``trail``. Lines inside multi-line string tokens are always raw (:func:`string_interior_lines`);
* **encode** - strict re-encoding with the recorded encoding and BOM.

Invariant R1: for every bufferable ``b`` and any partition of its lines into regions with any
prefix, ``encode(assemble(restore(trim(split(decode(b)))))) == b``. :func:`decode_bytes` verifies
the codec half of this at load (decode then re-encode must give back the same bytes; otherwise the
file is ``undecodable``), so codecs that are not bijective can never corrupt a file.

Segmentation (which lines form which region, and each region's prefix) is not done here; the
segmenters choose it and call :func:`trim_lines`. The module is pure: no I/O, no locks.
"""

from __future__ import annotations

import codecs
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from scigent.workspace.buffer import segment_py
from scigent.workspace.buffer.types import BufferLimits

__all__ = [
    "DEFAULT_EOL",
    "EOLS",
    "INDENT_WS",
    "TRAIL_WS",
    "DecodedFile",
    "EolProfile",
    "TextEncodeError",
    "TrimmedLine",
    "UnbufferableReason",
    "UnbufferableText",
    "assemble",
    "decode_bytes",
    "detect_source_encoding",
    "encode_text",
    "eol_profile",
    "leading_ws",
    "lines_from_view",
    "restore_line",
    "restore_lines",
    "split_lines",
    "split_trail",
    "string_interior_lines",
    "trim_lines",
    "view_text",
]

EOLS: tuple[str, ...] = ("\r\n", "\r", "\n")
DEFAULT_EOL = "\n"  # used when a file has no line ending at all (empty / one unterminated line)
# Trailing whitespace moved into ``trail``. ASCII only: ``\xa0``, ``\u2028`` and friends are content.
TRAIL_WS = " \t\f\v"
# Characters that make up an indent prefix (Python treats ``\f`` at line start as whitespace).
INDENT_WS = " \t\f"

UnbufferableReason = Literal["binary", "undecodable", "too_large"]

# BOMs, longest first: the UTF-32-LE BOM starts with the UTF-16-LE one.
_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)

# --------------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------------


class UnbufferableText(ValueError):
    """The bytes cannot be held by the buffer; tools write such files through (02 section 3.11)."""

    def __init__(self, reason: UnbufferableReason, message: str = "") -> None:
        self.reason: UnbufferableReason = reason
        super().__init__(f"{reason}: {message}" if message else reason)


class TextEncodeError(ValueError):
    """New text contains a character the file's encoding cannot represent.

    ``line`` and ``column`` are 1-based positions in the text that was being encoded."""

    def __init__(self, encoding: str, char: str, line: int, column: int) -> None:
        self.encoding = encoding
        self.char = char
        self.line = line
        self.column = column
        super().__init__(f"character {char!r} at line {line}, column {column} cannot be encoded as {encoding}")


# --------------------------------------------------------------------------------------------
# Line split and EOL map
# --------------------------------------------------------------------------------------------


def split_lines(text: str) -> list[tuple[str, str]]:
    """Split on ``\\r\\n``, ``\\r``, ``\\n`` only. Returns ``(content, eol)`` pairs; the last pair's
    ``eol`` is ``""`` when the text has no final newline. ``""`` gives ``[]``."""
    if "\r" not in text:  # LF only (the common case): one C-level split
        if not text:
            return []
        parts = text.split("\n")
        last = parts.pop()
        fast = [(c, "\n") for c in parts]
        if last:
            fast.append((last, ""))
        return fast
    out: list[tuple[str, str]] = []
    n = len(text)
    pos = 0
    find = text.find
    while pos < n:
        lf = find("\n", pos)
        cr = find("\r", pos, lf if lf != -1 else n)
        if cr != -1:
            if cr + 1 < n and text[cr + 1] == "\n":
                out.append((text[pos:cr], "\r\n"))
                pos = cr + 2
            else:
                out.append((text[pos:cr], "\r"))
                pos = cr + 1
        elif lf != -1:
            out.append((text[pos:lf], "\n"))
            pos = lf + 1
        else:
            out.append((text[pos:], ""))
            pos = n
    return out


def assemble(contents: Sequence[str], eols: Sequence[str]) -> str:
    """Inverse of :func:`split_lines`: ``assemble(*zip(*split_lines(t))) == t``."""
    if len(contents) != len(eols):
        raise ValueError(f"{len(contents)} lines but {len(eols)} line endings")
    n = len(contents)
    if n and eols[0] == "\n" and eols.count("\n") == n:  # all LF (the common case): one C join
        return "\n".join(contents) + "\n"
    return "".join(c + e for c, e in zip(contents, eols))


@dataclass(frozen=True, slots=True)
class EolProfile:
    """A file's line endings: ``dominant`` plus sparse ``exceptions`` (0-based line index -> eol).

    ``final_eol`` False means the last line has no ending. New lines take ``dominant``."""

    dominant: str = DEFAULT_EOL
    exceptions: dict[int, str] = field(default_factory=dict)
    final_eol: bool = True

    def __post_init__(self) -> None:
        if self.dominant not in EOLS:
            raise ValueError(f"bad dominant eol: {self.dominant!r}")
        for i, e in self.exceptions.items():
            if e not in EOLS or e == self.dominant or i < 0:
                raise ValueError(f"bad eol exception {i}: {e!r}")

    def eol_at(self, index: int, count: int) -> str:
        """The ending of line ``index`` in a file of ``count`` lines."""
        if index == count - 1 and not self.final_eol:
            return ""
        return self.exceptions.get(index, self.dominant)

    def eols(self, count: int) -> list[str]:
        out = [self.dominant] * count
        for i, e in self.exceptions.items():
            if i < count:
                out[i] = e
        if count and not self.final_eol:
            out[-1] = ""
        return out


def eol_profile(eols: Sequence[str]) -> EolProfile:
    """Build the profile of a split. Ties for dominant go to the ending seen first."""
    if not eols:
        return EolProfile(DEFAULT_EOL, {}, final_eol=False)
    final_eol = eols[-1] != ""
    body = eols if final_eol else eols[:-1]
    if "" in body:
        raise ValueError("only the last line may lack a line ending")
    if not body:
        return EolProfile(DEFAULT_EOL, {}, final_eol=final_eol)
    counts = Counter(body)
    first_seen = {e: body.index(e) for e in counts}
    dominant = min(counts, key=lambda e: (-counts[e], first_seen[e]))
    exc = {i: e for i, e in enumerate(body) if e != dominant}
    return EolProfile(dominant, exc, final_eol=final_eol)


# --------------------------------------------------------------------------------------------
# Decode / encode
# --------------------------------------------------------------------------------------------


def _canonical(encoding: str) -> str:
    return codecs.lookup(encoding).name


def _sniff_bom(data: bytes) -> tuple[bytes, str] | None:
    for bom, enc in _BOMS:
        if data.startswith(bom):
            return bom, enc
    return None


# PEP 263 (the same patterns as CPython's ``tokenize``; matched with ``re``, nothing is tokenized).
_COOKIE_RE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.ASCII)
_BLANK_RE = re.compile(rb"^[ \t\f]*(?:[#\r\n]|$)", re.ASCII)


def _normal_encoding_name(orig: str) -> str:
    enc = orig[:12].lower().replace("_", "-")
    if enc == "utf-8" or enc.startswith("utf-8-"):
        return "utf-8"
    if enc in ("latin-1", "iso-8859-1", "iso-latin-1") or enc.startswith(("latin-1-", "iso-8859-1-", "iso-latin-1-")):
        return "iso-8859-1"
    return orig


def detect_source_encoding(data: bytes) -> str:
    """The encoding of Python source ``data`` by PEP 263: a UTF-8 BOM and/or a ``coding`` cookie on
    one of the first two lines (the second only when the first is blank or a comment). Returns
    ``"utf-8-sig"`` when a BOM is present, else the cookie's (normalised) name or ``"utf-8"``.
    Raises :class:`SyntaxError` like CPython for a cookie line that is not UTF-8, an unknown
    encoding, or a BOM contradicting the cookie. Parser-free: two regex matches on two lines."""
    bom = data.startswith(codecs.BOM_UTF8)
    default = "utf-8-sig" if bom else "utf-8"
    rest = data[3:] if bom else data
    pos = 0
    for n in range(2):
        nl = rest.find(b"\n", pos)
        line = rest[pos:] if nl == -1 else rest[pos : nl + 1]
        if not line:
            return default
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            raise SyntaxError("invalid or missing encoding declaration") from None
        m = _COOKIE_RE.match(text)
        if m is not None:
            enc = _normal_encoding_name(m.group(1))
            try:
                codecs.lookup(enc)
            except LookupError:
                raise SyntaxError("unknown encoding: " + enc) from None
            if bom:
                if enc != "utf-8":
                    raise SyntaxError("encoding problem: utf-8")
                return enc + "-sig"
            return enc
        if n == 0 and not _BLANK_RE.match(line):
            return default
        if nl == -1:
            return default
        pos = nl + 1
    return default


def _detect(data: bytes, python: bool) -> tuple[str, bytes]:
    """Return ``(encoding, bom)``; raises :class:`UnbufferableText`."""
    if python:
        try:
            enc = detect_source_encoding(data)
        except (SyntaxError, LookupError) as exc:  # bad cookie, or cookie conflicting with a BOM
            raise UnbufferableText("undecodable", str(exc)) from None
        if enc == "utf-8-sig":
            return "utf-8", codecs.BOM_UTF8
        return _canonical(enc), b""
    sniffed = _sniff_bom(data)
    if sniffed is not None:
        bom, enc = sniffed
        return enc, bom
    return "utf-8", b""


def decode_bytes(data: bytes, *, python: bool, limits: BufferLimits | None = None) -> DecodedFile:
    """Decode file bytes into a :class:`DecodedFile`, or raise :class:`UnbufferableText`.

    ``python`` selects PEP 263 detection (``.py`` / ``.pyi``); which paths are Python, Markdown or
    notebooks is the segmenter registry's call, not this module's."""
    lim = limits or BufferLimits()
    if len(data) > lim.max_file_bytes:
        raise UnbufferableText("too_large", f"{len(data)} bytes > {lim.max_file_bytes}")
    encoding, bom = _detect(data, python)
    body = data[len(bom) :]
    # A NUL is binary unless the encoding is a wide one (where NUL bytes are ordinary).
    if not encoding.startswith(("utf-16", "utf-32")) and b"\x00" in body:
        raise UnbufferableText("binary", "NUL byte")
    try:
        text = body.decode(encoding)
    except (UnicodeDecodeError, LookupError) as exc:
        raise UnbufferableText("undecodable", f"{encoding}: {exc}") from None
    try:
        reencoded = text.encode(encoding)
    except UnicodeEncodeError:
        reencoded = None
    if reencoded != body:  # not a bijection for these bytes: refuse rather than risk corruption
        raise UnbufferableText("undecodable", f"{encoding} does not round-trip these bytes")
    pairs = split_lines(text)
    if len(pairs) > lim.max_file_lines:
        raise UnbufferableText("too_large", f"{len(pairs)} lines > {lim.max_file_lines}")
    contents = tuple(c for c, _ in pairs)
    return DecodedFile(encoding=encoding, bom=bom, lines=contents, eol=eol_profile([e for _, e in pairs]))


def encode_text(text: str, encoding: str, bom: bytes = b"") -> bytes:
    """Strictly encode ``text`` and prepend ``bom``; raises :class:`TextEncodeError`."""
    try:
        return bom + text.encode(encoding)
    except UnicodeEncodeError as exc:
        before = text[: exc.start]
        line = sum(1 for _ in split_lines(before + "x"))  # the line holding position exc.start
        last_break = max(before.rfind("\n"), before.rfind("\r"))
        raise TextEncodeError(encoding, text[exc.start], line, exc.start - last_break) from None


@dataclass(frozen=True, slots=True)
class DecodedFile:
    """A decoded file: encoding, BOM, line contents (no endings) and the EOL profile."""

    encoding: str
    bom: bytes
    lines: tuple[str, ...]
    eol: EolProfile

    @property
    def text(self) -> str:
        return assemble(self.lines, self.eol.eols(len(self.lines)))

    def encode(self, lines: Sequence[str] | None = None, eols: Sequence[str] | None = None) -> bytes:
        """Encode ``lines`` (default: this file's) with this file's encoding and BOM. ``eols``
        defaults to this file's profile applied to ``len(lines)``."""
        body = self.lines if lines is None else lines
        ends = self.eol.eols(len(body)) if eols is None else eols
        return encode_text(assemble(body, ends), self.encoding, self.bom)


# --------------------------------------------------------------------------------------------
# String interiors (Python)
# --------------------------------------------------------------------------------------------


def string_interior_lines(lines: Sequence[str]) -> frozenset[int]:
    """0-based indices of lines that continue a multi-line string literal (any prefix, f/t-strings
    from their opening to their closing quote, replacement fields included). The line holding a
    string's opening quote is not an interior line.

    ``lines`` are contents without endings, as from :func:`split_lines`, so indices match line
    numbers whatever the file's EOLs. Parser-free: the lexer state machine of
    :mod:`~scigent.workspace.buffer.segment_py`. An unterminated string runs to the last line, and its
    lines are reported as interior (conservative: a raw line is never re-indented). Never raises."""
    lines = tuple(lines)
    try:
        return segment_py.interior_of_lines(lines)
    except Exception:  # never raise; conservative: every line that could continue a string is raw
        return frozenset(range(1, len(lines)))


# --------------------------------------------------------------------------------------------
# Trimming and restoration
# --------------------------------------------------------------------------------------------


class TrimmedLine(NamedTuple):
    """One stored line: ``raw`` lines are kept verbatim, others get the region prefix back."""

    text: str
    raw: bool
    trail: str


def leading_ws(line: str) -> str:
    """The leading indent of ``line`` (spaces, tabs, form feeds), verbatim."""
    return line[: len(line) - len(line.lstrip(INDENT_WS))]


def split_trail(content: str) -> tuple[str, str]:
    """``(body, trail)`` with ``trail`` the trailing ASCII whitespace."""
    body = content.rstrip(TRAIL_WS)
    return body, content[len(body) :]


def trim_lines(
    contents: Iterable[str], prefix: str, interior: frozenset[int] | set[int] = frozenset(), start: int = 0
) -> tuple[TrimmedLine, ...]:
    """Trim a region's lines. ``contents`` are lines ``start, start+1, ...`` of the file;
    ``interior`` holds file-level indices from :func:`string_interior_lines`.

    A line is raw when it is a string interior or does not start with ``prefix``; otherwise the
    prefix is removed. Trailing whitespace goes to ``trail`` either way."""
    if not prefix and not interior:  # nothing to strip and nothing raw: only the trails move
        return tuple([TrimmedLine(b, False, c[len(b) :]) for c in contents for b in (c.rstrip(TRAIL_WS),)])
    out: list[TrimmedLine] = []
    append = out.append
    plen = len(prefix)
    for i, content in enumerate(contents, start):
        raw = i in interior or not content.startswith(prefix)
        if not raw:
            content = content[plen:]
        body = content.rstrip(TRAIL_WS)
        append(TrimmedLine(body, raw, content[len(body) :]))
    return tuple(out)


def restore_line(line: TrimmedLine, prefix: str) -> str:
    return (line.text if line.raw else prefix + line.text) + line.trail


def restore_lines(lines: Iterable[TrimmedLine], prefix: str) -> list[str]:
    return [(t if raw else prefix + t) + trail for t, raw, trail in lines]


def view_text(lines: Iterable[TrimmedLine]) -> str:
    """What readers see: dedented text (raw lines verbatim), trailing whitespace hidden, ``\\n``-joined."""
    return "\n".join(line.text for line in lines)


def lines_from_view(text: str, *, python: bool) -> tuple[TrimmedLine, ...]:
    """Turn new text written in the dedented view into stored lines (02 section 3.2).

    Any EOL style splits lines (the file's dominant EOL is applied on restore). Python string
    interiors are re-detected on the new text and kept raw verbatim; blank lines are raw (so no
    prefix is added to them); other lines are ``raw=False``. Trailing whitespace the writer typed is
    kept in ``trail``. A trailing newline at the end of ``text`` does not add an empty line."""
    contents = [c for c, _ in split_lines(text)]
    interior = string_interior_lines(contents) if python else frozenset()
    out: list[TrimmedLine] = []
    for i, content in enumerate(contents):
        body, trail = split_trail(content)
        out.append(TrimmedLine(body, i in interior or not body, trail))
    return tuple(out)
