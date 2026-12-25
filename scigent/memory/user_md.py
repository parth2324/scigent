"""Render ``user_prefs`` rows into the in-memory L4 prefs block (SOFT-2052, USER_MD_SPEC §4/§9).

The L4 prefs block is a *render* of the rows-canon ``user_prefs`` table — DB is canon.
``render_user_md`` reads rows only and produces the markdown block the kernel injects at L4.
Nothing here is persisted to disk: there is no on-disk USER.md file, and nothing is read from
or written to the filesystem.

Every rendered line leads with a ``[u<id>]`` HANDLE (= the row id). The LLM copies it verbatim
into supersede/contradict/confirm ops (the memory tool), and those ops resolve by it — so the
render is the read surface AND the addressing scheme for the write surface.

This module is the pure / testable core: stdlib-only, no kernel/state imports. L4 assembly reads
active ``user_prefs`` rows via ``StateDB.render_user_md_block`` and renders them via ``render_user_md``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from scigent.memory.handles import format_memory_handle

# --- Section config (recency-and-budget). Tunable; may be promoted to ScigentConfig.user_md_* later. ---
# Every ACTIVE row in a section is admissible (no trust floor — trust is dropped in u2); the only bound
# is the per-section token budget. Rows render newest-first, so an oversized section keeps the freshest
# lines and crowds out the stalest. Budgets stay small — the whole block is a few hundred tokens.
SECTION_ORDER: tuple[str, ...] = ("identity", "preference", "constraint", "glossary")
SECTION_BUDGET_TOKENS: dict[str, int] = {
    "identity": 120,
    "preference": 250,
    "constraint": 200,
    "glossary": 100,
}

# Token estimate = chars / _CHARS_PER_TOKEN. Mirrors ``scigent.kernel.compression._CHARS_PER_TOKEN``
# but is redefined locally on purpose: this module stays stdlib-only (no kernel/state imports) so
# the pure render core has no heavy deps and can't introduce an import cycle.
_CHARS_PER_TOKEN = 4.0

# Human-readable label per section, in SECTION_ORDER. Fixed strings keep the render deterministic.
_SECTION_HEADERS: dict[str, str] = {
    "identity": "## Identity",
    "preference": "## Preferences",
    "constraint": "## Constraints",
    "glossary": "## Glossary",
}

# Separator emitted between rendered sections. A blank line either side of a rule keeps the
# markdown readable and gives the joined block a stable, byte-identical shape.
_SECTION_SEP = "\n...\n"


def _parse_ts(value: Any) -> datetime | None:
    """Parse a timestamp to an aware UTC datetime, or ``None`` when missing/unparseable. Never raises.

    Accepts native ``datetime`` objects (psycopg2 hands these back for TIMESTAMPTZ columns) and
    ISO 8601 strings. Python 3.12's ``fromisoformat`` handles all common ISO variants (space
    separator, ``Z``, bare ``+HH`` offsets) so no normalization is needed.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _relative_age(then: datetime, now: datetime) -> str:
    """Coarse relative age of ``then`` vs ``now``: ``today``, ``<N>d``, ``<N>mo``, ``<N>y``.

    Buckets by whole days: 0 → ``today``; 1-29 → days; 30-364 → months (÷30); ≥365 → years
    (÷365). Deterministic (integer division), which is all the USER.md annotation needs.
    """
    delta_days = (now - then).days
    if delta_days <= 0:
        return "today"
    if delta_days < 30:
        return f"{delta_days}d"
    if delta_days < 365:
        return f"{delta_days // 30}mo"
    return f"{delta_days // 365}y"


def _age_annotation(row: dict[str, Any], now: datetime) -> str:
    """Return the trailing ``(YYYY-MM-DD[, unconfirmed <age>])`` clause for a row.

    - date = the ``created_at`` date (YYYY-MM-DD).
    - when ``confirm_count == 0`` append ``unconfirmed <age>`` where <age> is the relative age
      of ``last_confirmed`` (or ``created_at`` when never confirmed) vs ``now``.

    (There is no ``evidence`` verb: the column was dropped in u2/SOFT-2088, so nothing populated
    it — the render used to hard-code the literal ``stated`` on every line.)
    """
    created = _parse_ts(row.get("created_at"))
    date_str = created.strftime("%Y-%m-%d %H:%M:%S") if created is not None else "unknown"
    parts = [date_str]
    if not row.get("confirm_count"):  # 0, None, or absent → unconfirmed
        anchor = _parse_ts(row.get("last_confirmed")) or created
        if anchor is not None:
            parts.append(f"unconfirmed {_relative_age(anchor, now)}")
    return "(" + ", ".join(parts) + ")"


def render_user_md(rows: list[dict[str, Any]], *, now: datetime | None = None) -> str:
    """Render active ``user_prefs`` rows into a deterministic L4 prefs block (pure).

    The block is the surface the LLM reads to make reconcile decisions, so each line carries a
    ``[u<id>]`` HANDLE (the row id) the LLM copies verbatim into supersede/contradict/confirm ops.
    Recency-and-budget per section
    (``SECTION_ORDER``): NO trust floor — every active row is admissible (trust is dropped in u2);
    order by recency (newest ``updated_at``/``last_confirmed`` first, id as the tie-break) so the
    freshest lines survive; take until ``SECTION_BUDGET_TOKENS`` is spent. Deterministic layout; age
    annotation per line (the LLM's recency signal); byte-identical for identical rows.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    sections: list[str] = []
    for section in SECTION_ORDER:
        # No floor: every active row in this section is admissible (trust is gone in u2).
        take = [r for r in rows if r.get("category") == section]
        # Deterministic rank: recency DESC (newest first), then id DESC as the tie-break so the
        # newest-inserted row leads a same-instant tie.
        take.sort(key=lambda r: (_recency_key(r), _as_int(r.get("id"))), reverse=True)

        budget = SECTION_BUDGET_TOKENS.get(section, 0)
        spent = 0.0
        lines: list[str] = []
        for r in take:
            line = _render_row(r, now)
            cost = len(line) / _CHARS_PER_TOKEN
            # Break on the whole-line boundary once the budget would be exceeded — mirrors
            # prefetch._render_facts so we never build or join the discarded tail.
            if spent + cost > budget and lines:
                break
            lines.append(line)
            spent += cost
            if spent >= budget:
                break

        if lines:
            header = _SECTION_HEADERS.get(section, f"## {section.title()}")
            sections.append(header + "\n" + "\n".join(lines))

    return _SECTION_SEP.join(sections)


def _render_row(row: dict[str, Any], now: datetime) -> str:
    """One USER.md line for a row: ``- [u<id>] <content> <age-annotation>``.

    The ``[u<id>]`` handle is load-bearing — the LLM copies it into reconcile ops and the hand-edit
    fold resolves edits by it — so it leads every line.
    """
    content = str(row.get("content") or "").strip()
    handle = format_memory_handle("u", _as_int(row.get("id")))
    return f"- {handle} {content} {_age_annotation(row, now)}"


def _recency_key(row: dict[str, Any]) -> datetime:
    """Recency instant for ordering: the newest of ``updated_at`` / ``last_confirmed`` (the row's
    last-lifecycle-event clock), falling back to ``_EPOCH`` when neither parses so a malformed row
    sorts oldest instead of crashing the sort."""
    newest = _EPOCH
    for key in ("updated_at", "last_confirmed"):
        ts = _parse_ts(row.get(key))
        if ts is not None and ts > newest:
            newest = ts
    return newest


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# Sentinel "very old" instant so empty/unparseable rows sort oldest instead of crashing the sort.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
