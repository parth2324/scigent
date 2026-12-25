"""Bio Tools / Capability — wrapped tools exposed to the kernel.

Every tool body is a ``@bio_tool``-wrapped function in a module under this package
(``code/``, ``documents/``, ``web``, ``paperclip``, ``memory``, ``linear``, ...). This package
root only carries the shared wire helpers those modules reach for.
"""

from scigent.bio_tools.wrap import bio_tool


def _unavailable(tool: str, reason: str) -> dict:
    return {"ok": False, "error": f"[{tool}] {reason}", "summary": f"[{tool}] {reason}"}


__all__ = [
    "bio_tool",
    "_unavailable",
]
