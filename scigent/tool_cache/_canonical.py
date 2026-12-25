"""Canonical JSON encoding — the deterministic encoder shared by the cache key and the authority digest.

Extracted from :mod:`scigent.tool_cache.cache` by SOFT-2368 so that
:mod:`scigent.tool_cache.authority` can hash a manifest projection without importing ``cache``, which in
turn needs :class:`~scigent.tool_cache.authority.ToolAuthority` for its own signatures. One shared leaf
module breaks that cycle; nothing else moved, and ``cache`` re-exports both names under their original
private aliases so existing importers are unaffected.
"""

from __future__ import annotations

import json
from typing import Any


def canonical_default(o: Any) -> Any:
    """``json`` ``default`` handler that keeps :func:`canonical_json` deterministic where it can be.

    A ``set``/``frozenset`` is order-nondeterministic, so we normalize it to a list sorted by each
    element's OWN canonical encoding — two equal sets built in different insertion orders then encode
    identically. Anything else (a truly opaque object) falls back to ``str()``; that is stable within a
    process but its ``repr``/address is not stable across restarts, so such a param degrades to a
    cross-restart cache MISS — never corruption, never a wrong hit.
    """
    if isinstance(o, (set, frozenset)):
        return sorted(o, key=lambda e: json.dumps(e, sort_keys=True, default=str))
    return str(o)


def canonical_json(x: Any) -> str:
    """Canonical, stable JSON for hashing/persistence: sorted keys, no whitespace, normalized fallback.

    ``sort_keys`` makes the encoding order-independent (two dicts that differ only in key order hash the
    same) and ``separators`` strips whitespace. Determinism guarantee: JSON-able params (the real tool-call
    case) are FULLY deterministic; a ``set``/``frozenset`` is NORMALIZED (order-independent) by
    :func:`canonical_default`; a truly opaque object degrades to ``str()`` — stable within one process but
    not across restarts, so at worst a cross-restart cache MISS, never a wrong hit or corruption.
    """
    return json.dumps(x, sort_keys=True, separators=(",", ":"), default=canonical_default)
