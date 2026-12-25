"""Multi-level tool-result cache (epic k, SOFT-1717).

k2 (SOFT-1719) lands the stubbers: pure per-kind **decomposition primitives** that cut a tool result
into one level of contiguous *parts* (literals + holes) that tile the input losslessly. No DB, no
cache, no hashing — the cache layer (k3/k4) is the driver that mints each hole's node key, renders it,
recurses, and owns the stubbing policy + easing. :class:`ProjectToolCache`, the per-project registry,
and the persistence mapping to the ``tool_result_cache`` / ``tool_result_nodes`` tables are later
sub-issues.
"""

from __future__ import annotations

from scigent.tool_cache._base import (
    Hole,
    Part,
    Stubber,
    bound_text,
    get_stubber,
    hole_contents,
    is_leaf,
    register_stubber,
    registered_kinds,
    untile,
)
from scigent.tool_cache.cache import (
    CacheEntry,
    ProjectToolCache,
    _reset_singleton_for_tests,
    get_project_cache,
)
from scigent.tool_cache.expand import (
    DESCRIPTION,
    INPUT_SCHEMA,
    TOOL_NAME,
    expand_for_session,
    expand_tool_result,
    parse_served_key,
    reconstruct_raw,
    render_top_stub,
    serve_view,
)
from scigent.tool_cache.stub import split

__all__ = [
    "Hole",
    "Part",
    "Stubber",
    "bound_text",
    "get_stubber",
    "hole_contents",
    "is_leaf",
    "untile",
    "register_stubber",
    "registered_kinds",
    "split",
    # k3 (SOFT-1720): in-memory tool-result cache + registry + singleton accessor
    "ProjectToolCache",
    "CacheEntry",
    "get_project_cache",
    "_reset_singleton_for_tests",
    # k8 (SOFT-1725): worker-facing stub expansion (the internal expand_tool_result wire)
    "expand_tool_result",
    "expand_for_session",
    "render_top_stub",
    "serve_view",
    "parse_served_key",
    "reconstruct_raw",
    "TOOL_NAME",
    "DESCRIPTION",
    "INPUT_SCHEMA",
]
