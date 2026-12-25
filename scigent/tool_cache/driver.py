"""k3 — the stub-tree driver (epic k, SOFT-1720).

k2 (SOFT-1719) shipped the *stubbers*: pure, per-kind level-splitters. Given a tool result,
:func:`~scigent.tool_cache.split` cuts it into ONE level of contiguous *parts* — literals (kept verbatim)
and :class:`~scigent.tool_cache.Hole` s (elided child spans). It does no hashing, addressing, recursion,
or policy. THIS module is the driver that turns that one-level primitive into the whole multi-level
stub tree the cache stores:

- **easing** — :func:`budget` grows the keep-inline budget exponentially with depth, so a hole reveals
  exponentially more the deeper you drill it ("deeper ⇒ more revealed");
- **addressing** — :func:`node_key` mints a git-style truncated-hex key per (cache_key, content), with
  intra-call collapse (identical content ⇒ one node) and collision extension;
- **recursion** — :func:`build_tree` calls :func:`_cut` at each level, mints a child key per hole,
  writes the escaped-sentinel marker ``\x1e<key>\x1e`` into the parent's ``value``, and recurses on the
  hole's content;
- **F-LOG1 across-region elision** — :func:`_cut` is :func:`split` plus a fallback: when ``split``
  returns an all-literal leaf only because the text fragmented into many *sub-budget* regions (a log:
  no single region is over budget, so nothing gets stubbed, yet the whole is huge), the driver tiles
  the REGION SEQUENCE like a container — head regions + a middle megahole + tail regions — so a log
  still reduces. The megahole is a raw contiguous substring; it re-``segment`` s / re-``split`` s
  byte-exact on drill.
- **reconstruction** — :func:`reconstruct` scans an interior node's ``value`` for sentinel-delimited
  child markers (un-doubling escaped literal sentinels as it goes), substitutes each child's
  reconstructed subtree, and returns the byte-exact original; a leaf/frontier value is returned
  verbatim (raw, undecoded). This is the losslessness proof.
- **peek** — :func:`peek` renders one more cut of a hole's content for a human (literals verbatim,
  holes shown as an elision marker). Not stored anywhere.

**Pure & deterministic.** No DB, no LRU, no threading, no ``config`` — just string→tree transforms.
Storage, eviction (LRU/TTL), and the persistence mapping to ``tool_result_cache`` /
``tool_result_nodes`` live in later sub-issues (k1's schema, k4+). Identical
``(full_text, cache_key, base_budget, hash_chars)`` always yields an identical ``(root_key, nodes)``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from scigent.tool_cache._base import Hole, Part, bound_text, is_leaf, untile
from scigent.tool_cache.segment import segment
from scigent.tool_cache.stub import split_regions

# --- easing ------------------------------------------------------------------------------------
# Budget growth per depth level: depth d gets ``base * _BUDGET_GROWTH ** d`` bytes kept inline. A
# factor > 1 makes the reveal *exponential* in depth (deeper ⇒ much more shown), which both matches
# the reader's intent (they drilled here on purpose) AND guarantees termination — a hole's content is
# a strict sub-span, and the budget it is re-cut with only grows, so recursion always reaches a leaf.
_BUDGET_GROWTH = 4

# Defensive backstop on recursion depth. Termination is already guaranteed by (strict sub-span + a
# budget that only grows), but a corrupt input / pathological stubber shouldn't be able to blow the
# Python stack: past this depth we stop cutting and keep the remaining content as a leaf literal.
_MAX_DEPTH = 64

# F-LOG1: only fall back to region-sequence tiling when the leaf is *substantially* over budget — a
# text a hair over budget isn't worth carving a megahole (and ``split`` already left it a leaf on
# purpose). ``len(text) > _FLOG1_SLACK * budget`` is the trigger.
_FLOG1_SLACK = 2

# --- dominant-hole flattening (full disintegration of the level) --------------------------------
# A level whose ONE hole holds most of the text is a *frame*, not a stub: we spend the whole budget on
# structural glue (``{"ok": true, …}``) and hand the reader a bare marker. Measured on real traffic,
# 22% of stubs came out this shape — e.g. ``rank_drugs_by_phenotype`` served 71 chars of a 13,089-char
# result as ``{<HOLE>, "ok": true}`` — and the reader drilled 73-82% of the time because the served view
# carried no decision material at all (P(drill) falls to 11% once >60% of a result is literal).
#
# The cause is granularity, not budget: ``split`` cuts ONE level, so when a single member dominates, that
# member becomes one hole and the level is done — the finer parts INSIDE it only ever get created when a
# drill arrives. Flattening removes that ordering: re-cut the dominant hole now and splice its parts into
# this level, so the budget is applied over the *disintegrated* parts and depth 0 shows real content
# (``{"phenotype_scores": [<record>, <hole>, <record>], "ok": true}``). It also stops the hole from
# swallowing its own field key, which is what made the marker uninterpretable.
#
# Iterative (not recursive) so a chain of nested wrappers unwraps in one pass; capped for safety.
_FLATTEN_DOMINANCE = 0.75
_FLATTEN_MAX_PASSES = 8
# How far past its allowance a re-cut may spend before we call it a shred and decline the splice.
# Honest head+tail cuts land ~1.05x (stubber rounding); shreds land 10-50x. Anything in between is
# still a net reveal at this budget, and under-revealing is the worse error.
#
# Raised 1.5 -> 4.0. The reasoning above was right and the value was simply too conservative: at 1.5
# the splice was declined for re-cuts that were still honest head+tail work, so the level kept a bare
# dominant marker instead of real content. Measured with ``alignment.tuning`` — parameters chosen on
# a TRAIN split and scored on held-out SESSIONS, with the drill model refit inside each fold, paired
# across 60 folds (an unsplit sweep on this corpus overstates dim2 by ~30%, almost all of it the
# model scoring holes it was fit on):
#
#     overshoot   dim2      dim1     paired delta vs 1.5
#           1.5    522     1,690     baseline
#           2.0    569     1,620     +47 [+1,+149]   -71 [-181,-14]
#           4.0    594     1,569     +72 [+2,+189]  -121 [-254,-39]
#           8.0    604     1,543     +82 [-6,+241]  -147 [-316,-44]
#
# 4.0 is the largest value where BOTH dimensions improve with their paired 95% intervals excluding
# zero; past it the curve flattens and dim2 loses support. It stays well below the 10-50x band the
# shred guard exists to catch, so the guard still does its job.
_FLATTEN_OVERSHOOT = 4.0

# How many wrapper layers ``_peel_and_cut`` will strip looking for something cuttable. Real results nest
# two or three (``{"ok": true, "result": {"data": {"rows": [...]}}}``); the cap is a stack guard, not a
# policy, since each layer strictly shortens the body.
_PEEL_MAX_LAYERS = 8

# Render cost of a marker, minus the digits of its size: ``<`` + 12 hex key chars + ` ~` + `chars` + `>`.
_MARKER_FIXED = 1 + 12 + 2 + 5 + 1

# A spliced hole must save a real multiple of its own render cost, not merely break even: at break-even
# a 30-char hole "profits" by 7 chars while being noise to read, and sub-40-char holes stayed at 344 vs
# main's 124. At 1.5x they fall to 126 with NO loss of literal share, and nothing improves past it.
_PRUNE_FACTOR = 1.5

# --- per-format base scaling (the budget knee — selected once at the PUT seam) -----------------
# Measured on 2,205 real results and 1,260 real drill outcomes (kit: tool-stub-goal-analysis.md):
# raising the base to the per-format knee cuts WRONGLY-hidden chars ~31% while giving up ~3%
# of correctly-hidden chars — the two dimensions live on different size bands, so the knee trades
# almost nothing. Knees: 4x base for a single-region structured CONTAINER (a JSON/Python object —
# both dimensions IMPROVE up to 4x, because the flatten finally has room while large objects stay
# stubbed), 2x for everything else (plain, markup, markdown, code and mixed levels all knee at 2x).
#
# Selected ONCE from the whole result at put, then used as the base of the complete easing schedule.
# Persisting that effective base is what lets warm/cold resume produce the same bytes as the original
# put. ``format_scaled=True`` remains a convenience for pure-driver callers; runtime cache code computes
# and carries the effective base explicitly.
_FORMAT_MULT_CONTAINER = 4
_FORMAT_MULT_DEFAULT = 2


def _format_mult(regions: tuple) -> int:
    """Depth-0 base multiplier for a segmented whole result (see the knee constants above)."""
    if len(regions) == 1 and regions[0].kind == "structured" and regions[0].fmt in ("json", "python"):
        return _FORMAT_MULT_CONTAINER
    return _FORMAT_MULT_DEFAULT


def _format_base(regions: tuple, base: int) -> int:
    """Effective base for a whole result — the put seam's knee, exposed for the bench harness."""
    return base * _format_mult(regions)


