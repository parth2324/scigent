"""Shared contract for the tool-result stubbers (epic k / k2, SOFT-1719).

A *stubber* is a pure, per-kind **decomposition primitive**. Given a tool result, the kind's
``split`` cuts it into **one level**: an ordered tuple of *parts* that **tile the text contiguously**
— each part is either a literal ``str`` or a :class:`Hole` (elided child content). Because the parts
tile the input, concatenating them reproduces it **byte-exact** (losslessness is automatic):

    untile(split(text, budget=...)) == text

That's the whole job. A stubber does **no** hashing, addressing, storage, recursion, or policy — the
cache layer (k3/k4) is the driver: it mints each :class:`Hole`'s node key, renders it (peek + hash),
recurses, and owns the stubbing policy (head/tail counts, the over-stubbing threshold) + exponential
easing by depth. A stubber just answers "one level, please", parameterised by a ``budget`` the driver
passes (the keep-inline / head-tail size at this depth).

A **leaf** is a single literal part (nothing worth eliding / the whole text fit the budget); its full
content is the text itself. The registry mirrors the ``compute_class`` string-dispatch pattern: a
stubber is keyed by its ``kind`` (one of :func:`~scigent.tool_cache.segment.segment`'s region kinds).
"""

from __future__ import annotations

from typing import ClassVar, NamedTuple, Protocol, runtime_checkable


class Hole(NamedTuple):
    """An elided child span. ``content`` is an exact substring of the parent text, self-contained so
    the driver can hash it (the node key), render it (peek + ``<hash>``), and re-``split`` it."""

    content: str


# A part is a literal chunk of text (kept verbatim) or a Hole (elided child content). A node's parts
# tile its text: ``"".join(literal | hole.content) == text``.
Part = str | Hole


def untile(parts: tuple[Part, ...]) -> str:
    """Concatenate parts back into the original text (literals verbatim, holes by their content).
    The losslessness invariant every ``split`` must satisfy: ``untile(split(t)) == t``."""
    return "".join(p.content if isinstance(p, Hole) else p for p in parts)


def is_leaf(parts: tuple[Part, ...]) -> bool:
    """A node is a leaf iff it has no holes — there is nothing further to drill into."""
    return not any(isinstance(p, Hole) for p in parts)


# A hole retained by the all-literal guard must hide more than the ``<hash ~Nchars>`` marker that
# replaces it renders at (~25 chars) by a real margin, matching the driver's 1.5x ``_PRUNE_FACTOR``
# economics and the <40-char "tiny hole" diagnostic used throughout the k-epic measurements.
_GUARD_MIN_HOLE = 40


def prune_unworthy_holes(parts: tuple[Part, ...]) -> tuple[Part, ...]:
    """Inline any ``Hole`` that is SMALLER than its largest adjacent literal (SOFT-2139).

    A hole "much smaller than the surrounding text" isn't worth a ``<hash>`` stub: the region's
    visible skeleton is dominated by the literal beside it, and drilling it barely shrinks anything.
    A hole at least as large as its neighbours is KEPT, so genuine bulk still elides (a function body
    bigger than its header line; a big JSON value beside small structural glue) — size reduction is
    preserved. This is deliberately RELATIVE, not an absolute ``len(hole) >= budget`` floor: an
    absolute floor re-inlines large-but-sub-budget bodies and defeats reduction, whereas this only
    inlines holes the surrounding text already dwarfs.

    Lossless: ``Hole.content`` is the exact elided substring, so folding it back into an adjacent
    literal preserves ``untile(...) == text``. A hole with no literal neighbour (edge, or a would-be
    adjacent hole) is kept — there is no larger surrounding text for it to lose to. Applied once by
    the driver (:func:`~scigent.tool_cache.stub.split_regions`); not required to be idempotent.

    NEVER prunes a level to all-literal while a hole worth its marker exists: a stubber only emits
    holes for over-budget content (``split`` leafs sub-budget text first), so pruning EVERY hole
    stores the whole over-budget text as an undrillable terminal leaf — the R2-m4 under-stub, reached
    here as a FOURTH independent route. The relative rule degrades exactly as budgets grow: at budget
    25k a ``[LIT 12k, HOLE 3k, LIT 10k]`` cut pruned to one 25k literal. When pruning would empty the
    level, the LARGEST hole is retained instead — but only if it clears
    :data:`_GUARD_MIN_HOLE`; a level whose holes are all marker-noise (a module of one-line bodies,
    each smaller than the ``<hash>`` that would replace it) still collapses to the leaf, which serves
    fewer chars than the markers would. Measured on 2,205 real results: over-budget leaves 145 → 53
    (beyond the driver's 2x slack: 21 → 6), dims unchanged-or-better. Mirrors the guard
    ``driver._flatten_dominant`` applies at its own splice point.
    """
    n = len(parts)
    keep = [True] * n
    for i, p in enumerate(parts):
        if not isinstance(p, Hole):
            continue
        prev_len = len(parts[i - 1]) if i > 0 and isinstance(parts[i - 1], str) else 0
        next_len = len(parts[i + 1]) if i + 1 < n and isinstance(parts[i + 1], str) else 0
        if len(p.content) < max(prev_len, next_len):
            keep[i] = False  # surrounding literal dwarfs it → inline, not worth a stub
    hole_idx = [i for i, p in enumerate(parts) if isinstance(p, Hole)]
    if hole_idx and not any(keep[i] for i in hole_idx):
        # Pruning would leave NO hole for over-budget text. Retain the largest one — unless even the
        # largest is marker-noise, in which case the leaf genuinely serves fewer chars than the stubs.
        biggest = max(hole_idx, key=lambda i: len(parts[i].content))
        if len(parts[biggest].content) >= _GUARD_MIN_HOLE:
            keep[biggest] = True
    out: list[Part] = []
    buf: list[str] = []  # run of adjacent literal text (incl. any demoted holes)
    for i, p in enumerate(parts):
        if isinstance(p, Hole) and keep[i]:
            if buf:
                out.append("".join(buf))
                buf = []
            out.append(p)
        else:
            buf.append(p.content if isinstance(p, Hole) else p)
    if buf:
        out.append("".join(buf))
    return tuple(out)


