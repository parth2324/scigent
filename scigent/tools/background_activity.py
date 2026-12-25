"""`list_background_activity` agent tool (SOFT-2071).

A flat, cross-kind "what's running now" index over durable delegate/local-script activity plus
sanitized process-local host activity, one line each. This is the *index*; for delegate cost/tree
detail use ``check_delegations``.

The durable portion shares the read model behind the web Agents panel (SOFT-1832); this agent tool
also prepends sanitized live host rows. Session resolved via the delegation parent-context
ContextVar, like ``check_delegations``.
"""

from __future__ import annotations

from typing import Any

from scigent.bio_tools.wrap import bio_tool
from scigent.delegation.query import partial_result_descriptor, presented_status
from scigent.delegation.spawn import _resolve_parent_context
from scigent.state.db import get_state_db
from scigent.tools.host_background import active_host_tool_activity

# presented_status() → agent vocab. "active" reads as "running"; failures stay DISTINCT
# (the web panel's _DELEGATE_STATUS collapses them to "failed" for the UI — an agent wants the
# difference, e.g. to retry a timeout but not a hard error).
_DELEGATE_STATUS = {
    "active": "running",
    "completed": "completed",
    "error": "error",
    "timeout": "timeout",
    "interrupted": "interrupted",
    "stopped": "stopped",
}


def _delegate_entry(row: dict[str, Any]) -> dict[str, Any]:
    exit_reason = row.get("exit_reason")
    status = _DELEGATE_STATUS[presented_status(row.get("status"), exit_reason)]
    entry = {
        "kind": "delegate",
        "id": row["id"],
        "label": row.get("active_agent_id") or "?",
        "status": status,
        "busy": status == "running",
    }
    if status in ("error", "timeout") or (status == "interrupted" and exit_reason):
        entry["error"] = exit_reason
    partial_result = partial_result_descriptor(exit_reason, row.get("id"))
    if partial_result is not None:
        entry["stop_reason"] = exit_reason
        entry["partial_result"] = partial_result
    return entry


def _local_script_entry(row: dict[str, Any]) -> dict[str, Any]:
    entry = {
        "kind": "local_script",
        "id": row["run_id"],
        "label": row.get("source_display_path") or row["run_id"],
        "status": row["status"],
        "busy": bool(row.get("busy")),
        "output_path": row["output_dir"],
    }
    if row.get("error"):
        entry["error"] = str(row["error"])[:500]
    return entry


@bio_tool()
def list_background_activity() -> dict[str, Any]:
    """List this session's background activity — host background tools, delegates, and local scripts — with each
    one's live status. Use it to answer "what's still running?" in a single call. Returns
    ``{ok, count, running, activity: [{kind, id, label, status, busy, error?, stop_reason?,
    partial_result?}]}``; delegate status may be running/completed/error/timeout/interrupted/stopped."""
    parent_ctx = _resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "list_background_activity must be invoked from inside a ScigentAgent conversation.",
        }
    session_id = str(parent_ctx["parent_session_id"])
    rows = get_state_db().background_activity(session_id)
    durable = [
        _local_script_entry(r) if r["kind"] == "local_script" else _delegate_entry(r)
        for r in rows
        if r["kind"] in ("local_script", "delegate")
    ]
    activity = [*active_host_tool_activity(session_id=session_id), *durable][:50]
    return {
        "ok": True,
        "count": len(activity),
        "running": sum(1 for e in activity if e["busy"]),
        "activity": activity,
    }
