"""Fallback segmenters, the unbufferable classifier and the ``Segmenter`` registry (plan 02 3.11).

Granularity is chosen by file extension:

* Markdown (``.md`` / ``.markdown`` / ...): one ``section`` region per ATX or setext heading of
  level 1-3, nested by level (an H2 under an H1 is its child). ``@global`` holds the front matter
  and the preamble before the first such heading. Every line belongs to exactly one region: a
  section owns its heading line and its body up to the next H1-H3 heading (deeper headings stay in
  the body). Headings inside fenced code blocks and front matter are not headings.
* Brace languages (JS/TS, C/C++, Java, C#, Go, Rust, Kotlin, Swift, PHP) are cut by
  :mod:`segment_brace` and YAML by :mod:`segment_yaml`; both are built-in entries of the
  extension map (loaded on first registry use, so the modules can import this one).
* Any other decodable text file: a single ``@global`` region (whole-file lock). JSON can opt into
  ``json.loads`` validation with ``segmenter_for(path, validate=True)``.
* Python is owned by ``segment_py`` (BUF2); it plugs in through :func:`register_segmenter`. An
  unregistered suffix, including ``.py`` before that registration, falls back to whole-file, which
  is also the documented fallback for unparsable Python (plan 02 risk 6).
* ``.ipynb``, binary, undecodable and oversized files are not bufferable: :func:`classify`
  returns an :class:`~scigent.workspace.buffer.types.Unbufferable` and buffer tools write through.

Segmenters are pure functions of the decoded text: no I/O, never raise on any input. Lines are
physical lines split on ``\\r\\n``, ``\\r`` and ``\\n`` only (plan 02 3.1 rule 7; never
``str.splitlines``). Region line spans are 0-based, half-open, and together tile
``range(line_count)`` exactly once.
"""

from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from scigent.workspace.buffer.textcodec import detect_source_encoding
from scigent.workspace.buffer.types import (
    GLOBAL_SEGMENT,
    BufferLimits,
    RegionId,
    RegionKind,
    Segment,
    Unbufferable,
    region_id,
)

__all__ = [
    "BINARY_SUFFIXES",
    "MARKDOWN_SUFFIXES",
    "NOTEBOOK_SUFFIXES",
    "MarkdownSegmenter",
    "RegionNode",
    "RegionTree",
    "Segmenter",
    "WholeFileSegmenter",
    "classify",
    "count_lines",
    "heading_slug",
    "register_segmenter",
    "registered_suffixes",
    "segmenter_for",
    "split_lines",
]

Span = tuple[int, int]

# --------------------------------------------------------------------------------------------
# Tree shape shared by every segmenter
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RegionNode:
    """One region as segmented, before the store assigns uids and versions.

    ``spans`` are the 0-based half-open physical-line ranges the region owns. Chunked regions
    (a Python ``@global`` or class ``@shell``) may own several; a class lock node owns none.
    ``extent`` (whole statement, leading comments included) and ``header`` (the line that opens
    the body) are set by the brace cutter; ``None`` elsewhere.
    """

    segments: tuple[Segment, ...]
    kind: RegionKind
    spans: tuple[Span, ...]
    parent: tuple[Segment, ...] | None = None
    level: int = 0  # Markdown heading level; 0 otherwise
    title: str = ""  # Markdown heading text; "" otherwise
    extent: Span | None = None
    header: int | None = None

    @property
    def start(self) -> int:
        return self.spans[0][0] if self.spans else -1

    @property
    def end(self) -> int:
        return self.spans[-1][1] if self.spans else -1

    @property
    def name(self) -> str:
        return self.segments[-1].render()

    def id(self, path: str) -> RegionId:
        return region_id(path, *self.segments)


@dataclass(frozen=True, slots=True)
class RegionTree:
    """Segmenter output: regions in document order, ``@global`` first."""

    segmenter: str
    line_count: int
    regions: tuple[RegionNode, ...]
    unparsed: bool = False

    def ids(self, path: str) -> tuple[RegionId, ...]:
        return tuple(r.id(path) for r in self.regions)

    def children(self, parent: tuple[Segment, ...] | None) -> tuple[RegionNode, ...]:
        """Direct children of ``parent`` (``None`` = top level, excluding ``@global``)."""
        return tuple(r for r in self.regions if r.parent == parent and r.segments[-1].name != GLOBAL_SEGMENT)

    def signature(self, parent: tuple[Segment, ...] | None = None) -> tuple[tuple[str, str], ...]:
        """Direct-child structural signature ``[(kind, name)...]`` used for escalation (3.4)."""
        return tuple((r.kind, r.name) for r in self.children(parent))


