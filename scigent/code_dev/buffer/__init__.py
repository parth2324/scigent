"""Region buffer: the in-memory, region-addressed edit buffer behind the code-dev persona.

Pinned types live in :mod:`scigent.code_dev.buffer.types`; implementation modules (textcodec,
segmenters, anchors, locks, store, flush, reconcile, registry) are added by later build items.
"""

from scigent.code_dev.buffer.types import (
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
