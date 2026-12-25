"""The calling session's active directory as a ContextVar (plan 01 4.1, item WS1).

Bound by the kernel around every scigent tool call (next to the session-id ContextVar) and by the
fan-out bridge per child ``agent_id`` (Wave 5 integration items; this module only provides the
variable). Every code-dev tool handler reads it with :func:`current_active_dir`.

A ContextVar follows ``asyncio`` tasks created inside the binding (they copy the context) and does
not leak across threads, so concurrent tool calls of different sessions never see each other's
directory.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

from scigent.code_dev.interfaces import ActiveDir

__all__ = [
    "NoActiveDirError",
    "active_dir_or_none",
    "bind_active_dir",
    "current_active_dir",
    "reset_active_dir",
    "set_active_dir",
]

_ACTIVE_DIR: ContextVar[ActiveDir | None] = ContextVar("scigent_code_dev_active_dir", default=None)


class NoActiveDirError(LookupError):
    """Raised by :func:`current_active_dir` outside any binding (a wiring bug, not a user error)."""


def current_active_dir() -> ActiveDir:
    """The active directory bound for the current tool call. Raises :class:`NoActiveDirError` when
    unbound."""
    cur = _ACTIVE_DIR.get()
    if cur is None:
        raise NoActiveDirError("no active directory is bound for this tool call")
    return cur


def active_dir_or_none() -> ActiveDir | None:
    """The bound active directory, or ``None`` (non-code sessions have none)."""
    return _ACTIVE_DIR.get()


def set_active_dir(active_dir: ActiveDir | None) -> Token[ActiveDir | None]:
    """Bind ``active_dir`` (``None`` explicitly unbinds); pair with :func:`reset_active_dir`."""
    if active_dir is not None and not isinstance(active_dir, ActiveDir):
        raise TypeError(f"expected ActiveDir or None, got {type(active_dir).__name__}")
    return _ACTIVE_DIR.set(active_dir)


def reset_active_dir(token: Token[ActiveDir | None]) -> None:
    """Restore the binding that was current before the matching :func:`set_active_dir`."""
    _ACTIVE_DIR.reset(token)


@contextmanager
def bind_active_dir(active_dir: ActiveDir | None) -> Iterator[ActiveDir | None]:
    """``with bind_active_dir(ad): ...`` binds for the block and always restores (nesting is fine)."""
    token = set_active_dir(active_dir)
    try:
        yield active_dir
    finally:
        reset_active_dir(token)
