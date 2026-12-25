"""Per-turn memory prefetch + <memory-context> scrubbing (Plan 01 Task 1.12).

``prefetch(query)`` returns a ``<memory-context>`` block of remembered facts
relevant to ``query``, or ``""`` when there is nothing to add. Backed by
``search_memory`` (tsvector OR-token candidates reranked by Jaccard overlap + trust +
recency over the scoped facts store). The block is injected ephemerally (wire-only)
onto the user turn by the kernel, so it never enters persisted history.

The rendering and injection contract is pinned by ``tests/test_prefetch.py`` and
``tests/test_prefetch_wiring.py``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from scigent.memory.handles import format_memory_handle
from scigent.memory.retrieval import search_memory

if TYPE_CHECKING:
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

_OPEN = "<memory-context>"
_CLOSE = "</memory-context>"
# Complete block: open … close (non-greedy, DOTALL so the body may span newlines).
_BLOCK_RE = re.compile(re.escape(_OPEN) + r".*?" + re.escape(_CLOSE), re.DOTALL)
# Free pass: any orphan fence (open or close) left after complete-block removal.
_TAG_RE = re.compile(re.escape(_OPEN) + "|" + re.escape(_CLOSE))
_PREFETCH_EXCLUDED_CATEGORY = "lead"


def _render_facts(rows: list[dict[str, Any]], *, cap: int = 1500) -> str:
    """Render recalled facts into a compact block: one ``- [pN] content [category/scope]``
    line per fact. Empty rows → ``""``. ``cap`` is a total-length backstop: lines are
    added while a running char count (newlines included) stays within it, then we stop
    on the whole-line boundary — so we never build or join the discarded tail.

    The leading ``[pN]`` is the fact's handle: the agent copies it verbatim into the
    memory tool's ``id`` argument. The block is ephemeral (this turn only), so the
    handle is use-it-now — act while it is in front of you, or re-find it later via
    ``memory(search)``, which returns the same notation.
    """
    lines: list[str] = []
    total = -1  # start at -1 to ignore the first line's missing newline
    for r in rows:
        # Content is already whitespace-normalized at write time (StateDB.add_project_memory /
        # update_project_memory), so no reflow is needed on this per-turn render path.
        content = r.get("content") or ""
        meta = "/".join(x for x in (r.get("category"), r.get("scope")) if x)
        tag = f" [{meta}]" if meta else ""
        fid = r.get("id")
        handle = f"{format_memory_handle('p', fid)} " if fid is not None else ""
        line = f"- {handle}{content}{tag}"
        extra = len(line) + 1
        if total + extra > cap:
            break
        lines.append(line)
        total += extra
    return "\n".join(lines)


def prefetch(
    query: str,
    *,
    state_db: StateDB,
    limit: int = 5,
    user_id_int: int = 1,
    project_id_int: int = 1,
) -> str:
    """Return a ``<memory-context>`` block of facts relevant to ``query``, else ``""``.

    Backed by ``search_memory`` (tsvector OR-token candidates → Jaccard/trust/recency
    rerank over the scoped facts store). Best-effort: any backend error returns ``""``
    (recall must never break a turn — the frozen findings digest is still in the
    system prefix). Injected ephemerally onto the user turn by the kernel.
    """
    if not query or not query.strip():
        return ""
    try:
        rows: list[dict[str, Any]] = search_memory(
            query,
            user_id_int=user_id_int,
            project_id_int=project_id_int,
            exclude_category=_PREFETCH_EXCLUDED_CATEGORY,
            k=limit,
            _state_db=state_db,
        )
    except Exception:  # noqa: BLE001 — recall is best-effort; never break the turn
        logger.warning("prefetch: search_memory failed", exc_info=True)
        return ""
    body = _render_facts(rows)
    if not body:
        return ""
    return (
        f"{_OPEN}\nRelevant remembered facts (background; not part of this conversation). "
        f"To correct or delete one, copy its [pN] handle verbatim into memory(..., id=...):\n{body}\n{_CLOSE}"
    )


def scrub_memory_context(text: str) -> str:
    """Strip memory-context fences from ``text``.

    Two passes: first remove any COMPLETE ``<memory-context>…</memory-context>``
    span (tags *and* the content between them); then a "free pass" that removes
    any orphan fence left over — an open or close tag with no partner. Clean text
    (no fence at all) is returned unchanged, same object.
    """
    if not text or (_OPEN not in text and _CLOSE not in text):
        return text
    return _TAG_RE.sub("", _BLOCK_RE.sub("", text))


def _max_suffix_prefix(s: str, fence: str) -> int:
    """Longest k in [1, len(fence)-1] with ``s[-k:] == fence[:k]``, else 0.

    Identifies how many trailing chars of ``s`` could be the start of ``fence``
    and must be held back until more text arrives. Bounded by ``len(fence)`` —
    constant work (fences are ~17 chars).
    """
    max_k = min(len(s), len(fence) - 1)
    for k in range(max_k, 0, -1):
        if s[-k:] == fence[:k]:
            return k
    return 0


class StreamingContextScrubber:
    """Strip echoed memory-context fences from a streamed text callback.

    Growing-window filter. Each delta: run ``scrub_memory_context`` over the
    buffer (removes complete blocks AND orphan tags), then emit everything except
    a trailing run that is a prefix of EITHER fence — held until the next delta in
    case it is a tag forming across the chunk boundary. Only TAG syntax is ever
    held (at most one fence length); content always streams, so the display never
    stalls waiting for a close.

    LIVE-DISPLAY hygiene only: it keeps raw fence syntax off the screen, but it
    does NOT promise a split block's content stays hidden (an open/close arriving
    in separate deltas streams its content with just the tags removed). The
    persistence guarantee — complete blocks gone from history — rests on
    ``scrub_memory_context`` over the authoritative ``response.text``.
    """

    def __init__(self, sink: Callable[[str], None]) -> None:
        self._sink = sink
        self._buf = ""  # at most a partial fence awaiting the next delta

    def feed(self, delta: str) -> None:
        if not delta:
            return
        buf = scrub_memory_context(self._buf + delta)  # complete blocks + orphan tags gone
        # Hold only a trailing partial of either fence; emit the rest. No content
        # is ever held, so the stream never stalls on an unclosed block.
        keep = max(_max_suffix_prefix(buf, _OPEN), _max_suffix_prefix(buf, _CLOSE))
        hold = len(buf) - keep
        if hold > 0:
            self._sink(buf[:hold])
        self._buf = buf[hold:]

    def close(self) -> None:
        # Flush any trailing partial fence verbatim — it never completed, so treat
        # it as real text rather than swallow it.
        if self._buf:
            self._sink(self._buf)
        self._buf = ""
