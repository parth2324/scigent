"""Structured stubber — JSON + Python-literal + markup (XML/HTML) skeleton splitter (epic k / k2,
SOFT-1719).

The *structured* ``kind`` is a **family**: ``segment`` routes JSON, Python-literal mappings/sequences,
**and** markup (XML/HTML) here (tagged by its ``fmt`` dialect). This module is one stubber
(``kind = "structured"``) with three shape-identical paths — pick the path by the ``fmt`` dialect hint /
what the region actually is, then level ONE level of children the same way:

    keep the first-few + last-few members verbatim, merge the MIDDLE members into ONE hole — by
    position (NOT by size), and a kept-but-large member becomes its own Hole.

**Container path** (JSON + Python literals, PARSER-FREE). ``segment`` gives ``fmt="json"`` or
``fmt="python"`` for a balanced ``{…}``/``[…]`` (the ``python`` dialect when it saw a single-quoted
string or a ``#`` comment). We do NOT re-parse — ``_container_member_spans`` walks the ORIGINAL text
once, tracking bracket depth + string literals (both ``'`` and ``"``) + backslash escapes, and splits at
**top-level commas**; each member span is the whole tight ``key: value`` / element slice. This handles
JSON and Python literals uniformly (single/double quotes, barewords, ``True``/``False``/``None``,
``**unpack``) with one iterative scanner — so it cannot ``RecursionError``/``MemoryError`` on deep
input (unlike ``raw_decode``/``ast``). Then the shared ``_tile``. Bareword-key dicts (``{a: 1}``) never
reach here — ``segment`` leaves those ``general``.

**Markup path**. The region is a single root element ``<root …> …children… </root>`` (or a
self-closing / void / rawtext root). We treat the root's **open tag and close tag as the literal
frame** and the root's **immediate (depth-1) child elements** as the members — then apply the *same*
``_tile`` machinery. Interleaved text between children stays literal glue. A **rawtext** root
(``<script>``/``<style>``) has opaque content: its whole inner body is one member (a Hole if large,
else a leaf). Void/self-closing children (``<br>``, ``<img/>``) don't open a level, so they never
break a span. Comments / CDATA / PIs / declarations are skipped. Span finding reuses the segmenter's
tag helpers (``_scan_tag``, ``_tag_name``, ``_VOID``, ``_RAWTEXT``, ``_find_rawtext_close``) so this
splitter and ``segment`` agree byte-for-byte on tag boundaries.

Tiling (both paths, one level, via ``_tile``):

  ``[ open frame (bracket / root open tag) + leading literal ]``
  ``[ kept head members (literal | Hole) w/ literal separators ][ Hole(middle raw span) ]``
  ``[ kept tail members ][ trailing literal incl. closing bracket / root close tag ]``

- A KEPT member is left **literal** when its span length ``<= budget``; when ``> budget`` it becomes
  its **own** ``Hole(text[start:end])`` — the driver recurses into it (for markup its full
  ``<child>…</child>`` span; for a JSON array element / object member its ``[start:end)`` slice).
- The MIDDLE members collapse to **ONE** ``Hole`` spanning ``text[first_middle_start:last_middle_end]``
  — a contiguous RAW span (a JSON fragment or a run of sibling markup). We deliberately do NOT add
  brackets / synthesize a wrapper (that would break byte-exact tiling).

**Termination.** Every hole is a strict sub-span of ``text``: a kept member excludes at least the
outer frame + structural glue, and the middle fragment excludes the frame and the kept head/tail. No
``Hole.content`` ever equals the whole ``text``.

**Never raises.** ``segment`` routes valid JSON, a Python literal, *or* markup here, but any positional
surprise (decode / parse error, unbalanced tags, a degenerate element) degrades to a leaf ``(text,)``
rather than raising.
"""

from __future__ import annotations

import heapq

from scigent.tool_cache._base import Hole, Part, get_stubber, register_stubber
from scigent.tool_cache.bias import PROFILES, Unit, grow_window, seed_index
from scigent.tool_cache.segment import (
    _RAWTEXT,
    _VOID,
    _find_rawtext_close,
    _scan_tag,
    _tag_name,
)

_WS = " \t\n\r"

