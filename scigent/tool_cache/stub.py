"""Split a tool result one level, with :func:`~scigent.tool_cache.segment.segment` as the sole kind
authority (epic k / k2, SOFT-1719).

There is no separate ``classify`` step anymore. ``segment`` already tiles a blob into typed
:class:`~scigent.tool_cache.segment.Region` s (``general`` / ``structured`` / ``code``) and, in the same
pass, *migrates* each region to its dialect (``fmt``: ``json`` / ``python`` / ``markup``). So
:func:`split` just runs ``segment`` and dispatches:

- **one region** spanning the whole blob (the common case — a homogeneous result, or a hole's content
  during recursion) → hand it to that kind's stubber, passing the migrated ``fmt`` so the stubber
  doesn't re-sniff the dialect;
- **multiple regions** (a mixed blob) → keep small ``general`` glue literal and elide each island (and
  any over-budget glue) into a :class:`Hole`; the driver re-``segment`` s each hole, so cross-regime
  content (code inside a JSON string, JSON inside a docstring) surfaces on drill.

The cache driver (k3/k4) calls :func:`split` on the full result, then recurses on each hole's content.
Hashing, storage, the stubbing policy, and easing all live in the driver; this module is pure functions
— and, because ``segment`` is parser-free, so is this routing path (no ``json.loads`` / ``ast``).
"""

from __future__ import annotations

# Import the built-in stubbers for their registration side effects (compute_class-style dispatch).
from scigent.tool_cache import stubbers as _stubbers  # noqa: F401  (registration side effect)
from scigent.tool_cache._base import Part, get_stubber, prune_unworthy_holes
from scigent.tool_cache.segment import Region, segment

# Tools whose output is source code even when it doesn't parse cleanly (a diff, a partial body, a
# syntax-erroring file under edit). This nudges only the ROOT result — segment has no tool concept, so
# the router applies it here: a code-tool result that segment left ``general`` is treated as ``code``.
# Children (hole contents) carry no ``tool_name`` and are routed by ``segment`` alone.
_CODE_TOOLS = frozenset({"read_file", "edit_file", "write_file"})


def split_regions(regions: tuple[Region, ...], *, budget: int, tool_name: str = "") -> tuple[Part, ...]:
    """Dispatch an already-``segment``-ed region tiling ONE level into tiling parts (literals + holes).

    This is :func:`split`'s dispatch body, factored out so a caller that has already ``segment``-ed the
    text (the driver's :func:`~scigent.tool_cache.driver._cut`, which segments once and reuses the regions
    for its F-LOG1 fallback) can share the SAME per-region routing — the ``_CODE_TOOLS`` root nudge and
    the per-region "fits → literal, else run its kind's stubber" loop — without re-``segment``-ing or
    forking the logic.

    - **Root nudge**: a single-region ``general`` root from a source-producing tool (a diff, a truncated
      file that didn't parse) is treated as ``code``. Children (hole contents) carry no ``tool_name``.
    - **Per region**: keep it literal if it fits ``budget``; else hand it to its kind's stubber with the
      migrated ``fmt`` from ``segment`` (so the stubber doesn't re-sniff the dialect).

    Byte-exact (regions tile, and each stubber's parts tile its region); every hole is a strict sub-span
    (termination). Pure / deterministic; never raises.

    A final :func:`~scigent.tool_cache._base.prune_unworthy_holes` pass inlines any hole the surrounding
    literal already dwarfs — a stub is only worth it when the hole isn't much smaller than the text
    around it (SOFT-2139).
    """
    # Root nudge: a source-producing tool whose whole output didn't parse (a diff, a truncated file) —
    # segment left it ``general``; treat it as ``code``. Only for a single-region root.
    if len(regions) == 1 and regions[0].kind == "general" and tool_name in _CODE_TOOLS:
        return prune_unworthy_holes(get_stubber("code").split(regions[0].text, budget=budget, fmt="python"))

    # Dispatch each region to its kind's stubber (one level) and inline the parts; keep a small region
    # literal. For a single region this is just "run its stubber"; for a mixed blob it stubs each island
    # in place, with the ``general`` glue between them literal.
    parts: list[Part] = []
    for region in regions:
        if len(region.text) <= budget:
            parts.append(region.text)
        else:
            parts.extend(get_stubber(region.kind).split(region.text, budget=budget, fmt=region.fmt))
    return prune_unworthy_holes(tuple(parts))


def split(text: str, *, budget: int, tool_name: str = "") -> tuple[Part, ...]:
    """Split ``text`` ONE level into tiling parts (literals + holes), with ``segment`` as the authority.

    THE entry point: the driver calls this on the full result for the top level, then recurses on each
    hole's content (``split(hole.content, budget=…)`` — no ``tool_name``, so a hole is routed purely by
    ``segment``). Hashing each hole into a node key, prefetching, and storage are the driver's job.

    Lossless (``untile(split(text, budget)) == text`` byte-exact); a leaf when nothing is worth eliding;
    every hole a strict sub-span (termination). Pure / deterministic; never raises."""
    if len(text) <= budget:
        return (text,)  # fits outright — nothing to elide
    return split_regions(segment(text), budget=budget, tool_name=tool_name)
