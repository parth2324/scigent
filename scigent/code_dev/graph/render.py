"""Model-facing text for the graph read tools (plan 04 section 3.7; build item GR3).

Pure functions from graph data to strings. No snapshot lookups, no ranking and no I/O: the read
tools (GR7) choose *what* to show; this module decides *how* it reads, and is the single authored
home of every message those tools emit (headers, ``scope:`` lines, cut footers, no-match and
renamed texts).

Owner decision Q12 applies: the graph is addressing only (containment and imports), so there are
no call edges, confidence labels or "unresolved call site" footers here.

Caps are enforced here, before the tool manifest's ``max_result_size_chars`` backstop, and always
at whole-line (whole-entry) granularity so a tree or body is never cut mid-row:

* bodies: ``max_lines`` lines, then a footer naming the remaining count and the child ids;
* trees and lists: ``Caps.page_entries`` (40) / ``Caps.find_results`` (20) entries per page with a
  ``+N more (page=k)`` footer;
* everything: :func:`finish` trims whole lines to ``Caps.max_chars``.

Ids are spelled relative to the caller's active directory through :class:`Speller`
(:func:`scigent.workspace.buffer.ids.render`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from scigent.code_dev.graph.model import Node
from scigent.workspace.buffer import ids
from scigent.workspace.buffer.ids import IdError, IdKind

__all__ = [
    "DEFAULT_CAPS",
    "Caps",
    "DirEntry",
    "FindHit",
    "RelHit",
    "Speller",
    "UNFLUSHED",
    "finish",
    "nearest",
    "render_body",
    "render_dir_tree",
    "render_find",
    "render_header",
    "render_hidden",
    "render_no_match",
    "render_not_openable",
    "render_outline",
    "render_partial",
    "render_rel",
    "render_renamed",
    "render_signature",
    "render_unparsed",
    "scope_line",
]

# ---------------------------------------------------------------------------------------------
# Every model-facing template lives here (one authored home).
# ---------------------------------------------------------------------------------------------

UNFLUSHED = "buffered, unflushed"
_SCOPE_ROOT = "scope: graph root {root}"
_SCOPE_DETACHED = "scope: this file only; outside graph root {root}"
_BODY_CUT = "… {n} more lines; open a child id or pass max_lines"
_CHILDREN = "children:"
_MORE_PAGE = "+{n} more (page={page})"
_MORE_PLAIN = "+{n} more"
_OUTPUT_CAPPED = "… output capped at {chars} chars ({n} more lines); narrow the id or use page"
_NO_MATCH = "no node with id {id}; nearest: {nearest}"
_NO_MATCH_NONE = "no node with id {id}; nothing similar in {scope}"
_RENAMED = "id {old} was renamed to {new}"
_RENAMED_GEN = "id {old} was renamed to {new} at gen {gen}"
_PARTIAL = "partial: building ({built}/{total} files)"
_REL_HEAD = "{rel} of {id}  (depth {depth}, {scope}, {n} {noun})"
_REL_EMPTY = "(none)"
_FIND_HEAD = 'matches for "{name}"  (kind {kind}, {n} {noun})'
_FIND_EMPTY = 'no node named "{name}" (kind {kind}); try a shorter name or contract_search'
_GLOBAL_BODY = "@global body:"
_DIR_HEAD = "{id}   dir   {scope}"
_PAGE_EMPTY = "page {page} is past the end ({n} {noun})"
_UNPARSED = "not cut into regions ({reason}); read it with contract_read"
_NOT_OPENABLE = "{id} is an external module (an import target only); it cannot be opened"
_HIDDEN = "+{n} {noun} hidden: outside your access scope"


@dataclass(frozen=True, slots=True)
class Caps:
    max_lines: int = 400  # code_open default body cap
    page_entries: int = 40  # code_rel / dir tree entries per page
    find_results: int = 20  # code_find results per page
    child_ids: int = 20  # child ids listed under a cut body
    outline_global_lines: int = 60  # a file outline inlines @global when it is this short
    max_chars: int = 20_000  # below the ~24k manifest backstop


DEFAULT_CAPS = Caps()


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


# ---------------------------------------------------------------------------------------------
# Id spelling and scope
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Speller:
    """Spells canonical ids for one caller (active directory) against one graph root."""

    active_dir: str
    root: str
    windows: bool | None = None

    def __call__(self, canon: str) -> str:
        try:
            return ids.render(canon, self.active_dir, self.root, windows=self.windows)
        except IdError:
            return canon  # never fail a render over spelling; the canonical id still resolves

    def root_label(self) -> str:
        """The graph root as seen from the active directory: ``.``, ``..``, ``../..`` or absolute."""
        label = self(ids.ROOT_DIR_ID)
        if label == ids.ROOT_DIR_ID:
            return "."
        return label.rstrip("/") or label


def scope_line(speller: Speller, *, detached: bool = False) -> str:
    """The ``scope:`` text every structural answer carries (plan 04 section 3.6)."""
    if detached:
        return _SCOPE_DETACHED.format(root=speller.root_label())
    return _SCOPE_ROOT.format(root=speller.root_label())


def _is_detached(node: Node) -> bool:
    if "detached" in node.flags:
        return True
    try:
        return ids.parse(node.id).is_absolute
    except IdError:
        return False


# ---------------------------------------------------------------------------------------------
# Whole-output cap
# ---------------------------------------------------------------------------------------------


def finish(lines: Iterable[str], caps: Caps = DEFAULT_CAPS) -> str:
    """Join ``lines``; above ``caps.max_chars`` keep whole lines and add a capped footer."""
    out: list[str] = []
    seq = list(lines)
    used = 0
    budget = caps.max_chars - 120  # room for the footer
    for i, line in enumerate(seq):
        cost = len(line) + 1
        if used + cost > budget and i > 0:
            out.append(_OUTPUT_CAPPED.format(chars=caps.max_chars, n=len(seq) - i))
            return "\n".join(out)
        out.append(line if cost <= caps.max_chars else line[:budget] + " …")
        used += cost
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
# code_open: header, body, outline, directory tree
# ---------------------------------------------------------------------------------------------


def render_header(node: Node, speller: Speller, *, state: str | None = None) -> str:
    """``<id>   <kind>   L<a>-L<b>   gen=<gen>   (<state>)   scope: …`` for one node."""
    parts = [speller(node.id), str(node.kind)]
    a, b = node.span
    if a > 0:
        parts.append(f"L{a}-L{b}")
    if node.gen:
        parts.append(f"gen={node.gen}")
    if state:
        parts.append(f"({state})")
    parts.append(scope_line(speller, detached=_is_detached(node)))
    return "   ".join(parts)


def _numbered(
    text: str, first_line: int, limit: int | None, numbers: Sequence[int] | None = None
) -> tuple[list[str], int]:
    """Number ``text`` with file lines; return (rows, lines not shown).

    ``numbers`` gives the file line of every text line (chunked regions such as ``@global`` own
    non-contiguous lines); it is used only when its length matches the text, else lines count up
    from ``first_line``."""
    src = text.splitlines()
    if numbers is not None and len(numbers) == text.count("\n") + 1 and text:
        src = text.split("\n")  # keep trailing blank lines: each one owns a numbered file line
    shown = src if limit is None else src[: max(limit, 0)]
    if numbers is None or len(numbers) != len(src):
        numbers = range(first_line, first_line + len(src))
    width = max(4, len(str(numbers[-1] if len(numbers) else first_line)))
    rows = [f"{numbers[i]:>{width}} | {line}" for i, line in enumerate(shown)]
    return rows, len(src) - len(shown)


def render_body(
    node: Node,
    text: str,
    speller: Speller,
    *,
    first_line: int | None = None,
    max_lines: int | None = None,
    child_ids: Sequence[str] = (),
    state: str | None = None,
    caps: Caps = DEFAULT_CAPS,
    line_numbers: Sequence[int] | None = None,
) -> str:
    """Header, signature, then ``text`` numbered with file lines; cut at ``max_lines`` with a footer.

    ``text`` is the node's exact text with original indentation; ``first_line`` defaults to the
    node's span start. ``line_numbers`` (one per text line) numbers a non-contiguous region. A cut
    body names the remaining line count and lists ``child_ids``.
    """
    limit = caps.max_lines if max_lines is None else max_lines
    start = first_line if first_line is not None else max(node.span[0], 1)
    lines = [render_header(node, speller, state=state)]
    if node.sig:
        lines.append(node.sig)
    rows, rest = _numbered(text, start, limit, line_numbers)
    lines.extend(rows)
    if rest > 0:
        lines.append(_BODY_CUT.format(n=rest))
        if child_ids:
            lines.append(_CHILDREN)
            lines.extend(_capped_list([speller(c) for c in child_ids], caps.child_ids))
    return finish(lines, caps)


def _capped_list(items: Sequence[str], cap: int, indent: str = "  ") -> list[str]:
    out = [indent + s for s in items[:cap]]
    if len(items) > cap:
        out.append(indent + _MORE_PLAIN.format(n=len(items) - cap))
    return out


def _symbol_suffix(canon: str) -> str:
    """``"::C::m"`` for ``pkg/m.py::C::m``; the whole id when it has no symbol part."""
    path, sep, rest = canon.partition(ids.SEP)
    return sep + rest if sep else canon


def _outline_depth(canon: str) -> int:
    try:
        node = ids.parse(canon)
    except IdError:
        return 0
    depth = max(len(node.region) - 1, 0) + len(node.nested)
    if node.kind is IdKind.SHELL:
        depth -= 1
    return max(depth, 0)


def render_outline(
    file_node: Node,
    children: Sequence[Node],
    speller: Speller,
    *,
    global_text: str | None = None,
    global_first_line: int = 1,
    state: str | None = None,
    caps: Caps = DEFAULT_CAPS,
    global_lines: Sequence[int] | None = None,
) -> str:
    """A file outline: one row per node (``::sym  L<a>-L<b>  sig  # doc1``) in the given order,
    then the ``@global`` body when it has at most ``caps.outline_global_lines`` lines
    (``global_lines``: the file line of each of its lines)."""
    lines = [render_header(file_node, speller, state=state)]
    for n in children:
        row = "  " * (_outline_depth(n.id) + 1) + _symbol_suffix(n.id)
        if n.span[0] > 0:
            row += f"   L{n.span[0]}-L{n.span[1]}"
        if n.sig:
            row += f"   {n.sig}"
        if n.doc1:
            row += f"   # {n.doc1}"
        lines.append(row)
    if global_text is not None and global_text.strip():
        n_lines = len(global_text.splitlines())
        if n_lines <= caps.outline_global_lines:
            lines.append(_GLOBAL_BODY)
            lines.extend(_numbered(global_text, global_first_line, None, global_lines)[0])
    return finish(lines, caps)


def render_signature(node: Node, speller: Speller, *, state: str | None = None) -> str:
    """``code_open(view="signature")``: the header, the signature and the first docstring line."""
    lines = [render_header(node, speller, state=state)]
    if node.sig:
        lines.append(node.sig)
    if node.doc1:
        lines.append(f"# {node.doc1}")
    return finish(lines)


def render_unparsed(node: Node, speller: Speller, reason: str, *, state: str | None = None) -> str:
    """A file the graph could not cut into regions (binary, too large, undecodable)."""
    return finish([render_header(node, speller, state=state), _UNPARSED.format(reason=reason)])


def render_not_openable(canon: str, speller: Speller) -> str:
    """An ``ext:`` id: an import target only."""
    return _NOT_OPENABLE.format(id=speller(canon))


def render_hidden(n: int) -> str:
    """Footer for related nodes left out because the caller may not read them."""
    return _HIDDEN.format(n=n, noun=_plural(n, "result", "results"))


@dataclass(frozen=True, slots=True)
class DirEntry:
    """One child of a directory: a subdirectory or file, with its top-level symbol ids."""

    id: str  # canonical
    symbols: tuple[str, ...] = ()  # canonical ids of top-level symbols (files only)


def render_dir_tree(
    dir_id: str,
    entries: Sequence[DirEntry],
    speller: Speller,
    *,
    page: int = 0,
    caps: Caps = DEFAULT_CAPS,
) -> str:
    """A depth-2 tree: the directory's entries, each file with its top-level symbols."""
    items = [
        _Item(_leaf_name(e.id), tuple(_Item(_symbol_suffix(s)) for s in e.symbols))
        for e in sorted(entries, key=lambda e: (not e.id.endswith("/"), _key(e.id)))
    ]
    head = _DIR_HEAD.format(id=speller(dir_id), scope=scope_line(speller))
    return finish([head, *_paged_tree(items, page, caps.page_entries)], caps)


def _leaf_name(canon: str) -> str:
    if canon.endswith("/"):
        return canon.rstrip("/").rpartition("/")[2] + "/"
    return canon.rpartition("/")[2]


# ---------------------------------------------------------------------------------------------
# Trees with entry-counted pages
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Item:
    label: str
    children: tuple[_Item, ...] = ()

    @property
    def size(self) -> int:
        return 1 + sum(c.size for c in self.children)


def _take(item: _Item, budget: int) -> _Item:
    """``item`` with descendants trimmed (depth-first) so its size is at most ``budget``."""
    kept: list[_Item] = []
    left = budget - 1
    for child in item.children:
        if left <= 0:
            break
        piece = _take(child, left)
        kept.append(piece)
        left -= piece.size
    return _Item(item.label, tuple(kept))


def _paged_tree(items: Sequence[_Item], page: int, per_page: int) -> list[str]:
    """Render one page of top-level items, counting every row as an entry; ``+N more`` footer.

    Pages break between top-level items; a single item larger than a page is trimmed to the page.
    """
    total = sum(i.size for i in items)
    if not items:
        return [_REL_EMPTY]
    pages: list[list[_Item]] = [[]]
    used = 0
    for it in items:
        if pages[-1] and used + it.size > per_page:
            pages.append([])
            used = 0
        piece = it if it.size <= per_page else _take(it, per_page)
        pages[-1].append(piece)
        used += piece.size
    if page < 0 or page >= len(pages):
        return [_PAGE_EMPTY.format(page=page, n=total, noun=_plural(total, "entry", "entries"))]
    lines = _tree_lines(pages[page], "")
    shown_through = sum(i.size for p in pages[: page + 1] for i in p)
    remaining = total - shown_through
    if page + 1 < len(pages) and remaining > 0:
        lines.append(_MORE_PAGE.format(n=remaining, page=page + 1))
    elif remaining > 0:  # trimmed descendants on the last page
        lines.append(_MORE_PLAIN.format(n=remaining))
    return lines


def _tree_lines(items: Sequence[_Item], prefix: str) -> list[str]:
    out: list[str] = []
    for i, it in enumerate(items):
        last = i == len(items) - 1
        out.append(prefix + ("└─ " if last else "├─ ") + it.label)
        if it.children:
            out.extend(_tree_lines(it.children, prefix + ("   " if last else "│  ")))
    return out


def _key(canon: str) -> str:
    try:
        return ids.id_key(canon)
    except IdError:
        return canon


# ---------------------------------------------------------------------------------------------
# code_rel
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RelHit:
    """One related node. ``lines`` are file lines of the site (import line); ``children`` hold the
    next hop when depth > 1 (already filtered by the tool)."""

    id: str  # canonical (or ext:...)
    lines: tuple[int, ...] = ()
    note: str = ""
    children: tuple[RelHit, ...] = field(default=())


def _hit_label(hit: RelHit, text: str) -> str:
    label = text
    if hit.note:
        label += f"  [{hit.note}]"
    if hit.lines:
        label += "  " + ",".join(f"L{n}" for n in hit.lines)
    return label


def _hit_item(hit: RelHit, speller: Speller) -> _Item:
    kids = tuple(_hit_item(c, speller) for c in sorted(hit.children, key=lambda h: _key(h.id)))
    return _Item(_hit_label(hit, speller(hit.id)), kids)


def render_rel(
    rel: str,
    target_id: str,
    hits: Sequence[RelHit],
    speller: Speller,
    *,
    depth: int = 1,
    page: int = 0,
    detached: bool = False,
    caps: Caps = DEFAULT_CAPS,
) -> str:
    """A ``code_rel`` answer: header with ``scope:``, then hits grouped by file, sorted by id.

    Symbol hits under one file share a file row and show as ``::Sym``; file, directory and
    ``ext:`` hits are rows of their own. Paged at ``caps.page_entries`` rows.
    """
    groups: dict[str, list[RelHit]] = {}
    singles: dict[str, RelHit] = {}
    for h in hits:
        path, sep, _ = h.id.partition(ids.SEP)
        if sep and not h.id.startswith(ids.EXT_PREFIX):
            groups.setdefault(path, []).append(h)
        else:
            singles[h.id] = h
    items: list[tuple[str, _Item]] = []
    for path, members in groups.items():
        kids = []
        for h in sorted(members, key=lambda h: _key(h.id)):
            inner = tuple(_hit_item(c, speller) for c in sorted(h.children, key=lambda c: _key(c.id)))
            kids.append(_Item(_hit_label(h, _symbol_suffix(h.id)), inner))
        own = singles.pop(path, None)  # a file hit and symbol hits in it share one row
        label = _hit_label(own, speller(path)) if own is not None else speller(path)
        own_kids = tuple(_hit_item(c, speller) for c in own.children) if own is not None else ()
        items.append((_key(path), _Item(label, own_kids + tuple(kids))))
    for h in singles.values():
        items.append((_key(h.id), _hit_item(h, speller)))
    items.sort(key=lambda kv: (kv[0].startswith(ids.EXT_PREFIX), kv[0]))
    n = len(hits)
    head = _REL_HEAD.format(
        rel=rel,
        id=speller(target_id),
        depth=depth,
        scope=scope_line(speller, detached=detached),
        n=n,
        noun=_plural(n, "result", "results"),
    )
    return finish([head, *_paged_tree([it for _, it in items], page, caps.page_entries)], caps)


# ---------------------------------------------------------------------------------------------
# code_find
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FindHit:
    id: str  # canonical
    kind: str
    sig: str = ""


def render_find(
    name: str,
    hits: Sequence[FindHit],
    speller: Speller,
    *,
    kind: str = "any",
    page: int = 0,
    caps: Caps = DEFAULT_CAPS,
) -> str:
    """``code_find`` results in the order given (the tool ranks), ``caps.find_results`` per page."""
    if not hits:
        return _FIND_EMPTY.format(name=name, kind=kind)
    n = len(hits)
    noun = _plural(n, "result", "results")
    lines = [_FIND_HEAD.format(name=name, kind=kind, n=n, noun=noun) + "   " + scope_line(speller)]
    per = caps.find_results
    start = page * per
    if page < 0 or start >= n:
        lines.append(_PAGE_EMPTY.format(page=page, n=n, noun=noun))
        return finish(lines, caps)
    for h in hits[start : start + per]:
        row = f"  {speller(h.id)}   {h.kind}"
        if h.sig:
            row += f"   {h.sig}"
        lines.append(row)
    rest = n - (start + per)
    if rest > 0:
        lines.append(_MORE_PAGE.format(n=rest, page=page + 1))
    return finish(lines, caps)


# ---------------------------------------------------------------------------------------------
# Messages: no match, renamed, partial build
# ---------------------------------------------------------------------------------------------


def _lcp(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _edit_distance(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def nearest(target: str, candidates: Iterable[str], limit: int = 5) -> list[str]:
    """Up to ``limit`` candidate ids closest to ``target``: longest common prefix first, then edit
    distance, then the id itself (deterministic). Compared on :func:`ids.id_key` when parseable."""
    tkey = _key(target)
    scored = [(_lcp(tkey, _key(c)), c) for c in set(candidates)]
    if not scored or limit <= 0:
        return []
    scored.sort(key=lambda s: -s[0])
    cutoff = scored[min(limit, len(scored)) - 1][0]
    pool = [(-lcp, _edit_distance(tkey, _key(c)), c) for lcp, c in scored if lcp >= cutoff]
    pool.sort()
    return [c for _, _, c in pool[:limit]]


def render_no_match(
    raw: str, candidates: Iterable[str], speller: Speller, *, canon: str | None = None, limit: int = 5
) -> str:
    """``no node with id X; nearest: …`` (spelled for the caller). ``raw`` is shown as the model
    wrote it; ``canon`` (its canonical form, when it parsed) drives the similarity ranking."""
    near = nearest(canon if canon is not None else raw, candidates, limit)
    if not near:
        return _NO_MATCH_NONE.format(id=raw, scope=scope_line(speller))
    return _NO_MATCH.format(id=raw, nearest=", ".join(speller(c) for c in near))


def render_renamed(old: str, new: str, speller: Speller, *, gen: str | None = None) -> str:
    """``id X was renamed to Y [at gen G]`` from the alias table."""
    if gen:
        return _RENAMED_GEN.format(old=speller(old), new=speller(new), gen=gen)
    return _RENAMED.format(old=speller(old), new=speller(new))


def render_partial(built: int, total: int) -> str:
    """Marker line for answers served while a cold build is still running."""
    return _PARTIAL.format(built=built, total=total)
