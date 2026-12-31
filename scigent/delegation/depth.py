"""The ONE delegation depth counter, shared by every execution substrate (owner decision X3).

Children may have children at any depth, bounded only by ``ScigentConfig.max_delegation_depth``. A
host is depth 0; its delegates are depth 1, theirs depth 2, and so on. The same number governs:

* legacy kernel children (``spawn._run_one_brief``; the ``_depth_var`` ContextVar is the runtime copy),
* fan-out children in process B (the gate's ``ChildGateEntry.depth`` and the child's dispatch Context),
* CLI in-process subagents (``CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH``, :func:`cli_spawn_depth_env`).

**Stored at creation.** A delegated child's depth is written into its ``delegate_runtime`` as
:data:`DEPTH_RUNTIME_KEY` by the spawn path's one runtime write, right after the ``sessions`` row is
minted. :func:`session_depth` reads that value and, as a cross-check, the ``spawn_kind='delegate'``
lineage length; the LARGER wins, so a missing or stale stored value can never make a deep session look
shallow (a row that predates the key reads by its lineage).

:func:`may_delegate` is the one delegation rule every spawn path asks: step-by-step mode (autonomy 0)
has no children at all (Q5), then the depth cap. Capacity admission (:func:`capacity_refusal`) is the
throttling layers' verdict, read without blocking: the usage governor (plan B.2) and the RAM capacity
manager (plan A).

Refusal payloads carry codes and numbers; their wording lives here, once.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from scigent.workspace.active_dir import Refusal

logger = logging.getLogger(__name__)

#: ``delegate_runtime`` key holding the child's depth (root = 0, so a delegate is >= 1).
DEPTH_RUNTIME_KEY: Final = "delegation_depth"
#: Mirrors ``ScigentConfig.max_delegation_depth``'s default (used only when no config is given).
DEFAULT_MAX_DEPTH: Final = 3
#: Hard backstop over any configured cap for lineage walks (a corrupt chain must not stall a caller).
LINEAGE_WALK_BACKSTOP: Final = 64
#: The CLI's own subagent nesting cap variable (Claude Code CLI; S8 spike).
CLI_SPAWN_DEPTH_ENV: Final = "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"
#: The delegation tools a child holding a depth budget is granted (and nothing else host-only).
DELEGATION_TOOLS: Final[frozenset[str]] = frozenset({"delegate_task", "delegate_parallel"})
#: :func:`may_delegate` refusal codes.
STEP_MODE_NO_CHILDREN: Final = "STEP_MODE_NO_CHILDREN"
DEPTH_LIMIT: Final = "DEPTH_LIMIT"

# Model-facing refusal wording: this module is its one home.
_DEPTH_HINT = "delegation is capped at depth {cap}; finish this sub-task yourself instead of delegating it."
_CAPACITY_HINT = "no capacity for another delegate right now; do this sub-task yourself or try again later."


def max_depth(config: Any = None) -> int:
    """``config.max_delegation_depth`` (an object or a mapping; >= 1); the default when ``config`` is
    None, lacks it, or holds an invalid value (``ScigentConfig`` already rejects one)."""
    if config is None:
        value = None
    elif isinstance(config, Mapping):
        value = config.get("max_delegation_depth")
    else:
        value = getattr(config, "max_delegation_depth", None)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return DEFAULT_MAX_DEPTH
    return value


def walk_bound(config: Any = None) -> int:
    """How many hops a descendant / ancestor walk must allow to see the whole tree (cap + slack)."""
    return min(LINEAGE_WALK_BACKSTOP, max(8, max_depth(config) + 2))


def _runtime(row: Mapping[str, Any] | None) -> dict[str, Any]:
    raw = (row or {}).get("delegate_runtime")
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw:
        import json

        try:
            out = json.loads(raw)
        except ValueError:
            return {}
        return out if isinstance(out, dict) else {}
    return {}


def stored_depth(row: Mapping[str, Any] | None) -> int | None:
    """The depth written at creation, or None (absent / invalid)."""
    value = _runtime(row).get(DEPTH_RUNTIME_KEY)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def lineage_depth(db: Any, session_id: str) -> int:
    """The number of ``spawn_kind='delegate'`` edges above ``session_id`` (root = 0)."""
    try:
        chain = list(db.session_ancestors(session_id, max_depth=LINEAGE_WALK_BACKSTOP, spawn_kind="delegate"))
    except Exception:  # noqa: BLE001 - an unreadable lineage reads as the shallowest legal depth
        logger.warning("depth: lineage walk failed for %s", session_id, exc_info=True)
        return 0
    return max(0, len(chain) - 1)


def session_depth(session_id: str | None, *, db: Any = None, observed: int | None = None) -> int:
    """The session's depth: max(stored at creation, lineage length, ``observed`` runtime copy)."""
    candidates = [observed if isinstance(observed, int) and observed >= 0 else 0]
    if session_id:
        if db is None:
            try:
                from scigent.state.db import get_state_db

                db = get_state_db()
            except Exception:  # noqa: BLE001
                db = None
        if db is not None:
            try:
                row = db.get_session(session_id)
            except Exception:  # noqa: BLE001
                row = None
            stored = stored_depth(row)
            if stored is not None:
                candidates.append(stored)
            candidates.append(lineage_depth(db, session_id))
    return max(candidates)


