"""Node-id grammar of the workspace and its code graph (plan 04 section 3.1, unified grammar of plan 3.0).

Three spellings of one address:

* **canonical** (internal, every index key): the path part is POSIX and relative to the graph
  root, lexically normalized; a target outside the root (a ``detached`` file) keeps an absolute
  POSIX path instead.
* **rendered** (model-facing): relative to the caller's active directory, ``../`` allowed.
* **region id** (the buffer's key): ``<absolute path>::<region segments>``, built and parsed by
  :mod:`scigent.workspace.buffer.types`, which owns the segment rules (``#k`` ordinals, reserved
  ``@global`` / ``@shell``).

Grammar of a canonical id::

    ./                          the graph root directory
    pkg/                        a directory
    pkg/m.py                    a file
    pkg/m.py::@global           the file's module-level region
    pkg/m.py::f                 a top-level def (a region)
    pkg/m.py::C::@shell         class header, docstring and non-method body (a region)
    pkg/m.py::C::m#2            second same-named def in one scope (a region)
    pkg/m.py::C::m/inner        a def nested inside the region C::m (a node, not a region)
    pkg/m.py::@global/f         a conditional def kept in the module shell (a node)
    ext:numpy.linalg            an external module (edge target only)

Everything after the first ``/`` of the symbol part is a nested (sub-region) path, as pinned in
plan 02 section 3.1, so :func:`is_region_id` is purely syntactic. Segment names therefore may not
contain ``/`` here.

Accepted input (:func:`to_canonical`): relative to the active directory (``..`` allowed, like a
shell cwd), root-relative with a leading ``//``, absolute (POSIX, ``C:\\...``, ``C:/...``,
``\\\\server\\share\\...``, ``\\\\?\\`` long paths), plus ``file.py:123`` through
:func:`to_canonical_with_line` only. Windows path parts compare case-insensitively
(:func:`id_key`); spelling is preserved as given (the graph supplies the filesystem's spelling
at enumeration).

Lexical only: nothing here touches the filesystem, resolves symlinks or decides access. How far
``..`` may reach is the authority check's job (owner decision Q2: bounded by the parent's
privileges), not the grammar's.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
from dataclasses import dataclass
from enum import StrEnum

from scigent.workspace.buffer.types import (
    GLOBAL_SEGMENT,
    SEP,
    SHELL_SEGMENT,
    RegionId,
    Segment,
    parse_region_id,
    region_id,
)

__all__ = [
    "EXT_PREFIX",
    "GLOBAL_SEGMENT",
    "NESTED_SEP",
    "ROOT_DIR_ID",
    "SEP",
    "SHELL_SEGMENT",
    "GraphRefError",
    "IdError",
    "IdKind",
    "NodeId",
    "RegionRef",
    "Segment",
    "content_gen",
    "from_region_id",
    "id_key",
    "is_outside_root",
    "is_region_id",
    "parse",
    "render",
    "same_id",
    "to_canonical",
    "to_canonical_with_line",
    "to_region_id",
]

EXT_PREFIX = "ext:"
NESTED_SEP = "/"
ROOT_DIR_ID = "./"
ROOT_PREFIX = "//"

_WINDOWS = os.name == "nt"
_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/]")
_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?::\d+)?$")
_BAD_CHARS = ("\n", "\r", "\x00", "\t")


class IdError(ValueError):
    """An id outside the grammar. The message is safe to show the model."""


class IdKind(StrEnum):
    DIR = "dir"
    FILE = "file"
    GLOBAL = "global"
    SHELL = "shell"
    SYMBOL = "symbol"  # a def/class region (top-level, method, nested class)
    NESTED = "nested"  # a node inside a region (nested def, conditional def); not a region
    EXTERNAL = "external"


@dataclass(frozen=True, slots=True)
class NodeId:
    """A parsed canonical id. ``str(node_id)`` gives the canonical text back."""

    path: str = ""  # POSIX; relative to the root, or absolute for a detached target; "" = root
    region: tuple[Segment, ...] = ()
    nested: tuple[Segment, ...] = ()
    is_dir: bool = False
    ext: str | None = None

    @property
    def kind(self) -> IdKind:
        if self.ext is not None:
            return IdKind.EXTERNAL
        if self.is_dir:
            return IdKind.DIR
        if not self.region:
            return IdKind.FILE
        if self.nested:
            return IdKind.NESTED
        last = self.region[-1].name
        if last == GLOBAL_SEGMENT:
            return IdKind.GLOBAL
        if last == SHELL_SEGMENT:
            return IdKind.SHELL
        return IdKind.SYMBOL

    @property
    def is_absolute(self) -> bool:
        return self.ext is None and _is_abs_posix(self.path)

    @property
    def file_id(self) -> str | None:
        """The owning file's canonical id; ``None`` for directories and external ids."""
        if self.ext is not None or self.is_dir:
            return None
        return self.path

    @property
    def region_node(self) -> NodeId | None:
        """The region that holds this node (itself for a region); ``None`` for dir/file/ext."""
        if not self.region:
            return None
        return NodeId(self.path, self.region)

    @property
    def parent(self) -> NodeId | None:
        """Lexical parent: nested -> enclosing node, method -> class, region -> file, file -> dir."""
        if self.ext is not None:
            return None
        if self.nested:
            return NodeId(self.path, self.region, self.nested[:-1])
        if self.region:
            if len(self.region) > 1:
                return NodeId(self.path, self.region[:-1])
            return NodeId(self.path)
        if self.is_absolute:
            anchor, parts = _split_abs(self.path)
            return NodeId(_join_abs(anchor, parts[:-1]), is_dir=True) if parts else None
        if not self.path:
            return None
        return NodeId(self.path.rpartition("/")[0], is_dir=True)

    @property
    def name(self) -> str:
        """Last segment's name without ``#k``; the base name for a file or directory."""
        if self.ext is not None:
            return self.ext
        if self.nested:
            return self.nested[-1].name
        if self.region:
            return self.region[-1].name
        return self.path.rstrip("/").rpartition("/")[2]

    def __str__(self) -> str:
        if self.ext is not None:
            return EXT_PREFIX + self.ext
        if self.is_dir:
            if not self.path:
                return ROOT_DIR_ID
            return self.path if self.path.endswith("/") else self.path + "/"
        return self.path + _symbol_text(self)


