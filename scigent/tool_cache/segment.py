"""One-pass soft multi-region segmenter (epic k / k2, SOFT-1719).

``segment(text)`` returns the typed *tiling* of ``text``: an ordered tuple of :class:`Region` that
partition the text contiguously (``"".join(r.text) == text`` byte-exact). ``general`` is the
substrate; embedded ``structured`` (a family — JSON, XML/markup) and ``code`` (Python for now) spans
are *specialized out* when a candidate opener is confirmed. Downstream, the split/budget machinery
turns regions into literal/`Hole` parts and recurses into each — so this pass is only the top level of
one axis.

**Parser-free by design.** The scan uses **no** ``json.loads`` / ``ast`` / ``ElementTree`` — a single
linear pass with hand-rolled, incremental extent finders:

- **``{``/``[``** → :func:`find_extent`: a string/escape/depth-aware bracket scan (no recursion, so it
  cannot ``RecursionError`` on deep input, and cannot ``MemoryError`` the way ``ast.parse`` does).
- **``<``** → :func:`_markup_extent`: a tag-name-stack scan (void/rawtext/optional-close aware).
- **fence** → delimiter-bounded; the language tag alone picks the kind (no content validation).
- **line-start ``def``/``class``/``import``/``@``** → :func:`_try_code`: indentation-bounded with
  top-level continuation, gated by **evidence** (a ``def``/``class`` needs a bracket-depth-0 ``:`` —
  balanced-paren signature) instead of ``ast``.

Detection is deliberately **soft**: a balanced ``{…}`` that isn't strictly valid JSON is still carved
``structured`` (the stubber degrades it). Correctness rests on **byte-exact tiling**, not on a parser:
a wrong guess is a coarser stub, never lossy.

**O(n).** The substrate scan jumps opener-to-opener (``_OPENER``). An extent scan only ever fails by
reaching EOF; on failure the caller either advances one char (a later opener may still succeed — this
is what stops a stray ``{``/``<tag>`` from *poisoning* the real region behind it) or, when the scan
proved nothing can balance (no closing token exists ahead), **skips to EOF** — the guard that keeps
``[``×N / ``<div>``×N / ``def ``×N junk linear instead of quadratic.
"""

from __future__ import annotations

import re
from typing import NamedTuple


class Region(NamedTuple):
    kind: str  # "general" | "structured" (JSON/XML/…) | "code" (Python for now)
    text: str  # exact substring of the input; regions tile the input contiguously
    fmt: str = ""  # migrated dialect hint for the stubber: "json" | "python" | "markup" | "" (general)


# candidate openers in the substrate: a code fence, a JSON/markup opener char, or a line-start
# Python signal (def/async def/class/import/from/decorator). The Python alternation is anchored at a
# line start (``(?m)^`` after optional indent) so its match position maps to the opener line for
# indentation math; a bare ``{``/``[``/``<``/fence keeps its own char-level handler.
_OPENER = re.compile(r"```|[{\[<]|(?m:^[ \t]*(?:async def |def |class |import |from |@))")
# Openers of a kind OTHER than the brace/markup that just failed. Used by the frontier-skip: when a
# failed extent scan proves its own kind cannot close anywhere ahead (no closing token), we skip to the
# next opener of a *different* kind (never past it) — so dense same-kind junk (``[``×N / ``<div>``×N)
# stays linear, yet a real region of another kind behind the junk is never skipped (no poisoning). The
# code path doesn't need one: a rejected code header just advances past its own line.
_NONBRACE_OPENER = re.compile(r"```|<|(?m:^[ \t]*(?:async def |def |class |import |from |@))")
_NONMARKUP_OPENER = re.compile(r"```|[{\[]|(?m:^[ \t]*(?:async def |def |class |import |from |@))")
_WS = " \t\r\n"
# leading-content prefixes that mark a strong Python opener at a line start (checked against the
# *stripped* line content — see ``_try_code``).
_PY_OPENERS = ("async def ", "def ", "class ", "import ", "from ", "@")

# Same-indent line prefixes that CONTINUE a code region (siblings in the same scope) so a whole
# module is one region. A statement keyword, a decorator, or an assignment/call all continue; a prose
# line ends the region. (See ``_looks_code_line`` / ``_try_code``'s top-level continuation.)
_CONT_KW = _PY_OPENERS + (
    "for ",
    "while ",
    "if ",
    "elif ",
    "else",
    "try",
    "except",
    "finally",
    "with ",
    "return",
    "yield",
    "raise",
    "assert ",
    "pass",
    "break",
    "continue",
    "global ",
    "nonlocal ",
    "del ",
    "await ",
    "match ",
    "case ",
)
_ASSIGN_CALL = re.compile(r"[A-Za-z_][\w.]*\s*[=(]")

