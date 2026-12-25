"""State DB — durable persistence for sessions, messages, costs, audits.

The package-level names are resolved lazily (PEP 562): importing a light submodule such as
``scigent.state.browse`` must not import the whole StateDB stack (alembic, numpy, ...).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from scigent.state.db import StateDB, get_state_db

__all__ = ["StateDB", "get_state_db"]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from scigent.state import db

    value = getattr(db, name)
    globals()[name] = value
    return value