# What one elided run costs to render, used only to PRICE a candidate keep-set. The exact width depends
# on the child's size (``<key ~Nchars>``); a flat estimate is plenty for selection and keeps pricing
# O(1) per candidate. Deliberately a low estimate: under-counting lets a marginal keep through, while
# over-counting would hide more than necessary.
_STUB_COST_EST = 24


def _skip_ws(text: str, idx: int) -> int:
    """Return the index of the first non-whitespace char at/after ``idx`` (clamped to ``len``)."""
    n = len(text)
    while idx < n and text[idx] in _WS:
        idx += 1
    return idx


# How much more literal the scattered "elide the largest members" candidate must show before it is
# preferred over the contiguous window, and how many extra holes it may introduce doing so. The pair
# exists because literal share and hole count trade against each other, and only literal was measured
# when the window replaced main's cost-ordered selection: the window bought a 466 -> 9 collapse in
# sub-40-char holes, and preferring the scattered candidate on literal alone would hand that back.
_SCATTER_MARGIN = 1.15
_SCATTER_EXTRA_HOLES = 2


class StructuredStubber:
    """Pure, stateless structured (JSON + markup) skeleton splitter. See module docstring and
    :mod:`scigent.tool_cache._base`."""

    kind = "structured"

    def split(self, text: str, *, budget: int, fmt: str = "") -> tuple[Part, ...]:
        # ``fmt`` from segment: "json" | "python" | "markup" | "". "markup" -> the markup path; a
        # container dialect ("json"/"python"/"") -> a PARSER-FREE top-level member scan. No json/ast:
        # segment already gave the dialect and balanced the region, so we split by structure alone —
        # which is what makes this crash-safe (no raw_decode/ast to blow the stack on deep nesting).
        # Leaf: fits the budget outright — nothing worth eliding.
        if len(text) <= budget:
            return (text,)
        if fmt == "markup":
            return self._split_markup(text, budget=budget)
        spans = self._container_member_spans(text)
        if not spans:  # scalar / empty / not a container / positional surprise -> leaf.
            return (text,)
        return self._tile(text, spans, budget=budget)  # container: profile chosen from the opener

    # === container member scan (JSON + Python literals, parser-free) ============================
    def _container_member_spans(self, text: str) -> list[tuple[int, int]]:
        """Top-level member ``[start, end)`` spans of a balanced ``{…}`` / ``[…]`` / ``(…)`` container,
        WITHOUT a parser — split at top-level commas, tracking bracket depth + string literals (both
        ``'`` and ``"``) + ``\\`` escapes. Members are tight (no surrounding whitespace); for a mapping
        the span is the whole ``key: value`` slice (literals between members are only ``,`` / ws / the
        outer brackets, so the skeleton stays coherent). Handles JSON and Python literals uniformly
        (single/double quotes, barewords, ``True``/``False``/``None``). Being iterative it cannot
        ``RecursionError``/``MemoryError`` on deep input. Returns ``[]`` for a non-container / empty
        container / any surprise (caller degrades to a leaf)."""
        n = len(text)
        i = _skip_ws(text, 0)
        if i >= n or text[i] not in "{[(":
            return []
        i += 1  # past the opener
        spans: list[tuple[int, int]] = []
        depth = 0
        quote = ""
        member_start: int | None = None
        last_nonws = -1
        while i < n:
            c = text[i]
            if quote:
                if c == "\\":
                    i += 2
                    continue
                if c == quote:
                    quote = ""
                last_nonws = i
                i += 1
                continue
            if c in "\"'":  # a string literal opens (either quote kind)
                quote = c
                if member_start is None:
                    member_start = i
                last_nonws = i
                i += 1
                continue
            if c in " \t\r\n":
                i += 1
                continue
            if depth == 0 and c == ",":  # end of a top-level member
                if member_start is not None:
                    spans.append((member_start, last_nonws + 1))
                member_start = None
                i += 1
                continue
            if depth == 0 and c in "}])":  # closed the top-level container
                if member_start is not None:
                    spans.append((member_start, last_nonws + 1))
                return self._monotonic(spans)
            if member_start is None:  # first content char of a member
                member_start = i
            if c in "{[(":
                depth += 1
            elif c in "}])":
                depth -= 1
            last_nonws = i
            i += 1
        return []  # unterminated — segment gives a balanced region, so this shouldn't happen

    @staticmethod
    def _monotonic(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Verify the member spans are strictly increasing and non-overlapping (tiling requires it);
        return ``[]`` on any surprise so the caller degrades to a leaf rather than emitting a bad tile."""
        last_end = -1
        for start, end in spans:
            if start < last_end or end <= start:
                return []
            last_end = end
        return spans

    # === Markup path (XML/HTML) =================================================================
    def _split_markup(self, text: str, *, budget: int) -> tuple[Part, ...]:
        """Level a single markup root element one level over its depth-1 children.

        Frame = the root open tag + close tag (kept literal). Members = the root's immediate child
        elements (depth-1 ``<child>…</child>`` spans); interleaved text stays literal glue. Rawtext
        root (``<script>``/``<style>``) -> its whole inner body is one member. When the markup can't be
        cleanly framed/child-split (unterminated tag, optional-close children like ``<ul><li>…<li>…``
        the per-child extent can't bound, etc.) it degrades to a general line-split rather than an
        over-budget leaf, so it still drills (``split`` only calls this over budget)."""
        frame = self._root_frame(text)
        if frame is None:
            return get_stubber("general").split(text, budget=budget)  # can't frame -> line-split
        content_start, content_end, rawtext = frame
        if rawtext:
            # Opaque body: one member spanning the inner content. Elide if large, else leaf (the whole
            # is over budget only because of the tags — a small body isn't worth drilling).
            if content_start >= content_end or content_end - content_start <= budget:
                return (text,)
            return (
                text[:content_start],
                Hole(text[content_start:content_end]),
                text[content_end:],
            )
        spans = self._child_element_spans(text, content_start, content_end)
        if not spans:  # no cleanly-bounded depth-1 children -> line-split rather than a leaf
            return get_stubber("general").split(text, budget=budget)
        return self._tile(text, spans, budget=budget, profile="markup")

    def _root_frame(self, text: str) -> tuple[int, int, bool] | None:
        """Find the root element and return ``(content_start, content_end, rawtext)`` where
        ``[content_start, content_end)`` is the root's inner content (between its open tag and matching
        close tag) and ``rawtext`` flags a ``<script>``/``<style>`` root (opaque body).

        Skips leading comments / CDATA / PIs / declarations / whitespace to the root ``<name …>`` start
        tag. Returns None for a self-closing / void root (no content -> leaf) or any positional surprise
        (unterminated tag, no matching close, trailing content after the root close)."""
        n = len(text)
        i = _skip_ws(text, 0)
        # Skip any leading comments / CDATA / PIs / declarations before the root element.
        i = self._skip_prologue(text, i)
        if i is None or i >= n or text[i] != "<":
            return None
        if text.startswith("</", i):  # a close tag can't open the root.
            return None
        name = _tag_name(text, i + 1)
        if not name:
            return None
        open_end, self_close = _scan_tag(text, i)
        if open_end is None:
            return None
        if self_close or name in _VOID:
            return None  # no content to level -> leaf.
        if name in _RAWTEXT:
            close = _find_rawtext_close(text, open_end, name)
            if close is None:
                return None
            close_tag_start = self._rawtext_close_start(text, open_end, close, name)
            if close_tag_start is None:
                return None
            if _skip_ws(text, close) != n:  # trailing content after the root close -> bail.
                return None
            return (open_end, close_tag_start, True)
        # A normal element root: walk to its matching close tag at depth 0.
        content_end = self._matching_close_start(text, open_end, name)
        if content_end is None:
            return None
        return (open_end, content_end, False)

    @staticmethod
    def _skip_prologue(text: str, i: int) -> int | None:
        """Advance past leading comments / CDATA / PIs / declarations (and the whitespace between
        them) to the first char of the root start tag. None on an unterminated construct."""
        n = len(text)
        while i < n:
            i = _skip_ws(text, i)
            if i >= n or text[i] != "<":
                return i
            if text.startswith("<!--", i):
                k = text.find("-->", i + 4)
                if k == -1:
                    return None
                i = k + 3
                continue
            if text.startswith("<![CDATA[", i):
                k = text.find("]]>", i + 9)
                if k == -1:
                    return None
                i = k + 3
                continue
            if text.startswith("<?", i):
                k = text.find("?>", i + 2)
                if k == -1:
                    return None
                i = k + 2
                continue
            if text.startswith("<!", i):  # doctype / declaration
                k = text.find(">", i + 2)
                if k == -1:
                    return None
                i = k + 1
                continue
            return i  # a real start (or close) tag.
        return None

    def _matching_close_start(self, text: str, start: int, root_name: str) -> int | None:
        """From ``start`` (just after the root open tag), walk the inner content honoring nesting,
        void/self-close, rawtext, and comment/CDATA/PI/declaration skips, returning the index where the
        root's matching ``</root_name>`` BEGINS (its ``<``). None if the root never closes, or if there
        is trailing content after that close tag."""
        n = len(text)
        i = start
        stack: list[str] = [root_name]
        while i < n:
            if text[i] != "<":
                i += 1
                continue
            skipped = self._skip_non_tag(text, i)
            if skipped is not None:
                if skipped == -1:
                    return None  # unterminated comment/CDATA/PI/decl.
                i = skipped
                continue
            if text.startswith("</", i):
                name = _tag_name(text, i + 2)
                end, _ = _scan_tag(text, i)
                if end is None:
                    return None
                if len(stack) == 1 and name == root_name:  # closing the root.
                    if _skip_ws(text, end) != n:  # trailing content after root close -> bail.
                        return None
                    return i
                if name in stack:  # lenient pop-through (optional closes).
                    while stack and stack.pop() != name:
                        pass
                i = end
                continue
            # start tag
            name = _tag_name(text, i + 1)
            end, self_close = _scan_tag(text, i)
            if end is None:
                return None
            if name in _RAWTEXT and not self_close:
                close = _find_rawtext_close(text, end, name)
                if close is None:
                    return None
                i = close  # rawtext body is opaque; skip past its close tag.
                continue
            if self_close or name in _VOID:
                i = end  # void/self-close doesn't push a level.
                continue
            stack.append(name)
            i = end
        return None

    @staticmethod
    def _rawtext_close_start(text: str, open_end: int, close_after: int, name: str) -> int | None:
        """Given the index ``close_after`` just AFTER the rawtext ``</name>``, return the index where
        that close tag BEGINS (its ``<``). We locate it by the last ``</name`` at/after ``open_end`` and
        before ``close_after``. None on surprise."""
        needle = "</" + name
        low = text.lower()
        k = low.rfind(needle, open_end, close_after)
        if k == -1:
            return None
        return k

    def _child_element_spans(self, text: str, start: int, end: int) -> list[tuple[int, int]]:
        """``[cs, ce)`` of each DEPTH-1 child ELEMENT inside ``text[start:end)`` (the root's inner
        content), in source order. Text between children (and comments/CDATA/PIs) is NOT a member — it
        stays literal glue in the tiling. Void/self-closing children are their own single-tag spans;
        rawtext children span through their close tag; nested descendants are absorbed into their
        depth-1 ancestor's span. Returns ``[]`` on any positional surprise (caller degrades to leaf)."""
        spans: list[tuple[int, int]] = []
        n = end
        i = start
        while i < n:
            if text[i] != "<":
                i += 1
                continue
            skipped = self._skip_non_tag(text, i)
            if skipped is not None:
                if skipped == -1:
                    return []
                i = skipped
                continue
            if text.startswith("</", i):
                # A stray close tag at depth 1 (optional-close sibling boundary): not a child open.
                cend, _ = _scan_tag(text, i)
                if cend is None:
                    return []
                i = cend
                continue
            # A depth-1 child start tag: capture its full element span.
            child_end = self._element_extent(text, i, n)
            if child_end is None:
                return []
            spans.append((i, child_end))
            i = child_end
        return spans

    def _element_extent(self, text: str, j: int, limit: int) -> int | None:
        """From a start tag ``<name …>`` at ``j``, return the index just after the element (after its
        matching close tag, or after the tag itself for void/self-close, or after its close for
        rawtext). Bounded by ``limit`` (the root's content end). None on surprise.

        Mirrors ``segment._markup_extent``'s stack walk but for a SINGLE element rooted at ``j``."""
        n = limit
        name0 = _tag_name(text, j + 1)
        if not name0:
            return None
        open_end, self_close = _scan_tag(text, j)
        if open_end is None or open_end > n:
            return None
        if name0 in _RAWTEXT and not self_close:
            close = _find_rawtext_close(text, open_end, name0)
            if close is None or close > n:
                return None
            return close
        if self_close or name0 in _VOID:
            return open_end
        stack: list[str] = [name0]
        i = open_end
        while i < n:
            if text[i] != "<":
                i += 1
                continue
            skipped = self._skip_non_tag(text, i)
            if skipped is not None:
                if skipped == -1:
                    return None
                i = skipped
                continue
            if text.startswith("</", i):
                name = _tag_name(text, i + 2)
                cend, _ = _scan_tag(text, i)
                if cend is None or cend > n:
                    return None
                if name in stack:
                    while stack and stack.pop() != name:
                        pass
                if not stack:
                    return cend
                i = cend
                continue
            name = _tag_name(text, i + 1)
            cend, sc = _scan_tag(text, i)
            if cend is None or cend > n:
                return None
            if name in _RAWTEXT and not sc:
                close = _find_rawtext_close(text, cend, name)
                if close is None or close > n:
                    return None
                i = close
                continue
            if sc or name in _VOID:
                i = cend
                continue
            stack.append(name)
            i = cend
        return None  # element never closed within the root's content.

    @staticmethod
    def _skip_non_tag(text: str, i: int) -> int | None:
        """If ``text[i:]`` opens a comment / CDATA / PI / declaration, return the index just past it
        (or -1 if unterminated). Return None if ``i`` is a real element start/close tag."""
        if text.startswith("<!--", i):
            k = text.find("-->", i + 4)
            return k + 3 if k != -1 else -1
        if text.startswith("<![CDATA[", i):
            k = text.find("]]>", i + 9)
            return k + 3 if k != -1 else -1
        if text.startswith("<?", i):
            k = text.find("?>", i + 2)
            return k + 2 if k != -1 else -1
        if text.startswith("<!", i):  # doctype / declaration
            k = text.find(">", i + 2)
            return k + 1 if k != -1 else -1
        return None

    # === shared: head/tail partition + tiling (used by BOTH paths) ==============================
    @staticmethod
    def _partition(spans: list[tuple[int, int]], *, budget: int) -> tuple[int, int]:
        """Pick how many members to keep from the FRONT (``head``) and the BACK (``tail``).

        Greedily accumulate member span lengths from the front until the kept head reaches
        ~``budget // 2`` chars, and from the back until the kept tail reaches ~``budget // 2`` chars;
        members strictly between are the middle. Head and tail never overlap (capped at ``n``). At
        least one member is always kept on each side that has room, so the skeleton shows real
        first/last members. Returns ``(head, tail)`` member COUNTS with ``head + tail <= n``."""
        n = len(spans)
        half = max(1, budget // 2)  # always allow at least one member's worth on each side

        head = 0
        kept = 0
        while head < n:
            kept += spans[head][1] - spans[head][0]
            head += 1
            if kept >= half:
                break

        tail = 0
        kept = 0
        # walk from the back, but never past where the head already claimed.
        while head + tail < n:
            idx = n - 1 - tail
            kept += spans[idx][1] - spans[idx][0]
            tail += 1
            if kept >= half:
                break
        return head, tail

    def _tile(
        self, text: str, spans: list[tuple[int, int]], *, budget: int, profile: str = "container"
    ) -> tuple[Part, ...]:
        """Partition ``text`` into literal/hole parts by char offset, keeping the members the bias
                order prefers and merging each run of elided members into ONE hole.

                Selection is delegated to :mod:`scigent.tool_cache.bias` — cost-ordered for containers, plus an
                opaque-tag demotion for markup — so *which* members survive is a policy decision made in one
                place rather than a positional walk baked in here. The cut boundaries are unchanged: every hole
                still starts and ends on a member boundary.

                Everything outside a member (brackets, separators, the root's open/close tags) stays literal,
                and glue *inside* an elided run rides in that run's hole so the tiling stays byte-exact.

        Consecutive elided members always merge into ONE hole — an adjacent pair of markers
                would spend two keys to hide one contiguous stretch, and a run of siblings is exactly what the
                k2 middle hole always was. An interior split must yield at least one hole (``split`` only calls this when the text is over
                budget, so an all-literal result would be the R2-m4 under-stub). When the budget was generous
                enough to keep everything, the LEAST-preferred member is elided instead — the bias order
                already says which one that is. Falls back to a leaf only for a degenerate single member.
        """
        units = [Unit(index=i, start=a, end=b) for i, (a, b) in enumerate(spans)]
        if profile == "container":
            # Free discriminator: `{` means heterogeneous named fields whose ORDER the author chose,
            # `[` means interchangeable elements. They want opposite biases — see PROFILES.
            opener = text[_skip_ws(text, 0) : _skip_ws(text, 0) + 1]
            profile = "object" if opener == "{" else "container"
        biases = PROFILES.get(profile, PROFILES["container"])

        # `budget` bounds LITERAL text everywhere else in this system (`split` leafs at
        # ``len(text) <= budget``), so markers are deliberately not priced here — doing so would silently
        # redefine what the budget means.
        #
        # Selection is a CONTIGUOUS WINDOW grown from the bias-preferred unit, not a scattered keep-set.
        # Two reasons. Cost: a contiguous kept range hides exactly two runs (everything before it and
        # everything after), so a candidate prices in O(1) and the whole walk is O(n) — the previous
        # scattered greedy re-priced the entire member list per candidate, which was O(n^2) and measured
        # 4.7s on a 10,000-member array against 0.034s for the positional cut it replaced. `put` builds
        # the top stub on the tool-call thread, so that was ~1.2s of user-visible latency on the 151k
        # results this cache really sees. Legibility: a window renders as at most TWO holes, one on each
        # side of a coherent stretch, rather than a scatter of markers hiding one member each.
        n = len(units)
        starts = [u.start for u in units]
        ends = [u.end for u in units]
        span_start = starts[0]

        # The LAST member is anchored whenever there are three or more: this stubber's contract is
        # "show prefix and suffix, hide the middle", and a bare prefix window loses where the container
        # ENDS — for an array that is how a reader sees its extent, and for an object it is the closing
        # field. Anchoring keeps the elision a single middle run (one hole, as k2 always had) and costs
        # nothing asymptotically: what is hidden stays at most two contiguous runs, so pricing is O(1)
        # and the growth walk is O(n).
        tail: int | None = n - 1 if n >= 3 else None

        seed = seed_index(text, units, biases)

        def literal_for(lo: int, hi: int, anchor: int | None) -> int:
            """Literal chars if units[lo..hi] plus ``anchor`` are kept and everything else is elided.
            O(1) — what is hidden is the run before ``lo`` and the run between ``hi`` and the anchor."""
            hidden = 0
            if lo > 0:
                hidden += ends[lo - 1] - span_start
            stop = (anchor - 1) if anchor is not None else (n - 1)
            if hi < stop:
                hidden += ends[stop] - starts[hi + 1]
            return len(text) - hidden

        # Anchor the tail if the seed can afford to share the level with it; otherwise drop the anchor
        # before giving up any CONTENT. Order matters: the anchor is a legibility nicety (it shows where
        # the container ends), while the seed is the content the bias actually chose, so a tight budget
        # must sacrifice the anchor first. Getting this backwards elided everything and served a bare
        # `{}` frame.
        if tail is not None and seed >= tail:
            seed = tail - 1  # the tail is kept anyway — grow from just inside it
        if tail is not None and literal_for(seed, seed, tail) > budget:
            tail = None

        keep: set[int]
        if literal_for(seed, seed, tail) > budget and n >= 2:
            # Keeping a unit the budget cannot afford is an UNDER-stub, and under-stubbing is the worse
            # failure — over-stubbing merely hides more, at one marker. For a node with real alternatives
            # elide EVERYTHING into one run (still a strict sub-span of the framed text, still drillable).
            # A single-member node is the exception: nothing to choose between, so a leaf is honest.
            keep = set()
        else:
            grow_units = units[:tail] if tail is not None else units
            lo, hi = grow_window(grow_units, seed, fits=lambda a, b: literal_for(a, b, tail) <= budget)
            keep = set(range(lo, hi + 1))
            if tail is not None:
                keep.add(tail)

        # SECOND CANDIDATE: keep everything except the LARGEST members.
        #
        # A contiguous window cannot cherry-pick cheap members spread through a heterogeneous object —
        # it takes them in order and stops at the first expensive one. Measured against main on real
        # traffic, that cost one job-submit tool 44 points of literal share on 114 of its 118
        # results (0.745 -> 0.303), and turned five non-frame views into frames. Eliding the largest
        # members instead keeps every cheap field visible, which is what main's cost-ordered selection
        # did before the rewrite.
        #
        # Heap, not sort: heapify is O(n) and only the k largest are popped, so this is O(n + k log n)
        # and never the O(n^2) of re-pricing a keep-set per candidate (4.7s on 10,000 members).
        def exact_literal(kept: set[int]) -> int:
            """Literal chars for an ARBITRARY keep-set: total minus each elided RUN, glue included.
            O(n), and it must charge runs rather than members because adjacent elisions also hide the
            glue between them — which is exactly why the greedy estimate below is conservative."""
            hidden = 0
            i = 0
            while i < n:
                if i in kept:
                    i += 1
                    continue
                j = i
                while j + 1 < n and (j + 1) not in kept:
                    j += 1
                hidden += ends[j] - starts[i]
                i = j + 1
            return len(text) - hidden

        need = len(text) - budget
        if need > 0 and n > 1:
            heap = [(-(u.end - u.start), i) for i, u in enumerate(units)]
            heapq.heapify(heap)
            drop: set[int] = set()
            hidden_est = 0
            # Summing member spans UNDER-estimates what a run hides (it omits the glue), so it is
            # conservative in the safe direction: once the estimate clears `need`, the exact literal is
            # at or under budget. Verified below rather than assumed.
            while heap and hidden_est < need:
                size, i = heapq.heappop(heap)
                drop.add(i)
                hidden_est += -size
            if drop and len(drop) < n:
                cand = set(range(n)) - drop
                cand_lit = exact_literal(cand)
                keep_lit = exact_literal(keep) if keep else 0
                # A scattered keep-set emits one hole per GAP, where a window emits at most two, and a
                # scatter of markers reads worse than one coherent elision. So the candidate has to win
                # by a MATERIAL margin and must not fragment the view: pure literal-maximisation would
                # quietly give back the tiny-hole collapse (466 -> 9) the window bought.
                cand_runs = _count_runs(cand, n)
                keep_runs = _count_runs(keep, n) if keep else 1
                if (
                    cand_lit <= budget
                    and cand_lit > keep_lit * _SCATTER_MARGIN
                    and cand_runs <= keep_runs + _SCATTER_EXTRA_HOLES
                ):
                    keep = cand

        # An interior split must yield at least one hole: `split` only calls this when the text is over
        # budget, so an all-literal result would be the R2-m4 under-stub. If the window plus the anchor
        # covers every member, drop the member the bias ranks last — the order already says which.
        if len(keep) == n and n > 1:
            keep.discard(max(range(n), key=lambda i: (units[i].size, -i)))

        parts: list[Part] = []
        cursor = 0
        i = 0
        while i < len(units):
            u = units[i]
            if i in keep:
                if u.start > cursor:
                    parts.append(text[cursor : u.start])  # glue before a kept member stays literal
                parts.append(text[u.start : u.end])
                cursor = u.end
                i += 1
                continue
            j = i
            while j + 1 < len(units) and (j + 1) not in keep:
                j += 1  # extend the elided run; glue between them rides in the hole
            run_start, run_end = units[i].start, units[j].end
            if run_start > cursor:
                parts.append(text[cursor:run_start])
            parts.append(Hole(text[run_start:run_end]))
            cursor = run_end
            i = j + 1
        if cursor < len(text):
            parts.append(text[cursor:])

        if not any(isinstance(p, Hole) and p.content != text for p in parts):
            return (text,)
        return tuple(parts)


def _count_runs(kept: set[int], n: int) -> int:
    """How many separate HOLES a keep-set renders as — one per contiguous run of elided members.

    This is the legibility cost that has to be weighed against literal share: a contiguous window emits
    at most two holes, while a scattered keep-set emits one per gap, and a scatter of markers reads worse
    than one coherent elision. Without this check, maximising literal alone would give back the tiny-hole
    collapse (466 -> 9 sub-40-char holes) that the window bought.
    """
    runs = 0
    i = 0
    while i < n:
        if i in kept:
            i += 1
            continue
        runs += 1
        while i < n and i not in kept:
            i += 1
    return runs


register_stubber(StructuredStubber())
