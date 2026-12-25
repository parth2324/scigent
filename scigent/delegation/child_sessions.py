"""Background-activity rows → ``ChildSessionSummary`` (SOFT-1832 / design §4.3).

The gateway exposes a session's background activity (delegate children + local script runs) as
transport-neutral, ``kind``-tagged rows via :meth:`~scigent.gateway.contract.Gateway.background_activity`
— it must not know any UI's field vocabulary (the gateway-neutrality invariant, see
``scigent/gateway/contract.py``). This module maps those neutral rows to the
:class:`ChildSessionSummary` shape the desktop's child rail reads, plus the panel PATCH
(:func:`delegate_child_patch`) the fan-out sink publishes. Pure — no DB, no gateway, no I/O.

Distinct from :mod:`scigent.session_host.activity` (SOFT-1831), which translates live tool-progress
beats to per-turn frames; this is the polled, per-session activity list.

Also the one home of the persona display-name mapping (:func:`display_persona`), so every surface
that labels a persona agrees.
"""

from __future__ import annotations

import json
import os
from typing import Any

from pydantic import BaseModel

from scigent.delegation import stop_registry
from scigent.delegation.query import is_fanout_launching, partial_result_descriptor, presented_status
from scigent.platforms.internal_tools import is_internal_mechanism_tool
from scigent.state.transcript import content_to_text as _content_to_text

# One-line preview cap — mirrors the frontend MAIN_PREVIEW_MAX_CHARS so the muted subtitle
# reads consistently across rows (CSS truncates to one line regardless; this bounds the DOM string).
_PREVIEW_MAX_CHARS = 150

#: Persona id → human-facing label (SOFT-2794 Part B). ``agent_name`` / ``active_agent_id`` stay the
#: raw id everywhere; only a display field routes through :func:`display_persona`. Reversible:
#: delete the one entry to go back to the identity mapping.
HOST_PERSONA_DISPLAY: dict[str, str] = {"scigent_host": "Scigent"}


def display_persona(persona_id: str) -> str:
    """The human-facing label for a persona id; identity when unmapped."""
    return HOST_PERSONA_DISPLAY.get(persona_id, persona_id)


def _preview(content: Any) -> str | None:
    """Flatten a raw message ``content`` cell (str | Anthropic block-list | None) to a one-line,
    length-capped preview. Reuses :func:`~scigent.state.transcript.content_to_text` (the one
    block→text flatten) so decoding isn't re-implemented; ``None`` when empty."""
    text = _content_to_text(content).strip()
    if not text:
        return None
    return f"{text[:_PREVIEW_MAX_CHARS]}…" if len(text) > _PREVIEW_MAX_CHARS else text


class ChildSessionSummary(BaseModel):
    """One row of the web Agents / background-activity panel — a delegate child or a local script run.

    Field set matches the frontend ``ChildSessionWire`` (``useChildSessions.ts``); ``.id`` doubles as
    the ``_page_envelope`` cursor id. ``run_id`` is never rendered (a script run's ``id`` is href/key only).
    """

    id: str
    title: str | None = None
    tool: str | None = None
    session_name: str | None = None
    labels: dict[str, str] = {}
    current_task_status: str | None = None
    last_task_error: dict[str, str] | None = None
    busy: bool = False
    last_message_preview: str | None = None
    pending_elicitations_count: int = 0
    # Code-dev plan I6: the session's directory for display (``./sub`` under the parent's directory,
    # ``~/proj`` for the session's own row), or None for a session without one.
    active_dir: str | None = None


def _display_dir(row: dict[str, Any]) -> str | None:
    """The row's ``active_dir`` in display form: relative to ``parent_active_dir`` when the row
    carries it, else home-relative. Lexical only (no filesystem access)."""
    raw = row.get("active_dir")
    if not isinstance(raw, str) or not raw:
        return None
    from scigent.code_dev.interfaces import ActiveDir
    from scigent.code_dev.workspace.active_dir import display

    parent = row.get("parent_active_dir")
    relative_to = None
    if isinstance(parent, str) and parent:
        norm = os.path.normpath(parent)
        relative_to = ActiveDir(logical=norm, real=norm, key=os.path.normcase(norm))
    return display(raw, relative_to=relative_to)


# presented_status() adds durable interruption to the CLI glyph vocabulary; the frontend
# childStatus only renders the red "Failed" treatment for the literal "failed", so every
# failure bucket remaps here.
_DELEGATE_STATUS = {
    "active": None,
    "completed": "completed",
    "error": "failed",
    "timeout": "failed",
    "interrupted": "failed",
    "stopped": "stopped",
}