def effective_base_budget(content: str, base_budget: int) -> int:
    """Choose the knee-scaled base that must travel with ``content``'s persisted tree.

    Results that already fit the smallest (2x) knee need no segmentation. Larger results are segmented
    once to distinguish a single structured container (4x) from every other shape (2x). The returned
    integer is deterministic from ``content`` and ``base_budget`` and is safe to persist as call metadata.
    """
    if len(content) <= base_budget * _FORMAT_MULT_DEFAULT:
        return base_budget * _FORMAT_MULT_DEFAULT
    return _format_base(_segment(content, {}), base_budget)


# Peek elision marker: what a hole renders as in a human-readable :func:`peek` (never stored).
_PEEK_ELISION = "⟨…⟩"

# --- child-marker sentinel ---------------------------------------------------------------------
# The delimiter that brackets a child key inside an INTERIOR node's ``value``: ASCII RECORD SEPARATOR
# (0x1e). It is never meaningful in tool text, is a valid PG VARCHAR/TEXT character, and is NOT NUL —
# so a lone ``_MARK`` is a reliable, in-band structural signal. A node key is lowercase hex, so it can never
# itself contain ``_MARK``; and interior-node literals have every ``_MARK`` DOUBLED (see :func:`_escape`),
# so a LONE ``_MARK`` in an interior value is ALWAYS a marker delimiter — the encoding is provably
# unambiguous, independent of ``hash_chars`` (this replaces the old ``<key>`` scheme + its config floor).
_MARK = "\x1e"


def budget(depth: int, *, base: int) -> int:
    """The keep-inline byte budget at ``depth`` — ``base`` at depth 0, growing exponentially by
    :data:`_BUDGET_GROWTH` each deeper level (``base * _BUDGET_GROWTH ** depth``).

    Monotonically INCREASING in depth: ``budget(d) < budget(d + 1)`` for ``base >= 1``. This is the
    budget the driver passes to :func:`_cut` at each level, so drilling a hole re-cuts its content with
    a strictly larger budget → exponentially more is revealed the deeper you go. Deterministic; pure.
    """
    if depth < 0:
        depth = 0
    return base * (_BUDGET_GROWTH**depth)


# --- addressing --------------------------------------------------------------------------------
def _full_digest(cache_key: str, content: str) -> str:
    """The full 64-char sha256 hex of ``cache_key`` + NUL + ``content``. The NUL separator makes the
    (cache_key, content) pair unambiguous, so no ``a`` + ``bc`` / ``ab`` + ``c`` boundary collision."""
    return hashlib.sha256((cache_key + "\x00" + content).encode()).hexdigest()