@runtime_checkable
class Segmenter(Protocol):
    """Chooses region granularity for one file kind (plan 02 3.11)."""

    name: str

    def segment(self, text: str) -> RegionTree: ...

    def validate(self, unit_text: str) -> str | None:
        """An error message when ``unit_text`` is not valid for this kind, else ``None``."""
        ...


# --------------------------------------------------------------------------------------------
# Line splitting
# --------------------------------------------------------------------------------------------

_EOL = re.compile(r"\r\n|\r|\n")


def split_lines(text: str) -> list[str]:
    """Physical lines without EOLs. A final EOL does not start an extra line; ``""`` -> ``[]``."""
    if not text:
        return []
    lines = _EOL.split(text)
    if lines[-1] == "":
        lines.pop()
    return lines


def count_lines(text: str) -> int:
    if not text:
        return 0
    n = text.count("\n") if "\r" not in text else len(_EOL.findall(text))
    return n if text.endswith(("\n", "\r")) else n + 1


_GLOBAL = (Segment(GLOBAL_SEGMENT),)


def _global_node(spans: tuple[Span, ...]) -> RegionNode:
    return RegionNode(segments=_GLOBAL, kind="global", spans=spans)


# --------------------------------------------------------------------------------------------
# Whole-file segmenter
# --------------------------------------------------------------------------------------------


def _validate_json(text: str) -> str | None:
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return f"line {exc.lineno} col {exc.colno}: {exc.msg}"
    return None


class WholeFileSegmenter:
    """A single ``@global`` region covering the file; optional validator."""

    def __init__(self, name: str = "text", validator: Callable[[str], str | None] | None = None):
        self.name = name
        self._validator = validator

    def segment(self, text: str) -> RegionTree:
        n = count_lines(text)
        return RegionTree(self.name, n, (_global_node(((0, n),)),))

    def validate(self, unit_text: str) -> str | None:
        return self._validator(unit_text) if self._validator else None

    def __repr__(self) -> str:
        return f"WholeFileSegmenter({self.name!r})"


# --------------------------------------------------------------------------------------------
# Markdown segmenter
# --------------------------------------------------------------------------------------------

MAX_SPLIT_LEVEL = 3

_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_ATX_CLOSE = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)])(?:[ \t]|$)")
_QUOTE = re.compile(r"^ {0,3}>")
_THEMATIC = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_SLUG_JUNK = re.compile(r"[^\w.\-]+")
_SLUG_MAX = 80


def heading_slug(title: str) -> str:
    """Deterministic id segment for a heading: NFKC, lowercase, non-word runs -> ``-``."""
    s = unicodedata.normalize("NFKC", title).strip().lower()
    s = _SLUG_JUNK.sub("-", s).strip("-.")
    s = s[:_SLUG_MAX].rstrip("-.")
    return s or "section"


def _front_matter_end(lines: list[str]) -> int:
    """Number of leading lines that are YAML (``---``) or TOML (``+++``) front matter."""
    if not lines or lines[0].rstrip() not in ("---", "+++"):
        return 0
    opener = lines[0].rstrip()
    closers = ("---", "...") if opener == "---" else ("+++",)
    for i in range(1, len(lines)):
        if lines[i].rstrip() in closers:
            return i + 1
    return 0


def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """``(start_line, level, title)`` for every H1-H6 heading, in order, outside fences."""
    out: list[tuple[int, int, str]] = []
    fence: tuple[str, int] | None = None  # (char, length) of the open fence
    para_start: int | None = None
    i = _front_matter_end(lines)
    while i < len(lines):
        line = lines[i]
        if fence is not None:
            char, length = fence
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.rstrip(" \t") == char * len(stripped.rstrip(" \t"))
                and len(stripped.rstrip(" \t")) >= length
            ):
                fence = None
            i += 1
            continue
        if not line.strip():
            para_start = None
            i += 1
            continue
        m = _FENCE_OPEN.match(line)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = (m.group(1)[0], len(m.group(1)))
            para_start = None
            i += 1
            continue
        m = _ATX.match(line)
        if m:
            title = _ATX_CLOSE.sub("", m.group(2) or "").strip()
            out.append((i, len(m.group(1)), title))
            para_start = None
            i += 1
            continue
        m = _SETEXT.match(line)
        if m and para_start is not None:
            title = " ".join(s.strip() for s in lines[para_start:i])
            out.append((para_start, 1 if m.group(1)[0] == "=" else 2, title))
            para_start = None
            i += 1
            continue
        if _THEMATIC.match(line) or _LIST_ITEM.match(line) or _QUOTE.match(line):
            para_start = None
        elif para_start is None and not line.startswith(("    ", "\t")):
            para_start = i  # an indented line only continues a paragraph, never starts one
        i += 1
    return out