def _symbol_text(node: NodeId) -> str:
    """``"::C::m/inner"`` for a symbol id, ``""`` otherwise."""
    out = ""
    if node.region:
        out += SEP + SEP.join(s.render() for s in node.region)
    if node.nested:
        out += NESTED_SEP + NESTED_SEP.join(s.render() for s in node.nested)
    return out


# --------------------------------------------------------------------------------------------
# Absolute paths (POSIX-spelled): "C:/a/b", "/a/b", "\\\\server/share/a/b"
# --------------------------------------------------------------------------------------------


def _is_abs_posix(path: str) -> bool:
    return path.startswith("/") or path.startswith("\\\\") or bool(_DRIVE_RE.match(path))


def _split_abs(path: str) -> tuple[str, tuple[str, ...]]:
    """Split an already POSIX-spelled absolute path into (anchor, parts)."""
    m = _DRIVE_RE.match(path)
    if m:
        anchor, rest = m.group(1).upper() + ":/", path[3:]
    elif path.startswith("\\\\"):
        bits = path[2:].split("/", 2)
        if len(bits) < 2 or not bits[0] or not bits[1]:
            raise IdError(f"bad UNC path: {path!r}")
        anchor = "\\\\" + bits[0] + "/" + bits[1] + "/"
        rest = bits[2] if len(bits) == 3 else ""
    elif path.startswith("/"):
        anchor, rest = "/", path[1:]
    else:
        raise IdError(f"not an absolute path: {path!r}")
    return anchor, _normalize_parts((), rest)


