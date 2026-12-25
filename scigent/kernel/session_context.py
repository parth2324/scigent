"""The process-wide "active session id" signal (SOFT-2107).

A single ``ContextVar`` naming the SCIGENT session whose turn is currently executing.
Set once per turn by :meth:`scigent.kernel.agent.ScigentAgent.run_conversation` and read
at tool-dispatch time by callers that must scope behavior to the current session:

- ``scigent.bio_tools.web`` — keys the per-session ``web_fetch`` anti-injection guard
  so a URL surfaced by session A is not fetchable by session B in the same process.

Home rationale: this is a general Mind-layer signal, so it lives in ``scigent.kernel``.
``bio_tools`` already depends on ``scigent.kernel`` (``content_guard``), so reading it here
adds no new cross-layer coupling.

Propagation: the ContextVar reaches api-dispatch worker threads via
``contextvars.copy_context().run`` and the claude_code worker's
``asyncio.to_thread`` hop, so a tool dispatched on either backend observes the
current turn's id. The default is the empty string ``""``; a caller that gates on
identity MUST treat an empty id as "no active session" (fail closed) rather than a
shared bucket — an empty id means the value was never set on this path.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover — typing only; keeps this module import-light
    from scigent.state.session_ledger import LedgerAnchor

active_session_id: ContextVar[str] = ContextVar("scigent_active_session_id", default="")


def set_active_session_id(session_id: str) -> None:
    """Bind the active session id for tool calls in the current context.

    Called by ``ScigentAgent`` at the start of each turn. ContextVars propagate to
    asyncio Tasks and to ``copy_context().run`` worker threads, so MCP-dispatched
    tool calls inside the worker's run observe this value.
    """
    active_session_id.set(session_id)


def get_active_session_id() -> str:
    """Return the active session id for the current context (``""`` when unset)."""
    return active_session_id.get()


@contextmanager
def active_session_scope(session_id: str) -> Iterator[None]:
    """Bind ``session_id`` as the active session for the duration of the block, then reset (SOFT-2148).

    A **token-reset** scoped bind: sets the ContextVar on entry and restores the exact
    prior value on exit (including the empty default), even if the block raises. This is
    the *authoritative* binding used at the claude_code MCP dispatch boundary
    (``scigent.bio_tools.mcp_server._invoke_sync``) so a tool call reads the session it was
    dispatched for, independent of the SDK handler task's context lineage — unlike the
    fire-and-forget :func:`set_active_session_id`, which the kernel uses once per turn.

    Binding ``""`` is a real, authoritative bind (production fail-closed), not a no-op:
    within the scope the id is ``""``, so an identity-gating consumer treats it as
    "no active session" rather than trusting whatever the ambient context carried.
    """
    token = active_session_id.set(session_id)
    try:
        yield
    finally:
        active_session_id.reset(token)


# ---------- Session-ledger source anchor (SESSION_LEDGER.md section 3, "Anchor capture") ----------
#
# The anchor names the source point of the turn now executing: the session, its turn id, the durable
# ``messages.id`` of the turn's user row (the fork cut point) and, when known, the CLI transcript uuid.
# Every ledger node written during the turn (the ``ledger`` agent tool) records it, so "Fork from here"
# and "Jump to turn" resolve to a real message. The agent binds it once per turn, right after the user
# row becomes durable, inside the token-reset :func:`ledger_anchor_scope` that wraps the turn — so a
# synchronous delegate's child turn can never leak its anchor into the parent's later dispatches.

active_ledger_anchor: ContextVar[LedgerAnchor | None] = ContextVar("scigent_active_ledger_anchor", default=None)


def set_active_ledger_anchor(anchor: LedgerAnchor | None) -> None:
    """Bind (or clear, with ``None``) the ledger source anchor for the rest of the current turn."""
    active_ledger_anchor.set(anchor)


def get_active_ledger_anchor() -> LedgerAnchor | None:
    """The current turn's ledger anchor, or ``None`` when no turn has bound one.

    Fails closed on a session mismatch: when an active session id is bound and the anchor belongs to a
    different session (a stale ambient binding reaching a dispatch for another session), ``None`` is
    returned instead of an anchor that would point a node at the wrong transcript.
    """
    anchor = active_ledger_anchor.get()
    if anchor is None:
        return None
    sid = active_session_id.get()
    if sid and anchor.session_id != sid:
        return None
    return anchor


@contextmanager
def ledger_anchor_scope(anchor: LedgerAnchor | None = None) -> Iterator[None]:
    """Bind ``anchor`` for the block and restore the exact prior value on exit (token reset)."""
    token = active_ledger_anchor.set(anchor)
    try:
        yield
    finally:
        active_ledger_anchor.reset(token)


# ---------- The executing tool call's transcript id (SESSION_LEDGER.md section 2) ----------
#
# Bound by the agent's ``_invoke_tool`` around the tool callable, to the call's REAL transcript id
# (``tool_use_id``; ``""`` when the call has none, e.g. a ``request_tool`` escalation). The ``ledger``
# tool keys its writes on it (``source_ref='turn:<t>/call:<id>'``) so a retried call is idempotent.

active_tool_call_id: ContextVar[str] = ContextVar("scigent_active_tool_call_id", default="")


def get_active_tool_call_id() -> str:
    """The transcript id of the tool call now executing, or ``""``."""
    return active_tool_call_id.get()