# Cheap pre-filter for a ``{``/``[`` opener: the first non-ws char after the bracket must look like a
# value/key start, so a stray ``{ at line 5`` is rejected without a forward scan (and never gets a
# chance to swallow real data behind it). Single quotes are admitted so Python-literal mappings/lists
# (``{'a': 1}``) are carved too — ``find_extent`` then migrates the dialect to ``"python"``. Bareword
# keys (``{a: 1}``) stay out (too loose to admit safely); they fall to the general substrate.
_OBJ_NEXT = frozenset("\"'}")
_ARR_NEXT = frozenset("\"'{[]-tfn0123456789")

# HTML void elements (no close tag) and rawtext elements (content is opaque — `<`/braces inside
# are not markup). XML has neither, so an XML scan is the degenerate case of the same config.
_VOID = frozenset("area base br col embed hr img input keygen link meta param source track wbr".split())
_RAWTEXT = frozenset("script style textarea title".split())


# --- markup helpers (parser-free; also imported by the structured stubber) ----------------------
def _tag_name(text: str, i: int) -> str:
    """Read a (lowercased) tag name starting at ``i`` (the first char after ``<`` or ``</``)."""
    n = len(text)
    k = i
    while k < n and (text[k].isalnum() or text[k] in "-_:"):
        k += 1
    return text[i:k].lower()


def _find_rawtext_close(text: str, i: int, name: str) -> int | None:
    """Index just after the matching ``</name>`` for a rawtext element, scanning from ``i``.

    Locate each ``</`` with the C-level ``str.find`` and case-fold only the tiny ``len(name)``-char tag
    slice — NOT a ``text.lower()`` copy of the WHOLE input on every call. The old full-copy form was
    O(n) per call and, called once per rawtext element by ``_markup_extent`` (and the structured
    stubber), made rawtext-dense markup (``<script>x</script>`` × N) O(n²) in time and memory (CPLX-2).

    Same match set / order as the old ``low.find('</'+name)`` for **ASCII tag names** (the only
    real-world case — HTML/XML tag names are ASCII), and ``name`` is already lowercased by ``_tag_name``.
    It is deliberately NOT identical on pathological non-ASCII rawtext whose lowercasing *changes length*
    (e.g. U+0130 → two chars): there the old code returned an index into the length-shifted ``low`` and
    used it against ``text`` — an off-by-N mismatch. Indexing ``text`` directly (here) is byte-exact and
    correct. Byte-exact tiling holds either way (``segment`` always tiles); only the region boundary
    differs, and only on that pathological input (round-4 RAW-EQUIV-1, an accepted correction)."""
    nlen = len(name)
    k = text.find("</", i)
    while k != -1:
        if text[k + 2 : k + 2 + nlen].lower() == name:
            end, _ = _scan_tag(text, k)
            if end is not None:
                return end
        k = text.find("</", k + 2)
    return None


def _scan_tag(text: str, i: int) -> tuple[int | None, bool]:
    """From ``<`` at ``i``, scan to the tag's ``>`` respecting attribute quotes. Return
    (index_after_gt, is_self_closing) or (None, False) if unterminated."""
    n = len(text)
    k = i + 1
    quote = ""
    while k < n:
        c = text[k]
        if quote:
            if c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c == ">":
            return (k + 1, text[k - 1] == "/")
        k += 1
    return (None, False)


def _markup_extent(text: str, j: int) -> int | None:
    """Scan from ``<`` at ``j`` to where the root element closes, returning the index just after it.
    Uses a **tag-name stack** so optional-close omissions (HTML `<li>…<li>`) pop through; honors the
    **void** set (no nesting) and **rawtext** set (opaque skip); skips comments / CDATA / PIs /
    declarations. None if it never balances. For XML (no void/rawtext, matched closes) this is a plain
    balanced scan."""
    n = len(text)
    i = j
    stack: list[str] = []
    opened = False
    while i < n:
        if text[i] != "<":
            i += 1
            continue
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
        if text.startswith("</", i):
            name = _tag_name(text, i + 2)
            end, _ = _scan_tag(text, i)
            if end is None:
                return None
            if name in stack:  # lenient pop-through (optional closes)
                while stack and stack.pop() != name:
                    pass
            i = end
            if opened and not stack:
                return i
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
            if not stack:  # a top-level rawtext element (a bare <script>…</script>) IS the whole root
                return close
            i = close  # nested rawtext: skip its opaque body; the enclosing element continues
            continue
        if self_close or name in _VOID:
            i = end  # a lone void/self-close doesn't open a container level
            continue
        stack.append(name)
        opened = True
        i = end
    return None