def _join_abs(anchor: str, parts: tuple[str, ...]) -> str:
    return anchor + "/".join(parts)


def _normalize_parts(base: tuple[str, ...], rel: str) -> tuple[str, ...]:
    """Apply a POSIX relative path to ``base`` lexically; ``..`` stops at the anchor (like Linux)."""
    out = list(base)
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
            continue
        out.append(part)
    return tuple(out)


def _os_abs_to_posix(path: str, windows: bool) -> str:
    """An OS path to POSIX spelling; UNC keeps a leading ``\\\\`` (``//`` is the root prefix in ids)."""
    if any(c in path for c in _BAD_CHARS):
        raise IdError("path contains a control character")
    if not windows:
        return path
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith(("\\\\?\\", "//?/")):
        path = path[4:]
    if path.startswith(("\\\\", "//")):
        return "\\\\" + path[2:].replace("\\", "/")
    return path.replace("\\", "/")


def _abs_parts(path: str, windows: bool, drive_of: str | None = None) -> tuple[str, tuple[str, ...]]:
    """Split an absolute OS path; on Windows a rooted path without a drive takes ``drive_of``."""
    p = _os_abs_to_posix(os.fspath(path), windows)
    if windows and p.startswith("/"):
        if not (drive_of and drive_of.endswith(":/")):
            raise IdError(f"path has no drive: {path!r}")
        p = drive_of + p.lstrip("/")
    if not _is_abs_posix(p):
        raise IdError(f"path must be absolute: {path!r}")
    return _split_abs(p)


def _fold(s: str, windows: bool) -> str:
    return s.casefold() if windows else s


def _relative_parts(
    target: tuple[str, tuple[str, ...]], base: tuple[str, tuple[str, ...]], windows: bool
) -> tuple[str, ...] | None:
    """``target`` relative to ``base`` as a parts tuple ("..", ...); None if on another anchor."""
    (t_anchor, t_parts), (b_anchor, b_parts) = target, base
    if _fold(t_anchor, windows) != _fold(b_anchor, windows):
        return None
    common = 0
    for a, b in zip(t_parts, b_parts, strict=False):
        if _fold(a, windows) != _fold(b, windows):
            break
        common += 1
    return ("..",) * (len(b_parts) - common) + t_parts[common:]


# --------------------------------------------------------------------------------------------
# Segments
# --------------------------------------------------------------------------------------------


def _parse_segment(raw: str, *, strict: bool) -> Segment:
    if not raw:
        raise IdError("empty segment (doubled separator?)")
    if NESTED_SEP in raw or ":" in raw:
        raise IdError(f"bad segment: {raw!r}")
    name, hash_, ordinal = raw.partition("#")
    k = 1
    if hash_:
        if not ordinal.isdigit():
            raise IdError(f"bad ordinal in segment: {raw!r}")
        k = int(ordinal)
        if strict and (ordinal.startswith("0") or k < 2):
            raise IdError(f"ordinal must be #2 or more, written without leading zeros: {raw!r}")
        if k < 1:
            raise IdError(f"ordinal must be at least 1: {raw!r}")
    try:
        return Segment(name, k)
    except ValueError as exc:
        raise IdError(str(exc)) from None


def _parse_symbol(sym: str, *, strict: bool) -> tuple[tuple[Segment, ...], tuple[Segment, ...]]:
    region_text, has_nested, nested_text = sym.partition(NESTED_SEP)
    region = tuple(_parse_segment(s, strict=strict) for s in region_text.split(SEP))
    nested = tuple(_parse_segment(s, strict=strict) for s in nested_text.split(NESTED_SEP)) if has_nested else ()
    names = [s.name for s in region]
    if GLOBAL_SEGMENT in names and names != [GLOBAL_SEGMENT]:
        raise IdError("@global must be the only region segment")
    if SHELL_SEGMENT in names[:-1]:
        raise IdError("@shell must be the last region segment")
    if names[-1] == SHELL_SEGMENT and len(names) < 2:
        raise IdError("@shell needs a class before it")
    if any(s.name in (GLOBAL_SEGMENT, SHELL_SEGMENT) for s in nested):
        raise IdError("reserved segments cannot appear in a nested path")
    return region, nested


