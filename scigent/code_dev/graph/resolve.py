"""Import resolution for the addressable graph (plan 04 section 3.4, build item GR5).

Owner decision Q12 (``docs/plans/DECISIONS_2026-12-24.md``) shrinks this item to **import
resolution only**: the graph is addressing plus explicit IMPORT edges. There are no call edges, no
callers/callees, no inheritance/MRO edges and nothing inferred. Finding callers is ``contract_search``'s
job. Everything here is parser-free: it consumes the per-region facts of
:mod:`scigent.code_dev.graph.extract` and never reads a file.

Three layers:

* :class:`ModuleMap` - which module a dotted name means. Path based (a set of canonical file ids
  plus ordered source roots), so lookups are a handful of set probes and adding or removing a file
  only touches the files whose recorded ``probes`` mention its stems (:func:`stems_for_file`).
* :class:`Resolver` - per-file module namespaces (the binding table) and the import records, with
  ``from x import y`` re-export chains followed through other modules (``__init__.py`` included)
  up to :data:`MAX_HOPS` hops, a cycle guard, and star imports expanded from a literal ``__all__``
  (or the public names when there is none).
* :class:`FileResolution` - what one file contributes: its bindings, its import records, its
  IMPORTS edges (``file -> file | dir | ext:``) and the dependency sets the service needs for
  incremental invalidation (``deps``: files consulted; ``probes``: module stems looked up).

Import rules (these replace the plan's call rules 1-7, which Q12 removed):

====  ===================================================================================
I1    ``import a.b.c`` targets module ``a.b.c`` and binds ``a`` to module ``a``;
      ``import a.b as c`` binds ``c`` to ``a.b``.
I2    Module lookup per source root, in order (the graph root, ``src/`` when present, then
      ``pyproject.toml`` package roots); per stem: ``stem/__init__.py``, ``stem.py``,
      ``stem/__init__.pyi``, ``stem.pyi``, then a namespace directory (one holding Python files).
I3    Relative imports resolve by path from the importing file's package; climbing above the
      graph root is ``beyond_root``.
I4    ``from m import n``: ``n`` in ``m``'s namespace (following re-exports, hop-counted), else
      the submodule ``m.n``, else ``missing_name``. A module importing from itself
      (``from . import sub`` in a package ``__init__``) goes to the submodule directly.
I5    ``from m import *`` brings ``m.__all__`` when it is a literal, else ``m``'s public names;
      a dynamic ``__all__`` or an external module leaves the star's names unknown.
I6    Modules not found in the repo are ``ext:<dotted as written>``; their names stay external.
I7    Namespace precedence, low to high: star names, assignments, conditional defs kept in
      ``@global``, explicit imports (later line wins), top-level def/class regions (later
      ``#k`` wins). Chains longer than ``MAX_HOPS`` or cyclic are unresolved, never raised.
====  ===================================================================================

Determinism: every output is sorted or in source order. Results that saw a cycle are never
memoised, so answers do not depend on the order files were resolved in.
"""

from __future__ import annotations

import builtins
import keyword
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

import tomllib

from scigent.code_dev.graph.extract import ImportFact, RegionFacts, extract_snapshot, is_python_path
from scigent.code_dev.graph.model import Edge, Rel
from scigent.workspace.buffer.ids import EXT_PREFIX, SEP, from_region_id, parse
from scigent.workspace.buffer.types import FileSnapshot, RegionKind, Unbufferable

__all__ = [
    "MAX_HOPS",
    "FileFacts",
    "FileResolution",
    "ImportRecord",
    "ModuleMap",
    "RegionInfo",
    "Resolver",
    "Target",
    "affected_files",
    "file_facts",
    "importers_index",
    "region_lines",
    "resolve_all",
    "source_roots_from_pyproject",
    "stems_for_file",
]

MAX_HOPS = 5

TargetKind = Literal["module", "class", "function", "variable", "external", "unresolved"]
_BUILTINS = frozenset(dir(builtins))
_INIT_STEMS = ("__init__.py", "__init__.pyi")


