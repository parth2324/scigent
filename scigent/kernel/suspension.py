"""The per-dispatch runtime context (``BriefRuntimeContext``) and its scoped accessors.

The kernel publishes a :class:`BriefRuntimeContext` before every tool dispatch so tools can read
runtime facts (active persona, turn id, headless wake, user authorization) they cannot
obtain for themselves. An unpublished context is **not** permission — the accessor returns
``None`` and every caller refuses. Binds are token-scoped (:func:`brief_runtime_bound`) or
re-published per dispatch (:func:`set_brief_runtime_context`), because ``run_conversation``
re-enters on the same thread for a synchronous delegate and for ``bg_review``.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BriefRuntimeContext:
    """Runtime facts a tool cannot obtain for itself, bound **per dispatch**.

    The name is historical (it was introduced for the research-brief tools, which are gone);
    it is the general per-dispatch runtime context and the rename is deferred
    (LEDGER_ONLY.md D5).

    Deliberately carries **no** ``session_id``. Session identity comes from
    ``get_active_session_id()`` — the authoritative, dispatch-boundary bind (SOFT-2148), which
    exists precisely so callers stop trusting the handler task's context lineage. Two
    disagreeing identity sources for a row keyed by ``session_id`` would be strictly worse than
    one.

    **Per dispatch, never per turn.** ``_turn_id`` is incremented after the per-message reset
    seam and again on each kernel iteration (busy-message fold, continuation nudge), so a
    context minted once per turn would carry the *previous* turn's id — maximally collision-prone
    against the previous turn's state.
    """

    #: The resolved active persona for this dispatch. This is authorization data: callers may
    #: not infer it from prompt text, tool arguments, or ambient delegation state.
    #: Required with no default so an omitted authority field raises ``TypeError`` at the
    #: construction site instead of silently choosing a permissive or inconsistent identity.
    active_agent_id: str
    turn_id: int
    spawn_kind: str | None
    #: Whether this turn is a HEADLESS daemon wake (``inject_turn`` / ``inject_child_turn``).
    #:
    #: **Required, with no default, deliberately** (SOFT-2569). The standing rule is that omitting
    #: an authority field must never broaden access. Required means a new site cannot be written
    #: wrong silently; where a value genuinely cannot be determined, callers pass ``True``.
    headless: bool
    #: Whether this dispatch is backed by a genuine user-authored message. Attendance alone does
    #: not grant this authority.
    #: Required so new construction sites cannot silently choose the permissive identity.
    user_message_authorized: bool


# ``default=None`` is the fail-closed default: an unpublished context means the tool has no
# runtime to talk to, not that it may assume one.
_brief_ctx_var: contextvars.ContextVar[BriefRuntimeContext | None] = contextvars.ContextVar(
    "scigent_brief_runtime_context", default=None
)


def current_brief_context() -> BriefRuntimeContext | None:
    """The runtime context bound for this dispatch, or ``None`` outside one.

    ``None`` means the tool cannot establish its runtime (persona, turn, authority); callers refuse.
    """
    return _brief_ctx_var.get()


@contextmanager
def brief_runtime_bound(context: BriefRuntimeContext) -> Iterator[None]:
    """Bind *context* for the duration of a block, restoring the previous one after.

    The form tests and any lexically-scoped caller should use.
    """
    token = _brief_ctx_var.set(context)
    try:
        yield
    finally:
        _brief_ctx_var.reset(token)


def set_brief_runtime_context(context: BriefRuntimeContext) -> None:
    """Publish *context* for the current dispatch, without a reset token.

    Unscoped **deliberately**, and only safe because of an invariant the kernel already
    maintains for ``set_parent_context``: every tool dispatch re-publishes *before any tool
    runs*, on both the api and worker paths. So a tool can only ever read the binding its own
    dispatch just made, and staleness is bounded by that re-publish rather than by a reset.

    The context now carries ``active_agent_id`` authority. The unscoped publish remains safe
    because both api and worker dispatches re-publish before execution, while the turn-level
    binding resets at turn exit; those boundaries, rather than an absence of authority, bound
    staleness.

    It is nonetheless published OUTSIDE the kernel's ``try/except Exception: pass`` telemetry
    block. A swallowed publish would leave the PREVIOUS binding in place — and because a
    ContextVar read cannot tell "published" from "left over", the tool would proceed on a stale
    turn id instead of failing closed. A publish failure here must surface.
    """
    _brief_ctx_var.set(context)
