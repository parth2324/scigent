"""Parse captured output, join tool_audit, evaluate hints, render markdown (SOFT-1761).

The harness *captures and presents* — this module turns raw ``CaseResult``s into
a report a Claude Code session reads to derive ground truth and judge accuracy.
``Expect`` flags are advisory aids surfaced in the table, never verdicts.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import text as _sa_text

from scigent.livetest.runner import CaseResult, strip_ansi
from scigent.livetest.suite import MODE_SHARES_SESSION, Expect, Suite
from scigent.reasoning.query import _decode_meta, list_traces, weave_turn_trace

logger = logging.getLogger(__name__)

_MARKDOWN_TABLE_DELIMITER_CELL_RE = re.compile(r"^:?-{3,}:?$")

_BOX_CHARS = "│╭╮╰╯─┌┐└┘├┤┬┴┼"
_INTENT_RE = re.compile(r"^intent\s+(.+?)\s*$")
_TOOLS_RE = re.compile(r"^tools\s+(.+?)\s*$")
_COST_RE = re.compile(r"^cost\s+\$([\d.]+)\s+·\s+(\d+)\s+iters\s+·\s+(.+?)\s*$")
_SESSION_RE = re.compile(r"^session\s+([0-9a-fA-F]{8})\s*$")
# ``turns  <lo>[–<hi>]`` — the per-case boundary line, COORDINATES ONLY (SOFT-1918; SOFT-1978 dropped the
# per-case ``· $cost`` suffix — the report derives cost at report time from cost_ledger, and the renderer
# + this parser ship and run at the same version on in-memory same-run output, so a cost-carrying panel
# has no producer). The range separator is an explicit dash class ([-–—]: hyphen / en-dash / em-dash). The
# end is optional; a lone ``turns 4`` yields end==start. Endpoints are bounded to 1–9 digits so a corrupt
# panel can't bind an int that overflows the DB.
_TURN_RE = re.compile(r"^turns\s+(\d{1,9})(?:\s*[-–—]\s*(\d{1,9}))?\s*$")


@dataclass
class ParsedSummary:
    """Fields recovered from a turn's summary panel (any may be None/empty)."""

    intent: str | None = None
    tools_in_summary: list[str] = field(default_factory=list)
    cost_usd: float | None = None
    iterations: int | None = None
    exit_reason: str | None = None
    session_id: str | None = None
    # Per-case turn boundary (SOFT-1918); None on panels from before the feature or on pre-dispatch
    # early returns. (SOFT-1978: the panel is coordinates-only — per-case cost is no longer parsed off it;
    # the report derives cost at report time from cost_ledger.)
    turn_id_start: int | None = None
    turn_id_end: int | None = None


def _debox_lines(raw_output: str) -> list[str]:
    """Strip ANSI + Rich box-drawing chars, return trimmed non-empty lines."""
    text = strip_ansi(raw_output)
    table = {ord(c): " " for c in _BOX_CHARS}
    lines = [ln.translate(table).strip() for ln in text.splitlines()]
    return [ln for ln in lines if ln]


def parse_summary(raw_output: str) -> ParsedSummary:
    """Recover ``intent``/``tools``/``cost``/``iters``/``exit``/``session``/``turns`` from the panel.

    The fields are read ONLY from the last summary panel: the deboxed panel title (``summary``)
    resets the accumulator, so a stray line in the answer body (e.g. a Markdown ``turns 2`` or a
    ``session``-shaped line) can't masquerade as a boundary for a case whose real panel omits it.
    This matters for the *conditional* ``turns`` line especially — ``cost``/``session`` are always
    in the panel, but a case with no per-case boundary must not pick one up from the answer text.
    """
    ps = ParsedSummary()
    for ln in _debox_lines(raw_output):
        if ln == "summary":  # the panel title (deboxed) — a new summary panel begins; only its fields count
            ps = ParsedSummary()
        elif m := _INTENT_RE.match(ln):
            ps.intent = m.group(1)
        elif m := _TOOLS_RE.match(ln):
            ps.tools_in_summary = [t.strip() for t in m.group(1).split(",") if t.strip()]
        elif m := _COST_RE.match(ln):
            ps.cost_usd = float(m.group(1))
            ps.iterations = int(m.group(2))
            ps.exit_reason = m.group(3)
        elif m := _SESSION_RE.match(ln):
            ps.session_id = m.group(1)
        elif m := _TURN_RE.match(ln):
            # SOFT-1978: read only the range — per-case cost is derived at report time from cost_ledger.
            ps.turn_id_start = int(m.group(1))
            ps.turn_id_end = int(m.group(2)) if m.group(2) is not None else ps.turn_id_start
    return ps


def summary_from_result(result: Any) -> ParsedSummary:
    """Build a :class:`ParsedSummary` from an authoritative ``ResultDict`` (SOFT-2724).

    ``ParsedSummary`` is a field-for-field shadow of a subset of ``ResultDict``: every value the
    pty/subprocess modes recover by regex off a Rich panel is already a typed field on the object
    ``ScigentGateway.run_turn`` returns. A producer that holds that object therefore needs no parsing.

    ``tools_in_summary`` is deliberately left EMPTY rather than filled from ``result.tools_used``: the
    renderer reads tools (and per-case cost) from turn-scoped ``tool_audit``/``cost_ledger`` rows, which
    is the authoritative source for what actually ran. Copying the model-reported list in here would
    hand the report a second, weaker oracle for the same fact.
    """
    return ParsedSummary(
        intent=result.intent_label,
        tools_in_summary=[],
        cost_usd=result.cost_usd,
        iterations=result.iterations_used,
        exit_reason=result.exit_reason,
        session_id=result.session_id,
        turn_id_start=result.turn_id_start,
        turn_id_end=result.turn_id_end,
    )