# --------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Target:
    """What a name or module resolves to.

    ``id`` is canonical: a file id or namespace dir id (``module``), a def/class node id, the
    defining file's ``::@global`` id (``variable``, with ``symbol`` the name), ``ext:<dotted>``
    (``external``, ``symbol`` the attribute path below it), or for ``unresolved`` the last module
    reached (may be ``""``) with ``detail`` saying why: ``missing_module``, ``missing_name``,
    ``beyond_root``, ``cycle``, ``too_deep``, ``star_unknown``, ``unparsed``, ``attribute``.
    ``via`` lists the re-exporting files followed, in order; ``hops == len(via)``.
    """

    id: str
    kind: TargetKind
    symbol: str = ""
    via: tuple[str, ...] = ()
    detail: str = ""

    @property
    def hops(self) -> int:
        return len(self.via)

    @property
    def resolved(self) -> bool:
        return self.kind != "unresolved"

    def _prefixed(self, file_id: str) -> Target:
        return Target(self.id, self.kind, self.symbol, (file_id, *self.via), self.detail)


def _unresolved(detail: str, at: str = "", symbol: str = "") -> Target:
    return Target(at, "unresolved", symbol, (), detail)


@dataclass(frozen=True, slots=True)
class ImportRecord:
    """One import clause, resolved. ``module`` is as written (``..helpers``; ``a.b`` for plain)."""

    region: str  # canonical id of the region holding the statement
    line: int  # 1-based file line (region-relative when the region's lines are unmappable)
    scope: Literal["module", "class", "local"]
    module: str
    target: Target  # the module (``from``) or the full dotted module (plain import)
    names: tuple[tuple[str, str | None, Target], ...] = ()  # from-import (name, alias, target)
    star: tuple[str, ...] | None = None  # names a star brings; None = unknown or not a star
    flags: frozenset[str] = frozenset()  # star from conditional type_checking local syntax_error


@dataclass(frozen=True, slots=True)
class FileResolution:
    file_id: str
    bindings: Mapping[str, Target] = field(default_factory=lambda: MappingProxyType({}))
    imports: tuple[ImportRecord, ...] = ()
    edges: tuple[Edge, ...] = ()  # IMPORTS, src == file_id, lines are file lines, sorted by dst
    deps: frozenset[str] = frozenset()  # other files whose content this result depends on
    probes: frozenset[str] = frozenset()  # module stems looked up (for file add/remove)
    exports: tuple[str, ...] | None = None  # what ``from <this> import *`` brings
    unresolved: int = 0  # import clauses or names left unresolved


# --------------------------------------------------------------------------------------------
# Inputs: per-file facts with file-line maps
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RegionInfo:
    id: str  # canonical region id
    kind: RegionKind
    facts: RegionFacts
    lines: tuple[int, ...] | None = None  # file line of each region-text line; None = unknown

    def file_line(self, rel: int) -> int:
        if self.lines is not None and 1 <= rel <= len(self.lines):
            return self.lines[rel - 1]
        return rel


@dataclass(frozen=True, slots=True)
class FileFacts:
    """The resolver's view of one file: its regions in buffer order."""

    file_id: str
    regions: tuple[RegionInfo, ...] = ()
    python: bool = True

    def region(self, canon: str) -> RegionInfo | None:
        for r in self.regions:
            if r.id == canon:
                return r
        return None


def region_lines(snap: FileSnapshot) -> dict[str, tuple[int, ...] | None]:
    """File line numbers owned by each text-bearing region, keyed by buffer region id.

    A region owns its extent minus the extents of its children (and, for a ``@shell``, of its
    class's other children). The result is checked against the region text's line count and is
    ``None`` when they disagree, so a caller never shows a wrong line.
    """
    by_parent: dict[str | None, list] = {}
    for r in snap.regions:
        by_parent.setdefault(r.parent, []).append(r)
    out: dict[str, tuple[int, ...] | None] = {}
    for r in snap.regions:
        if r.kind == "class":
            continue
        cut = [c for c in by_parent.get(r.id, ()) if c.id != r.id]
        if r.kind == "shell":
            cut += [c for c in by_parent.get(r.parent, ()) if c.id != r.id]
        # [start, end] minus the (clipped) child extents, by interval subtraction.
        lo, hi = r.start_line, r.end_line
        kept: list[int] = []
        pos = lo
        for a, b in sorted((max(c.start_line, lo), min(c.end_line, hi)) for c in cut):
            if b < a:
                continue
            if a > pos:
                kept.extend(range(pos, a))
            if b + 1 > pos:
                pos = b + 1
        if pos <= hi:
            kept.extend(range(pos, hi + 1))
        owned = tuple(kept)
        want = r.text.count("\n") + 1 if r.text else 0
        out[r.id] = owned if len(owned) == want else None
    return out


