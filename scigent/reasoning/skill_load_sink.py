"""A per-turn skill-load sink published on a ContextVar (SOFT-1917 / LT2-2).

``load_skill`` (``scigent/bio_tools/skills_runtime.py``) runs in three different execution contexts — the api
dispatch thread pool, and the claude_code in-process MCP server's ``asyncio.to_thread`` hop (both the
native tool handler and the ``request_tool`` execute-on-behalf path). It cannot see the kernel's
``_trace_buffer`` directly, so it reports its outcome to a sink the kernel publishes here.

A ``ContextVar`` (NOT a ``threading.local``) is used deliberately: it propagates across the
``asyncio.run`` / ``to_thread`` hop the in-process MCP server uses, exactly as the delegation ContextVars
in ``scigent/delegation/spawn.py`` do (see the note at the top of that module). The kernel re-publishes the
sink before every worker call and every tool dispatch (overwrite semantics, never cleared in production —
each turn re-publishes before any load can run), so a delegated child's loads attribute to the innermost
active agent (the bg-review curator fork, being a full child ``run_conversation``, publishes its OWN sink
and so attributes to the child session). A genuinely unpublished context — a direct ``load_skill`` call
outside any kernel turn — emits nothing.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# Holds a callback ``cb(*, name: str, root: str | None, ok: bool)`` bound to the enclosing agent's turn,
# or ``None`` when no turn has published one.
_sink_var: contextvars.ContextVar[Callable[..., Any] | None] = contextvars.ContextVar(
    "scigent_skill_load_sink", default=None
)


def set_skill_load_sink(cb: Callable[..., Any]) -> None:
    """Publish the enclosing turn's skill-load sink (best-effort telemetry; overwrite semantics)."""
    _sink_var.set(cb)


def clear_skill_load_sink() -> None:
    """Drop any published sink (child has no enclosing turn again)."""
    _sink_var.set(None)


def emit_skill_load(*, name: str, root: str | None, ok: bool) -> None:
    """Report a skill-load outcome to the published sink, if any.

    Best-effort: an unpublished context is a silent no-op, and any exception the sink raises is logged
    and swallowed — reporting telemetry must never break ``load_skill`` or the worker turn. **This
    no-raise guarantee is load-bearing**: ``load_skill`` calls this on its success path with no local
    guard, so any statement added here that could raise (outside the ``cb(...)`` try) would turn a
    successful skill load into a tool error. Keep every non-``cb`` line here infallible.
    """
    cb = _sink_var.get()
    if cb is None:
        return
    try:
        cb(name=name, root=root, ok=ok)
    except Exception:  # noqa: BLE001 — telemetry sink must never break the caller
        logger.debug("skill_load sink raised for %r (root=%s ok=%s)", name, root, ok, exc_info=True)
