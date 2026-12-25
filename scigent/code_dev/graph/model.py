"""Graph data model (plan 04 sections 3.2, 3.5, 3.8; pinned in plan section 5).

Pure data: immutable nodes, edges and per-file records, the snapshot readers hold, the reference
the edit path resolves to, and the ``TextSource`` protocol the graph reads text through. Ids in
every field are canonical (:mod:`scigent.code_dev.graph.ids`), except ``RegionRef.region_id``,
which is the buffer's absolute region id.

Regions come from the buffer (plan 3.0: the buffer owns segmentation), so the text source hands
the graph a :class:`~scigent.code_dev.buffer.types.FileSnapshot` whose regions are the partition;
the graph only extracts facts per region.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, Protocol, runtime_checkable

from scigent.code_dev.buffer.types import FileSnapshot, RegionId, Unbufferable

__all__ = [
    "Conf",
    "Edge",
    "FileRecord",
    "GraphSnapshot",
    "Kind",
    "Node",
    "RegionRef",
    "Rel",
    "TextSource",
    "content_gen",
]

Conf = Literal["exact", "inferred"]

_EMPTY: Mapping[str, Any] = MappingProxyType({})


class Kind(StrEnum):
    DIR = "dir"
    FILE = "file"
    GLOBAL = "global"  # the module-level region
    SHELL = "shell"  # class header, docstring and non-method body
    CLASS = "class"
    FUNCTION = "function"
    METHOD = "method"
    NESTED = "nested"  # def/class inside a region (nested or conditional); a node, not a region
    EXTERNAL = "external"


class Rel(StrEnum):
    """The only edge kinds the graph has (Q12, addressing only). There are deliberately no call,
    inheritance or use edges: finding callers is ``code_search``'s job. Do not add them back."""

    CONTAINS = "contains"  # dir->file, file->global/class/function, class->method/shell, fn->nested
    IMPORTS = "imports"  # file -> file | ext


def content_gen(text: str) -> str:
    """The 8-hex content hash used as a node's optimistic-concurrency token (``gen``)."""
    return hashlib.blake2s(text.encode("utf-8", "surrogatepass"), digest_size=4).hexdigest()


@dataclass(frozen=True, slots=True)
class Node:
    id: str  # canonical
    kind: Kind
    name: str  # last segment without #k
    region: str | None  # owning region's canonical id (== id for regions); None for dir/file/ext
    span: tuple[int, int] = (0, 0)  # 1-based inclusive file lines in the current view; display only
    sig: str = ""  # one-line signature, e.g. "def run(self, prompt: str) -> Result"
    doc1: str = ""  # first docstring line, trimmed
    flags: frozenset[str] = frozenset()  # {"async", "decorated", "property", "syntax_error", "detached", ...}
    gen: str = ""  # content_gen of the node's text


@dataclass(frozen=True, slots=True)
class Edge:
    src: str
    dst: str
    rel: Rel
    conf: Conf = "exact"
    lines: tuple[int, ...] = ()  # sites, relative to src's region (rendered as file lines)


@dataclass(frozen=True, slots=True)
class RegionRef:
    """What ``GraphService.resolve(id)`` returns to the edit path (plan 04 section 3.8)."""

    node_id: str  # canonical id that was resolved (after aliases)
    file_id: str  # canonical file id
    region_id: RegionId  # the buffer's absolute region id to lock and write
    slice: tuple[int, int] | None  # character offsets inside the region text, nested nodes only
    gen: str  # content_gen of the addressed text


@dataclass(frozen=True, slots=True)
class FileRecord:
    """Everything the graph knows about one file, built from one buffer view. Immutable.

    ``facts`` holds the per-region extraction results keyed by region id (their shape belongs to
    the extractor); ``out_edges`` are edges whose source lies in this file.
    """

    file_id: str
    buffer_gen: int  # FileSnapshot.file_version it was built from (self-heal check)
    nodes: tuple[Node, ...] = ()
    out_edges: tuple[Edge, ...] = ()
    facts: Mapping[str, Any] = field(default=_EMPTY)
    flags: frozenset[str] = frozenset()  # {"unparsed", "resolve_error", "detached", ...}
    stamp: tuple[int, int] | None = None  # (mtime_ns, size) at build, for the disk sweep
    unresolved: int = 0  # import clauses or imported names the resolver left unresolved

    def node(self, node_id: str) -> Node | None:
        for n in self.nodes:
            if n.id == node_id:
                return n
        return None


@dataclass(frozen=True, slots=True)
class GraphSnapshot:
    """An immutable view of one root's graph. Readers keep a reference and never block writers.

    Index keys are canonical ids; index values are sorted tuples (determinism).
    """

    root: str  # absolute graph root (the daemon group's root)
    generation: int = 0
    files: Mapping[str, FileRecord] = field(default=_EMPTY)
    nodes: Mapping[str, Node] = field(default=_EMPTY)
    importers: Mapping[str, tuple[str, ...]] = field(default=_EMPTY)  # file/ext id -> importing file ids
    defs_by_name: Mapping[str, tuple[str, ...]] = field(default=_EMPTY)  # bare name -> defining node ids
    aliases: Mapping[str, str] = field(default=_EMPTY)  # old id -> new id (renames, #k renumbering)
    partial: tuple[int, int] | None = None  # (built, total) while a cold build is still running

    def node(self, node_id: str) -> Node | None:
        return self.nodes.get(node_id)

    def file(self, file_id: str) -> FileRecord | None:
        return self.files.get(file_id)

    def out_edges(self, node_id: str, rel: Rel | None = None) -> tuple[Edge, ...]:
        node = self.nodes.get(node_id)
        if node is None:
            return ()
        file_id = node_id.partition("::")[0]
        record = self.files.get(file_id)
        if record is None:
            return ()
        return tuple(e for e in record.out_edges if e.src == node_id and (rel is None or e.rel == rel))

    @property
    def is_partial(self) -> bool:
        return self.partial is not None


@runtime_checkable
class TextSource(Protocol):
    """Where the graph reads text: the buffer inside scigent, the disk for the stdio server.

    Paths are absolute. ``snapshot`` returns the current text (buffered if dirty, else disk) with
    its region partition; ``version`` is the cheap generation check a read uses to self-heal a
    missed change event (``None`` when the file is unknown or gone).
    """

    def snapshot(self, path: str) -> FileSnapshot | Unbufferable: ...

    def version(self, path: str) -> int | None: ...
