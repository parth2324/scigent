"""The per-session skill-authority ContextVar (SOFT-2286).

:func:`scigent.bio_tools.skills_runtime.load_skill` is a bare ``@bio_tool()`` resolved from a
registry manifest (``scigent/tools/_bundled/load_skill.yaml``), so it has no session context of
its own. Four things reach it, and only an **ambient** binding covers all four:

* the api worker's ``ToolSpec`` dispatch (``ScigentAgent._invoke_tool``);
* the claude_code worker's in-process MCP server, across an ``asyncio.to_thread`` hop;
* ``request_tool`` escalation, which **re-resolves the spec from the registry** rather than
  from the kernel's ``_tools_by_name`` — so rebinding the kernel's ``ToolSpec.func`` would
  leave this path holding an unbound spec;
* the tool-result cache, which can serve a stored result without executing the tool at all.

A :class:`~contextvars.ContextVar` — deliberately **not** a ``threading.local`` — is the
mechanism that propagates across the ``to_thread`` hop and the ``copy_context()`` handoff
delegation uses, exactly as ``scigent/reasoning/skill_load_sink.py`` already does for
telemetry.

Two deliberate inversions of that precedent
-------------------------------------------
This module mirrors the telemetry sink's *mechanism* and inverts its *posture* twice.
Both inversions are load-bearing; do not "align" them with the precedent.

1. **Fail-closed, not fail-open.** The telemetry sink documents that "a genuinely
   unpublished context ... emits nothing", which is right for best-effort reporting. Here,
   an unpublished context means **no authority** — :func:`current_skill_scope` returns
   ``None`` and every caller denies. Absence of a published scope is never permission.

2. **Scoped, not overwrite-only.** The telemetry sink is "never cleared in production".
   Copying that would be worse than having no filter: after one host turn published its
   authority, a later nominally-unpublished call in the same context would read the *host's*
   scope and be authorized. Every publish therefore returns a token and must be reset —
   :func:`skill_scope_bound` is the ergonomic form and the one production should use, since
   its ``finally`` also covers a worker send that raises.

Unlike the telemetry sink, this module is **not** best-effort and does not swallow errors:
a failure to publish or reset authority is a security-relevant fault and must surface. A
foreign-context ``reset`` raises rather than silently leaving stale authority in place.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scigent.skills.scope import SkillScope

# The enclosing session's authority, or None when nothing has published one. ``default=None``
# is the fail-closed default: an unpublished context is unauthorized, not unrestricted.
_scope_var: contextvars.ContextVar[SkillScope | None] = contextvars.ContextVar("scigent_skill_scope", default=None)


def push_skill_scope(scope: SkillScope) -> contextvars.Token:
    """Publish *scope* as the enclosing session's authority; return its reset token.

    Prefer :func:`skill_scope_bound` — a raw push whose token is never reset is exactly the
    staleness hazard this module exists to avoid. Use the primitives only where the
    publish and reset genuinely cannot share a lexical scope.
    """
    return _scope_var.set(scope)


def pop_skill_scope(token: contextvars.Token) -> None:
    """Restore the authority that was in effect before *token*'s push.

    Restores the *previous* value rather than clearing, so a nested
    parent → child → parent sequence returns the parent to its own authority instead of
    dropping it to unauthorized.
    """
    _scope_var.reset(token)


def current_skill_scope() -> SkillScope | None:
    """The enclosing session's authority, or ``None`` when none is published.

    ``None`` means **unauthorized**, not unrestricted — callers deny on it.
    """
    return _scope_var.get()


@contextmanager
def skill_scope_bound(scope: SkillScope) -> Iterator[None]:
    """Bind *scope* for the duration of the block, resetting it in a ``finally``.

    The form production should use. The ``finally`` is the point: a worker send that raises
    (e.g. the claude_code resume failure that triggers a reseed) would otherwise leave the
    session's authority published past its own turn.
    """
    token = push_skill_scope(scope)
    try:
        yield
    finally:
        pop_skill_scope(token)