class MarkdownSegmenter:
    """Heading sections (H1-H3), nested by level; ``@global`` = front matter + preamble."""

    name = "markdown"

    def __init__(self, max_level: int = MAX_SPLIT_LEVEL):
        if not 1 <= max_level <= 6:
            raise ValueError("max_level must be 1..6")
        self.max_level = max_level

    def segment(self, text: str) -> RegionTree:
        lines = split_lines(text)
        n = len(lines)
        heads = [h for h in _headings(lines) if h[1] <= self.max_level]
        first = heads[0][0] if heads else n
        regions: list[RegionNode] = [_global_node(((0, first),))]
        stack: list[tuple[int, tuple[Segment, ...]]] = []  # (level, segments)
        seen: dict[tuple[tuple[Segment, ...] | None, str], int] = {}
        for k, (start, level, title) in enumerate(heads):
            end = heads[k + 1][0] if k + 1 < len(heads) else n
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = stack[-1][1] if stack else None
            slug = heading_slug(title)
            ordinal = seen.get((parent, slug), 0) + 1
            seen[(parent, slug)] = ordinal
            segs = (*(parent or ()), Segment(slug, ordinal))
            regions.append(RegionNode(segs, "section", ((start, end),), parent=parent, level=level, title=title))
            stack.append((level, segs))
        return RegionTree(self.name, n, tuple(regions))

    def validate(self, unit_text: str) -> str | None:
        return None


# --------------------------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------------------------

MARKDOWN_SUFFIXES = frozenset({".md", ".markdown", ".mdown", ".mkd", ".mkdn"})
NOTEBOOK_SUFFIXES = frozenset({".ipynb"})

_WHOLE = WholeFileSegmenter()
_JSON_STRICT = WholeFileSegmenter("json", _validate_json)
_MARKDOWN = MarkdownSegmenter()

_registry_lock = threading.Lock()
_by_suffix: dict[str, Segmenter] = dict.fromkeys(MARKDOWN_SUFFIXES, _MARKDOWN)
_builtins_loaded = False


def _builtin_segmenters() -> dict[str, Segmenter]:
    """Brace-language and YAML entries of the extension map (imported lazily: those modules
    import this one)."""
    from scigent.workspace.buffer.segment_brace import brace_segmenters
    from scigent.workspace.buffer.segment_yaml import YAML_SUFFIXES, YamlSegmenter

    out: dict[str, Segmenter] = dict(brace_segmenters())
    out.update(dict.fromkeys(YAML_SUFFIXES, YamlSegmenter()))
    return out


def _ensure_builtins() -> None:
    """Add the built-in entries once, without overriding an explicit registration. Call with
    ``_registry_lock`` held."""
    global _builtins_loaded
    if _builtins_loaded:
        return
    for s, seg in _builtin_segmenters().items():
        _by_suffix.setdefault(s, seg)
    _builtins_loaded = True


