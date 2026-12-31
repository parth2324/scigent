"""Region buffer: the in-memory, region-addressed edit buffer behind the workspace tools.

Pinned types live in :mod:`scigent.workspace.buffer.types`; the implementation modules are textcodec,
the segmenters, anchors, locks, store, flush, reconcile, events and registry.
"""

from scigent.workspace.buffer.types import (
    BufferErrorCode,
    BufferRegistry,
    FileSnapshot,
    RegionId,
    RegionView,
    WriteResult,
    get_registry,
    parse_region_id,
    region_id,
)

__all__ = [
    "BufferErrorCode",
    "BufferRegistry",
    "FileSnapshot",
    "RegionId",
    "RegionView",
    "WriteResult",
    "get_registry",
    "parse_region_id",
    "region_id",
]
