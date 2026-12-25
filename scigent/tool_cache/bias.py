"""Keep-priority biases for the tool-result stubbers (epic k).

A stubber decides WHERE to cut. This module answers a different question — of the units those cuts
produce, **which are worth keeping as the model's first exposure**. Cut-unit boundaries are untouched,
but different survivors can split or merge contiguous elided runs, so profiles may change the number
of holes, rendered markers, and persisted node rows. Nothing extra is emitted to the model (a hole still
renders as a bare ``<key ~Nchars>``).

**A bias is a signal, not a constraint.** :func:`keep_order` returns a *preference order*; a stubber is
free to depart from it to honour its own invariants (byte-exact tiling, a strict sub-span for every
hole, at least one hole for an over-budget node, a skeleton that stays coherent). When a stubber is
edited it should try to follow the order — it is not required to, and nothing here enforces it.

**Biases compose first-to-last, and abstention is a first-class move.** Callers pass a *list* of
biases. For any pair of units the first bias that has an opinion about *both* decides; a bias that
returns ``None`` for a unit is skipped for comparisons involving it, and a bias that returns ``None``
for every unit (because the content is not its kind) drops out entirely. This makes an inconsistent
list well-defined rather than an error: an earlier bias simply wins over a later one that disagrees.

**Ties resolve to the lower raw index** — the unit that appeared first in the original text. Cheap,
deterministic, and a genuinely cold path: it only matters when every supplied bias abstained or tied.

**Cost.** Each bias is handed the whole text and all units *once* and returns one rank per unit, so a
bias is naturally O(n) — there is no per-unit callback to accidentally rescan from. The ordering itself
is a comparison sort over UNITS (not characters), which is the unavoidable cost of ranking.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Sequence
from functools import cmp_to_key
from typing import NamedTuple, TypeAlias


class Unit(NamedTuple):
    """One cut unit: a span the stubber could keep or elide, plus its place in raw order.

    ``index`` is the unit's position in the stubber's own sequence (0-based, raw order) and is the
    final tie-break. ``start``/``end`` are absolute offsets into the text the stubber is cutting.
    """

    index: int
    start: int
    end: int

    @property
    def size(self) -> int:
        return self.end - self.start


#: A rank per unit. Lower sorts earlier (= keep sooner). ``None`` means **abstain**: this bias has no
#: opinion about that unit and is skipped for any comparison involving it.
Rank: TypeAlias = "int | float | None"

#: A bias sees the text and every unit exactly once, and returns one :data:`Rank` per unit, in the
#: same order. Being batch (not per-unit) is what keeps a bias O(n) by construction.
Bias: TypeAlias = Callable[[str, Sequence[Unit]], Sequence[Rank]]


def keep_order(text: str, units: Sequence[Unit], biases: Sequence[Bias]) -> list[int]:
    """Unit indices in keep-preference order — most worth keeping first.

    Biases are consulted first-to-last. For a pair of units the first bias that ranks *both*
    differently decides; abstentions (``None``) are skipped, and a bias that abstains everywhere has no
    effect. Remaining ties go to the lower raw index, so the result is total and deterministic.

    Returns positions into ``units`` (not ``Unit.index``), so a caller can index straight back.
    """
    if not units:
        return []
    columns: list[Sequence[Rank]] = []
    for bias in biases:
        col = bias(text, units)
        if len(col) != len(units):  # a misbehaving bias must not silently mis-rank
            raise ValueError(
                f"bias {getattr(bias, '__name__', bias)!r} returned {len(col)} ranks for {len(units)} units"
            )
        if any(r is not None for r in col):  # a wholly-abstaining bias drops out
            columns.append(col)

    def compare(i: int, j: int) -> int:
        for col in columns:
            a, b = col[i], col[j]
            if a is None or b is None:
                continue  # skip: this bias has no opinion about one of them
            if a != b:
                return -1 if a < b else 1
        return units[i].index - units[j].index  # cold path: raw order

    return sorted(range(len(units)), key=cmp_to_key(compare))


def render_cost(units: Sequence[Unit], keep: set[int], *, marker_cost: int, glue: int = 0) -> int:
    """What the level renders at: kept units' own bytes, plus ONE marker per contiguous elided run.

    Units inside a single elided run are hidden together, so a run costs one marker regardless of how
    many units it spans. ``glue`` is charged once per emitted unit boundary (separators, whitespace)
    when a caller wants it counted; stubbers with their own frame accounting can leave it at 0.
    """
    order = sorted(range(len(units)), key=lambda i: units[i].start)
    total = emitted = 0
    in_run = False
    for i in order:
        if i in keep:
            total += units[i].size
            emitted += 1
            in_run = False
        elif not in_run:
            total += marker_cost
            emitted += 1
            in_run = True
    return total + glue * max(0, emitted - 1)


def seed_index(text: str, units: Sequence[Unit], biases: Sequence[Bias]) -> int:
    """The single most-preferred unit index — the seed a contiguous window grows from. O(n) in units.

    Each bias is a BATCH function, so its whole rank column is computed once (``len(biases)`` passes,
    a small constant) and the winner is a single lexicographic argmin over those columns. No sorting and
    no pairwise comparator, which is what makes this linear.

    Abstention is treated as "this bias does not prefer you" (ranked after every concrete rank) rather
    than as :func:`keep_order`'s pairwise skip. The two cannot coincide: picking ONE winner needs a total
    order, and a comparator that skips abstained pairs is not transitive enough to give one. A bias that
    abstains for every unit therefore drops out entirely, which matches ``keep_order``'s behaviour; the
    difference only shows when a bias abstains for SOME units, where here it demotes them.

    Ties fall to the lower raw index — the same final tie-break :func:`keep_order` uses.
    """
    if not units:
        raise ValueError("seed_index requires at least one unit")
    columns: list[list[Rank]] = []
    for bias in biases:
        column = bias(text, units)
        if len(column) != len(units):
            raise ValueError(
                f"bias {getattr(bias, '__name__', bias)!r} returned {len(column)} ranks for {len(units)} units"
            )
        if any(rank is not None for rank in column):
            columns.append(column)
    best = 0
    best_key: tuple | None = None
    for i in range(len(units)):
        # None -> (1, 0) sorts after every concrete rank -> (0, rank); the pair keeps the comparison
        # total without inventing a sentinel value that could collide with a real rank.
        key = tuple((1, 0) if column[i] is None else (0, column[i]) for column in columns) + (i,)
        if best_key is None or key < best_key:
            best, best_key = i, key
    return best


def grow_window(units: Sequence[Unit], seed: int, *, fits: Callable[[int, int], bool]) -> tuple[int, int]:
    """Grow a CONTIGUOUS window outward from ``seed`` while ``fits(lo, hi)`` holds. O(n) in units.

    Each step extends the window by exactly one unit, trying the cheaper side first, and stops as soon
    as neither side fits. Because the kept set stays contiguous, a caller can price a candidate in O(1)
    — everything hidden is the single run before ``lo`` plus the single run after ``hi`` — which is what
    turns selection from quadratic into linear. It also renders as at most TWO holes rather than a
    scatter of markers, so the reader sees one elision on each side of a coherent window.

    ``fits(seed, seed)`` is NOT required to hold: a caller whose seed alone busts the budget gets the
    degenerate ``(seed, seed)`` window back and decides for itself whether to keep or elide it.
    """
    lo = hi = seed
    last = len(units) - 1
    while lo > 0 or hi < last:
        candidates = []
        if lo > 0:
            candidates.append((units[lo - 1].size, lo - 1, hi))
        if hi < last:
            candidates.append((units[hi + 1].size, lo, hi + 1))
        candidates.sort()  # at most 2 entries — cheaper side first
        for _size, new_lo, new_hi in candidates:
            if fits(new_lo, new_hi):
                lo, hi = new_lo, new_hi
                break
        else:
            break
    return lo, hi


def select_keep(
    text: str,
    units: Sequence[Unit],
    biases: Sequence[Bias],
    *,
    budget: int,
    marker_cost: int,
    glue: int = 0,
    at_least_one: bool = True,
    cost_fn: Callable[[set[int]], int] | None = None,
) -> set[int]:
    """Greedily keep units down the bias order while the level still renders within ``budget``.

    A unit that does not fit is skipped rather than ending the walk, so a cheap high-priority unit
    later in the order is still picked up. ``at_least_one`` keeps the single most-preferred unit even
    when nothing fits, so a stubber never has to render a skeleton with no content at all — that is a
    floor, not budget enforcement, and the caller remains free to override it.

    ``cost_fn`` lets a stubber price a candidate keep-set EXACTLY instead of using :func:`render_cost`.
    That matters: the default prices unit spans only, so a stubber whose emission also carries frame
    and separator text (braces, ``", "``, root tags) would under-count and drift over budget — 40 kept
    members carry ~80 chars of separators the default never sees.
    """
    price = cost_fn if cost_fn is not None else (lambda k: render_cost(units, k, marker_cost=marker_cost, glue=glue))
    keep: set[int] = set()
    for i in keep_order(text, units, biases):
        cand = keep | {i}
        if price(cand) <= budget:
            keep = cand
    if at_least_one and not keep and units:
        keep = {keep_order(text, units, biases)[0]}
    return keep


# --------------------------------------------------------------------------------------------------
# biases
# --------------------------------------------------------------------------------------------------
#: Cost differences narrower than a marker are noise, not signal — see :func:`cheapest_first`.
COST_BUCKET = 24


def cheapest_first(text: str, units: Sequence[Unit]) -> list[Rank]:
    """Prefer the units that cost least, in buckets — the general-purpose bias.

    At a fixed budget the number of units you can afford is set by cost per unit, so spending on cheap
    units buys strictly more of them: more items seen, more distinct values seen, and far more of the
    sequence covered than a positional rule, which clusters at the ends and leaves the middle unseen.

    **Ranks by cost BUCKET, not exact size**, because exact size is often correlated with position and
    that turns this bias into an accidental prefix rule. In ``{"k0": 0, … "k199": 199}`` every member is
    interchangeable, yet ``"k0": 0`` is 9 chars and ``"k199": 199`` is 12 — ranking exactly would keep a
    run of low-numbered keys and never show the end of the sequence. Bucketing at
    :data:`COST_BUCKET` (one marker's worth) makes differences that small tie, so a following bias —
    typically :func:`edges_first` — decides among them on merit instead.

    Sound wherever units are **interchangeable in role** — records, table rows, list items, sibling
    elements. It is the wrong proxy where units differ in role (see :func:`connector_first`).
    """
    return [u.size // COST_BUCKET for u in units]


def largest_first(text: str, units: Sequence[Unit]) -> list[Rank]:
    """Prefer the biggest units — fewest units seen, but each in full. Provided for symmetry and for
    callers that want depth over breadth; measured worse than :func:`cheapest_first` on every
    first-exposure metric tried."""
    return [-u.size for u in units]


def leading_first(text: str, units: Sequence[Unit]) -> list[Rank]:
    """Prefer earlier units. Defensible for prose, where an opening states the subject."""
    return [u.index for u in units]


def edges_first(text: str, units: Sequence[Unit]) -> list[Rank]:
    """Prefer units at either end, working inwards — today's head/tail instinct, expressed as a bias
    so it can be composed or replaced rather than hard-coded into a walk."""
    n = len(units)
    return [min(u.index, n - 1 - u.index) for u in units]


_IDENT = re.compile(r"[A-Za-z_]\w*")
_TOP_DEF = re.compile(r"(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")


def connector_first(text: str, units: Sequence[Unit]) -> list[Rank]:
    """Prefer bodies that call the most *other* top-level definitions in this module, per character.

    Where units differ in role, cost says nothing about value: an orchestrator and a one-line helper
    are both "a body", and the small one is not the informative one. A body that calls several local
    functions reveals the module's wiring — the names, and how they fit together — for very few chars,
    which is exactly what a first exposure should buy.

    **Abstains wholesale** (all ``None``) when the text has no top-level definitions, so this bias can
    sit in a shared profile list and simply drop out for non-code content.

    O(n): one scan for definition names, one scan for call sites. Each hit is credited to its unit by
    binary search over unit starts, so no unit is ever rescanned.
    """
    names: set[str] = set()
    for line_match in re.finditer(r"^(?:async\s+def|def|class)\s+[A-Za-z_]\w*", text, re.M):
        m = _TOP_DEF.match(line_match.group(0))
        if m:
            names.add(m.group(1))
    if not names:
        return [None] * len(units)

    order = sorted(range(len(units)), key=lambda i: units[i].start)
    starts = [units[i].start for i in order]
    edges: list[set[str]] = [set() for _ in units]
    for m in _IDENT.finditer(text):
        token = m.group(0)
        if token not in names:
            continue
        end = m.end()
        if end >= len(text) or text[end] != "(":
            continue  # only call sites, not mentions
        pos = bisect_right(starts, m.start()) - 1
        if pos < 0:
            continue
        idx = order[pos]
        if units[idx].start <= m.start() < units[idx].end:
            edges[idx].add(token)

    if not any(edges):
        return [None] * len(units)  # code, but nothing calls anything local: no opinion to offer
    # negative so that more-wiring-per-char sorts earlier
    return [-(len(edges[i]) / max(1, units[i].size)) for i in range(len(units))]


_OPAQUE_TAGS = ("script", "style", "noscript", "svg", "iframe", "template")


def demote_opaque(text: str, units: Sequence[Unit]) -> list[Rank]:
    """Push opaque markup subtrees (``<script>``, ``<style>``, …) to the back of the order.

    Optional polish rather than a requirement: opaque subtrees are usually large, so
    :func:`cheapest_first` already avoids them. This matters only for a *small* script or style block,
    where cost alone would happily keep something the reader cannot use.

    Abstains WHOLESALE — every rank ``None`` — when no unit opens with a recognised opaque tag, so on
    non-markup content the bias drops out entirely. But once it has found even one opaque unit it must
    rank ALL of them, opaque as 1 and the rest as 0. Returning ``None`` for the non-opaque units instead
    made the bias a silent no-op: :func:`keep_order`'s comparator skips any pair where either side
    abstains, so every opaque-vs-non-opaque comparison was skipped and the order never changed — including
    in the small-script case this exists for. Abstention means "no opinion about this unit", which is not
    the same as "this unit is fine", and only the first reading is safe to express as ``None``.
    """
    opaque = [text[u.start : u.start + 12].lower().startswith(tuple("<" + t for t in _OPAQUE_TAGS)) for u in units]
    if not any(opaque):
        return [None] * len(units)  # not markup (or nothing opaque here) — drop out entirely
    return [1 if is_opaque else 0 for is_opaque in opaque]


#: Suggested bias lists per cut unit. Six of the seven cut units are served by the same cost-ordered
#: rule; ``code`` is the one place a domain signal is needed, and it leads with ``connector_first`` so
#: that bias wins where it has an opinion and cost decides the rest.
PROFILES: dict[str, tuple[Bias, ...]] = {
    # A cutter's own signals LEAD; ``edges_first`` is the trailing default every profile carries.
    #
    # Seeing where a sequence starts and ends is worth having, and as a trailing tie-break it is nearly
    # free: it lifts "last unit visible" from 37% to 57% for 2pp of coverage. Leading with it instead
    # COSTS the exposure it is meant to buy — 32.8% of units kept versus 44.6%, coverage 43% versus
    # 67% — because the ends can be expensive and eat the budget before anything else is seen.
    # Measured over 3,000 containers.
    "code": (connector_first, cheapest_first, edges_first),
    # An ARRAY's elements are interchangeable — "one of the things this result contains" — so cost is a
    # fair proxy and buys breadth.
    "container": (cheapest_first, edges_first),
    # An OBJECT's members are NOT interchangeable: the author chose the field order, and the field that
    # explains the result is usually the LONGEST one. Cost-ordering hides exactly that. Observed live:
    # `depmap_search` puts a `summary` first carrying the diagnostic for a data-integrity fault, and
    # cheapest-first elided it while keeping every cheap scalar — the note vanished at precisely the
    # failure it exists to report. Position leads here; cost only breaks ties.
    "object": (leading_first, cheapest_first, edges_first),
    "markup": (demote_opaque, cheapest_first, edges_first),
    "list": (cheapest_first, edges_first),
    "table": (cheapest_first, edges_first),
    "markdown": (leading_first, edges_first),
    "prose": (edges_first,),
}