def file_facts(
    snap: FileSnapshot | Unbufferable,
    root: str,
    facts: Mapping[str, RegionFacts] | None = None,
    *,
    windows: bool | None = None,
) -> FileFacts | None:
    """Build :class:`FileFacts` from a buffer snapshot (``None`` for an unbufferable file).

    ``facts`` reuses already-extracted region facts keyed by buffer region id."""
    if isinstance(snap, Unbufferable) or not snap.regions:
        return None
    facts = extract_snapshot(snap) if facts is None else facts
    py = is_python_path(snap.path) and not snap.unparsed
    lines = region_lines(snap) if py else {}
    regions = []
    for r in snap.regions:
        f = facts.get(r.id)
        if f is None:
            continue
        regions.append(RegionInfo(from_region_id(r.id, root, windows=windows), r.kind, f, lines.get(r.id)))
    file_id = parse(regions[0].id).path if regions else ""
    return FileFacts(file_id, tuple(regions), py) if file_id else None


# --------------------------------------------------------------------------------------------
# Module map
# --------------------------------------------------------------------------------------------


def _join(base: str, name: str) -> str:
    return f"{base}/{name}" if base else name


def _dirname(path: str) -> str:
    return path.rpartition("/")[0]


def _is_ident(s: str) -> bool:
    return s.isidentifier() and not keyword.iskeyword(s)


def stems_for_file(file_id: str) -> tuple[str, ...]:
    """Module stems a file can satisfy: ``a/b/c.py`` -> ``a/b/c``, ``a/b``, ``a`` (namespace dirs)."""
    parts = file_id.split("/")
    leaf = parts[-1]
    if leaf in _INIT_STEMS:
        parts = parts[:-1]
    else:
        stem, dot, _ = leaf.rpartition(".")
        parts[-1] = stem if dot else leaf
    return tuple("/".join(parts[:k]) for k in range(len(parts), 0, -1) if parts[:k])


def source_roots_from_pyproject(text: str | None) -> tuple[str, ...]:
    """Package roots named by ``pyproject.toml`` (setuptools, hatch, poetry, pdm); best effort."""
    if not text:
        return ()
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, TypeError):
        return ()
    tool = data.get("tool", {}) if isinstance(data.get("tool"), dict) else {}
    roots: list[str] = []

    def add(p: object) -> None:
        if isinstance(p, str):
            p = p.replace("\\", "/").strip("/")
            p = "" if p in (".", "") else p
            if p not in roots and ".." not in p.split("/"):
                roots.append(p)

    st = tool.get("setuptools", {})
    if isinstance(st, dict):
        pdir = st.get("package-dir", {})
        if isinstance(pdir, dict):
            add(pdir.get(""))
        pk = st.get("packages")
        if isinstance(pk, dict) and isinstance(pk.get("find"), dict):
            for w in pk["find"].get("where", []) or []:
                add(w)
    hatch = tool.get("hatch", {})
    wheel = hatch.get("build", {}).get("targets", {}).get("wheel", {}) if isinstance(hatch, dict) else {}
    if isinstance(wheel, dict):
        for p in wheel.get("packages", []) or []:
            if isinstance(p, str):
                add(_dirname(p.replace("\\", "/").strip("/")))
    for owner in (tool.get("poetry", {}), tool.get("pdm", {})):
        if isinstance(owner, dict):
            for p in owner.get("packages", []) or []:
                if isinstance(p, dict):
                    add(p.get("from", ""))
    return tuple(roots)