def node_key(
    cache_key: str,
    content: str,
    *,
    hash_chars: int,
    taken: dict[str, str],
    by_content: dict[str, str] | None = None,
) -> str:
    """Mint a git-style truncated-hex node key for ``content`` under ``cache_key``.

    Starts at ``hash_chars`` chars of ``sha256(cache_key + "\\x00" + content)``. ``taken`` maps every
    key already minted in this build → the content that minted it, and is UPDATED here (the caller
    shares one ``taken`` dict across the whole tree). Behaviour:

    - **intra-call collapse**: if this exact ``content`` already has a key, return that SAME key —
      identical content ⇒ one node. When ``by_content`` (content → key) is supplied, this is an O(1)
      lookup; otherwise it's an O(M) scan of ``taken`` (kept for direct/test callers that pass no index);
    - **collision extension**: if the truncation collides with a *different* content already in
      ``taken``, extend the key one hex char at a time (up to the full 64) until it's unique;
    - the chosen key is registered in ``taken`` (and in ``by_content`` when supplied).

    ``by_content`` is a reverse index the caller may pass to make collapse O(1) (so a whole build is
    O(M) rather than O(M²) in the number of nodes). It must be kept in lockstep with ``taken`` — this
    function registers the chosen key in BOTH — and the caller must pass a fresh, matching pair per build.

    Deterministic: the same ``(cache_key, content, hash_chars, taken-state)`` always yields the same key.
    """
    # Collapse: has this exact content already been keyed? With the reverse index this is O(1); without
    # it, fall back to the O(M) scan (compare by content — two distinct contents can share a truncated
    # prefix, so a prefix match is NOT identity). Same key either way, so determinism is unchanged.
    if by_content is not None:
        existing_key = by_content.get(content)
        if existing_key is not None:
            return existing_key
    else:
        for key, keyed_content in taken.items():
            if keyed_content == content:
                return key

    digest = _full_digest(cache_key, content)
    n = max(1, min(hash_chars, len(digest)))
    length = n
    while length <= len(digest):
        candidate = digest[:length]
        existing = taken.get(candidate)
        if existing is None:
            taken[candidate] = content
            if by_content is not None:
                by_content[content] = candidate
            return candidate
        if existing == content:  # (shouldn't reach here — collapse above caught it — but be safe)
            return candidate
        length += 1  # truncation clash with a DIFFERENT content — reveal one more hex char
    # Exhausted 64 chars against a different content: sha256 collision (astronomically improbable). Use
    # the full digest as the key regardless; register it so the caller still sees a stable mapping.
    taken[digest] = content
    if by_content is not None:
        by_content[content] = digest
    return digest


def _marker(key: str, size: int) -> str:
    """The in-``value`` placeholder for a child node: ``\\x1e<key> ~<size>chars\\x1e`` — the key plus a
    child-size annotation, bracketed by the :data:`_MARK` RECORD SEPARATOR sentinel. ``size`` is the char
    count of the child's content; the ``~Nchars`` hint rides through to the worker-facing render
    (:func:`render_stub` → ``<key ~Nchars>``) so the LLM can see how much each hole hides and prioritize
    which ``<hash>`` to drill. Written into an INTERIOR node's ``value`` where the hole was, and decoded
    back in :func:`reconstruct`. A node key is lowercase hex and the annotation is ``~``/digits/``chars`` —
    neither can contain ``_MARK`` — so the closing sentinel is unambiguous. Interior literals have every
    ``_MARK`` doubled (see :func:`_escape`), so a LONE ``_MARK`` in an interior value is ALWAYS a marker
    delimiter: the encoding is provably unambiguous regardless of what the tool output contained (no
    ``hash_chars`` floor needed). Key parsers (:func:`reconstruct`, :func:`child_keys`) recover the bare key
    via ``value[j+1:e].split()[0]``; :func:`render_stub` keeps the whole annotated span for the LLM."""
    return f"{_MARK}{key} ~{size}chars{_MARK}"


def _escape(s: str) -> str:
    """Escape an INTERIOR node's literal chunk by DOUBLING every :data:`_MARK` sentinel (``\\x1e`` →
    ``\\x1e\\x1e``). This is the sole ambiguity-remover: after escaping, the only place a LONE ``_MARK``
    appears in an interior ``value`` is as a real marker delimiter, so :func:`reconstruct` can tell a
    marker from a literal sentinel by looking at the next char alone. Leaf/frontier values are stored
    RAW (never escaped) — they are returned verbatim and re-cut verbatim, so their bytes must not change."""
    return s.replace(_MARK, _MARK + _MARK)


# --- the driver's cut (split + F-LOG1) ---------------------------------------------------------
def _cut(text: str, budget: int, *, tool_name: str = "", segcache: dict[str, tuple] | None = None) -> tuple[Part, ...]:
    """One level of cut for the driver: k2's per-region dispatch + the **F-LOG1 across-region elision**.

    Calls :func:`segment` EXACTLY ONCE and reuses the resulting regions — each already carrying its
    migrated ``fmt`` — for BOTH the per-region cut and the F-LOG1 fallback, so a level is never segmented
    twice. The per-region dispatch itself is NOT forked here: it is delegated to
    :func:`~scigent.tool_cache.stub.split_regions` (the shared body of k2's :func:`~scigent.tool_cache.stub.split`),
    so the ``_CODE_TOOLS`` root nudge and any future ``split`` fixes are inherited automatically. Passing
    the same ``regions`` to ``split_regions`` and to the F-LOG1 fallback keeps the one-segmentation
    guarantee.

    ``tool_name`` (top-level only; children/drills pass ``""``) lets ``split_regions`` fire the root nudge:
    a source-producing tool whose whole output ``segment`` left ``general`` is routed through the code
    stubber. If the shared dispatch already elided something, we're done.

    :func:`segment` inlines every region that fits and only stubs regions LARGER than budget — so a blob
    that fragments into many *sub-budget* regions (a log, a run of small JSON objects, prose interleaved
    with tiny objects) comes back ALL-LITERAL, a leaf that reduces nothing even when the whole is
    ``≫ budget``. F-LOG1 detects that and tiles the REGION SEQUENCE like a container instead: keep head
    regions (~``budget // 2``) + tail regions (~``budget // 2``) literal and merge the entire middle run
    into ONE ``Hole`` (a raw contiguous substring; it re-``segment`` s byte-exact on drill).

    Byte-exact (``untile(_cut(text, b)) == text``) and every hole a strict sub-span. When there's no
    worthwhile middle run (≤ 1 region, or head+tail already cover everything), stay a leaf.

    ``segcache`` is the optional build-scoped segmentation memo (see :func:`_segment`). The "never
    segmented twice" guarantee above is *within one level*; the memo is what extends it ACROSS levels,
    since a hole the flatten segmented and then declined to splice is segmented again by the recursion.
    Purely a cost optimization — ``segment`` is pure, so a hit and a miss return the same regions and the
    tree is byte-identical either way.
    """
    parts = _cut_level(text, budget, tool_name=tool_name, segcache=segcache)
    return _flatten_dominant(parts, budget, segcache=segcache)


