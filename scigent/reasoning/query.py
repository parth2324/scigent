"""Reasoning cache read paths — ``explain`` narrative, raw trace fetch, and the per-turn
behaviour-trace weaver the livetest report renders (SOFT-1920 / LT2-5).
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from typing import Any

from scigent.state.db import get_state_db

# ``tool_rationale`` content is ``"invoked <name> with <args> → success=<bool>"`` (capture_rationale writes
# NO meta), so the tool name lives only in the text — parse it to align rationales to ``tool_exec`` by name.
# NOTE (LT2-5 debt): this couples to the kernel's prose format (agent.py ``capture_rationale`` call site);
# ``test_rationale_name_re_matches_kernel_prose`` pins that coupling so a format drift fails loudly here
# rather than silently degrading every rationale to ``unmatched``. The deeper fix is to emit ``tool_name``
# in ``capture_rationale``'s meta (like ``tool_exec`` already does) — a capture-layer follow-up.
_RATIONALE_NAME_RE = re.compile(r"^invoked (\S+) ")
_INLINE_CAP = 160  # bounded inline preview/error/gate length — keep a behaviour-trace line readable
_FAILURE_DETAIL_CAP = 500
_KNOWN_TYPES = {"thinking", "plan", "tool_exec", "tool_rationale", "skill_load", "gate_dialog"}


def _tool_payload(text: Any) -> tuple[str, dict[str, Any] | None]:
    """Decode only a complete seam-owned payload, never an embedded JSON object."""
    # Keep the kernel import below reasoning's module boundary. Importing
    # ``scigent.kernel.content_guard`` initializes ``scigent.kernel`` (and therefore the
    # provider graph, which imports this module), so a module-level import makes a
    # reasoning-first consumer depend on CLI import order.
    from scigent.kernel.content_guard import unwrap_envelope_body

    raw = text if isinstance(text, str) else (str(text) if text is not None else "")
    candidate = unwrap_envelope_body(raw)
    candidate = candidate if candidate is not None else raw
    try:
        payload = json.loads(candidate)
    except Exception:  # noqa: BLE001 — telemetry extraction is best-effort for arbitrary tool bytes
        return candidate, None
    return candidate, payload if isinstance(payload, dict) else None


def tool_payload_failed(text: Any) -> bool:
    """Whether the complete seam-owned payload explicitly reports ``ok=false``."""
    _candidate, payload = _tool_payload(text)
    return payload is not None and payload.get("ok") is False


def failure_detail(text: Any) -> str:
    """Prefer the complete seam-owned payload's error, with a bounded raw fallback.

    API capture passes the exact serialized result; Claude Code capture passes the
    exact :func:`scigent.kernel.content_guard.envelope` frame. Embedded JSON inside
    arbitrary output is never promoted to structured telemetry. Model-facing bytes
    are untouched.
    """
    candidate, payload = _tool_payload(text)
    if payload is not None:
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()[:_FAILURE_DETAIL_CAP]
    return candidate[:_FAILURE_DETAIL_CAP]


def _decode_meta(raw: Any) -> dict[str, Any]:
    """``reasoning_traces.meta`` is a ``json.dumps`` string (db.append_traces) — decode defensively."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def list_traces(session_id: str, *, turn_id: int | None = None, db: Any = None) -> list[dict[str, Any]]:
    """Fetch reasoning traces for a session (optionally one turn).

    ``db`` is an optional injected state-db (LT2-5): callers with their own handle — the livetest report,
    tests — pass it; the CLI/default path uses ``get_state_db()``. Reuses the single ``list_traces`` read
    path (no re-implemented SQL).
    """
    return (db or get_state_db()).list_traces(session_id, turn_id=turn_id)


def explain_turn(session_id: str, turn_id: int) -> str:
    """Render a human-readable narrative of a single turn's reasoning (reuses ``weave_turn_trace``)."""
    traces = list_traces(session_id, turn_id=turn_id)
    if not traces:
        return f"(no traces captured for session={session_id} turn={turn_id})"
    lines = [f"## Session {session_id} — Turn {turn_id}", ""]
    lines.extend(weave_turn_trace(traces))
    return "\n".join(lines).strip()