def _summary_for(r: CaseResult) -> ParsedSummary:
    """The one selection point: authoritative structured result if present, else parse the panel.

    Selection is WHOLESALE — the structured result replaces the summary outright. A field-wise
    ``structured or parsed`` chain would leak the panel's value for every legitimately falsy field
    (``intent_label=None``, ``tools_used=[]``, ``cost_usd=0.0``, ``iterations_used=0``, absent turn
    range — the shape empty-input and gate-red turns really produce), reporting another turn's numbers
    as this one's.
    """
    if r.result is not None:
        return summary_from_result(r.result)
    return parse_summary(r.raw_output)


def _is_shared_session(suite: Suite) -> bool:
    """True for modes whose cases all run on ONE session, so per-case telemetry needs turn scoping.

    Reads the TOTAL classification that lives beside the mode vocabulary itself, rather than
    re-listing the shared modes here. A mode with no entry raises ``KeyError`` — fail-loud — because
    the alternative default (``False``) is the cross-contamination direction: every case would render
    the whole session's tools, skills and children.
    """
    return MODE_SHARES_SESSION[suite.mode]


def attribution_warnings(db: Any, results: list[CaseResult]) -> list[str]:
    """Detect writer(child)/reader(parent) state-DB divergence — one warning per suspect case.

    The livetest child subprocess WRITES tool_audit/cost rows to its state DB; this parent
    process READS them back to attribute tools + cost per case. If the two resolve to different
    databases — an unisolated shared DB, or a concurrent worktree's autouse ``TRUNCATE`` firing
    mid-run — the report silently shows ``tools fired: —`` and ``$0.0000`` for a case that really
    ran (the panel's in-memory cost still shows real spend). That silent wrong number is exactly
    what this harness must never present, so surface it LOUDLY instead of rendering a dash.

    A session that actually ran ALWAYS persists its own ``sessions`` row in the same DB it writes
    audit rows to, so a session id parsed off a real summary panel that is ABSENT from THIS (reader)
    DB is a definitive divergence — a low-false-positive signal (a correct single-DB run never trips
    it). A case with no panel session id (timeout / pre-dispatch early return) is skipped. Returns an
    empty list when every attributable case is trustworthy.
    """
    warnings: list[str] = []
    try:
        db_name = db._engine.url.database  # noqa: SLF001 — surfaced only to make the warning actionable
    except Exception:  # noqa: BLE001 — a missing engine attr must not break the health check
        db_name = "?"
    for r in results:
        sid = _summary_for(r).session_id
        if not sid:
            continue  # no panel session id → nothing to attribute, nothing to verify
        if db.get_session(sid) is None:
            warnings.append(
                f"{r.case_id}: session {sid} ran but is ABSENT from the reader state DB "
                f"'{db_name}' — writer/reader DB mismatch (unisolated shared DB, or a concurrent "
                f"worktree TRUNCATE). Tool + cost attribution is unreliable for this run; isolate "
                f"via SCIGENT_DB_NAME / SCIGENT_HOME and re-run."
            )
    return warnings


def tools_fired(
    db: Any, session_id: str | None, turn_lo: int | None = None, turn_hi: int | None = None
) -> list[dict[str, Any]]:
    """Tool-audit rows for ``session_id`` (the full 8-hex id from the summary panel).

    The session id is a full 8-hex value end to end — ``create_session`` mints
    ``uuid.uuid4().hex[:8]`` and the summary panel prints it in full (display.py:101),
    so this is an exact match (no prefix, no truncation).

    When BOTH ``turn_lo`` and ``turn_hi`` are given, the rows are additionally scoped to
    ``turn_id BETWEEN turn_lo AND turn_hi`` — the per-case turn range (SOFT-1918 / LT2-3),
    so an earlier case's tools don't bleed into a later one within a shared chat session.
    When BOTH are ``None`` (the legacy 2-arg call), the result is session-wide as before.
    Passing exactly ONE bound is a caller error — raise rather than silently widen the scope
    to session-wide (a plausible-but-wrong result the harness must not present).
    """
    if (turn_lo is None) != (turn_hi is None):
        raise ValueError("tools_fired: turn_lo and turn_hi must be provided together (both or neither)")
    if not session_id:
        return []
    scoped = turn_lo is not None and turn_hi is not None
    # ORDER BY id (autoincrement PK) — PG's SERIAL/IDENTITY id preserves insertion order.
    sql = "SELECT tool_name, args, success, turn_id FROM tool_audit WHERE session_id = :sid"
    params: dict[str, Any] = {"sid": session_id}
    if scoped:
        sql += " AND turn_id BETWEEN :turn_lo AND :turn_hi"
        params["turn_lo"] = turn_lo
        params["turn_hi"] = turn_hi
    sql += " ORDER BY id"
    with db._session() as session:  # noqa: SLF001 — same read pattern as cli.py findings cmds
        rows = session.execute(_sa_text(sql), params).mappings().all()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["success"] = bool(d["success"])
        out.append(d)
    return out