def _segment(text: str, segcache: dict[str, tuple] | None) -> tuple:
    """:func:`segment` behind a build-scoped memo (the ``segcache`` :func:`build_subtree` threads down).

    ``segment`` is one of the two expensive calls on the put path, and the one-segmentation-per-level
    guarantee :func:`_cut` documents is a per-*call* guarantee: it says a level never segments its own
    text twice to serve the F-LOG1 fallback. It does NOT cover the case the flatten introduced —
    :func:`_flatten_dominant` segments a dominant hole's content at ``allowance``, and when the splice is
    DECLINED (a leaf ``inner``, or an overshoot) that hole survives into the tree, so the recursive build
    segments the very same string again one level down at ``budget(depth + 1)``. Measured over a
    4,417-result corpus that was 534 of 8,310 segmentations (6.4%) recomputing a known answer.

    A memo closes it exactly, because ``segment`` is a pure function of the text ALONE — the budget plays
    no part in it, which is precisely why two calls at different budgets are the same computation. Sharing
    the returned tuple between callers is safe: :class:`~scigent.tool_cache.segment.Region` is a
    ``NamedTuple`` and ``split_regions`` only reads it, so no consumer can mutate another's regions.

    Scoped to ONE :func:`build_subtree` call rather than module-global on purpose: a global cache would
    pin arbitrary tool text for the life of the process and make the driver stateful, breaking the "pure &
    deterministic — no DB, no LRU" contract at the top of this module. Per build the memo holds only
    substrings of the content already being materialized into node values, so it costs the same order as
    the build it serves. ``None`` disables it — the direct-call path (:func:`peek`, tests) is unchanged.
    """
    if segcache is None:
        return segment(text)
    hit = segcache.get(text)
    if hit is None:
        hit = segcache[text] = segment(text)
    return hit


def _cut_level(
    text: str, budget: int, *, tool_name: str = "", segcache: dict[str, tuple] | None = None
) -> tuple[Part, ...]:
    """ONE level of cut — k2's per-region dispatch plus F-LOG1, with no flattening.

    Split out of :func:`_cut` so :func:`_flatten_dominant` can re-cut a dominant hole's content without
    re-entering the flattening pass (which iterates instead of recursing).
    """
    if len(text) <= budget:
        return (text,)  # fits outright — nothing to elide (and no need to segment)

    regions = _segment(text, segcache)  # THE single segmentation for this level — reused by F-LOG1 below

    # Shared per-region dispatch (k2's one-level split body), reusing `regions` so F-LOG1 doesn't re-segment.
    parts = split_regions(regions, budget=budget, tool_name=tool_name)

    if not is_leaf(parts):
        return parts  # a region was large enough to elide — real reduction, nothing to add
    if len(regions) <= 1 or len(text) <= _FLOG1_SLACK * budget:
        return parts  # a genuine (or barely-over) leaf — not worth a megahole
    return _elide_region_run(text, regions, budget)  # F-LOG1, reusing the single segmentation


def _stub_cost(size: int) -> int:
    """What a spliced hole costs to RENDER: ``<key ~Nchars>`` — the key plus the size annotation. A hole
    smaller than its own marker is pure loss: it hides less than it spends saying so."""
    return _MARKER_FIXED + len(str(size))


def _prune_cheap_holes(parts: tuple[Part, ...]) -> tuple[Part, ...]:
    """Inline any spliced hole that costs more to mark than to show, merging it into its neighbours.

    ``prune_unworthy_holes`` runs INSIDE ``split_regions``, so holes introduced later by the flatten
    never faced it — measured as a 3x rise in sub-40-char holes, which is the very pathology the stub
    tree exists to avoid. Lossless: a Hole's content is the exact elided substring, so folding it back
    into adjacent literal text preserves ``untile(...) == text``.
    """
    out: list[Part] = []
    buf: list[str] = []
    for p in parts:
        if isinstance(p, Hole) and len(p.content) > _PRUNE_FACTOR * _stub_cost(len(p.content)):
            if buf:
                out.append("".join(buf))
                buf = []
            out.append(p)
        else:
            buf.append(p.content if isinstance(p, Hole) else p)
    if buf:
        out.append("".join(buf))
    return tuple(out)


_KEY_PREFIX = __import__("re").compile(r'^\s*(?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')\s*:\s*')


def _peel_and_cut(content: str, budget: int, *, segcache: dict | None = None) -> tuple[Part, ...] | None:
    """Descend through wrapper layers until something can be cut, keeping every peeled layer literal.

    A dominant hole whose content is a FRAGMENT (``"result": {"rows": [...]}``) carries no container the
    stubbers can cut, and a SINGLE-member container is deliberately a leaf too, so one peel is not enough
    — ``{"ok": true, "result": {"rows": [...]}}`` needs the key peeled, then the braces stripped, then the
    inner key peeled, before the array underneath is reachable. Each iteration removes one layer:

    - a leading ``"key":`` (or ``'key':``), or
    - an enclosing bracket pair.

    Returns ``prefix + the cut parts + suffix``, or ``None`` when no layer can be removed or nothing
    underneath elides. The peeled layers stay LITERAL on purpose: they are what makes the resulting marker
    interpretable, and they are precisely what a bare frame was hiding.

    Lossless by construction — prefix, parts and suffix are exact, adjacent substrings of ``content``, so
    they tile it, and any hole is a strict sub-span of the innermost body and therefore of the parent text.
    """
    prefix: list[str] = []
    suffix: list[str] = []
    body = content
    for _ in range(_PEEL_MAX_LAYERS):
        match = _KEY_PREFIX.match(body)
        if match is not None:
            prefix.append(body[: match.end()])
            body = body[match.end() :]
        elif len(body) > 2 and body[0] in "{[" and body[-1] in "}]":
            prefix.append(body[0])
            suffix.insert(0, body[-1])
            body = body[1:-1]
        else:
            return None
        if not body:
            return None
        spent = sum(len(x) for x in prefix) + sum(len(x) for x in suffix)
        parts = _cut_level(body, max(1, budget - spent), segcache=segcache)
        if not is_leaf(parts):
            return (*prefix, *parts, *suffix)
    return None


