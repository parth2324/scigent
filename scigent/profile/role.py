"""The session access context: every install runs as the single role ``user``, because a second role the model could grant itself (it runs as the same OS user) protects nothing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Role = Literal["user"]


@dataclass(frozen=True, slots=True)
class AccessContext:
    """A session's access scope, with ``entitlements`` reserved for per-user scoping (``None`` means all)."""

    role: Role = "user"
    entitlements: frozenset[str] | None = None

    def __post_init__(self) -> None:
        """Refuse any role other than ``user``."""
        if self.role != "user":
            raise ValueError(f"invalid role {self.role!r}; the only role is 'user'")


def resolve_access_context() -> AccessContext:
    """Return the session's access context."""
    return AccessContext()