def hole_contents(parts: tuple[Part, ...]) -> tuple[str, ...]:
    """The elided child contents, in order — what the driver hashes and recurses on."""
    return tuple(p.content for p in parts if isinstance(p, Hole))


@runtime_checkable
class Stubber(Protocol):
    """Pure, stateless, per-kind level-splitter. Implementations live in
    :mod:`scigent.tool_cache.stubbers` and register via :func:`register_stubber`."""

    kind: ClassVar[str]

    def split(self, text: str, *, budget: int, fmt: str = "") -> tuple[Part, ...]:
        """Cut ``text`` into one level of contiguous, tiling parts (literals + holes).

        ``fmt`` is the dialect hint from ``segment`` (``json`` / ``python`` / ``markup`` / ``""``) — a
        stubber may use it to skip re-detecting its format, or ignore it. It's optional and advisory.

        - **Lossless:** ``untile(split(text, budget)) == text`` (byte-exact — parts are exact
          substrings of ``text`` that tile it with no gaps/overlaps).
        - **Leaf:** return ``(text,)`` (a single literal) when ``len(text) <= budget`` or there is
          nothing worth eliding.
        - **Termination:** no ``Hole.content`` may equal the whole ``text`` (else the driver would
          recurse forever); a hole is always a strict sub-span.
        - ``budget`` (driver-set, eased by depth) bounds how much stays literal before eliding.
        - Pure / deterministic (no clock, no randomness). Must not raise for inputs of its kind —
          degrade to a leaf.
        """
        ...


# --- registry (compute_class-style string dispatch) --------------------------------------------
_REGISTRY: dict[str, Stubber] = {}


def register_stubber(stubber: Stubber) -> Stubber:
    """Register (or replace) the stubber for ``stubber.kind``; returns it for one-line use on a
    module-level singleton instance."""
    _REGISTRY[stubber.kind] = stubber
    return stubber


def get_stubber(kind: str) -> Stubber:
    """Look up the stubber for ``kind`` (one of ``segment``'s region kinds)."""
    try:
        return _REGISTRY[kind]
    except KeyError:
        raise KeyError(
            f"no stubber registered for kind={kind!r}; registered kinds: "
            f"{sorted(_REGISTRY)} (did scigent.tool_cache.stubbers fail to import?)"
        ) from None


def registered_kinds() -> tuple[str, ...]:
    """All currently-registered stubber kinds, sorted (introspection / tests)."""
    return tuple(sorted(_REGISTRY))


# --- shared text util (used by the driver's peek rendering; generic) ---------------------------
def bound_text(text: str, limit: int) -> str:
    """Collapse ``text`` to one line and truncate to ``limit`` chars, appending ``…`` when cut.
    Newlines collapse to spaces so a preview is a single line."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    if limit <= 1:
        return "…"
    return flat[: limit - 1].rstrip() + "…"