def _flatten_dominant(
    parts: tuple[Part, ...], budget: int, *, segcache: dict[str, tuple] | None = None
) -> tuple[Part, ...]:
    """Splice a DOMINANT single hole's own parts into this level (see :data:`_FLATTEN_DOMINANCE`).

    Fires only when the level has exactly one :class:`Hole` and that hole holds at least
    :data:`_FLATTEN_DOMINANCE` of the level's text — the "frame, not a stub" shape. The hole's content is
    re-cut with the budget the frame's literals did NOT consume, and the resulting parts replace the hole
    in place, so the reader sees content from inside the dominant member instead of a bare marker.

    Repeats while the spliced result is *still* frame-shaped (nested single-member wrappers unwrap in one
    pass), bounded by :data:`_FLATTEN_MAX_PASSES`. Stops early when the re-cut yields nothing to elide —
    splicing a leaf would inline the whole member and defeat the reduction.

    Lossless: every spliced part is an exact substring of the hole's content, which is an exact substring
    of the parent text, so the parts still tile byte-exact (``untile(...) == text``) and each hole remains
    a strict sub-span. Literal spend stays bounded by ``budget`` — the re-cut is given ``budget`` minus what
    the surrounding frame already holds.
    """
    # ``total`` is a LOOP INVARIANT, so it is computed once outside: every pass rewrites ``parts`` into
    # something that tiles the same text (the splice replaces one hole with parts tiling exactly that
    # hole's content; the prune only re-partitions holes into their literal neighbours), so the level's
    # byte count can never change. Recomputing it per pass was one full traversal of ``parts`` per pass
    # for a number that is fixed before the loop starts.
    total = sum(len(p.content) if isinstance(p, Hole) else len(p) for p in parts)
    threshold = _FLATTEN_DOMINANCE * total

    for _ in range(_FLATTEN_MAX_PASSES):
        # ONE traversal per pass finds the dominant hole AND totals the frame's literals. They used to be
        # two separate scans (plus the ``total`` scan above); fusing them is free because the dominance
        # test and the literal spend both need nothing more than each part's kind and length.
        #
        # A hole at or above _FLATTEN_DOMINANCE of the level is unique by arithmetic (two cannot both
        # exceed 75%), so we look for THE dominant hole rather than requiring it be the only one — a
        # level like ``[0.88, 0.00, 0.01, 0.01]`` is still a frame, and is the worst-looking shape there
        # is: a dominant marker surrounded by holes too small to be worth their own render cost. Because
        # it is unique, taking the FIRST match is the same hole the old ``next(...)`` scan picked.
        i = -1
        hole: Hole | None = None
        frame = 0
        for j, p in enumerate(parts):
            if isinstance(p, Hole):
                if i < 0 and len(p.content) >= threshold:
                    i, hole = j, p
            else:
                frame += len(p)
        if hole is None:
            return parts  # no single member dominates — the level has real structure to show
        if frame >= budget:
            return parts  # the literal budget is spent — splicing more would push this level over it
        allowance = budget - frame
        inner = _cut_level(hole.content, allowance, segcache=segcache)
        if is_leaf(inner):
            # A dominant hole whose content is a FRAGMENT — ``"result": {...}`` — carries no container of
            # its own, so the stubbers see nothing to cut and hand back a leaf. Bailing here left the
            # commonest wrapper shape in real tool results (``{"ok": true, "result": {"rows": [...]}}``)
            # serving a 14-char frame: exactly the pathology this pass exists to remove. Peel the leading
            # ``"key":`` off and re-cut what follows, keeping the key literal so the marker stays labelled.
            inner = _peel_and_cut(hole.content, allowance, segcache=segcache)
            if inner is None:
                return parts  # genuinely nothing to elide inside — keep the single hole
        candidate = parts[:i] + inner + parts[i + 1 :]
        # VALIDATE, don't predict. A starved inner budget can make a stubber keep head+tail on EVERY
        # member and shred the level into dozens of tiny holes with far more literal than we allowed
        # (the R2-m4 failure mode, reached from the other side). So check what the re-cut actually spent
        # against what it was given — a shred overshoots its allowance by orders of magnitude (1973 vs 37
        # observed), while an honest head+tail cut lands just over it (324 vs 311, the stubber's own
        # rounding). :data:`_FLATTEN_OVERSHOOT` separates those decisively.
        #
        # Deliberately NOT a hard ``literal <= budget`` line: that rejected a perfect
        # ``{"phenotype_scores": [<record>, <hole>, <record>]}`` view over 13 chars and fell back to a
        # 14-char frame. Under-revealing is the worse failure — the reader then drills blind, which is
        # the whole defect this pass exists to remove.
        inner_literal = sum(len(p) for p in inner if isinstance(p, str))
        if inner_literal > _FLATTEN_OVERSHOOT * allowance:
            return parts
        pruned = _prune_cheap_holes(candidate)
        # NEVER let pruning leave an all-literal level for over-budget text. When every spliced hole is
        # cheap, pruning folds them all into one literal and `_cut` returns a LEAF — which `build` stores
        # as a terminal node: the whole over-budget result lands in context with nothing drillable. That
        # is the R2-m4 under-stub reached from a third direction (measured at the production budget: a
        # 365-char result became a 365-char leaf where the unspliced cut gave a clean [1, hole(351), 13]).
        # Reverting to the pre-splice parts keeps a real reduction; the tiny-hole tidy-up is only ever a
        # bonus on top of a splice that already reduced something.
        parts = pruned if not is_leaf(pruned) else parts
    return parts


