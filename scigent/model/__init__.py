"""Model Router — role-based provider dispatch.

``ModelRouter`` / ``ModelResponse`` load lazily (PEP 562): importing a submodule such as
``scigent.model.providers.worker_env`` must not pull in the router and every provider SDK
(seconds of import time that delayed the desktop UI's splash).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from scigent.model.router import ModelResponse, ModelRouter

__all__ = ["ModelRouter", "ModelResponse"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from scigent.model import router

        value = getattr(router, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