def skills_loaded(
    db: Any, session_id: str | None, turn_lo: int | None = None, turn_hi: int | None = None
) -> tuple[list[str], bool]:
    """Loaded skill names for ``session_id`` from ``skill_load`` reasoning traces + a completeness bit
    (SOFT-1922 / LT3-2).

    The right-skill sibling of :func:`tools_fired`, but reads ``reasoning_traces`` via ``list_traces`` —
    ``skill_load`` rows live there (LT2-2), not in the ``tool_audit`` table ``tools_fired`` queries. Same
    scoping contract as ``tools_fired``: when BOTH bounds are given, rows are kept where
    ``turn_lo <= turn_id <= turn_hi`` (inclusive, mirrors the behaviour-trace scope at
    :func:`render_behaviour_trace`); BOTH ``None`` reads session-wide. Passing exactly ONE bound is a
    caller error — raise, never silently widen.

    Returns ``(names, complete)``. ``complete`` is ``False`` when the read raised OR a ``skill_load`` row in
    scope had no decodable name — the observed set is then a *floor*, not the full truth, so the caller must
    NOT treat a missing expected skill as genuinely absent. This is the parent-side analog of
    ``child_attribution``'s ``telemetry_ok``: without it a partial parent read plus a folded sibling skill
    would yield a false ✗ for a skill that actually loaded. Best-effort — never raises out of the read (the
    bound guard is the sole deliberate raise).
    """
    if (turn_lo is None) != (turn_hi is None):
        raise ValueError("skills_loaded: turn_lo and turn_hi must be provided together (both or neither)")
    if not session_id:
        return [], True
    scoped = turn_lo is not None and turn_hi is not None
    out: list[str] = []
    complete = True
    try:
        for tr in list_traces(session_id, db=db):
            if tr.get("capture_type") != "skill_load":
                continue
            if scoped:
                tid = tr.get("turn_id")
                if tid is None or not (turn_lo <= tid <= turn_hi):
                    continue
            name = _decode_meta(tr.get("meta")).get("name")
            if isinstance(name, str) and name:
                out.append(name)
            else:
                complete = False  # missing OR non-string name ⇒ UNKNOWN, not "no skill" (never a false ✗/crash)
    except Exception:  # noqa: BLE001 — a failed read is UNKNOWN evidence, not "no skills" → incomplete
        complete = False
    return out, complete


_DELEGATION_TOOLS = {"delegate_task", "delegate_parallel"}
# child_session_id rides in the delegate result BEFORE the long ``text`` field, so it survives the
# 200-char tool_exec ``result_preview`` truncation — extract by regex, never json.loads (a truncated
# payload is invalid JSON a full-document decode would silently drop).
_CHILD_ID_RE = re.compile(r'"child_session_id":\s*"([0-9a-fA-F]{6,})"')
_PAYLOAD_OK_FALSE_RE = re.compile(r'"ok":\s*false')
# The claude_code worker guards MCP tool output (scigent/kernel/content_guard.py) — its ~200-char
# <untrusted_tool_output> preamble prefixes the JSON, pushing the delegate payload past the 200-char
# tool_exec preview. A preview starting with this tag means the child id is unrecoverable on cc.
_GUARD_ENVELOPE_PREFIX = "<untrusted_tool_output"
# Only a still-running child is "pending"; every terminal status (completed/error/timeout/…) is complete.
_PENDING_STATUS = {None, "", "active"}


def child_delegations(
    db: Any, session_id: str | None, turn_lo: int | None = None, turn_hi: int | None = None
) -> list[dict[str, Any]]:
    """Delegation signals for a case — from structured ``delegation`` records first (SOFT-2060), else the
    legacy ``tool_exec`` regex (SOFT-1919 / LT2-4).

    Returns ``{"child_session_id": <id>|None, "kind": ...}`` dicts. Kinds:

    - **precise**: the REAL delegated child, named by its ``child_session_id`` (folded + attributed). Internal
      ``bg_review`` forks make no delegate call and are never returned here.
    - **failed**: a foreground delegation error, OR (fan-out) an individual child that failed/timed-out with
      no session — never silently dropped, so a partly-failed fan-out is never rendered complete.
    - **background**: a fire-and-forget delegation (``background_task_id``, no child id yet).
    - **incomplete**: SOFT-2060 reconciliation — a delegate ``tool_exec`` in range produced no readable
      ``delegation`` record (a capture gap), so attribution is incomplete; degrades the case, never a false ✓.
    - **unresolved** / **fanout**: LEGACY-only (pre-SOFT-2060 traces) — the cc guard envelope hid the child
      id, or a fan-out exceeded the 200-char preview. Not emitted by the structured path.

    **Structured path (SOFT-2060):** ``delegate_task`` / ``delegate_parallel`` report their outcome to a
    ContextVar sink BEFORE the claude_code MCP guard/truncation; the kernel writes a ``delegation`` trace
    (``{tool_name, children:[{child_session_id, ok}], ok, background_task_id}``). When any such record exists
    in range it is authoritative (lossless on cc and for fan-outs). The regex over the truncated
    ``result_preview`` remains only for traces recorded before this change. When a turn range is given,
    out-of-range rows are ignored.
    """
    if not session_id:
        return []
    scoped = turn_lo is not None and turn_hi is not None
    records: list[dict[str, Any]] = []  # decoded metas of capture_type="delegation" in range (SOFT-2060)
    tool_exec_metas: list[dict[str, Any]] = []  # delegate tool_exec metas in range (legacy + gap reconcile)
    for tr in db.list_traces(session_id):
        ct = tr.get("capture_type")
        if ct not in ("delegation", "tool_exec"):
            continue
        if scoped:
            tid = tr.get("turn_id")
            if tid is None or not (turn_lo <= tid <= turn_hi):
                continue
        meta = _decode_meta(tr.get("meta"))
        if ct == "delegation":
            records.append(meta)
        elif meta.get("tool_name") in _DELEGATION_TOOLS:
            tool_exec_metas.append(meta)
    if records:  # structured path is authoritative; #tool_exec is used only for gap reconciliation
        return _delegation_rows_from_records(records, len(tool_exec_metas))
    return _legacy_delegation_rows(tool_exec_metas)