def _bounded(text: Any) -> str:
    """Collapse whitespace + cap length so a preview/error/gate stays on one readable line."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= _INLINE_CAP else flat[:_INLINE_CAP] + "…"


def _ordinal_key(meta: dict[str, Any]) -> tuple[bool, int]:
    """Defensive ordinal sort key over a DECODED meta — ANY non-int ordinal (None/str/…) sorts LAST."""
    ordinal = meta.get("ordinal")
    valid = isinstance(ordinal, int) and not isinstance(ordinal, bool)
    return (not valid, ordinal if valid else 0)


def _align_rationales(
    exec_metas: list[dict[str, Any]], rationales: list[dict[str, Any]]
) -> tuple[dict[int, str], list[tuple[str, str]]]:
    """Pair ``tool_exec`` metas to ``tool_rationale`` rows by UNIQUE name only.

    A rationale attaches to an exec IFF exactly ONE exec and exactly ONE rationale in the turn share the
    (non-None) parsed tool name. Concurrent same-name calls have no join key (ThreadPoolExecutor dispatch,
    and rationales carry no ordinal), so they are left unpaired rather than mis-attached.

    Returns ``(matched, leftover)``: ``matched`` maps an exec's index → the rationale content; ``leftover``
    is ``[(label, content)]`` for un-attached rationales — ``ambiguous`` when the name did match ≥1 exec
    (duplicate-name collision), else ``unmatched``. The ``if/else`` makes "matched ⇒ not leftover"
    structural — a matched rationale can't also fall through to leftover.
    """
    # Coerce a corrupt (non-str) tool_name to None: meta is arbitrary persisted JSON, so a
    # {"tool_name": []} is possible and would make Counter choke on an unhashable value. The tool still
    # renders (as "?"), just unaligned — never raise (keeps weave_turn_trace's never-raises contract).
    exec_names = [n if isinstance(n, str) else None for n in (m.get("tool_name") for m in exec_metas)]
    rat_entries = [
        ((m.group(1) if (m := _RATIONALE_NAME_RE.match(r.get("content", ""))) else None), r.get("content", ""))
        for r in rationales
    ]
    exec_count = Counter(exec_names)
    rat_count = Counter(name for name, _ in rat_entries)
    exec_name_set = {n for n in exec_names if n is not None}

    matched: dict[int, str] = {}
    leftover: list[tuple[str, str]] = []
    for name, content in rat_entries:
        if name is not None and exec_count[name] == 1 and rat_count[name] == 1:
            matched[exec_names.index(name)] = content  # count==1 ⇒ the index is unique
        else:
            leftover.append(("ambiguous" if name in exec_name_set else "unmatched", content))
    return matched, leftover


def _tool_lines(meta: dict[str, Any], rationale: str | None) -> list[str]:
    """One tool call: effective outcome + latency + bounded payload preview/error, with its rationale."""
    name = meta.get("tool_name") or "?"
    # SOFT-2123: `ok` is the EFFECTIVE outcome (boundary AND payload) — a soft {ok:false} payload now
    # records ok=False here, with its detail in `error`. (The BOUNDARY signal — did the call raise — lives
    # on ToolPostSpan.success / tool_audit.success / the JSONL logger, not this trace.)
    head = f"- tool `{name}` — ok={meta.get('ok')}"
    if meta.get("latency_ms") is not None:
        head += f" ({meta['latency_ms']}ms)"
    if meta.get("result_preview"):  # bounded success preview (soft/boundary failures carry `error` instead)
        head += f" · preview: {_bounded(meta['result_preview'])}"
    if meta.get("error"):
        head += f" · error: {_bounded(meta['error'])}"
    out = [head]
    if rationale:
        out.append(f"    ↳ rationale: {_bounded(rationale)}")
    return out


def weave_turn_trace(traces: list[dict[str, Any]]) -> list[str]:
    """Weave ONE turn's ``reasoning_traces`` rows into readable markdown lines (SOFT-1920 / LT2-5).

    Fixed semantic order — thinking → plan → tool calls (by ordinal, each UNIQUE-name-aligned to its
    rationale) → skill_load(s) → gate_dialog(s) → unknown/future capture types (generic, labelled by
    type). Best-effort: never raises (defensive meta decode + ordinal sort), never drops a ``tool_exec``,
    never mis-attaches a rationale under concurrent same-name dispatch. ``[]`` for empty input.
    """
    if not traces:
        return []
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tr in traces:
        by_type[tr.get("capture_type") or "?"].append(tr)

    lines: list[str] = []
    for tr in by_type.get("thinking", []):
        lines.append(f"- thinking: {tr.get('content', '')}")
    for tr in by_type.get("plan", []):
        phase = _decode_meta(tr.get("meta")).get("phase")
        tag = f" ({phase})" if phase and phase != "plan" else ""  # "plan (plan)" is redundant
        lines.append(f"- plan{tag}: {tr.get('content', '')}")

    exec_metas = [_decode_meta(e.get("meta")) for e in by_type.get("tool_exec", [])]  # decode once
    matched, leftover = _align_rationales(exec_metas, by_type.get("tool_rationale", []))
    for i in sorted(range(len(exec_metas)), key=lambda idx: _ordinal_key(exec_metas[idx])):
        lines.extend(_tool_lines(exec_metas[i], matched.get(i)))
    for label, content in leftover:
        lines.append(f"- rationale ({label}): {content}")

    for tr in by_type.get("skill_load", []):
        meta = _decode_meta(tr.get("meta"))
        extras = [f"{k}={meta[k]}" for k in ("root", "source") if meta.get(k)]
        suffix = f" ({', '.join(extras)})" if extras else ""
        lines.append(f"- skill `{meta.get('name') or '?'}`{suffix}")

    for tr in by_type.get("gate_dialog", []):
        meta = _decode_meta(tr.get("meta"))
        bits = [str(meta[k]) for k in ("verdict", "phase") if meta.get(k)]
        if meta.get("round") is not None:
            bits.append(f"round {meta['round']}")
        head = "- gate"
        if meta.get("tool"):
            head += f" `{meta['tool']}`"
        if bits:
            head += f" ({', '.join(bits)})"
        lines.append(f"{head}: {_bounded(tr.get('content', ''))}")

    for capture_type, rows in by_type.items():  # unknown/future types render generically (AC3)
        if capture_type in _KNOWN_TYPES:
            continue
        for tr in rows:
            lines.append(f"- {capture_type}: {tr.get('content', '')}")
    return lines