def _suffix(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def _norm_suffix(suffix: str) -> str:
    s = suffix.lower()
    if not s.startswith(".") or len(s) < 2 or any(c in s for c in "/\\"):
        raise ValueError(f"bad suffix: {suffix!r}")
    return s


def register_segmenter(suffixes: Iterable[str], segmenter: Segmenter, *, replace: bool = False) -> None:
    """Route ``suffixes`` (``".py"``...) to ``segmenter``. Re-registering needs ``replace=True``;
    registering the same instance again is a no-op."""
    if not isinstance(segmenter, Segmenter):
        raise TypeError(f"not a Segmenter: {segmenter!r}")
    norm = [_norm_suffix(s) for s in suffixes]
    with _registry_lock:
        _ensure_builtins()
        if not replace:
            clash = [s for s in norm if s in _by_suffix and _by_suffix[s] is not segmenter]
            if clash:
                raise ValueError(f"suffix already registered: {clash}")
        for s in norm:
            _by_suffix[s] = segmenter


def registered_suffixes() -> dict[str, str]:
    with _registry_lock:
        _ensure_builtins()
        return {s: seg.name for s, seg in sorted(_by_suffix.items())}


def segmenter_for(path: str, *, validate: bool = False) -> Segmenter:
    """The segmenter for ``path`` by extension; whole-file for anything unregistered.

    ``validate=True`` turns on the opt-in validators of whole-file kinds (JSON).
    """
    suffix = _suffix(path)
    with _registry_lock:
        _ensure_builtins()
        seg = _by_suffix.get(suffix)
    if seg is not None:
        return seg
    if validate and suffix == ".json":
        return _JSON_STRICT
    return _WHOLE


def _reset_registry_for_tests() -> None:
    global _builtins_loaded
    with _registry_lock:
        _by_suffix.clear()
        _by_suffix.update(dict.fromkeys(MARKDOWN_SUFFIXES, _MARKDOWN))
        _builtins_loaded = False


# --------------------------------------------------------------------------------------------
# Unbufferable classifier
# --------------------------------------------------------------------------------------------

# Extensions that are binary by format; classified without reading content.
BINARY_SUFFIXES = frozenset(
    {
        ".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a", ".lib",
        ".obj", ".class", ".jar", ".war", ".whl", ".egg", ".zip", ".gz", ".tgz", ".bz2", ".xz",
        ".zst", ".7z", ".rar", ".tar", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp",
        ".tif", ".tiff", ".psd", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".odt", ".ods", ".mp3", ".mp4", ".wav", ".flac", ".ogg", ".avi", ".mov", ".mkv",
        ".webm", ".ttf", ".otf", ".woff", ".woff2", ".eot", ".sqlite", ".sqlite3", ".db",
        ".npy", ".npz", ".pkl", ".pickle", ".parquet", ".feather", ".h5", ".hdf5", ".pt",
        ".pth", ".onnx", ".safetensors", ".ckpt",
    }
)  # fmt: skip

_SNIFF_BYTES = 8192
_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),  # before utf-16-le: same first two bytes
    (b"\xfe\xff", "utf-16-be"),
    (b"\xff\xfe", "utf-16-le"),
)


def _decode(path: str, data: bytes) -> str | None:
    """Decoded text under the buffer's encoding rules (plan 02 3.2), or ``None``."""
    try:
        for bom, enc in _BOMS:
            if data.startswith(bom):
                return data[len(bom) :].decode(enc)
        if _suffix(path) in (".py", ".pyi"):
            enc = detect_source_encoding(data)
            return data.decode(enc)
        return data.decode("utf-8-sig")
    except (UnicodeDecodeError, LookupError, SyntaxError):
        return None


def _unbufferable(path: str, reason: str) -> Unbufferable:
    return Unbufferable(path=path, reason=reason)  # type: ignore[arg-type]


def classify(path: str, data: bytes | None = None, *, limits: BufferLimits | None = None) -> Unbufferable | None:
    """``None`` when ``path`` is bufferable, else why not (``notebook`` / ``binary`` /
    ``too_large`` / ``undecodable`` / ``missing``).

    With ``data`` the bytes are classified as given; otherwise the file is stat'ed and read
    (no read when the extension or size already decides). Never raises for I/O errors: an
    unreadable or vanished file is ``missing``.
    """
    lim = limits or BufferLimits()
    suffix = _suffix(path)
    if suffix in NOTEBOOK_SUFFIXES:
        return _unbufferable(path, "notebook")
    if suffix in BINARY_SUFFIXES:
        return _unbufferable(path, "binary")
    if data is None:
        try:
            if os.stat(path).st_size > lim.max_file_bytes:
                return _unbufferable(path, "too_large")
            with open(path, "rb") as fh:
                data = fh.read(lim.max_file_bytes + 1)
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError):
            return _unbufferable(path, "missing")
        except OSError:
            return _unbufferable(path, "missing")
    if len(data) > lim.max_file_bytes:
        return _unbufferable(path, "too_large")
    has_bom = any(data.startswith(bom) for bom, _ in _BOMS)
    if not has_bom and b"\x00" in data[:_SNIFF_BYTES]:
        return _unbufferable(path, "binary")
    text = _decode(path, data)
    if text is None:
        return _unbufferable(path, "undecodable")
    if count_lines(text) > lim.max_file_lines:
        return _unbufferable(path, "too_large")
    return None