def _delegation_rows_from_records(records: list[dict[str, Any]], n_delegate_exec: int) -> list[dict[str, Any]]:
    """Structured ``delegation`` record metas → child rows (SOFT-2060) — pure.

    Per-child: an id with ``ok=True`` → ``precise`` (fold); any other child (``ok=False`` or no id) →
    ``failed`` — never dropped, so a partially-failed fan-out cannot render complete (F4). A childless
    record → ``background`` (``background_task_id``), ``failed`` (payload ``ok=False``), or nothing (an
    empty ``delegate_parallel([])`` delegated no one). Reconciliation (never-a-false-complete): a malformed
    record (no ``children`` list) does not count as valid, and when fewer VALID records than delegate
    ``tool_exec`` rows are present in range (a per-call capture gap) an ``incomplete`` row degrades the case.
    Programmatic callers legitimately produce MORE records than tool_exec rows — that is never a gap.
    """
    rows: list[dict[str, Any]] = []
    valid = 0
    for meta in records:
        children = meta.get("children")
        if not isinstance(children, list) or "ok" not in meta:
            continue  # malformed/undecodable record → excluded from `valid` → counted as a gap below
        valid += 1
        if children:
            for c in children:
                if isinstance(c, dict):
                    cid, ok = c.get("child_session_id"), c.get("ok")
                else:
                    cid, ok = None, False
                if isinstance(cid, str) and cid and ok:
                    rows.append({"child_session_id": cid, "kind": "precise"})
                else:
                    rows.append({"child_session_id": None, "kind": "failed"})  # failed/timed-out child, no id
            continue
        bg_ids = meta.get("background_task_ids")
        if isinstance(bg_ids, list) and bg_ids:
            # SOFT-2871: a `delegate_parallel` LAUNCH record — N fire-and-forget handles, no child ids
            # yet. One background row EACH: folding them into a single row (or, worse, falling through
            # to the empty-fan-out case below and emitting nothing) would under-report a fan-out as
            # "delegated no one", which is the reporting half of the very loss SOFT-2871 fixed.
            rows.extend({"child_session_id": None, "kind": "background"} for _ in bg_ids)
        elif meta.get("background_task_id"):  # childless: fire-and-forget, no child id yet
            rows.append({"child_session_id": None, "kind": "background"})
        elif meta.get("ok") is False:  # whole-delegation failure (early error / bad persona)
            rows.append({"child_session_id": None, "kind": "failed"})
        elif meta.get("tool_name") != "delegate_parallel":
            # childless ok=True is valid ONLY for an empty delegate_parallel([]); a childless successful
            # delegate_task (or an unknown tool) is a MALFORMED record → gap, never a silent complete.
            rows.append({"child_session_id": None, "kind": "incomplete"})
        # else: empty delegate_parallel — nothing delegated, no row, no marker
    if valid < n_delegate_exec:  # a delegate tool call left no readable record → honest incompleteness
        rows.append({"child_session_id": None, "kind": "incomplete"})
    return rows


