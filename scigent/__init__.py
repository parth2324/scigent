"""SCIGENT v2 — Autonomous Research Agent.

L0 layering (mirrors agent-arch-main/scigent-arch/level0.md):

- **World**: ``scigent.gateway`` (multi-tenant runner) + ``scigent.platforms`` (CLI/Web/etc.)
- **Mind**: ``scigent.kernel`` (ScigentAgent loop) + ``scigent.model`` (router + providers)
- **Context**: ``scigent.skills`` + ``scigent.tools`` + ``scigent.agents`` + ``scigent.review`` (the selection layer + shared reviewer transport)
- **Body / Capability**: ``scigent.bio_tools`` + ``scigent.external_mcp``
- **Body / Lifecycle**: ``scigent.state`` + ``scigent.memory`` + ``scigent.reasoning`` + ``scigent.profile`` + ``scigent.credentials``

The Kernel does not own state. Sessions, memory, costs, credentials all live in
Lifecycle; the Kernel reads through their public APIs and writes through them.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scigent.state.db import StateDB

__version__ = "0.2.0"


# ---------- partition-id resolver ----------
#
# The standard read-only lookup from string (user, project) NAMES to their integer
# FK ids — used everywhere a request carries names but the DB stores integer keys
# (skills, curator, snapshot, CLI). The SOLE creation path is session init
# (StateDB._get_or_create_*); this never mints a row, so a typo can't register a
# bogus partition. Resolutions are LRU-cached process-wide since users/projects are
# effectively append-only; the cache is cleared on DB-singleton reset and can be
# invalidated selectively when a partition is removed.
_PARTITION_IDS: OrderedDict[tuple[str, str], tuple[int, int]] = OrderedDict()
_PARTITION_IDS_MAX = 256
_PARTITION_IDS_LOCK = threading.RLock()
# Bumped by every `invalidate_ids` call. `resolve_ids` samples it BEFORE its DB reads and refuses to
# cache if it changed by the time it writes — see there for the race this closes (SOFT-3155).
_PARTITION_IDS_GEN = 0


def resolve_ids(user_id: str, project_id: str, *, state_db: StateDB | None = None) -> tuple[int | None, int | None]:
    """Resolve string ``(user, project)`` names to their integer FK ids (read-only, LRU-cached).

    Returns ``(user_id_int, project_id_int)``; either is ``None`` if that name isn't
    registered (the partition is created only at session init, never here). Only a
    FULLY-resolved partition (both ids present) is cached — a not-yet-created one
    re-resolves on each call until its ids are minted, so the cache never serves a
    stale miss. ``state_db`` overrides the singleton (tests / explicit config).

    **Why the generation check** (SOFT-3155): the DB read and the cache write are two
    separate steps with a round trip between them, and ``_PARTITION_IDS_LOCK`` is only
    held across the dict access — never across the read. So a resolver could read a
    live ``project_id``, have ``delete_project`` commit AND invalidate in the gap
    (removing nothing, because this key was not cached yet), and then install its
    now-dangling id, which nothing would ever evict. Sampling the generation before
    the read and refusing to cache if it moved makes the write conditional on "no
    invalidation happened while I was reading". A racing resolver simply re-resolves
    next call; the cost of a false negative is one indexed SELECT.
    """
    key = (user_id, project_id)
    with _PARTITION_IDS_LOCK:
        hit = _PARTITION_IDS.get(key)
        if hit is not None:
            _PARTITION_IDS.move_to_end(key)
            return hit
        gen = _PARTITION_IDS_GEN
    from scigent.state.db import get_state_db

    db = state_db or get_state_db()
    user_id_int = db.get_user_id(user_id)
    project_id_int = db.get_project_id(user_id_int, project_id) if user_id_int is not None else None
    if user_id_int is not None and project_id_int is not None:
        with _PARTITION_IDS_LOCK:
            if _PARTITION_IDS_GEN == gen:
                _PARTITION_IDS[key] = (user_id_int, project_id_int)
                _PARTITION_IDS.move_to_end(key)
                while len(_PARTITION_IDS) > _PARTITION_IDS_MAX:
                    _PARTITION_IDS.popitem(last=False)
    return user_id_int, project_id_int


def invalidate_ids(user_id: str | None = None, project_id: str | None = None) -> None:
    """Drop cached partition resolutions — call when a partition no longer exists.

    No args → clear everything (the DB-reset path). ``user_id`` alone → drop every
    cached project under that user. Both → drop that one ``(user, project)`` entry.

    Always bumps ``_PARTITION_IDS_GEN``, whether or not anything was actually removed —
    the case that matters most is the one where there was NOTHING to remove because a
    concurrent ``resolve_ids`` has read its ids but not yet cached them. See there.
    """
    global _PARTITION_IDS_GEN
    with _PARTITION_IDS_LOCK:
        _PARTITION_IDS_GEN += 1
        if user_id is None:
            _PARTITION_IDS.clear()
            return
        stale = [k for k in _PARTITION_IDS if k[0] == user_id and (project_id is None or k[1] == project_id)]
        for k in stale:
            _PARTITION_IDS.pop(k, None)


# Auto-load credentials from ~/.scigent_v2/.env so any entrypoint (CLI, scripts,
# notebooks, programmatic kernel use) sees the same environment.
from scigent.credentials.org_config import ConfigHydrationError  # noqa: E402 — bound before the try below

try:
    from scigent.onboarding import maybe_autoload_env as _autoload

    _autoload()
except ConfigHydrationError:
    # An opted-in org-config store (SCIGENT_CONFIG_SSM_ENV set) that can't be reached must
    # abort the boot LOUDLY on EVERY entrypoint — including a bare `import scigent` in a
    # notebook (SOFT-2190). Re-raise past the best-effort guard below
    # so the process fails naming the store instead of silently running half-configured.
    raise
except Exception:  # noqa: BLE001 — never fail import over env-file parsing
    pass