# --- line helpers (parser-free) -----------------------------------------------------------------
def _line_bounds(text: str, i: int) -> tuple[int, int]:
    """[start, end_excl_newline) of the physical line containing ``i`` — ``start`` is the char after
    the previous ``\\n`` (or 0), ``end`` is the index of the line's ``\\n`` (or ``len``)."""
    start = text.rfind("\n", 0, i) + 1  # rfind → -1 when none, +1 → 0
    end = text.find("\n", start)
    if end == -1:
        end = len(text)
    return start, end


def _indent_width(text: str, line_start: int, line_end: int) -> int | None:
    """Leading-whitespace width of a non-blank line (tab = 1 unit; only ever compared). None if the
    line is blank/whitespace-only."""
    k = line_start
    while k < line_end and text[k] in " \t":
        k += 1
    if k == line_end:  # blank / whitespace-only line
        return None
    return k - line_start


def _skip_ws(text: str, i: int) -> int:
    n = len(text)
    while i < n and text[i] in _WS:
        i += 1
    return i


def find_extent(text: str, j: int) -> tuple[int | None, bool, str, bool]:
    """Parser-free extent of a ``{``/``[`` region opening at ``j``, **with the migrated dialect AND a
    carve-worthiness verdict in the same pass** (guess→migrate, fused — no second scan). Track bracket
    depth, skipping string literals (both quote kinds) and their ``\\`` escapes so braces inside strings
    don't count; accumulate dialect evidence (a **single-quoted** string or a ``#`` comment outside
    strings ⇒ Python literal, not JSON); and accumulate **container evidence** — at depth 1 (the top
    level inside the outer bracket) a ``,`` (multiple members) or a ``:`` right after a closed string key
    (an object member) means this is a real container, not bracket punctuation.

    Return ``(end_exclusive, saw_close, fmt, worthy)``: ``end`` is the index just past the balancing
    close (depth back to 0), or ``None`` if it never balances (always by reaching EOF); ``saw_close``
    records whether any closing bracket was seen (caller chooses skip-to-EOF vs advance-one); ``fmt`` is
    ``"python"`` when Python-literal evidence was seen, else ``"json"``; ``worthy`` is whether container
    evidence was seen — ``_try_brace`` leaves an *unworthy* balanced span (``[12:00:00]``, ``[42]``,
    ``{}``) in the general substrate rather than carve a noise ``structured`` island that fragments logs
    (F-LOG1). Byte-exact either way. O(scanned)."""
    n = len(text)
    depth = 0
    quote = ""
    saw_close = False
    py = False  # Python-literal evidence: a single-quoted string, or a '#' comment outside strings
    worthy = False  # container evidence at depth 1: a ',' (multi-member) or a ':' after a quoted key
    d1_prev = ""  # last significant (non-ws) char at depth 1, outside strings ('"'/"'" ⇒ a key just closed)
    i = j
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
                if depth == 1:
                    d1_prev = c  # a string just closed at depth 1 — a candidate object key
            i += 1
            continue
        if c in "\"'":
            if c == "'":
                py = True  # single-quoted string ⇒ not JSON
            quote = c
        elif c == "#":
            py = True  # a comment outside strings ⇒ not JSON
        elif c in "{[":
            depth += 1
        elif c in "}]":
            saw_close = True
            depth -= 1
            if depth == 0:
                return (i + 1, True, "python" if py else "json", worthy)
        elif depth == 1 and c not in _WS:
            if c == "," or (c == ":" and d1_prev in "\"'"):
                worthy = True  # multi-member, or a quoted-key object member ⇒ a real container
            d1_prev = c
        i += 1
    return (None, saw_close, "python" if py else "json", worthy)


def _looks_code_line(stripped: str) -> bool:
    """Does a same-indent line CONTINUE a code region? True for a statement-keyword line (def / class /
    import / for / while / if / return / … or a decorator) or an assignment/call (``name = …`` /
    ``name(…``). A prose line matches neither and ends the region."""
    # ``str.startswith(tuple)`` does the whole prefix test in one C call (≡ any(startswith)) — this
    # runs per same-indent line in _try_code's continuation loop, so the one-call form is ~4x faster.
    return stripped.startswith(_CONT_KW) or bool(_ASSIGN_CALL.match(stripped))


