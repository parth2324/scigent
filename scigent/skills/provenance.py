"""Authored-extension write-origin provenance (d2.3, SOFT-1307).

A ``ContextVar`` that distinguishes a *foreground* (user-directed) authored write
from a *background-review* (agent-directed) authored write, mirroring Hermes
``tools/skill_provenance.py``. d2 does not own the writers (epic f) — it owns the
**source label** the guard keys on: :func:`current_source` maps the active write
origin to an ``extension_guard`` ``Source`` so a scanned artifact is stamped
``user-authored`` vs ``agent-authored``.

Epic-f wires ``set``/``reset`` around the background-review fork
(``scigent/kernel/agent.py`` ``_spawn_bg_review``); this module just provides the
ContextVar so both the guard and the writers can import it. It is **stdlib-only
(no ``scigent`` imports)** so the kernel guard can import it without a cycle and it
can land independently of the writers.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from contextvars import Token

# The two non-bundled provenance lanes — these are the guard ``Source`` labels
# (``bundled`` is never a write origin; callers pass it explicitly).
USER_AUTHORED = "user-authored"
AGENT_AUTHORED = "agent-authored"

_write_origin: ContextVar[str] = ContextVar("scigent_ext_write_origin", default=USER_AUTHORED)


def set_current_write_origin(origin: str) -> Token[str]:
    """Bind the active write origin; returns a Token for :func:`reset_current_write_origin`.

    An empty/falsey origin falls back to ``user-authored`` (least-surprising default).
    Use in a ``try/finally`` so the prior origin is always restored.
    """
    return _write_origin.set(origin or USER_AUTHORED)


def reset_current_write_origin(token: Token[str]) -> None:
    """Restore the write origin to its value before the matching ``set``."""
    _write_origin.reset(token)


def get_current_write_origin() -> str:
    """The active raw write origin (``'user-authored'`` | ``'agent-authored'``)."""
    return _write_origin.get()


def current_source() -> str:
    """Map the active write origin to a guard ``Source`` label (default ``user-authored``).

    Only the explicit agent-authored lane resolves to ``agent-authored``; any other
    value resolves to ``user-authored``, so an unexpected origin never silently
    changes how an artifact is attributed.
    """
    return AGENT_AUTHORED if get_current_write_origin() == AGENT_AUTHORED else USER_AUTHORED