def to_child_session_summary(row: dict[str, Any]) -> ChildSessionSummary:
    """Map one neutral, ``kind``-tagged activity row to a :class:`ChildSessionSummary`."""
    kind = row.get("kind")
    if kind == "self":
        return _self_to_summary(row)
    if kind == "local_script":
        return _local_script_to_summary(row)
    if kind == "delegate":
        return _delegate_to_summary(row)
    raise ValueError(f"unknown activity kind: {kind!r}")


def _self_to_summary(row: dict[str, Any]) -> ChildSessionSummary:
    """The host session's own row (``gateway.session_activity`` prepends it). Renders the panel's
    LIVE main line: persona (``active_agent_id``) as the label, ``status=='running'`` → busy dot, and
    the live ``current_span`` as the "what it's doing now" preview. ``None`` when thinking / idle: a
    SETTLED row falls back to the snapshot message preview, while a BUSY row keeps the last live span
    the frontend was given (see below) rather than swapping the line mid-turn.

    A span that is kernel MECHANISM
    (:func:`~scigent.platforms.internal_tools.is_internal_mechanism_tool` — the ``expand_tool_result``
    drill) reads as "no live span" here, the POLLED twin of the live drop in
    ``activity.py::child_session_delta``; both are needed because a poll landing mid-drill would
    otherwise re-assert the name the delta declined to send, ~15s apart.

    The two halves say it with different wire shapes — the delta OMITS the field (patch semantics),
    this sends ``None`` — and they mean the SAME thing only because of what the frontend does with a
    busy row: while ``busy`` is true, ``MainRow`` keeps the last live span it was given rather than
    falling through to the snapshot message preview, so "absent" and "null" both land on "keep naming
    the last REAL step". Before that, the two disagreed in a way the user could see — the delta held
    ``query_compound`` while a poll landing mid-drill swapped the line to message text — which made a
    drill a visible event on the row, the exact thing this filter exists to prevent. The fall-through
    is still what a SETTLED row does, which is what makes the preview line read as "last message"
    once the turn ends.

    The gateway keeps reporting the real span (``runner.py::_self_activity_row``): this is a
    render-side filter, and the CLI fleet view (``scigent sessions``) still shows the drill, which is
    right for an operator surface."""
    persona = display_persona(row.get("active_agent_id") or "?")
    span = row.get("current_span")
    return ChildSessionSummary(
        id=row["id"],
        title=persona,
        tool=persona,
        session_name=None,
        labels={"kind": "self"},
        current_task_status=None,
        last_task_error=None,
        busy=row.get("status") == "running",
        last_message_preview=None if is_internal_mechanism_tool(span) else span,
        pending_elicitations_count=0,
        active_dir=_display_dir(row),
    )


def _local_script_to_summary(row: dict[str, Any]) -> ChildSessionSummary:
    busy = bool(row.get("busy"))
    status = None if busy else ("completed" if row.get("status") == "succeeded" else "failed")
    error = row.get("error")
    return ChildSessionSummary(
        id=row["run_id"],
        title=row.get("source_display_path") or row["run_id"],
        tool="local script",
        labels={"kind": "local_script"},
        current_task_status=status,
        last_task_error={"code": row.get("status") or "failed", "message": error or row.get("status") or "failed"}
        if status == "failed"
        else None,
        busy=busy,
        last_message_preview=None,
        pending_elicitations_count=0,
    )


def _delegate_labels(row: dict[str, Any]) -> dict[str, str]:
    """Labels for a delegate row, including its stop state when one was requested.

    SOFT-3071 #3 asks for "stop requested" to be distinguishable from "stopped". A stop is
    cooperative — signalled now, honored at the child's next loop head — so for a window the child is
    genuinely neither running-normally nor stopped, and collapsing that into either one is the thing
    the operator currently cannot see.

    Carried as a LABEL rather than as ``current_task_status`` deliberately: the durable status
    vocabulary (``_DELEGATE_STATUS``) is a closed set the frontend's ``childStatus`` maps to specific
    treatments, and a value it does not know would render as nothing. A label is additive and cannot
    break that mapping. Making it *visible* still needs a small frontend change.
    """
    labels = {"kind": "delegate", "spawn_kind": row.get("spawn_kind") or "delegate"}
    state = stop_registry.stop_state(row["id"])
    if state in ("stopping", "winding_down", "stopped"):
        labels["stop_state"] = state
    return labels