def _sig_colon_end(text: str, start: int) -> tuple[int | None, int]:
    """Return ``(colon_end, scan_end)`` for a ``def``/``class`` signature starting at ``start``.

    ``colon_end`` is the index just after the first bracket-depth-0 ``:`` at/after ``start`` (string /
    escape / bracket aware) — the terminator of a signature, which may **wrap across lines** (the
    newlines sit inside the open parens, at depth > 0, so they don't end it). It is ``None`` if the
    logical header line ends (a depth-0 newline) or EOF is reached first — i.e. there's no signature
    colon (``def (:`` has its ``:`` at paren-depth 1). Balanced-paren evidence in place of an ``ast`` parse.

    ``scan_end`` is the index where scanning STOPPED — the colon, the depth-0 newline, or EOF. The caller
    charges ``scan_end - start`` to the ``work`` budget, so a **cheap prose reject** (``class of 2000\\n``
    — stops at the first depth-0 newline) is billed for ONE line, while only a genuine unbalanced-``(``
    scan-to-EOF is billed for the whole tail. Conflating the two (always charging ``n - start``) let a
    few prose lines exhaust the budget and suppress a following valid module (round-4 CODE-WORK-1)."""
    n = len(text)
    depth = 0
    quote = ""
    i = start
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "\"'":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            if c == ":":
                return i + 1, i + 1
            if c == "\n":
                # cheap reject: the logical header line ended without a depth-0 ':'. scan_end is
                # exclusive (the newline at i WAS inspected), uniform with the colon (i+1) and EOF (n)
                # branches — so the work charge counts every inspected char (CODE-WORK-2).
                return None, i + 1
        i += 1
    return None, n  # scanned to EOF (an unbalanced '(' swallowed every newline)


# --- the scan -----------------------------------------------------------------------------------
def segment(text: str) -> tuple[Region, ...]:
    """Typed byte-exact tiling of ``text`` (see module docstring). Parser-free; never raises."""
    if not text:
        return ()
    return tuple(_scan(text))


def _scan(text: str) -> list[Region]:
    out: list[Region] = []
    n = len(text)
    glue_start = 0
    i = 0
    # Cumulative extent-scan char budget. Each brace/markup opener that scans (and fails) charges its
    # scanned length here; when it runs out we stop carving and flush the rest as general. Normal input
    # scans each region ~once (total ≈ n, far under 8n), so this only fires on pathological "many
    # openers, ~one close" junk — bounding it to O(n) instead of O(n²) (R2-Ma/Mb). Byte-exact either way.
    work = [8 * n + 256]
    while i < n:
        if work[0] <= 0:
            break
        m = _OPENER.search(text, i)
        if m is None:
            break
        j = m.start()
        res = _try_open(text, j, work)
        if res is None:
            i = j + 1  # cheap reject / no balance yet — advance one and re-search (no poisoning)
            continue
        if isinstance(res, int):
            i = res  # frontier skip: nothing before ``res`` can open a region (the O(n) guard)
            continue
        kind, rs, re_, nxt, fmt = res
        if rs > glue_start:
            out.append(Region("general", text[glue_start:rs]))
        out.append(Region(kind, text[rs:re_], fmt))
        glue_start = re_
        i = nxt
    if glue_start < n:
        out.append(Region("general", text[glue_start:n]))
    return out


def _try_open(text: str, j: int, work: list[int]) -> tuple[str, int, int, int, str] | int | None:
    """Confirm a region opening at ``j``. Return ``(kind, region_start, region_end, next_i, fmt)`` on
    success (``fmt`` = the migrated dialect hint); ``None`` for a cheap reject (caller advances one
    char); or an ``int`` frontier to skip to (a scan reached EOF and nothing before that index can
    open a region). ``work`` is the cumulative scan-work budget: the scanning brace/markup paths AND the
    code path (its ``_sig_colon_end`` signature scans) charge it; only the line-bounded fence path does not."""
    c = text[j]
    if c == "`":
        return _try_fence(text, j)
    if c == "<":
        return _try_markup(text, j, work)
    if c in "{[":
        return _try_brace(text, j, work)
    return _try_code(text, j, work)  # a line-start Python signal


