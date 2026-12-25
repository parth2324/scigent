"""A per-turn delegation-outcome sink published on a ContextVar (SOFT-2060).

``delegate_task`` / ``delegate_parallel`` (``scigent/delegation/spawn.py``) run in three execution contexts —
the api dispatch, the claude_code in-process MCP server's ``asyncio.to_thread`` hop, and background /
fan-out worker threads. None of them can see the kernel's ``_trace_buffer`` directly, so the delegate
wrapper reports the structured outcome (child session ids, payload ok, background task id) to a sink the
kernel publishes here. The kernel appends a ``delegation`` reasoning trace from it — the structured value
travels through the callback, BEFORE the MCP guard/truncation that hides the child id in the tool result.

A ``ContextVar`` (NOT a ``threading.local``) is used deliberately: it propagates across the
``asyncio.to_thread`` hop the in-process MCP server uses, exactly as the delegation ContextVars in
``scigent/delegation/spawn.py`` do. This mirrors ``scigent/reasoning/skill_load_sink.py`` (LT2-2) with ONE
deliberate difference: ``emit_delegation`` takes a **pre-captured** sink rather than reading ``_sink_var``
at emit time. The delegate wrapper snapshots the sink with :func:`current_delegation_sink` at ENTRY — before
it runs the child, whose own ``_call_llm`` republishes ITS sink into the (foreground-inline) context. Emit
must attribute to the caller that made the delegation, not to the child it spawned (SOFT-2060 C1).
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# Holds a callback ``cb(*, tool_name: str, children: list[dict], ok: bool, background_task_id: str | None)``
# bound to the enclosing agent's turn, or ``None`` when no turn has published one.
_sink_var: contextvars.ContextVar[Callable[..., Any] | None] = contextvars.ContextVar(
    "scigent_delegation_sink", default=None
)


def set_delegation_sink(cb: Callable[..., Any]) -> None:
    """Publish the enclosing turn's delegation sink (best-effort telemetry; overwrite semantics)."""
    _sink_var.set(cb)


def clear_delegation_sink() -> None:
    """Drop any published sink (child has no enclosing turn again)."""
    _sink_var.set(None)


def current_delegation_sink() -> Callable[..., Any] | None:
    """Snapshot the currently-published sink, or ``None``.

    The delegate wrapper calls this at ENTRY and passes the result to :func:`emit_delegation` at exit, so a
    child spawned in between (which republishes its own sink into the same context on the foreground-inline
    path) cannot redirect the parent's delegation record to the child's session (SOFT-2060 C1).
    """
    return _sink_var.get()


def emit_delegation(
    sink: Callable[..., Any] | None,
    *,
    tool_name: str,
    children: list[dict[str, Any]],
    ok: bool,
    background_task_id: str | None,
    background_task_ids: list[str] | None = None,
) -> None:
    """Report a delegation outcome to a PRE-CAPTURED sink, if any.

    Best-effort: a ``None`` sink is a silent no-op, and any exception the sink raises is logged and
    swallowed — reporting telemetry must never break the delegation, the tool call, or the turn. The only
    fallible statement here is the ``sink(...)`` call, inside try/except; keep every other line infallible.

    ``background_task_ids`` (SOFT-2871) is an ADDITIVE widening, defaulted so every existing caller is
    unchanged: ``delegate_parallel`` now returns N background handles rather than a joined result, and
    a single ``background_task_id`` cannot carry N. It is always passed to the sink (never
    conditionally), so the sink's keyword contract stays one fixed shape rather than two.
    """
    if sink is None:
        return
    try:
        sink(
            tool_name=tool_name,
            children=children,
            ok=ok,
            background_task_id=background_task_id,
            background_task_ids=background_task_ids,
        )
    except Exception:  # noqa: BLE001 — telemetry sink must never break the caller
        logger.debug("delegation sink raised for %r (ok=%s)", tool_name, ok, exc_info=True)