def may_grant_delegation(child_depth: int | None, config: Any = None) -> bool:
    """A child at ``child_depth`` gets the delegation tools iff it could still spawn one level more."""
    return isinstance(child_depth, int) and child_depth >= 1 and child_depth < max_depth(config)


def depth_allows_child(depth: int, config: Any = None) -> bool:
    """THE depth-cap comparison: a session at ``depth`` may spawn a child at ``depth + 1``."""
    return depth < max_depth(config)


def may_delegate(depth: int, config: Any = None, mode: int | None = None) -> Refusal | None:
    """``None`` when a session at ``depth`` in autonomy ``mode`` may spawn a child; mode 0 never may, then the depth cap."""
    from scigent.runtime.autonomy import STEP_BY_STEP
    from scigent.workspace.active_dir import Refusal

    if mode == STEP_BY_STEP and not isinstance(mode, bool):
        return Refusal(STEP_MODE_NO_CHILDREN, {"limit": "children", "mode": mode})
    cap = max_depth(config)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        return Refusal(DEPTH_LIMIT, {"limit": "invalid_depth", "max": cap})
    if not depth_allows_child(depth, config):
        return Refusal(DEPTH_LIMIT, {"limit": "depth", "depth": depth, "max": cap})
    return None


def depth_refusal(depth: int, config: Any = None) -> dict[str, Any] | None:
    """``None`` when a session at ``depth`` may spawn a child; else the structured refusal."""
    if depth_allows_child(depth, config):
        return None
    cap = max_depth(config)
    return {
        "ok": False,
        "error": "recursion_cap_exceeded",
        "depth": depth,
        "depth_cap": cap,
        "hint": _DEPTH_HINT.format(cap=cap),
    }


def usage_refusal() -> dict[str, Any] | None:
    """``None`` while the usage governor admits new children; else the refusal (soft / hard: no new
    children, plan B.2). Every spawn substrate asks this, the legacy rail included. Never blocks; a
    probe fault admits."""
    try:
        from scigent.runtime import usage_governor

        if not usage_governor.admits_new_work():
            return {"ok": False, "error": "delegation_capacity", "limit": "usage", "hint": _CAPACITY_HINT}
    except Exception:  # noqa: BLE001
        logger.debug("depth: usage governor probe failed", exc_info=True)
    return None


def capacity_refusal(capacity: Any = None) -> dict[str, Any] | None:
    """``None`` when the throttling layers admit one more nested delegate now; else the refusal.

    Never blocks: the usage governor's in-memory verdict, then the capacity manager's (the given one,
    else the live singleton if one exists). Any fault in a probe admits (the spawn's own admission
    still applies downstream)."""
    if (refused := usage_refusal()) is not None:
        return refused
    cap = capacity if capacity is not None else _current_capacity()
    if cap is not None:
        try:
            if not bool(cap.child_dispatch_allowed()):
                return {"ok": False, "error": "delegation_capacity", "limit": "memory", "hint": _CAPACITY_HINT}
        except Exception:  # noqa: BLE001
            logger.debug("depth: capacity probe failed", exc_info=True)
    return None


def _current_capacity() -> Any | None:
    try:
        from scigent.runtime import capacity as capacity_mod

        return capacity_mod._MANAGER  # read only: a probe never builds the manager

    except Exception:  # noqa: BLE001
        return None


def cli_spawn_depth_env(config: Any, depth: int) -> dict[str, str]:
    """``{CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH: n}`` for a CLI whose main thread runs at ``depth``.

    ``n`` = the levels still allowed below it (``max_delegation_depth - depth``), at least 1 so a
    process that exists to dispatch (process B) can always reach its own children. The gate stays
    authoritative for every nested call; this only keeps the CLI's own cap from exceeding ours."""
    return {CLI_SPAWN_DEPTH_ENV: str(max(1, max_depth(config) - max(0, int(depth))))}


__all__ = [
    "CLI_SPAWN_DEPTH_ENV",
    "DEFAULT_MAX_DEPTH",
    "DELEGATION_TOOLS",
    "DEPTH_LIMIT",
    "DEPTH_RUNTIME_KEY",
    "STEP_MODE_NO_CHILDREN",
    "capacity_refusal",
    "cli_spawn_depth_env",
    "depth_allows_child",
    "depth_refusal",
    "lineage_depth",
    "max_depth",
    "may_delegate",
    "may_grant_delegation",
    "session_depth",
    "stored_depth",
    "usage_refusal",
    "walk_bound",
]