def _try_brace(text: str, j: int, work: list[int]) -> tuple[str, int, int, int, str] | int | None:
    """A ``{``/``[`` opener. A cheap pre-filter rejects a stray opener (``{ at``) without scanning;
    else ``find_extent`` gives the balanced extent, the migrated dialect (``json``/``python``), **and a
    carve-worthiness verdict**. A balanced-but-*unworthy* span — bracket punctuation with no container
    evidence (``[12:00:00]``, ``[42]``, ``{}``) — is rejected (advance one) so it stays in the general
    substrate instead of carving a tiny ``structured`` island that fragments logs into no-reduction runs
    (F-LOG1, k3 SOFT-1720). On no-balance failure: skip to EOF when nothing can balance (no closing
    bracket was seen — pure ``[``×N junk), else advance one. The scanned length is charged to ``work``."""
    nxt = _skip_ws(text, j + 1)
    ok = (text[j] == "{" and nxt < len(text) and text[nxt] in _OBJ_NEXT) or (
        text[j] == "[" and nxt < len(text) and text[nxt] in _ARR_NEXT
    )
    if not ok:
        return None
    end, saw_close, fmt, worthy = find_extent(text, j)
    work[0] -= (end - j) if end is not None else (len(text) - j)  # charge the scan (fail = to EOF)
    if end is not None:
        if not worthy:
            return None  # balanced bracket punctuation, no container evidence — leave in general (F-LOG1)
        return ("structured", j, end, end, fmt)
    if saw_close:
        return None  # a close bracket exists ahead → a later opener may balance; advance one
    m = _NONBRACE_OPENER.search(text, j + 1)  # no close anywhere ahead → all braces doomed; skip them
    return m.start() if m else len(text)


def _try_markup(text: str, j: int, work: list[int]) -> tuple[str, int, int, int, str] | int | None:
    """A ``<`` opener. ``_markup_extent`` finds the balanced element (no ET/html validation — soft),
    emitting ``fmt="markup"`` (the structured stubber's markup path handles XML/HTML alike, so it needs
    no finer split). On failure: skip to EOF when nothing can close ahead (no ``>``, or no ``</``/``/>``),
    else advance one (a stray ``<foo`` shouldn't hide a real ``<x>y</x>`` behind it). The scanned length
    is charged to ``work``."""
    if j + 1 >= len(text) or not (text[j + 1].isalpha() or text[j + 1] in "/!?"):
        return None
    end = _markup_extent(text, j)
    work[0] -= (end - j) if end is not None else (len(text) - j)  # charge the scan (fail = to ~EOF)
    if end is not None:
        return ("structured", j, end, end, "markup")
    if text.find(">", j) != -1 and (text.find("</", j) != -1 or text.find("/>", j) != -1):
        return None  # a real close tag exists ahead → a later opener may balance; advance one
    m = _NONMARKUP_OPENER.search(text, j + 1)  # nothing can close ahead → markup doomed; skip it
    return m.start() if m else len(text)


def _try_fence(text: str, j: int) -> tuple[str, int, int, int, str] | None:
    """A ```` ``` ```` fence, delimiter-bounded (no content validation): the language tag picks the
    kind — ``python``/``py`` → code, ``json`` → structured. Region is the fence *content* (the ```` ```
    ```` markers become glue, so ``next_i`` skips past the closing fence line). Other langs / no close
    → not a region."""
    if not text.startswith("```", j):
        return None
    line_end = text.find("\n", j)
    if line_end == -1:
        return None
    lang = text[j + 3 : line_end].strip().lower()
    content_start = line_end + 1
    close = text.find("\n```", content_start)
    if close == -1 or close <= content_start:
        return None
    content_end = close
    after = text.find("\n", close + 4)
    nxt = after + 1 if after != -1 else len(text)
    if lang in ("python", "py"):
        return ("code", content_start, content_end, nxt, "python")
    if lang == "json":
        return ("structured", content_start, content_end, nxt, "json")
    return None