class ModuleMap:
    """Dotted module name -> canonical id, from a set of root-relative file ids. Immutable."""

    def __init__(self, files: Iterable[str], source_roots: Sequence[str] = ("",)) -> None:
        self._files = frozenset(f for f in files if f and SEP not in f)
        self._ns_dirs = frozenset(d for f in self._files if f.endswith((".py", ".pyi")) for d in stems_for_file(f)[1:])
        roots: list[str] = []
        for r in source_roots:
            r = r.strip("/")
            if r not in roots:
                roots.append(r)
        self.source_roots: tuple[str, ...] = tuple(roots) or ("",)

    @classmethod
    def build(cls, files: Iterable[str], pyproject: str | None = None) -> ModuleMap:
        """Source roots: the graph root, ``src`` when it holds Python files, pyproject roots."""
        files = list(files)
        roots = [""]
        if any(f.startswith("src/") and f.endswith((".py", ".pyi")) for f in files):
            roots.append("src")
        roots += source_roots_from_pyproject(pyproject)
        return cls(files, roots)

    @property
    def files(self) -> frozenset[str]:
        return self._files

    def module_at(self, stem: str) -> str | None:
        """The module a path stem names (I2 order); a namespace dir id ends with ``/``."""
        for cand in (f"{stem}/__init__.py", f"{stem}.py", f"{stem}/__init__.pyi", f"{stem}.pyi"):
            if cand in self._files:
                return cand
        return f"{stem}/" if stem in self._ns_dirs else None

    def find_in(self, base: str, dotted: str, probes: set[str] | None = None) -> str | None:
        """Module ``dotted`` below directory ``base`` (``""`` = the graph root)."""
        cur, found = base, None
        parts = dotted.split(".")
        for i, part in enumerate(parts):
            stem = _join(cur, part)
            if probes is not None:
                probes.add(stem)
            found = self.module_at(stem)
            if found is None:
                return None
            if i < len(parts) - 1 and not (found.endswith("/") or found.rpartition("/")[2] in _INIT_STEMS):
                return None  # a plain module has no submodules
            cur = stem
        return found

    def find(self, dotted: str, probes: set[str] | None = None) -> str | None:
        for root in self.source_roots:
            hit = self.find_in(root, dotted, probes)
            if hit is not None:
                return hit
        return None

    def package_dir(self, module_id: str) -> str | None:
        """The directory whose submodules a module has; ``None`` for a plain module."""
        if module_id.endswith("/"):
            return module_id[:-1]
        if module_id.rpartition("/")[2] in _INIT_STEMS:
            return _dirname(module_id)
        return None

    def submodule(self, module_id: str, name: str, probes: set[str] | None = None) -> str | None:
        pkg = self.package_dir(module_id)
        if pkg is None or not _is_ident(name):
            return None
        return self.find_in(pkg, name, probes)

    def module_name(self, module_id: str) -> str | None:
        """The dotted name of a module id under the most specific source root, if it has one."""
        stem = module_id[:-1] if module_id.endswith("/") else stems_for_file(module_id)[0]
        for root in sorted(self.source_roots, key=len, reverse=True):
            if root and not stem.startswith(root + "/"):
                continue
            rel = stem[len(root) + 1 :] if root else stem
            parts = rel.split("/")
            if rel and all(_is_ident(p) for p in parts):
                return ".".join(parts)
        return None


# --------------------------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Raw:
    """One module-level binding before cross-file resolution."""

    rank: tuple[int, int]  # I7 precedence
    kind: Literal["def", "import_module", "import_from", "variable"]
    target: str = ""  # def: node id; import_module: dotted module bound
    def_kind: TargetKind = "function"
    imp: ImportFact | None = None
    name: str = ""  # import_from: the original name


@dataclass(frozen=True, slots=True)
class _Namespace:
    raw: Mapping[str, _Raw]
    stars: tuple[ImportFact, ...]  # module-scope star imports, source order
    all_names: tuple[str, ...] | None
    dynamic_all: bool
    global_id: str


class _Acc:
    """Accumulates what a computation consulted; ``tainted`` once it hit a cycle."""

    __slots__ = ("deps", "probes", "tainted")

    def __init__(self) -> None:
        self.deps: set[str] = set()
        self.probes: set[str] = set()
        self.tainted = False

    def merge(self, other: _Acc) -> None:
        self.deps |= other.deps
        self.probes |= other.probes
        self.tainted = self.tainted or other.tainted


