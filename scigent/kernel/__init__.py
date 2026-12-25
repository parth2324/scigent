"""Kernel — the ScigentAgent loop and its support modules.

The package-level names are resolved lazily (PEP 562): importing a light support module such as
``scigent.kernel.content_guard`` (the secret redaction pass uses it) must not import the whole agent
loop and its provider SDKs (seconds of import time, ~1200 modules).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from scigent.kernel.agent import ScigentAgent
    from scigent.kernel.budget import IterationBudget

__all__ = ["ScigentAgent", "IterationBudget"]

_LAZY = {"ScigentAgent": "scigent.kernel.agent", "IterationBudget": "scigent.kernel.budget"}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
