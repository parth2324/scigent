"""The delegation depth rule: one stored counter, one function (plan 01 3.6, WS2).

Owner decisions (2026-12-24) that shape this module:

- **X3 true multi-level.** Children may have children at any depth, bounded only by
  ``config.max_delegation_depth``. There is ONE depth counter across every execution substrate
  (fan-out, forks, CLI in-process subagents). Its one home is :mod:`scigent.delegation.depth`
  (stored at creation in the row's ``delegate_runtime``, cross-checked with the lineage by
  ``session_depth``); this module reads through it, so the rule takes no substrate argument.
- **Q5 step-by-step mode (0): no children at all**, at any depth and from any persona.
- An unknown mode (``None``) applies no mode limits; the depth cap still applies.

Callers: ``delegate_task``, ``delegate_parallel`` and the fan-out gate's ``delegate_*`` branch call
:func:`may_delegate` before spawning, passing ``delegation.depth.session_depth`` as
``observed_depth``. Capacity admission (RAM/usage) is the throttling gate's job, not this module's.
Refusals carry codes and numbers only; the wording lives with the tool that renders them.
"""

from __future__ import annotations

from collections.abc import Mapping

from scigent.code_dev.interfaces import DEPTH_LIMIT, STEP_MODE_NO_CHILDREN
from scigent.code_dev.workspace.step_policy import Refusal, normalize_mode, step_limits
from scigent.delegation import depth as _delegation_depth

DEFAULT_MAX_DELEGATION_DEPTH = _delegation_depth.DEFAULT_MAX_DEPTH  # one home: delegation.depth
LINEAGE_DEPTH_FIELD = "lineage_depth"
"""Legacy spelling of a precomputed depth on a plain mapping/object row (no such column exists;
the stored counter is ``delegation.depth.stored_depth``)."""


def _field(obj: object, name: str) -> object:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


#: The cap reader is :func:`scigent.delegation.depth.max_depth` (its one home; re-exported here).
max_depth = _delegation_depth.max_depth


def lineage_depth(row: object, *, observed_depth: int | None = None) -> int | None:
    """The session's depth (root = 0), or ``None`` when the stored value is invalid.

    A row without the column (created before the migration) reads as 0. ``observed_depth`` is the
    caller's runtime cross-check (e.g. the legacy depth ContextVar); the larger of the two wins, so
    a stale or missing stored value can never make a deep session look shallow."""
    stored = _delegation_depth.stored_depth(row) if isinstance(row, Mapping) else None
    if stored is None:
        stored = _field(row, LINEAGE_DEPTH_FIELD)
    if stored is None:
        stored = 0
    if isinstance(stored, bool) or not isinstance(stored, int) or stored < 0:
        return None
    if observed_depth is not None:
        if isinstance(observed_depth, bool) or not isinstance(observed_depth, int) or observed_depth < 0:
            return None
        return max(stored, observed_depth)
    return stored


def may_delegate(row: object, config: object, mode: int | None, *, observed_depth: int | None = None) -> Refusal | None:
    """``None`` when the session ``row`` may spawn a child now, else a :class:`Refusal`.

    Order: mode first (mode 0 never delegates, whatever the depth), then the depth cap: a session
    at depth ``d`` may spawn children at ``d + 1`` only while ``d < max_delegation_depth``. The same
    rule holds for single and parallel delegation and for every substrate."""
    effective_mode = normalize_mode(mode)
    limits = step_limits(effective_mode, config)
    if limits is not None and not limits.children:
        return Refusal(STEP_MODE_NO_CHILDREN, {"limit": "children", "mode": effective_mode})
    cap = max_depth(config)
    depth = lineage_depth(row, observed_depth=observed_depth)
    if depth is None:
        return Refusal(DEPTH_LIMIT, {"limit": "invalid_depth", "max": cap})
    if not _delegation_depth.depth_allows_child(depth, config):
        return Refusal(DEPTH_LIMIT, {"limit": "depth", "depth": depth, "max": cap})
    return None


def child_lineage_depth(row: object, *, observed_depth: int | None = None) -> int:
    """The ``lineage_depth`` to store on a child of ``row`` (parent + 1). Raises on an invalid row."""
    depth = lineage_depth(row, observed_depth=observed_depth)
    if depth is None:
        raise ValueError("parent row has an invalid lineage_depth")
    return depth + 1


__all__: list[str] = [
    "DEFAULT_MAX_DELEGATION_DEPTH",
    "LINEAGE_DEPTH_FIELD",
    "child_lineage_depth",
    "lineage_depth",
    "max_depth",
    "may_delegate",
]
