"""Per-call identity for in-process scigent MCP tool calls (wave 2, workstream C; spike S1).

One in-process ``scigent_tools`` server can serve several callers at once: the persistent host's
turns (workstream A) and the subagent children of a fan-out process B or of a Q-11 host
(workstream C's :class:`~scigent.delegation.fanout_gate.FanoutGate`). Closure capture at build time
cannot tell those callers apart, so a server built with a ``dispatch_resolver`` asks, on EVERY
``tools/call``, "whose call is this?":

    T  = current_tool_use_id()             # _meta["claudecode/toolUseId"] on the tools/call (S1)
    dc = await resolver(T, bare_tool_name)  # the caller's DispatchContext, or None
    None → refuse, nothing executed (fail closed: unknown T, unbound agent, stale turn, any error)

When no resolver is given the server is byte-identical to wave 1 (``mcp_server`` keeps its
build-time capture). Nothing here imports the kernel or the SDK.

Code-dev (item I4): a resolver may also say WHERE the caller works. ``DispatchContext.active_dir`` is
bound as ``workspace.context``'s ContextVar around the handler (``mcp_server.
_run_in_dispatch_context``), and :attr:`DispatchContext.owner` is the caller's buffer / daemon
:class:`~scigent.workspace.interfaces.Owner`. Both default to "not a workspace caller"; workspace tools
then resolve the session's directory from its row.

``batch`` (DECISIONS 2026-12-24): ``DispatchContext.decide_tool`` decides each batched call as a direct
one, and ``DispatchContext.tool_progress`` reports each one live.
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from scigent.workspace.active_dir import ActiveDir  # pure stdlib module: no kernel / SDK import
from scigent.workspace.interfaces import Owner

__all__ = [
    "MCP_MAJOR_VERSION",
    "TOOL_USE_ID_META_KEY",
    "UNBOUND_TOOL_CALL_REFUSAL",
    "DispatchContext",
    "DispatchResolver",
    "current_tool_use_id",
    "refusal_result",
]

#: The ``tools/call`` ``_meta`` key the CLI (2.1.337) stamps with the calling tool_use id (S1).
TOOL_USE_ID_META_KEY = "claudecode/toolUseId"
#: The mcp major version :func:`current_tool_use_id` is written against (structural test pins it).
MCP_MAJOR_VERSION = 1
#: Model-facing refusal for a call no caller could be bound to. This module is its one home.
UNBOUND_TOOL_CALL_REFUSAL = "this tool call could not be bound to an active scigent caller; nothing was executed"


@dataclass(frozen=True)
class DispatchContext:
    """The per-call identity of one scigent MCP tool call."""

    session_id: str  # authoritative scigent session (host, or the child row)
    active_agent_id: str  # persona authority ("" = denied, as today)
    tool_use_id: str | None
    allowed_tools: frozenset[str] | None  # bare names; None = everything advertised
    tool_cache_resolver: Callable[[], Any] | None
    tool_events: list[dict[str, Any]] | None  # host: the per-turn buffer; child: the bridge-fed buffer
    on_tool_invocation: Callable[..., Any] | None = None
    on_tool_result_capture: Callable[..., Any] | None = None
    tool_cache_bypass: Callable[[str, dict], bool] | None = None
    registry_lookup: Callable[[str], list[Any]] | None = None  # find_tools
    run_tool_on_behalf: Callable[[str, dict], Awaitable[str]] | None = None  # request_tool (gated)
    on_expand: Callable[[str], str] | None = None
    ctx: contextvars.Context | None = None  # run the handler body in ctx.copy()
    # Workspace (I4): the caller's active directory (bound as the workspace ContextVar for the call; None =
    # unknown here, a workspace tool then reads the session row), the native subagent id of an in-process
    # CLI subagent (None = the session's main thread) and its wait-die age for buffer locks.
    active_dir: ActiveDir | None = None
    subagent_id: str | None = None
    born_at: float = 0.0
    # ``batch`` (DECISIONS 2026-12-24): the caller's permission decision for one scigent tool call,
    # the same path a direct call of that tool gets (gate, broker, autonomy mode). Returns
    # ``(deny_reason_or_None, effective_args)``. ``None`` = no decision path bound: ``batch`` then
    # refuses and runs nothing (fail closed).
    decide_tool: Callable[[str, dict], Awaitable[tuple[str | None, dict]]] | None = None
    # Bare tool names this caller may NOT run even though the server serves them (a Q-11 host turn:
    # the in-host children's tools). Checked by :meth:`permits` on every call.
    denied_tools: frozenset[str] = frozenset()
    # ``batch``: the caller's live tool-progress callback ``(display_name, status)`` for each batched
    # call (the claude_code stream state's ``tool_progress``), so the UI shows a batched call starting
    # and finishing like a direct one. ``None`` = no live beats (the batch still runs).
    tool_progress: Callable[[str, str], Any] | None = None

    def permits(self, tool_name: str) -> bool:
        """May this caller run ``tool_name`` (bare name)? The one scope check both a direct call
        (``mcp_server._resolve_dispatch``) and a batched call use."""
        if tool_name in self.denied_tools:
            return False
        return self.allowed_tools is None or tool_name in self.allowed_tools

    @property
    def owner(self) -> Owner:
        """The caller as a workspace buffer / daemon :class:`~scigent.workspace.interfaces.Owner`."""
        return Owner(self.session_id, self.subagent_id, self.born_at)


#: ``(tool_use_id, bare tool name) -> DispatchContext | None``.
DispatchResolver = Callable[[str | None, str], Awaitable[DispatchContext | None]]


def current_tool_use_id() -> str | None:
    """The calling tool_use id T of the MCP request being handled, or ``None``.

    mcp 1.x: the lowlevel server publishes the request in ``request_ctx`` around every handler call
    and its ``meta`` model keeps unknown keys, so ``meta.model_dump()`` carries
    ``"claudecode/toolUseId"`` (S1: 200/200 calls). mcp 2.x passes the ctx explicitly instead; the
    structural test fails on a major-version change so this adapter is revisited, never guessed.
    """
    try:
        from mcp.server.lowlevel.server import request_ctx
    except ImportError:  # pragma: no cover - mcp is a hard dependency of the SDK
        return None
    try:
        rc = request_ctx.get()
    except LookupError:
        return None
    meta = getattr(rc, "meta", None)
    if meta is None:
        return None
    try:
        data = meta.model_dump() if hasattr(meta, "model_dump") else dict(meta)
    except Exception:  # noqa: BLE001 - an unreadable meta is an unbound call
        return None
    value = data.get(TOOL_USE_ID_META_KEY)
    return value if isinstance(value, str) and value else None


def refusal_result(tool_name: str) -> dict[str, Any]:
    """The MCP tool result for an unbound call (``is_error``; nothing executed, nothing cached)."""
    body = json.dumps({"ok": False, "error": f"{tool_name}: {UNBOUND_TOOL_CALL_REFUSAL}"})
    return {"content": [{"type": "text", "text": body}], "is_error": True}
