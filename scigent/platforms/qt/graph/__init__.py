"""The one graph widget the ledger (top-down) and the Subagents pane (left-to-right) share.

docs/SUBAGENTS_GRAPH.md §2 / §5. ``layout`` is pure (no Qt); ``items`` / ``view`` / ``hover`` are the
Qt parts. Each use keeps its own node painting, content and actions (``workspace/ledger.py``,
``delegation/graph.py``). The Qt names are imported lazily, so ``graph.layout`` imports no Qt.
"""

from __future__ import annotations

import importlib
from typing import Any

from scigent.platforms.qt.graph.layout import GraphLayout, LayoutParams, NodeSpec, Orientation, layout_tree, transpose

_LAZY = {
    "GraphNodeItem": "items",
    "EdgesItem": "items",
    "edge_path": "items",
    "paint_card_frame": "items",
    "paint_badge": "items",
    "LOD_TEXT_MIN": "items",
    "GraphView": "view",
    "GraphHoverCard": "hover",
    "HoverController": "hover",
}

__all__ = [
    "LOD_TEXT_MIN",
    "EdgesItem",
    "GraphHoverCard",
    "GraphLayout",
    "GraphNodeItem",
    "GraphView",
    "HoverController",
    "LayoutParams",
    "NodeSpec",
    "Orientation",
    "edge_path",
    "layout_tree",
    "paint_badge",
    "paint_card_frame",
    "transpose",
]


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value