def _check_ext(rest: str) -> str:
    if not rest or any(c.isspace() for c in rest) or SEP in rest:
        raise IdError(f"bad external id: {EXT_PREFIX + rest!r}")
    return rest


# --------------------------------------------------------------------------------------------
# Canonical parse / format
# --------------------------------------------------------------------------------------------


def parse(canon: str) -> NodeId:
    """Parse a canonical id (strict: normalized, no ``//``, no ``..``, no ``#1``)."""
    if not isinstance(canon, str) or not canon:
        raise IdError("empty id")
    if any(c in canon for c in _BAD_CHARS) or canon != canon.strip():
        raise IdError(f"id contains whitespace or control characters at an edge: {canon!r}")
    if canon.startswith(EXT_PREFIX):
        return NodeId(ext=_check_ext(canon[len(EXT_PREFIX) :]))
    if canon == ROOT_DIR_ID:
        return NodeId(is_dir=True)
    path, has_sym, sym = canon.partition(SEP)
    if _is_abs_posix(path):
        is_dir = path.endswith("/")
        anchor, parts = _split_abs(path)
        path_value = _join_abs(anchor, parts)
        if path != (path_value + "/" if is_dir and parts else path_value):
            raise IdError(f"absolute path is not normalized: {path!r}")
    else:
        if path.startswith("/") or "\\" in path:
            raise IdError(f"bad relative path: {path!r}")
        is_dir = path.endswith("/")
        body = path[:-1] if is_dir else path
        parts = body.split("/")
        if not body or any(p in ("", ".", "..") for p in parts):
            raise IdError(f"path is not a normalized root-relative path: {path!r}")
        path_value = body
    if has_sym:
        if is_dir:
            raise IdError("a directory id has no symbol part")
        region, nested = _parse_symbol(sym, strict=True)
        return NodeId(path_value, region, nested)
    return NodeId(path_value, is_dir=is_dir)


def is_region_id(canon: str) -> bool:
    """True for ids that name a buffer region (``@global``, ``@shell``, def/class regions)."""
    try:
        return parse(canon).kind in (IdKind.GLOBAL, IdKind.SHELL, IdKind.SYMBOL)
    except IdError:
        return False


def is_outside_root(canon: str) -> bool:
    """True for a canonical id that kept an absolute path (target outside the graph root)."""
    return parse(canon).is_absolute


# --------------------------------------------------------------------------------------------
# Input -> canonical, canonical -> rendered
# --------------------------------------------------------------------------------------------


def _windows(windows: bool | None) -> bool:
    return _WINDOWS if windows is None else windows


def _input_is_abs(path: str, windows: bool) -> bool:
    if path.startswith(ROOT_PREFIX):
        return False
    if path.startswith("/"):
        return True
    if windows:
        return path.startswith("\\\\") or bool(_DRIVE_RE.match(path))
    return False


def to_canonical_with_line(
    raw: str, active_dir: str | os.PathLike[str], root: str | os.PathLike[str], *, windows: bool | None = None
) -> tuple[str, int | None]:
    """Like :func:`to_canonical`, also accepting ``file.py:123`` (``code_open`` only).

    Returns ``(canonical_id, line)``; ``line`` is ``None`` when no line suffix was given. A
    ``:line:col`` suffix (grep, tracebacks) drops the column.
    """
    win = _windows(windows)
    text = raw.strip() if isinstance(raw, str) else raw
    if isinstance(text, str) and SEP not in text and not text.startswith(EXT_PREFIX):
        m = _LINE_RE.match(text)
        if m and not (win and len(m.group("path")) == 1):  # "C:12" is a drive-relative path, not a line
            line = int(m.group("line"))
            if line < 1:
                raise IdError("line numbers start at 1")
            canon = _to_canonical(m.group("path"), active_dir, root, win)
            if parse(canon).kind is not IdKind.FILE:
                raise IdError("a line suffix needs a file path")
            return canon, line
    return _to_canonical(raw, active_dir, root, win), None