def _elide_region_run(text: str, regions: tuple, budget: int) -> tuple[Part, ...]:
    """F-LOG1: keep head + tail regions literal, merge the middle run of regions into one ``Hole``.

    ``regions`` is the single segmentation from :func:`_cut` (regions tile ``text`` byte-exact, so
    cumulative region lengths give exact spans). Returns ``head_literal + Hole(middle) + tail_literal``,
    byte-exact with the middle hole a strict sub-span. Falls back to the leaf ``(text,)`` when no strict
    middle run of whole regions can be carved.
    """
    # Region byte offsets (regions tile text byte-exact, so cumulative lengths give exact spans).
    offsets: list[int] = [0]
    for r in regions:
        offsets.append(offsets[-1] + len(r.text))
    total = offsets[-1]  # == len(text)

    head_target = max(budget // 2, 0)
    tail_target = max(budget - head_target, 0)

    # Head/tail take WHOLE regions from each end (keeping the split on a region edge so the middle hole is
    # a clean contiguous span): head while cumulative bytes stay within head_target, tail symmetrically.
    head_end = 0  # number of whole regions kept as head
    while head_end < len(regions) and offsets[head_end + 1] <= head_target:
        head_end += 1
    tail_start = len(regions)  # index of the first region that belongs to the tail
    while tail_start > 0 and (total - offsets[tail_start - 1]) <= tail_target:
        tail_start -= 1

    # Need a strict, non-empty middle run of >= 1 whole region between head and tail. If the greedy
    # head/tail meet or overlap, force a minimal 1-head / 1-tail split (there are >= 2 regions here).
    if head_end >= tail_start:
        head_end, tail_start = 1, len(regions) - 1
    if head_end >= tail_start:
        return (text,)  # can't carve a strict middle run of whole regions — stay a leaf

    mid_start, mid_end = offsets[head_end], offsets[tail_start]
    if not (0 < mid_start < mid_end < total):
        return (text,)  # degenerate span (shouldn't happen given the guards) — stay a leaf

    out: list[Part] = []
    if text[:mid_start]:
        out.append(text[:mid_start])
    out.append(Hole(text[mid_start:mid_end]))
    if text[mid_end:]:
        out.append(text[mid_end:])
    return tuple(out)


# --- the tree ----------------------------------------------------------------------------------
# How many levels BELOW the top stub the driver prefetches on a fresh put — the "~2 levels ahead of the
# last exposed layer" window (SOFT-1720). The top stub (root cut) is the one unavoidable split; level 1
# is its holes, level 2 is one more stubber pass over those holes. Deeper layers build on demand as the
# worker drills (k8), each drill advancing the frontier by re-running :func:`build_subtree` from the
# drilled node. Because ``budget(depth)`` is deterministic, a lazily-built node is byte-identical to the
# one an eager full build would produce — the tree is "frozen" by content+depth, not by *when* it's cut.
PREFETCH_AHEAD = 2


def build_subtree(
    content: str,
    *,
    cache_key: str,
    base_budget: int,
    hash_chars: int,
    start_depth: int = 0,
    ahead: int | None = None,
    tool_name: str = "",
    format_scaled: bool = False,
) -> tuple[str, list[dict], list[tuple[str, int]]]:
    """Cut ``content`` into a stub (sub)tree, materializing at most ``ahead`` levels below ``start_depth``.

    Returns ``(root_key, nodes, frontier)``. The ONE build primitive behind both the driver's async
    prefetch (``ahead=PREFETCH_AHEAD``) and k8's on-demand drill (``build_subtree(frontier_content,
    start_depth=frontier_depth, ahead=…)``):

    - ``ahead=None`` cuts all the way to leaves — a fully-expanded tree (used to prove losslessness /
      realize a full expansion). ``frontier`` is then empty.
    - ``ahead=k`` cuts ``k`` levels then stops: a node just past the window is stored **raw**
      (``value == its content``, ``children == []``) and recorded in ``frontier`` as ``(key, depth)``.
      A frontier node is byte-exact lossless (its value IS the elided span) AND drillable later — since
      it is content-addressed, re-cutting it refreshes the SAME node's ``value``/``children`` in place.

    ``frontier`` is the list of ``(node_key, depth)`` for nodes stopped at the window edge — i.e. the
    ones that still have structure to reveal. A **genuine leaf** (``_cut`` found nothing to elide) is
    also stored raw with ``children == []`` but is NOT in ``frontier`` (nothing to drill). So a childless
    node's drillability is not inferable from the node row alone (the schema has no such flag) — it is
    carried here in memory, or recomputed on drill by re-``split``-ting the value at its (walk-known) depth.

    Each node is ``{"key", "cache_key", "value", "children"}``. A node at depth ``d`` in the window is cut
    with ``budget(d, base=base_budget)``. The **root** (depth 0) reuses ``cache_key`` as its key (so the
    cache row's key == root FK == root node key — no separate root hash); every deeper node is
    content-addressed, so a repeated ``(cache_key, content)`` collapses to one shared node. Deterministic;
    terminates (strict sub-span holes + growing budget + ``ahead`` / ``_MAX_DEPTH`` backstops).

    ``tool_name`` is threaded to :func:`_cut` ONLY at the very top of a fresh build (``depth ==
    start_depth == 0``) so k2's ``_CODE_TOOLS`` root nudge can fire on the whole tool result; children
    (holes) and drills (``start_depth >= 1``) route by ``segment`` alone (no tool concept), matching k2.

    ``format_scaled=True`` applies the per-format base knee (:func:`effective_base_budget`) before
    cutting. Runtime cache code instead passes the persisted effective base explicitly so put,
    prefetch, warm advance, and cold drill share one schedule. Default ``False`` keeps the unscaled
    contract for direct callers. Deterministic either way.
    """
    taken: dict[str, str] = {}  # minted key → the content that minted it (shared across the subtree)
    # Build-scoped segmentation memo (see :func:`_segment`): ``segment`` is pure in the text, but the
    # flatten pass segments a dominant hole's content at its own allowance and the recursion segments that
    # same content again one level down whenever the splice was declined. One dict per build removes that
    # repeat without making the module stateful — it dies with this call, like ``taken``/``nodes_by_key``.
    segcache: dict[str, tuple] = {}
    by_content: dict[str, str] = {}  # content → minted key: O(1) collapse reverse index (lockstep w/ taken)
    nodes_by_key: dict[str, dict] = {}  # key → node dict (each built once)
    frontier: list[tuple[str, int]] = []  # (key, depth) of window-edge nodes that can be drilled further

    if format_scaled and start_depth == 0:
        # Keep the segmentation in this build's memo so the root cut reuses it.
        if len(content) <= base_budget * _FORMAT_MULT_DEFAULT:
            base_budget *= _FORMAT_MULT_DEFAULT
        else:
            base_budget = _format_base(_segment(content, segcache), base_budget)

    def build(text: str, depth: int, remaining: int | None) -> str:
        # Root-key simplification: the depth-0 node (the whole result) REUSES the cache key itself, so the
        # cache row's ``key`` == its ``root`` FK == the root node's ``key`` — no separate root hash. Every
        # DEEPER node stays content-addressed (``hash(cache_key + content)``), which is what gives the
        # intra-call collapse (identical content → one shared node). A drill re-enters at ``depth >= 1``,
        # so a subtree root is always content-addressed and matches the frontier node it refreshes.
        key = (
            cache_key
            if depth == 0
            else node_key(cache_key, text, hash_chars=hash_chars, taken=taken, by_content=by_content)
        )
        if key in nodes_by_key:
            return key  # already built this exact node — collapse / share it
        if depth == 0:
            taken[key] = text  # reserve the cache key so no deeper key can be extended onto it
            by_content[text] = key  # keep the reverse index consistent so a collapse onto the root works

        # Reserve the slot BEFORE recursing so a self-referential collapse can't loop (a hole's content
        # is a strict sub-span so this can't actually recurse onto itself, but reserving is cheap safety).
        node: dict = {"key": key, "cache_key": cache_key, "value": "", "children": []}
        nodes_by_key[key] = node

        # Window edge (out of ``remaining`` levels) or the depth backstop → FRONTIER: store the content
        # raw (lossless — the value IS the elided span) and record it as drillable. Re-running build from
        # here later cuts it one or more further levels.
        if (remaining is not None and remaining <= 0) or depth >= _MAX_DEPTH:
            node["value"] = text
            frontier.append((key, depth))
            return key

        # ``tool_name`` nudges the root only: the very top of THIS build (a fresh put, depth 0). Children
        # (holes) and drills (start_depth >= 1) carry no tool_name — they route by ``segment`` alone,
        # matching k2's design (only the whole tool result gets the code-tool nudge).
        cut_tool_name = tool_name if depth == start_depth == 0 else ""
        parts = _cut(text, budget(depth, base=base_budget), tool_name=cut_tool_name, segcache=segcache)
        if is_leaf(parts):
            node["value"] = text  # a genuine leaf holds its whole content verbatim — terminal, not frontier
            return key

        nxt = None if remaining is None else remaining - 1
        value_chunks: list[str] = []
        children: list[str] = []
        for part in parts:
            if isinstance(part, Hole):
                child_key = build(part.content, depth + 1, nxt)
                value_chunks.append(_marker(child_key, len(part.content)))
                children.append(child_key)
            else:
                # INTERIOR literal: escape (double) every _MARK so a lone sentinel in this value is only
                # ever a marker delimiter. Leaf/frontier values (built above) stay RAW — never escaped.
                value_chunks.append(_escape(part))
        node["value"] = "".join(value_chunks)
        node["children"] = children
        return key

    root_key = build(content, start_depth, ahead)
    return root_key, list(nodes_by_key.values()), frontier


def build_tree(
    full_text: str,
    *,
    cache_key: str,
    base_budget: int,
    hash_chars: int,
) -> tuple[str, list[dict]]:
    """Build the FULLY-EXPANDED stub tree (every branch cut to a leaf) — :func:`build_subtree` with no
    window. Returns ``(root_key, nodes)`` (the frontier is empty by construction). Deterministic and
    losslessly reconstructable; used to prove/realize a complete expansion. The runtime cache does NOT
    call this on the hot path — it prefetches a bounded window via :func:`build_subtree` and drills the
    rest on demand.
    """
    root_key, nodes, _frontier = build_subtree(
        full_text,
        cache_key=cache_key,
        base_budget=base_budget,
        hash_chars=hash_chars,
        start_depth=0,
        ahead=None,
    )
    return root_key, nodes


def reconstruct(key: str, nodes_by_key: Mapping[str, dict]) -> str:
    """Walk from ``key`` and rebuild the byte-exact original text.

    Branches on whether the node has children:

    - **leaf / frontier** (``children == []``): return ``value`` VERBATIM — no decode. Its bytes are the
      raw elided span (unescaped), returned exactly and re-cut exactly on a later drill, so any ``_MARK``
      it happens to contain is content, never a delimiter, and must be left untouched.
    - **interior** (``children != []``): scan ``value`` for sentinel-delimited child markers. A LONE
      :data:`_MARK` opens a marker (its key runs to the next ``_MARK``, whose subtree is substituted);
      a DOUBLED ``_MARK`` is an escaped literal sentinel, emitted as a single ``_MARK``. Literal runs
      between sentinels contain no ``_MARK`` at all (escaping doubled them), so this is O(n),
      self-delimiting, and provably unambiguous.

    Correctness comes from the sentinel encoding, not the ``children`` list: the markers the scan finds
    correspond to ``node["children"]`` in order, but a marker is recognized structurally. This exactly
    inverts :func:`build_tree` (which escaped interior literals and wrote one ``\\x1e<key>\\x1e`` per
    child), so ``reconstruct(root, {n["key"]: n for n in nodes}) == full_text`` byte-exact.
    """
    node = nodes_by_key[key]
    if not node["children"]:
        return node["value"]  # leaf / frontier: raw content, verbatim (never decoded)
    value = node["value"]
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        j = value.find(_MARK, i)
        if j == -1:
            out.append(value[i:])  # tail literal (no more sentinels)
            break
        out.append(value[i:j])  # literal run before the sentinel (contains no _MARK)
        if j + 1 < n and value[j + 1] == _MARK:
            out.append(_MARK)  # doubled sentinel → one literal _MARK
            i = j + 2
        else:
            e = value.find(_MARK, j + 1)  # closing sentinel of a real marker
            child_key = value[j + 1 : e].split()[0]  # strip the ``~Nchars`` size annotation → bare node key
            out.append(reconstruct(child_key, nodes_by_key))  # the child's reconstructed subtree
            i = e + 1
    return "".join(out)


def reconstruct_bounded(key: str, nodes_by_key: Mapping[str, dict], *, max_chars: int) -> str:
    """Reconstruct ``key`` byte-exact, aborting before more than ``max_chars`` are materialized.

    This is the cold-reveal counterpart to :func:`reconstruct`: persisted interior nodes need recursive
    assembly, but the expand seam must never allocate an unbounded result merely to discover that it is
    above its reveal ceiling. Missing children, malformed markers, cycles, and oversize content raise
    ``ValueError`` so the caller can fall back to a one-level stub.
    """
    active: set[str] = set()

    def walk(node_key_: str) -> str:
        if node_key_ in active:
            raise ValueError(f"cycle while reconstructing {node_key_}")
        try:
            node = nodes_by_key[node_key_]
        except KeyError as exc:
            raise ValueError(f"missing child {node_key_}") from exc
        active.add(node_key_)
        try:
            if not node["children"]:
                value = node["value"]
                if len(value) > max_chars:
                    raise ValueError("reconstruction exceeds reveal ceiling")
                return value

            value = node["value"]
            out: list[str] = []
            size = 0
            i = 0
            while i < len(value):
                j = value.find(_MARK, i)
                if j == -1:
                    chunk = value[i:]
                    size += len(chunk)
                    if size > max_chars:
                        raise ValueError("reconstruction exceeds reveal ceiling")
                    out.append(chunk)
                    break
                literal = value[i:j]
                size += len(literal)
                if size > max_chars:
                    raise ValueError("reconstruction exceeds reveal ceiling")
                out.append(literal)
                if j + 1 < len(value) and value[j + 1] == _MARK:
                    size += 1
                    if size > max_chars:
                        raise ValueError("reconstruction exceeds reveal ceiling")
                    out.append(_MARK)
                    i = j + 2
                    continue
                end = value.find(_MARK, j + 1)
                if end == -1:
                    raise ValueError("unterminated child marker")
                child_key = value[j + 1 : end].split()[0]
                child = walk(child_key)
                size += len(child)
                if size > max_chars:
                    raise ValueError("reconstruction exceeds reveal ceiling")
                out.append(child)
                i = end + 1
            return "".join(out)
        finally:
            active.remove(node_key_)

    if max_chars < 0:
        raise ValueError("max_chars must be non-negative")
    return walk(key)


# --- peek --------------------------------------------------------------------------------------
def peek(content: str, *, depth: int, base_budget: int) -> str:
    """A human-readable preview of ``content`` cut ONE more level (never stored anywhere).

    Runs :func:`_cut` on ``content`` at ``budget(depth, base=base_budget)`` and renders the result:
    literal parts are shown VERBATIM, and each ``Hole`` is shown as the elision marker :data:`_PEEK_ELISION`
    (``⟨…⟩``). So a peek of a stubbed value looks like ``head text ⟨…⟩ tail text`` — the literal
    skeleton at this level with each drilled-away child collapsed to a single ``⟨…⟩``. (Distinct from
    the stored ``value``'s ``\x1e<key> ~Nchars\x1e`` markers, which address a real child node; a peek shows no keys.)
    """
    parts = _cut(content, budget(depth, base=base_budget))
    return "".join(_PEEK_ELISION if isinstance(p, Hole) else p for p in parts)


# --- worker-facing render (k8) -----------------------------------------------------------------
# The bracket pair a hole renders as in the worker-facing stub: ``<key ~Nchars>`` (the k2 stub format
# ``[tool_result key=k0] A B <k1 ~340chars> K L``). The ``~Nchars`` is the child's size hint so the LLM can
# prioritize which hole to drill. Distinct from the STORED ``\x1e<key> ~Nchars\x1e`` sentinel form
# (:func:`_marker`) and from :func:`peek`'s keyless ``⟨…⟩`` elision — a ``<key ~Nchars>`` hole is drillable:
# the worker feeds the KEY straight back to ``expand_tool_result`` (which strips the ``~Nchars`` annotation).
_HOLE_OPEN, _HOLE_CLOSE = "<", ">"


def render_stub(value: str) -> str:
    """Render a stored node ``value`` into the worker-facing stub, one level: each ``\\x1e<key> ~Nchars\\x1e``
    child marker becomes a drillable ``<key ~Nchars>`` hole (annotation kept — it's the child's size hint so
    the LLM can prioritize which to drill); each DOUBLED ``\\x1e\\x1e`` un-escapes to one literal ``\\x1e``;
    literal runs are emitted verbatim.

    This is the k8 expand seam's presenter — the inverse of :func:`build_subtree`'s interior encoding, but
    STOPPING at the child (emit its key + size as a hole) instead of recursing into it (:func:`reconstruct`),
    so the worker sees exactly one bounded level with each drilled-away child addressable by ``<key ~Nchars>``
    (the expand seam strips the ``~Nchars`` back off the key it feeds to ``expand_tool_result``). A
    childless leaf/frontier ``value`` has no lone ``\\x1e`` (it is stored raw, never escaped), so it is
    returned VERBATIM — a genuine leaf IS its full content. Same O(n) self-delimiting scan as
    :func:`reconstruct`: interior literals doubled every ``\\x1e``, so a lone ``\\x1e`` is always a marker.
    """
    if _MARK not in value:
        return value  # leaf / frontier: raw content, verbatim (no markers to render)
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        j = value.find(_MARK, i)
        if j == -1:
            out.append(value[i:])  # tail literal (no more sentinels)
            break
        out.append(value[i:j])  # literal run before the sentinel (contains no lone _MARK)
        if j + 1 < n and value[j + 1] == _MARK:
            out.append(_MARK)  # doubled sentinel → one literal _MARK
            i = j + 2
        else:
            e = value.find(_MARK, j + 1)  # closing sentinel of a real marker
            if e == -1:
                out.append(value[j:])  # dangling sentinel: emit remaining raw text VERBATIM, no hole
                break
            hole = value[j + 1 : e]  # ``key ~Nchars`` — kept WHOLE so the LLM sees each hole's child size
            out.append(f"{_HOLE_OPEN}{hole}{_HOLE_CLOSE}")  # drillable ``<key ~Nchars>`` hole (NOT recursed)
            i = e + 1
    return "".join(out)


def child_keys(value: str) -> list[str]:
    """The immediate child node keys embedded in an INTERIOR node's ``value`` (its ``\\x1e<key> ~Nchars\\x1e``
    markers, with the ``~Nchars`` size annotation stripped back to the bare key), in order. A DOUBLED
    ``\\x1e\\x1e`` is an escaped literal sentinel, not a marker, and is skipped; a childless leaf/frontier
    value (no lone ``\\x1e``) yields ``[]``.

    Matches ``node["children"]`` (the DB carries the same list explicitly), but derives it straight from the
    RAM ``value`` — which is all :class:`~scigent.tool_cache.cache.CacheEntry` keeps — so k8's expand seam can
    fire its prefetch-ahead trigger on a warm node without a DB round-trip. Same O(n) self-delimiting scan as
    :func:`render_stub` / :func:`reconstruct`."""
    keys: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        j = value.find(_MARK, i)
        if j == -1:
            break
        if j + 1 < n and value[j + 1] == _MARK:
            i = j + 2  # doubled sentinel → escaped literal, not a marker
            continue
        e = value.find(_MARK, j + 1)
        if e == -1:
            break  # dangling sentinel (shouldn't happen in a well-formed interior value)
        keys.append(value[j + 1 : e].split()[0])  # strip the ``~Nchars`` size annotation → bare node key
        i = e + 1
    return keys


# Re-exported helpers the driver builds on, so downstream (k4+) can import them from one place.
__all__ = [
    "PREFETCH_AHEAD",
    "budget",
    "node_key",
    "build_subtree",
    "build_tree",
    "reconstruct",
    "render_stub",
    "child_keys",
    "peek",
    "untile",
    "bound_text",
]