def _try_code(text: str, j: int, work: list[int]) -> tuple[str, int, int, int, str] | int | None:
    """``j`` is the start of a line whose stripped content begins with a Python opener. Bound a code
    region by indentation with **top-level continuation** — blank lines, deeper-indented bodies, AND
    same-indent sibling code lines all extend it, so a whole module is ONE region (finer splitting into
    per-statement segments is the code stubber's job). Gate on **evidence** (no ``ast``): a
    ``def``/``class`` needs a bracket-depth-0 ``:`` (a paren-balanced signature). Each code line's
    trailing newline is kept in the region; trailing blank lines fall to glue.

    Return the ``code`` region on success; on evidence-reject return the candidate's end as an ``int``
    frontier to skip to (the rejected block is prose — the guard that keeps ``def ``×N junk linear);
    return ``None`` when the line isn't a Python opener after all.

    ``work`` is the shared scan-work budget: every ``_sig_colon_end`` signature scan is charged to it
    (a scan runs to EOF on an unbalanced ``(``, so ``def f(`` × N would be O(n²) uncharged — CPLX-1),
    and the continuation loop bails once it is exhausted. Byte-exact either way (a bail just ends the
    region early; ``_scan`` flushes the rest as ``general``)."""
    n = len(text)
    op_start, op_end = _line_bounds(text, j)
    op_indent = _indent_width(text, op_start, op_end)
    if op_indent is None:
        return None
    stripped = text[op_start + op_indent : op_end]
    kind = next((p for p in _PY_OPENERS if stripped.startswith(p)), None)
    if kind is None:
        return None
    if kind in ("def ", "async def ", "class "):
        # Evidence gate: a def/class needs a bracket-depth-0 ':'. The signature may WRAP across lines
        # (black formatting), so find the colon across lines and extend the header to the line holding
        # it. No depth-0 ':' (``def (:``) -> reject: skip to the next opener of another kind.
        colon_end, sig_scan_end = _sig_colon_end(text, op_start + op_indent)
        # Charge only the chars actually scanned: a cheap prose reject stops at the first depth-0
        # newline (~one line); an unbalanced '(' runs to EOF (the O(n²) case — CPLX-1). Billing a cheap
        # reject as a full EOF scan let a few prose lines exhaust the budget and drop a valid module to
        # general (CODE-WORK-1). Mirrors _try_brace/_try_markup's charge of what they scanned.
        work[0] -= sig_scan_end - (op_start + op_indent)
        if colon_end is None:
            # Not a real header (e.g. a prose line ``class of 2020 …`` / ``def not really …``, or a
            # broken ``def (:``). Skip past THIS line only — a real ``def``/``class`` on a *following*
            # line must still be found (no poisoning, mirroring the brace/markup guarantee). O(n): each
            # rejected header advances one line.
            return op_end + 1 if op_end < n else n
        if colon_end > op_end:  # wrapped signature — extend the header to the line with its colon
            nl = text.find("\n", colon_end)
            op_end = n if nl == -1 else nl
    last = op_end + 1 if op_end < n else n  # end of region; include the header line's newline
    i = op_end
    while i < n:
        if work[0] <= 0:  # scan budget spent (e.g. many unbalanced-sig siblings) — end the region here
            break
        if text[i] != "\n":
            break
        ls = i + 1
        if ls > n:
            break
        le = text.find("\n", ls)
        if le == -1:
            le = n
        ind = _indent_width(text, ls, le)
        if ind is None:  # blank line — provisional (glue unless more code follows)
            i = le
            continue
        if ind > op_indent:  # deeper → body of the current statement
            last = le + 1 if le < n else n
            i = le
            continue
        if ind == op_indent:  # same-indent sibling statement
            sib = text[ls + ind : le]
            if sib.startswith(("def ", "async def ", "class ")):
                # A sibling def/class header — its signature may WRAP across lines; skip to its depth-0
                # colon so the region doesn't tear at the wrapped ``):`` line. This keeps a module of
                # functions ONE code region so the stubber can give each its own signature-literal +
                # body-hole (respecting function separation). A malformed header (no colon) falls through.
                sib_colon, sib_scan_end = _sig_colon_end(text, ls + ind)
                # Charge only the chars this sibling scan inspected (a cheap reject stops at its newline;
                # an unbalanced '(' runs to EOF), so a real header followed by ``def b(`` × N stays
                # linear (CPLX-1, sibling variant) without over-billing ordinary sibling prose (CODE-WORK-1).
                work[0] -= sib_scan_end - (ls + ind)
                if sib_colon is not None:
                    nl = text.find("\n", sib_colon)
                    hdr_end = n if nl == -1 else nl
                    last = hdr_end + 1 if hdr_end < n else n
                    i = hdr_end
                    continue
            if _looks_code_line(sib):  # a plain (single-line) sibling statement
                last = le + 1 if le < n else n
                i = le
                continue
        break  # dedent below the opener, or a prose line → region ends
    return ("code", op_start, last, last, "python")  # evidence (the signature colon) checked up front