def _legacy_delegation_rows(tool_exec_metas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pre-SOFT-2060 fallback: recover child ids by regex over the 200-char ``result_preview`` (LT2-4).

    Kept verbatim for ``tool_exec`` traces recorded before structured delegation capture. Degrades honestly:
    the cc guard envelope → ``unresolved``; a fan-out with later ids past the window → ``fanout``.
    """
    out: list[dict[str, Any]] = []
    for meta in tool_exec_metas:
        tool = meta.get("tool_name")
        preview = meta.get("result_preview") or ""
        guarded = preview.startswith(_GUARD_ENVELOPE_PREFIX)  # claude_code MCP-guarded result
        ids = _CHILD_ID_RE.findall(preview)  # findall: fold every in-window child, not just the first
        # A recovered child id means the delegation SUCCEEDED (spawn.py emits child_session_id only on
        # success) — so this outranks the failure/background checks below.
        if ids:
            out.extend({"child_session_id": cid, "kind": "precise"} for cid in ids)
            if tool == "delegate_parallel":
                out.append({"child_session_id": None, "kind": "fanout"})  # recovered ⊆ children → flag partial
            continue
        # No recoverable child id — classify WHY (failure must be checked before the fan-out fallback, else a
        # failed delegate_parallel would be mislabeled a partial fan-out instead of (delegation failed)).
        if guarded:
            out.append({"child_session_id": None, "kind": "unresolved"})
        elif meta.get("ok") is False or _PAYLOAD_OK_FALSE_RE.search(preview):
            out.append({"child_session_id": None, "kind": "failed"})
        elif tool == "delegate_parallel":
            out.append({"child_session_id": None, "kind": "fanout"})  # succeeded but no id in window
        else:
            out.append({"child_session_id": None, "kind": "background"})
    return out


def child_attribution(db: Any, child_session_id: str) -> dict[str, Any] | None:
    """Fold a delegated child's telemetry, attributed to ITS persona (SOFT-1919 / LT2-4).

    Returns ``None`` when the child session is absent (caller → ``(unattributed child)``). A child
    still ``active`` returns ``{"pending": True, ...}`` with NO telemetry — never present a partial
    child as complete. A terminal child returns its ``tool_exec`` tool names + ``skill_load`` skill
    names + session cost, keyed by ``active_agent_id``. Best-effort: any read error yields ``None``.

    ``telemetry_ok`` (SOFT-1922 / LT3-2) is ``False`` when the trace read itself FAILED — the tools/skills
    are then empty because they are UNKNOWN, not because none ran. Callers must not treat that empty skill
    set as complete evidence (it would let advisory skill judging emit a false ✗ for a skill that may have
    loaded in the unread child). A cost-read failure alone leaves ``telemetry_ok`` True (skills were read).
    """
    try:
        row = db.get_session(child_session_id)
    except Exception:  # noqa: BLE001 — a read failure degrades to (unattributed child), never raises
        return None
    if row is None:
        return None
    persona = row.get("active_agent_id") or "?"
    if (row.get("status") or "active") in _PENDING_STATUS:
        return {"pending": True, "persona": persona, "tools": [], "skills": [], "cost_usd": None, "telemetry_ok": True}
    tools: list[str] = []
    skills: list[str] = []
    telemetry_ok = True
    try:
        for tr in db.list_traces(child_session_id):
            ct = tr.get("capture_type")
            if ct == "tool_exec":
                name = _decode_meta(tr.get("meta")).get("tool_name")
                if name:
                    tools.append(name)
            elif ct == "skill_load":
                name = _decode_meta(tr.get("meta")).get("name")
                if isinstance(name, str) and name:
                    skills.append(name)
                else:
                    telemetry_ok = False  # corrupt/non-string skill name ⇒ unknown evidence, not "no skill"
    except Exception:  # noqa: BLE001 — best-effort telemetry read; empty ⇒ UNKNOWN, so flag it incomplete
        telemetry_ok = False
    try:
        cost: float | None = float(db.session_cost_usd(child_session_id))
    except Exception:  # noqa: BLE001
        cost = None
    return {
        "pending": False,
        "persona": persona,
        "tools": tools,
        "skills": skills,
        "cost_usd": cost,
        "telemetry_ok": telemetry_ok,
    }


def _fold_children(
    db: Any, child_rows: list[dict[str, Any]], case_id: str
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """Resolve delegation rows → (tagged tool display, raw tool names, folded child skills, case markers,
    child section lines).

    Raw tool names + skills feed ``eval_expect`` (a specialist tool satisfies ``expect.tool_fired``; a
    specialist skill satisfies ``expect.skill_loaded``); the ``persona:tool`` display goes in the tools
    cell; child cost/skills are rendered in the after-table section ONLY (never summed into the case-cost
    column — see render_report). Any non-terminal child (failed/background/unresolved/fan-out/unattributed/
    pending) OR a terminal child whose telemetry read failed appends a MARKER and folds NO skills — so the
    caller's ``skills_complete = not markers`` degrades advisory skill judging to ``—``, never a false ✗.
    """
    display: list[str] = []
    raw: list[str] = []
    skills: list[str] = []
    markers: list[str] = []
    section: list[str] = []
    for d in child_rows:
        kind = d["kind"]
        if kind == "failed":
            markers.append("(delegation failed)")
            continue
        if kind == "background":
            markers.append("(background child)")
            continue
        if kind == "unresolved":  # claude_code guard truncated the child id past the preview (legacy)
            markers.append("(child unresolved)")
            continue
        if kind == "fanout":  # delegate_parallel — recovered children folded, but may be partial (legacy)
            markers.append("(fan-out — may be partial)")
            continue
        if kind == "incomplete":  # SOFT-2060: a delegate call left no readable structured record → gap
            markers.append("(delegation capture incomplete)")
            continue
        attr = child_attribution(db, d["child_session_id"])
        if attr is None:
            markers.append("(unattributed child)")
            continue
        if attr["pending"]:
            markers.append("(child pending)")
            continue
        if not attr.get("telemetry_ok", True):  # trace read failed ⇒ skills UNKNOWN, not "none" — mark incomplete
            markers.append("(child telemetry unread)")
            continue
        persona = attr["persona"]
        display.extend(f"{persona}:{t}" for t in attr["tools"])
        raw.extend(attr["tools"])
        skills.extend(attr["skills"])
        cost = attr["cost_usd"]
        cost_str = f"${cost:.4f}" if cost is not None else "—"
        tools_str = ", ".join(attr["tools"]) or "—"
        skills_str = ", ".join(attr["skills"]) or "—"
        section.append(f"- `{case_id}` ↳ **{persona}** · tools: {tools_str} · skills: {skills_str} · {cost_str}")
    return display, raw, skills, markers, section


def eval_expect(
    expect: Expect | None,
    raw_output: str,
    fired_tool_names: list[str],
    loaded_skill_names: list[str] | None = None,
    *,
    skills_complete: bool = True,
) -> dict[str, bool | None]:
    """Evaluate populated ``Expect`` hint lists into ✓/✗/— flags (advisory only).

    ``skill_loaded`` (SOFT-1922 / LT3-2) is tri-state: ``True`` when every expected skill was observed
    (safe even under incomplete evidence); ``False`` ONLY when ≥1 skill was observed, the evidence is
    COMPLETE (``skills_complete``), and an expected skill is genuinely absent; else ``None`` (rendered
    ``—``). ``None`` on a no-signal / incomplete case is the cardinal "never a false ✗" rule — a missing
    skill may live in telemetry a truncated/unresolved/unread delegated child dropped (``skills_complete``
    is False then). ``loaded_skill_names=None`` (a legacy 3-arg call) is treated as "no signal" → ``—``.
    """
    flags: dict[str, bool | None] = {}
    if expect is None:
        return flags
    text = strip_ansi(raw_output)
    if expect.contains:
        flags["contains"] = all(sub in text for sub in expect.contains)
    if expect.regex:
        flags["regex"] = all(re.search(pat, text) is not None for pat in expect.regex)
    if expect.table_header:
        flags["table_header"] = expect.table_header in _markdown_table_headers(text)
    if expect.tool_fired:
        fired = set(fired_tool_names)
        flags["tool_fired"] = all(t in fired for t in expect.tool_fired)
    if expect.skill_loaded:
        loaded = set(loaded_skill_names or [])
        if all(s in loaded for s in expect.skill_loaded):
            flags["skill_loaded"] = True  # ✓ — a positive is safe even under incomplete evidence
        elif loaded and skills_complete:
            flags["skill_loaded"] = False  # ✗ — ≥1 skill observed, evidence complete, expected absent
        else:
            flags["skill_loaded"] = None  # — : no signal or incomplete evidence → never a false ✗
    return flags


def _markdown_table_headers(text: str) -> list[list[str]]:
    """Return every Markdown table's ordered header cells.

    A table requires a header row immediately followed by a delimiter row whose every cell is
    at least three dashes with optional alignment colons. This keeps prose containing pipes from
    becoming a false table and makes the livetest contract a cell-list equality check.
    """

    headers: list[list[str]] = []
    lines = text.splitlines()
    for header_line, delimiter_line in zip(lines, lines[1:], strict=False):
        header = _markdown_row_cells(header_line)
        delimiter = _markdown_row_cells(delimiter_line)
        if not header or len(header) != len(delimiter):
            continue
        if all(_MARKDOWN_TABLE_DELIMITER_CELL_RE.fullmatch(cell.replace(" ", "")) for cell in delimiter):
            headers.append(header)
    return headers


def _markdown_row_cells(line: str) -> list[str]:
    stripped = line.strip()
    if "|" not in stripped:
        return []
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _flags_cell(flags: dict[str, bool | None]) -> str:
    """Render expect flags as a compact ``key:✓/✗/—`` cell (``—`` when none).

    A ``None`` value renders ``—`` (advisory "not evaluated" — SOFT-1922), distinct from a ``✗``.
    """
    if not flags:
        return "—"

    def _mark(v: bool | None) -> str:
        return "—" if v is None else ("✓" if v else "✗")

    return " ".join(f"{k}:{_mark(v)}" for k, v in flags.items())


_NO_TRACES = "(no reasoning traces captured)"


def render_behaviour_trace(
    db: Any,
    session_id: str | None,
    *,
    turn_lo: int | None,
    turn_hi: int | None,
    scoped: bool,
    shared_session: bool,
    intent: str | None,
    exit_reason: str | None,
    case_id: str,
) -> list[str]:
    """Per-case behaviour-trace block (SOFT-1920 / LT2-5): ``### <case_id>`` + per-turn woven traces.

    Scope mirrors the summary attribution EXACTLY (so it can't bleed a sibling case's turns):

    - **scoped chat** — traces in ``[turn_lo, turn_hi]``.
    - **ask mode** (``not shared_session``) — one session per case, so whole-session is already per-case.
    - **chat + not scoped** — no trustworthy boundary → ``(behaviour trace unavailable …)``; NEVER a
      session-wide read (that is the UNSCOPED-DELEGATION-BLEED the summary path guards against).

    Groups by ``turn_id`` ascending, weaves each turn via ``query.weave_turn_trace``. Zero in-scope traces
    → ``(no reasoning traces captured)``. Best-effort: any read/render error degrades to the sentinel,
    never raises.
    """
    head = f"### {case_id}" + (f" — intent: {intent}" if intent else "")
    lines = [head]
    # Single return so exit_reason (esp. "timeout") is appended even on the degraded paths below — a
    # timed-out case must show its exit in the block, consistent with the table's ⏱timeout marker.
    if shared_session and not scoped:
        lines.append("(behaviour trace unavailable — unattributed case)")
    elif not session_id:
        lines.append(_NO_TRACES)
    else:
        # The WHOLE read+scope+weave is best-effort: a trace-read error OR a render failure on one case
        # degrades that case to the sentinel and never aborts the report for the other cases.
        try:
            traces = list_traces(session_id, db=db)
            if scoped and turn_lo is not None and turn_hi is not None:
                traces = [t for t in traces if t.get("turn_id") is not None and turn_lo <= t["turn_id"] <= turn_hi]
            by_turn: dict[Any, list[dict[str, Any]]] = defaultdict(list)
            for t in traces:
                by_turn[t.get("turn_id")].append(t)
            body: list[str] = []
            for turn_id in sorted(by_turn, key=lambda x: (x is None, x or 0)):
                woven = weave_turn_trace(by_turn[turn_id])
                if woven:
                    body.append(f"**Turn {turn_id}**")
                    body.extend(woven)
            lines.extend(body or [_NO_TRACES])
        except Exception:  # noqa: BLE001 — read/render failure degrades to the sentinel, never aborts
            logger.warning(
                "behaviour trace: render failed for case %s (session=%s)", case_id, session_id, exc_info=True
            )
            lines.append(_NO_TRACES)
    if exit_reason:
        lines.append(f"_exit: {exit_reason}_")
    return lines


def render_report(suite: Suite, results: list[CaseResult], *, db: Any, out_dir: Path) -> Path:
    """Write ``report.md`` + per-case ``<id>.out`` under ``out_dir``; return ``out_dir``.

    Deterministic: the caller (CLI) owns the timestamped directory; this writes
    directly into ``out_dir``.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    expect_by_id = {c.id: c.expect for c in suite.cases}

    header = (
        f"# Live-test report — suite `{suite.name}` (mode `{suite.mode}`, persona `{suite.persona or 'scigent_host'}`)\n\n"
        f"{len(results)} case(s). Latency is wall-clock; tools/cost are attributed per case by turn "
        f"range in shared-session modes (`chat`, `gateway`), else joined session-wide. **cost** is "
        f"the per-case figure — the interactive panel's `cost` line is session-cumulative, so the "
        f"two differ. `expect` flags are advisory aids — **Claude judges accuracy**.\n\n"
        "| case | latency (s) | intent | iters | cost | tools fired | expect |\n"
        "|---|---|---|---|---|---|---|\n"
    )
    # Only a suite whose cases SHARE one session needs per-case scoping (SOFT-1918). Chat mode does
    # (one pty session for all cases); ask mode is one subprocess/session per case, so session-wide
    # already IS per-case there — it scopes by session and never shows "(unattributed)".
    shared_session = _is_shared_session(suite)

    prev_hi = 0  # high-water end of the last SCOPED case's range (shared-session monotonicity check)
    rows: list[str] = []
    child_section: list[str] = []  # per-case delegated-child sub-lines (SOFT-1919), rendered after the table
    behaviour_section: list[str] = []  # per-case woven behaviour traces (SOFT-1920 / LT2-5), after the table
    for r in results:
        ps = _summary_for(r)
        # A usable per-case boundary needs a session id AND both endpoints. In a SHARED session the
        # range must also be ordered (lo<=hi) AND start strictly after the previous scoped case: the
        # real kernel emits contiguous, non-overlapping ranges, so a reversed or overlapping range is
        # CORRUPT (parse drift / interleaved panels), not a benign miss — and a silent double-count is
        # exactly the wrong-but-invisible number this harness must never present. Flag it distinctly.
        has_range = bool(ps.session_id and ps.turn_id_start is not None and ps.turn_id_end is not None)
        ordered = has_range and ps.turn_id_start <= ps.turn_id_end
        in_order = ordered and (not shared_session or ps.turn_id_start > prev_hi)
        scoped = bool(shared_session and in_order)
        if scoped:
            fired = tools_fired(db, ps.session_id, ps.turn_id_start, ps.turn_id_end)
            # SOFT-1978: derive per-case cost at REPORT time from cost_ledger — symmetric with tools_fired
            # above (same session + turn range). The session-teardown embed now rides turn_id=None, so
            # `turn_id BETWEEN lo AND hi` excludes it (as it already excludes delegation rollups); no
            # pre-teardown snapshot on the panel is needed. A scoped case with no rows renders $0.0000.
            case_cost = db.session_cost_usd_for_turns(ps.session_id, ps.turn_id_start, ps.turn_id_end)
            prev_hi = ps.turn_id_end
        else:
            fired = tools_fired(db, ps.session_id)  # session-wide (legacy)
            # An unattributable CHAT case has NO trustworthy per-case cost — show "—", not the
            # session-cumulative figure the header labels per-case. ASK mode (one session per case) instead
            # keeps its panel total ``ps.cost_usd``: it has no turn-range to scope by, and a turn-agnostic
            # DB query (session_cost_usd) would RE-INCLUDE the NULL-turn teardown embed this ticket excludes
            # — so the pre-teardown panel figure IS the teardown-free per-case cost for ask (SOFT-1978).
            case_cost = None if shared_session else ps.cost_usd
        parent_names = [f["tool_name"] for f in fired]

        # Fold delegated child telemetry (SOFT-1919 / LT2-4). Only cases with a trustworthy
        # case→session scope get children: a chat-scoped case uses its turn range; ask mode (one
        # session per case) uses the whole session; a chat-unscoped FALLBACK case gets NONE — never
        # inherit a neighbour's delegation via the session-wide list (UNSCOPED-DELEGATION-BLEED).
        # Per-case loaded skills (SOFT-1922) are scoped EXACTLY like delegated children — strict, so a
        # sibling case's skill can't bleed in: chat-scoped → turn range; ask → whole session; chat-unscoped
        # → NONE (deliberately NOT the session-wide `tools_fired` fallback above — that would leak a
        # sibling's skill into an advisory flag the AC says must never be falsely "wrong").
        if scoped:
            child_rows = child_delegations(db, ps.session_id, ps.turn_id_start, ps.turn_id_end)
            parent_skills, parent_complete = skills_loaded(db, ps.session_id, ps.turn_id_start, ps.turn_id_end)
        elif not shared_session:
            child_rows = child_delegations(db, ps.session_id)
            parent_skills, parent_complete = skills_loaded(db, ps.session_id)
        else:
            child_rows = []
            parent_skills, parent_complete = [], True
        child_display, child_raw, child_skills, child_markers, child_lines = _fold_children(db, child_rows, r.case_id)
        child_section.extend(child_lines)

        # Child tools count toward expect.tool_fired (a specialist tool satisfies the hint); child
        # cost is NOT summed into the case cost — it is legible in the child section only.
        fired_names = parent_names + child_raw
        # Skill evidence = parent skills + folded child skills. It is COMPLETE only when the parent read was
        # whole (``parent_complete``) AND no child was dropped/unresolved/pending/unread (``child_markers``)
        # — else advisory skill judging degrades to `—` rather than a false ✗ for a skill that may live in
        # the missing telemetry.
        loaded_skills = parent_skills + child_skills
        skills_complete = parent_complete and not child_markers
        flags = eval_expect(
            expect_by_id.get(r.case_id), r.raw_output, fired_names, loaded_skills, skills_complete=skills_complete
        )
        (out_dir / f"{r.case_id}.out").write_text(r.raw_output, encoding="utf-8")

        case_cell = r.case_id
        if r.timed_out:
            case_cell += " ⏱timeout"
        if shared_session and not scoped:
            if has_range:  # a full boundary was present but rejected → reversed or overlapping = corrupt
                logger.warning(
                    "livetest report: case %s has a corrupt turn range %s..%s (prev case ended at %s, "
                    "session=%s); falling back to session-wide attribution",
                    r.case_id,
                    ps.turn_id_start,
                    ps.turn_id_end,
                    prev_hi,
                    ps.session_id,
                )
                case_cell += " (range-corrupt)"
            else:
                case_cell += " (unattributed)"  # boundary genuinely absent → benign session-wide fallback
        # child markers: (background child) / (delegation failed) / (child pending) / (unattributed child)
        for marker in child_markers:
            case_cell += f" {marker}"
        intent_cell = ps.intent or "—"
        iters_cell = str(ps.iterations) if ps.iterations is not None else "—"
        cost_cell = f"${case_cost:.4f}" if case_cost is not None else "—"
        # Parent tools raw + folded child tools tagged by persona (specialist:tool) in the tools cell.
        tools_cell = ", ".join(parent_names + child_display) or "—"
        rows.append(
            f"| {case_cell} | {r.latency_s:.1f} | {intent_cell} | {iters_cell} | "
            f"{cost_cell} | {tools_cell} | {_flags_cell(flags)} |"
        )

        # Per-case behaviour trace (SOFT-1920 / LT2-5). Exit reason: a timed-out case's truth is
        # r.timed_out (it may have no summary panel), overriding any parsed exit_reason. turn_lo/hi are
        # passed raw — render_behaviour_trace reads them ONLY under `scoped`, so no `if scoped` here.
        # NOTE (LT2-5 debt): the (scoped, shared_session) → range/whole-session/none decision is now
        # expressed in three places (summary attribution above, the child_delegations branch, and here).
        # A future cleanup could resolve one scope directive per case and hand it to all three consumers.
        case_exit_reason = "timeout" if r.timed_out else ps.exit_reason
        behaviour_section.extend(
            render_behaviour_trace(
                db,
                ps.session_id,
                turn_lo=ps.turn_id_start,
                turn_hi=ps.turn_id_end,
                scoped=scoped,
                shared_session=shared_session,
                intent=ps.intent,
                exit_reason=case_exit_reason,
                case_id=r.case_id,
            )
        )
    body = header + "\n".join(rows) + "\n"
    if child_section:
        body += "\n## Delegated children\n\n" + "\n".join(child_section) + "\n"
    if behaviour_section:
        body += "\n## Behaviour trace\n\n" + "\n".join(behaviour_section) + "\n"
    (out_dir / "report.md").write_text(body, encoding="utf-8")
    return out_dir