def to_canonical(
    raw: str, active_dir: str | os.PathLike[str], root: str | os.PathLike[str], *, windows: bool | None = None
) -> str:
    """Convert a model- or user-supplied id into the canonical root-relative id.

    ``active_dir`` and ``root`` are absolute OS paths (the caller's active directory and the
    graph root). A bare name without a trailing ``/`` is taken as a file; the graph may retry it
    as a directory. ``#1`` is accepted and dropped. ``path:line`` is refused here.
    """
    canon, line = to_canonical_with_line(raw, active_dir, root, windows=windows)
    if line is not None:
        raise IdError("a 'path:line' address is accepted by code_open only")
    return canon


def _to_canonical(raw: str, active_dir: str | os.PathLike[str], root: str | os.PathLike[str], win: bool) -> str:
    if not isinstance(raw, str):
        raise IdError("id must be a string")
    text = raw.strip()
    if not text:
        raise IdError("empty id")
    if any(c in text for c in _BAD_CHARS):
        raise IdError("id contains a control character")
    if text.startswith(EXT_PREFIX):
        return str(NodeId(ext=_check_ext(text[len(EXT_PREFIX) :])))

    path, has_sym, sym = text.partition(SEP)
    if has_sym and not path:
        raise IdError("a symbol id needs a file path before '::'")

    root_abs = _abs_parts(os.fspath(root), win)
    root_anchor = root_abs[0]
    absolute = _input_is_abs(path, win)
    if win and not absolute:
        path = path.replace("\\", "/")
    tail = path.replace("\\", "/") if win else path
    is_dir = tail in ("", ".", "..") or tail.endswith(("/", "/.", "/.."))

    if path.startswith(ROOT_PREFIX):
        target = (root_anchor, _normalize_parts(root_abs[1], path[2:]))
    elif absolute:
        target = _abs_parts(path, win, drive_of=root_anchor)
    else:
        if win and re.match(r"^[A-Za-z]:", path):
            raise IdError(f"drive-relative paths are not supported: {path!r}")
        base = _abs_parts(os.fspath(active_dir), win, drive_of=root_anchor)
        target = (base[0], _normalize_parts(base[1], path))

    rel = _relative_parts(target, root_abs, win)
    if rel is not None and ".." not in rel:
        node = NodeId("/".join(rel), is_dir=is_dir)
    else:
        node = NodeId(_join_abs(*target), is_dir=is_dir)
    if not node.is_dir and not node.path:
        raise IdError("the graph root is a directory; spell it './' or '//'")
    if not node.is_dir and node.is_absolute and not target[1]:
        raise IdError(f"a drive or share root is not a file: {path!r}")
    if has_sym:
        if node.is_dir:
            raise IdError("a directory id has no symbol part")
        region, nested = _parse_symbol(sym, strict=False)
        node = NodeId(node.path, region, nested)
    return str(node)


def render(
    canon: str, active_dir: str | os.PathLike[str], root: str | os.PathLike[str], *, windows: bool | None = None
) -> str:
    """Spell a canonical id relative to the caller's active directory (``../`` when outside it).

    A target on another drive or share than the active directory renders absolute. The result
    always converts back with :func:`to_canonical` to the same canonical id.
    """
    win = _windows(windows)
    node = parse(canon)
    if node.ext is not None:
        return canon
    root_abs = _abs_parts(os.fspath(root), win)
    if node.is_absolute:
        target = _split_abs(node.path)
    else:
        target = (root_abs[0], _normalize_parts(root_abs[1], node.path))
    base = _abs_parts(os.fspath(active_dir), win, drive_of=root_abs[0])
    rel = _relative_parts(target, base, win)
    if rel is None:
        head = _join_abs(*target)
    elif not rel:
        head = "."
    else:
        head = "/".join(rel)
    if node.is_dir:
        return ROOT_DIR_ID if head == "." else (head if head.endswith("/") else head + "/")
    if head == ".":  # a file spelled as its own directory cannot happen lexically; keep absolute
        head = _join_abs(*target)
    return head + _symbol_text(node)