# Plan §3.3: the deferred-fork fallback's reason a launching child is waiting. Closed set; anything
# else in ``delegate_runtime.launch_wait`` is ignored rather than forwarded to the frontend.
_LAUNCH_WAIT_LABELS = frozenset({"host_turn"})


def _fanout_runtime(row: dict[str, Any]) -> dict[str, Any]:
    """The decoded ``delegate_runtime`` object, or ``{}`` when absent/unreadable/not an object.

    Only the fan-out keys are read from it here; an unreadable cell degrades to the legacy
    presentation (no launching state), never to an error on the panel read."""
    raw = row.get("delegate_runtime")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _delegate_to_summary(row: dict[str, Any]) -> ChildSessionSummary:
    exit_reason = row.get("exit_reason")
    durable_status = presented_status(row.get("status"), exit_reason)
    current = _DELEGATE_STATUS[durable_status]
    runtime = _fanout_runtime(row)
    # "Launching" (plan §3.3) is DERIVED, not a durable status: ``_DELEGATE_STATUS`` stays closed and
    # only an active fan-out child whose subagent has not started yet reads as the frontend's existing
    # "launching" value (busy, so the activity strip shows it as "Starting").
    launching = current is None and is_fanout_launching(row.get("status"), exit_reason, runtime.get("fanout_state"))
    last_task_error = None
    if current == "failed":
        fallback = "interrupted" if durable_status == "interrupted" else "error"
        detail = exit_reason or fallback
        last_task_error = {"code": detail, "message": detail}
    partial_result = partial_result_descriptor(exit_reason, row.get("id"))
    labels = _delegate_labels(row)
    if partial_result is not None:
        labels["stop_reason"] = str(exit_reason)
        labels["partial_result_retrievable"] = "true"
    if launching and runtime.get("launch_wait") in _LAUNCH_WAIT_LABELS:
        labels["launch_wait"] = str(runtime["launch_wait"])
    persona = display_persona(row.get("active_agent_id") or "?")
    # Live busy (SOFT-1832 v2), not just exit_reason: a durable terminal exit_reason always wins
    # (never busy, even if a stale live span lingers). Otherwise a positive live signal
    # (``live_status=='running'``) decides; with no live signal fall back to exit_reason truthiness
    # — `not exit_reason` (not `is None`) matches terminal_status, so an empty-string exit_reason
    # reads active/busy rather than "Idle".
    live_status = row.get("live_status")
    if current is not None:
        busy = False
    elif launching:
        busy = True
    elif live_status is not None:
        busy = live_status == "running"
    else:
        busy = not exit_reason
    return ChildSessionSummary(
        id=row["id"],
        title=persona,
        tool=persona,
        session_name=None,
        labels=labels,
        current_task_status="launching" if launching else current,
        last_task_error=last_task_error,
        busy=busy,
        # The child's latest message, flattened from the raw content session_activity passes through
        # (None when it has spoken nothing yet). session_name stays None (persona is already the label
        # via childPrimaryLabel) and pending_elicitations 0 (no per-session elicitation surface exists
        # yet — mirrors GatewaySnapshot's honest-empty default).
        last_message_preview=_preview(row.get("last_message_content")),
        pending_elicitations_count=0,
        active_dir=_display_dir(row),
    )


#: Summary fields a bare ``sessions`` row cannot fill (they come from the panel read's joins). A live
#: PATCH built from the row alone must OMIT them — an omitted key means "unchanged" to
#: ``applyChildSessionUpdated``, while ``None`` would blank a real preview.
_ROW_ONLY_PATCH_EXCLUDE = frozenset({"last_message_preview", "session_name", "pending_elicitations_count"})


def delegate_child_patch(row: dict[str, Any]) -> dict[str, Any]:
    """The ``child`` object of a ``session.child_session.updated`` PATCH for one delegate, built from
    its bare ``sessions`` row by the SAME derivation the panel poll uses (:func:`_delegate_to_summary`),
    so a pushed status (``launching`` → running → terminal) can never disagree with the next poll.

    Wave 2: the fan-out sink pushes this through ``scigent.delegation.updates_hub`` (to the desktop core's subscriber)
    whenever a fan-out child's ``fanout_state`` or terminal status moves."""
    summary = _delegate_to_summary(row).model_dump()
    exclude = _ROW_ONLY_PATCH_EXCLUDE
    if "parent_active_dir" not in row:
        # Without the parent's directory the relative form cannot be built; omit (= unchanged).
        exclude = exclude | {"active_dir"}
    return {k: v for k, v in summary.items() if k not in exclude}
