"""Built-in stubbers (epic k / k2, SOFT-1719).

Importing this package registers every built-in stubber (compute_class-style string dispatch) via
the ``register_stubber`` calls at the bottom of each module. :mod:`scigent.tool_cache.stub` imports
this package for that side effect, so the registry is populated whenever the cache package loads.
"""

from __future__ import annotations

# Import for registration side effects (each module calls register_stubber at import time).
from scigent.tool_cache.stubbers import code, general, structured  # noqa: F401

__all__ = ["code", "general", "structured"]