def _scope_kind(region: RegionInfo, imp: ImportFact) -> Literal["module", "class", "local"]:
    if imp.scope:
        return "local"
    if region.kind == "global":
        return "module"
    return "class" if region.kind == "shell" else "local"


def _own(file_id: str, target: Target) -> Target:
    """A target seen from its own file: the file's own import is not a re-export hop."""
    if target.via[:1] == (file_id,):
        return Target(target.id, target.kind, target.symbol, target.via[1:], target.detail)
    return target


def _written(imp: ImportFact) -> str:
    return "." * imp.level + imp.module


class Resolver:
    """Resolves module namespaces and imports over a :class:`ModuleMap` and per-file facts.

    ``facts_of(file_id)`` returns the file's :class:`FileFacts` or ``None`` (not Python, not
    decodable, not loaded). Untainted results are memoised with their dependency sets;
    :meth:`invalidate` drops the ones touching changed files. Not thread-safe: the service runs
    resolution on its serialized writer path.
    """

    def __init__(self, modmap: ModuleMap, facts_of: Callable[[str], FileFacts | None]) -> None:
        self.modmap = modmap
        self._facts_of = facts_of
        self._ns: dict[str, _Namespace | None] = {}
        self._lookup: dict[tuple[str, str], tuple[Target, _Acc]] = {}
        self._exports: dict[str, tuple[tuple[str, ...] | None, _Acc]] = {}
        self._stack: set[tuple[str, str]] = set()

    # -- cache control -----------------------------------------------------------------------
    def set_module_map(self, modmap: ModuleMap) -> None:
        self.modmap = modmap
        self.clear()

    def clear(self) -> None:
        self._ns.clear()
        self._lookup.clear()
        self._exports.clear()

    def invalidate(self, file_ids: Iterable[str]) -> None:
        """Forget results that depend on any of ``file_ids`` (their facts changed)."""
        changed = set(file_ids)
        for f in changed:
            self._ns.pop(f, None)
        for key in [k for k, (_, acc) in self._lookup.items() if k[0] in changed or acc.deps & changed]:
            del self._lookup[key]
        for key in [k for k, (_, acc) in self._exports.items() if k in changed or acc.deps & changed]:
            del self._exports[key]

    # -- namespaces ------------------------------------------------------------------------
    def _namespace(self, file_id: str) -> _Namespace | None:
        if file_id in self._ns:
            return self._ns[file_id]
        ff = self._facts_of(file_id)
        ns = None if ff is None or not ff.python else self._build_namespace(ff)
        self._ns[file_id] = ns
        return ns

    @staticmethod
    def _build_namespace(ff: FileFacts) -> _Namespace:
        raw: dict[str, _Raw] = {}

        def put(name: str, item: _Raw) -> None:
            cur = raw.get(name)
            if cur is None or item.rank >= cur.rank:
                raw[name] = item

        glob = next((r for r in ff.regions if r.kind == "global"), None)
        stars: list[ImportFact] = []
        all_names, dynamic_all = None, False
        named: set[str] = set()
        if glob is not None:
            f = glob.facts
            all_names, dynamic_all = f.all_names, "dynamic_all" in f.flags
            for d in f.defs:
                if len(d.path) == 1:
                    named.add(d.name)
                    put(d.name, _Raw((2, d.span[0]), "def", f"{glob.id}/{d.nested}", d.kind))
            for imp in f.imports:
                if imp.scope:
                    continue
                if "star" in imp.flags:
                    stars.append(imp)
                    continue
                if imp.is_from:
                    for name, alias in imp.names:
                        named.add(alias or name)
                        put(alias or name, _Raw((3, imp.line), "import_from", imp=imp, name=name))
                else:
                    bound = imp.alias or imp.module.partition(".")[0]
                    named.add(bound)
                    put(bound, _Raw((3, imp.line), "import_module", imp.module if imp.alias else bound, imp=imp))
            scope = f.scope(())
            for name in scope.bound if scope is not None else ():
                if name not in named:
                    put(name, _Raw((1, 0), "variable"))
        order = 0
        for r in ff.regions:
            node = parse(r.id)
            if r.kind in ("function", "class") and len(node.region) == 1 and not node.nested:
                order += 1
                put(node.region[0].name, _Raw((4, order), "def", r.id, "class" if r.kind == "class" else "function"))
        gid = glob.id if glob is not None else f"{ff.file_id}{SEP}@global"
        return _Namespace(MappingProxyType(raw), tuple(stars), all_names, dynamic_all, gid)

    # -- modules ---------------------------------------------------------------------------
    def _module(self, file_id: str, imp: ImportFact, acc: _Acc, dotted: str | None = None) -> Target:
        """The module an import clause names (``dotted`` overrides the clause's own module)."""
        mod = imp.module if dotted is None else dotted
        if imp.level:
            base = _dirname(file_id)
            for _ in range(imp.level - 1):
                if not base:
                    return _unresolved("beyond_root", symbol=_written(imp))
                base = _dirname(base)
            if not mod:
                hit = self.modmap.module_at(base) if base else None
                if base:
                    acc.probes.add(base)
                return self._module_target(hit, base or ".", acc, external=False)
            return self._module_target(self.modmap.find_in(base, mod, acc.probes), mod, acc, external=False)
        if not all(_is_ident(p) for p in mod.split(".")):
            return _unresolved("missing_module", symbol=mod)
        return self._module_target(self.modmap.find(mod, acc.probes), mod, acc, external=True)

    @staticmethod
    def _module_target(hit: str | None, written: str, acc: _Acc, *, external: bool) -> Target:
        if hit is not None:
            acc.deps.add(hit)
            return Target(hit, "module")
        if external:
            return Target(EXT_PREFIX + written, "external")
        return _unresolved("missing_module", symbol=written)

    # -- names -----------------------------------------------------------------------------
    def lookup(self, file_id: str, name: str) -> Target:
        """What ``name`` means in ``file_id``'s module namespace (re-exports followed)."""
        target, _ = self._lookup_acc(file_id, name)
        return self._cap(_own(file_id, target))

    def _lookup_acc(self, file_id: str, name: str) -> tuple[Target, _Acc]:
        key = (file_id, name)
        hit = self._lookup.get(key)
        if hit is not None:
            return hit
        if key in self._stack:
            acc = _Acc()
            acc.tainted = True
            return _unresolved("cycle", file_id, name), acc
        self._stack.add(key)
        try:
            acc = _Acc()
            target = self._lookup_raw(file_id, name, acc)
        finally:
            self._stack.discard(key)
        if not acc.tainted:
            self._lookup[key] = (target, acc)
        return target, acc

    def _lookup_raw(self, file_id: str, name: str, acc: _Acc) -> Target:
        if file_id.endswith("/"):
            return _unresolved("missing_name", file_id, name)  # namespace package: submodules only
        ns = self._namespace(file_id)
        if ns is None:
            return _unresolved("unparsed", file_id, name)
        item = ns.raw.get(name)
        if item is not None:
            if item.kind == "def":
                return Target(item.target, item.def_kind)
            if item.kind == "variable":
                return Target(ns.global_id, "variable", name)
            assert item.imp is not None
            if item.kind == "import_module":
                return self._module(file_id, item.imp, acc, item.target)._prefixed(file_id)
            mod = self._module(file_id, item.imp, acc)
            return self._attr(file_id, mod, item.name, acc)._prefixed(file_id)
        unknown = False
        for star in reversed(ns.stars):
            mod = self._module(file_id, star, acc)
            names = self._exports_acc(mod, acc)
            if names is None:
                unknown = True
            elif name in names:
                return self._attr(file_id, mod, name, acc)._prefixed(file_id)
        return _unresolved("star_unknown" if unknown else "missing_name", file_id, name)

    def _attr(self, importer: str, mod: Target, name: str, acc: _Acc) -> Target:
        """``from <mod> import name`` seen from ``importer`` (I4)."""
        if mod.kind == "external":
            return Target(mod.id, "external", name)
        if mod.kind != "module":
            return mod
        target: Target | None = None
        if mod.id != importer:
            target, sub_acc = self._lookup_acc(mod.id, name)
            acc.merge(sub_acc)
            if target.resolved or target.detail not in ("missing_name", "cycle"):
                return target
        sub = self.modmap.submodule(mod.id, name, acc.probes)
        if sub is not None:
            acc.deps.add(sub)
            return Target(sub, "module")
        if target is None:  # a module importing from itself, no such submodule
            target, sub_acc = self._lookup_acc(mod.id, name)
            acc.merge(sub_acc)
        return target

    def exports(self, module_id: str) -> tuple[str, ...] | None:
        """Names ``from <module_id> import *`` brings; ``None`` when unknown (I5)."""
        return self._exports_acc(Target(module_id, "module"), _Acc())

    def _exports_acc(self, mod: Target, acc: _Acc) -> tuple[str, ...] | None:
        if mod.kind != "module":
            return None
        hit = self._exports.get(mod.id)
        if hit is not None:
            acc.merge(hit[1])
            return hit[0]
        key = ("*", mod.id)
        if key in self._stack:
            acc.tainted = True
            return ()
        self._stack.add(key)
        mine = _Acc()
        try:
            names = self._exports_raw(mod.id, mine)
        finally:
            self._stack.discard(key)
        if not mine.tainted:
            self._exports[mod.id] = (names, mine)
        acc.merge(mine)
        return names

    def _exports_raw(self, module_id: str, acc: _Acc) -> tuple[str, ...] | None:
        if module_id.endswith("/"):
            return ()
        ns = self._namespace(module_id)
        if ns is None or ns.dynamic_all:
            return None
        if ns.all_names is not None:
            return tuple(ns.all_names)
        names = set(ns.raw)
        for star in ns.stars:
            sub = self._exports_acc(self._module(module_id, star, acc), acc)
            names.update(sub or ())
        return tuple(sorted(n for n in names if not n.startswith("_")))

    def _cap(self, target: Target) -> Target:
        if target.hops > MAX_HOPS:
            return Target(target.id, "unresolved", target.symbol, target.via, "too_deep")
        return target

    def resolve_expr(self, file_id: str, expr: str) -> Target:
        """Resolve a dotted expression (``models.Leaf``, ``eng.run_engine``, ``Base``) in a file's
        module namespace. Builtins map to ``ext:builtins``. Attributes of a class map to its
        member region when one exists; anything else past a def is ``attribute``."""
        first, *rest = expr.strip().split(".")
        acc = _Acc()
        cur, sub = self._lookup_acc(file_id, first)
        cur = _own(file_id, cur)
        acc.merge(sub)
        if not cur.resolved and cur.detail == "missing_name" and first in _BUILTINS:
            cur = Target(EXT_PREFIX + "builtins", "external", first)
        for i, part in enumerate(rest):
            if cur.kind == "external":
                cur = Target(cur.id, "external", f"{cur.symbol}.{part}" if cur.symbol else part, cur.via)
            elif cur.kind == "module":
                nxt = self._attr("", cur, part, acc)
                cur = Target(nxt.id, nxt.kind, nxt.symbol, cur.via + nxt.via, nxt.detail)
            elif cur.kind == "class" and self._has_node(cur.id, part):
                cur = Target(f"{cur.id}{SEP}{part}", self._member_kind(cur.id, part), "", cur.via)
            else:
                if cur.resolved:
                    cur = Target(cur.id, "unresolved", ".".join(rest[i:]), cur.via, "attribute")
                break
        return self._cap(cur)

    def _member(self, class_id: str, name: str) -> RegionInfo | None:
        ff = self._facts_of(parse(class_id).path)
        return ff.region(f"{class_id}{SEP}{name}") if ff is not None else None

    def _has_node(self, class_id: str, name: str) -> bool:
        return self._member(class_id, name) is not None

    def _member_kind(self, class_id: str, name: str) -> TargetKind:
        m = self._member(class_id, name)
        return "class" if m is not None and m.kind == "class" else "function"

    # -- files -----------------------------------------------------------------------------
    def resolve_file(self, file_id: str) -> FileResolution:
        ff = self._facts_of(file_id)
        if ff is None or not ff.python:
            return FileResolution(file_id)
        acc = _Acc()
        records: list[ImportRecord] = []
        unresolved = 0
        for region in ff.regions:
            for imp in region.facts.imports:
                rec = self._record(file_id, region, imp, acc)
                unresolved += (not rec.target.resolved) + sum(not t.resolved for _, _, t in rec.names)
                records.append(rec)
        bindings: dict[str, Target] = {}
        ns = self._namespace(file_id)
        names = set(ns.raw) if ns is not None else set()
        for star in ns.stars if ns is not None else ():
            names.update(self._exports_acc(self._module(file_id, star, acc), acc) or ())
        for name in sorted(names):
            target, sub = self._lookup_acc(file_id, name)
            acc.merge(sub)
            bindings[name] = self._cap(_own(file_id, target))
        exports = self._exports_acc(Target(file_id, "module"), acc)
        acc.deps.discard(file_id)
        return FileResolution(
            file_id=file_id,
            bindings=MappingProxyType(bindings),
            imports=tuple(records),
            edges=_edges(file_id, records),
            deps=frozenset(acc.deps),
            probes=frozenset(acc.probes),
            exports=exports,
            unresolved=unresolved,
        )

    def _record(self, file_id: str, region: RegionInfo, imp: ImportFact, acc: _Acc) -> ImportRecord:
        flags = set(imp.flags)
        if region.facts.syntax_error:
            flags.add("syntax_error")
        line = region.file_line(imp.line)
        scope = _scope_kind(region, imp)
        mod = self._module(file_id, imp, acc)
        if not imp.is_from:
            return ImportRecord(region.id, line, scope, imp.module, mod, flags=frozenset(flags))
        if "star" in imp.flags:
            star = self._exports_acc(mod, acc)
            return ImportRecord(region.id, line, scope, _written(imp), mod, star=star, flags=frozenset(flags))
        names = tuple((n, a, self._cap(self._attr(file_id, mod, n, acc))) for n, a in imp.names)
        return ImportRecord(region.id, line, scope, _written(imp), mod, names, flags=frozenset(flags))