# --------------------------------------------------------------------------------------------
# Comparison keys and the buffer's absolute region ids
# --------------------------------------------------------------------------------------------


def id_key(canon: str, *, windows: bool | None = None) -> str:
    """A lookup key: on Windows the path part is case-folded (NTFS); symbol names keep case."""
    win = _windows(windows)
    node = parse(canon)
    if node.ext is not None or not win:
        return str(node)
    text = str(node)
    path, sep, rest = text.partition(SEP)
    return path.casefold() + sep + rest


def same_id(a: str, b: str, *, windows: bool | None = None) -> bool:
    return id_key(a, windows=windows) == id_key(b, windows=windows)


def to_region_id(canon: str, root: str | os.PathLike[str], *, windows: bool | None = None) -> RegionId:
    """The buffer's absolute region id for a canonical region id (or for a nested node's region).

    A nested id maps to its holding region: edits to nested nodes lock the parent region.
    """
    win = _windows(windows)
    node = parse(canon)
    region = node.region_node
    if region is None:
        raise IdError(f"not a region or a node inside one: {canon!r}")
    if node.is_absolute:
        abs_path = node.path
    else:
        anchor, parts = _abs_parts(os.fspath(root), win)
        abs_path = _join_abs(anchor, _normalize_parts(parts, node.path))
    return region_id(abs_path, *region.region)


def from_region_id(rid: str, root: str | os.PathLike[str], *, windows: bool | None = None) -> str:
    """The canonical id for a buffer region id (absolute when the file lies outside ``root``)."""
    win = _windows(windows)
    try:
        parts = parse_region_id(rid)
    except ValueError as exc:
        raise IdError(str(exc)) from None
    if any(NESTED_SEP in s.name for s in parts.segments):
        raise IdError(f"region name contains '/', which the graph grammar reserves: {rid!r}")
    return str(NodeId(_canon_file_path(parts.path, os.fspath(root), win), parts.segments))


@functools.lru_cache(maxsize=8192)
def _canon_file_path(path: str, root: str, win: bool) -> str:
    """The canonical path part for an absolute file ``path`` under ``root`` (memoised: every
    region of a file shares it, and a cold build converts every region id)."""
    target = _abs_parts(path, win)
    rel = _relative_parts(target, _abs_parts(root, win), win)
    if rel is not None and ".." not in rel and rel:
        return "/".join(rel)
    return _join_abs(*target)


def content_gen(text: str) -> str:
    """The 8-hex content hash used as a node's optimistic-concurrency token (``gen``)."""
    return hashlib.blake2s(text.encode("utf-8", "surrogatepass"), digest_size=4).hexdigest()


@dataclass(frozen=True, slots=True)
class RegionRef:
    """What a code graph resolves an id to for the edit path (plan 04 section 3.8)."""

    node_id: str  # canonical id that was resolved (after aliases)
    file_id: str  # canonical file id
    region_id: RegionId  # the buffer's absolute region id to lock and write
    slice: tuple[int, int] | None  # character offsets inside the region text, nested nodes only
    gen: str  # content_gen of the addressed text


class GraphRefError(LookupError):
    """An id the graph cannot resolve. ``reason``: ``not_found``, ``not_region``, ``bad_id``."""

    def __init__(self, node_id: str, reason: str, message: str = "") -> None:
        super().__init__(message or f"{reason}: {node_id}")
        self.node_id = node_id
        self.reason = reason