def _edges(file_id: str, records: Sequence[ImportRecord]) -> tuple[Edge, ...]:
    lines: dict[str, set[int]] = {}
    for rec in records:
        dsts = []
        if rec.target.kind in ("module", "external"):
            dsts.append(rec.target.id)
        dsts += [t.id for _, _, t in rec.names if t.kind == "module"]
        for d in dsts:
            if d != file_id:
                lines.setdefault(d, set()).add(rec.line)
    return tuple(Edge(file_id, d, Rel.IMPORTS, "exact", tuple(sorted(lines[d]))) for d in sorted(lines))


# --------------------------------------------------------------------------------------------
# Whole-root helpers (cold build and invalidation)
# --------------------------------------------------------------------------------------------


def resolve_all(
    modmap: ModuleMap, facts: Mapping[str, FileFacts | None], order: Iterable[str] | None = None
) -> dict[str, FileResolution]:
    """Resolve every file in ``facts``; ``order`` only changes the work order, never the result."""
    resolver = Resolver(modmap, facts.get)
    files = list(order) if order is not None else sorted(facts)
    out = {f: resolver.resolve_file(f) for f in files}
    return {f: out[f] for f in sorted(out)}


def importers_index(resolutions: Mapping[str, FileResolution]) -> dict[str, tuple[str, ...]]:
    """``{module id: sorted importing file ids}`` from IMPORTS edges (``ext:`` targets included)."""
    idx: dict[str, set[str]] = {}
    for res in resolutions.values():
        for e in res.edges:
            idx.setdefault(e.dst, set()).add(e.src)
    return {k: tuple(sorted(v)) for k, v in sorted(idx.items())}


def affected_files(
    resolutions: Mapping[str, FileResolution],
    changed: Iterable[str] = (),
    added_or_removed: Iterable[str] = (),
) -> tuple[str, ...]:
    """Files to re-resolve after ``changed`` files got new facts and files were added or removed.

    A result depends on its own file, on every file in its ``deps`` (chains are recorded whole,
    so one reverse step suffices) and, for added or removed files, on any probed module stem the
    file can satisfy."""
    changed = set(changed)
    moved = set(added_or_removed)
    stems = {s for f in moved for s in stems_for_file(f)}
    touched = changed | moved
    hit = touched & set(resolutions)
    for fid, res in resolutions.items():
        if not res.deps.isdisjoint(touched) or (stems and not res.probes.isdisjoint(stems)):
            hit.add(fid)
    return tuple(sorted(hit))
