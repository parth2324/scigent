"""Region leases: multi-granularity locks over the region tree, wait-die, sticky idle release.

Plan 02 section 3.6 (layer L1) and owner decision Q6. The per-file mutex (L0) belongs to the
store; this module only knows lock *nodes* and *owners*.

Lock nodes are strings derived from the absolute region-id grammar in
:mod:`scigent.workspace.buffer.types`::

    /abs/path.py                 FILE (the lock root; see :func:`file_node`)
    /abs/path.py::@global        module-level region
    /abs/path.py::f              a top-level def
    /abs/path.py::C              a class (covers its shell and every member)
    /abs/path.py::C::@shell      class membership + header/docstring/non-method body
    /abs/path.py::C::m           a method

Ancestors come from the grammar alone (``C::m`` -> ``C`` -> FILE), so the manager needs no
segment tree. Requesting ``X``/``IX`` on a node also takes ``IX`` on every ancestor; ``S``/``IS``
takes ``IS``. Compatibility is checked per node between different owners with
:data:`~scigent.workspace.buffer.types.LOCK_COMPAT`; the same owner never conflicts with itself
(re-entry is free). Parent and child agents are different owners.

Duration:

* **implicit** leases (taken by writes through :meth:`LockManager.acquire`) are sticky: they
  last until the owner has not touched them for ``idle_release_s`` (default 20 s), its turn
  ends (:meth:`release_owner`), it dies, or an explicit :meth:`release`;
* **explicit** leases (:meth:`claim`) last until ``ttl_s`` after the claim (if given) and in any
  case until ``hold_cap_s`` without activity (the 10-minute hard cap, renewed by activity).

Expiry is lazy (checked on every request, and by waiters at the next deadline), so the manager
owns no thread.

Deadlock avoidance is wait-die on owner age (``born_at``, ties broken by session and agent
id): a requester older than every conflicting holder waits up to ``lock_wait_s``; a requester
younger than any conflicting holder fails at once with ``BUSY``. One request carries its whole
lock set and is granted all-or-nothing, so nobody holds-and-waits inside a request, and wait-for
edges only point from older to younger owners: no cycle can form.
"""

from __future__ import annotations

import asyncio
import ntpath
import posixpath
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from scigent.workspace.buffer.types import (
    SEP,
    BufferErrorCode,
    BufferLimits,
    LeaseHolder,
    LeaseMode,
    LeaseResult,
    RegionId,
    compatible,
    parse_region_id,
)
from scigent.workspace.interfaces import NULL_METRICS, Owner, RuntimeMetricsSink

__all__ = [
    "LockManager",
    "age_key",
    "ancestors",
    "file_node",
    "file_of",
    "intention_for",
    "join_modes",
]

_MODES: frozenset[str] = frozenset({"IS", "IX", "S", "X"})
_STRENGTH = {"IS": 0, "IX": 1, "S": 1, "X": 2}


# --------------------------------------------------------------------------------------------
# Node helpers
# --------------------------------------------------------------------------------------------


def file_node(path: str) -> RegionId:
    """The FILE lock node for an absolute path (forward slashes, like region ids)."""
    if not path or SEP in path or not (posixpath.isabs(path) or ntpath.isabs(path)):
        raise ValueError(f"file lock node needs an absolute path: {path!r}")
    return RegionId(path.replace("\\", "/"))


def _check_node(node: str) -> RegionId:
    if SEP in node:
        return parse_region_id(node).render()  # validates and canonicalizes; raises ValueError
    return file_node(node)


def file_of(node: str) -> RegionId:
    """The FILE node a lock node belongs to."""
    return RegionId(node.partition(SEP)[0].replace("\\", "/"))


def ancestors(node: str) -> tuple[RegionId, ...]:
    """Proper ancestors, nearest first, ending with the FILE node; ``()`` for a FILE node."""
    if SEP not in node:
        return ()
    parts = parse_region_id(node)
    out: list[RegionId] = []
    cur = parts.container
    while cur is not None:
        out.append(cur.render())
        cur = cur.container
    out.append(RegionId(parts.path))
    return tuple(out)


def _is_at_or_below(node: str, top: str) -> bool:
    return node == top or node.startswith(top + SEP)


def _order_key(node: str) -> tuple[str, tuple[str, ...]]:
    """File path, then tree pre-order (a parent sorts before its children)."""
    path, _, rest = node.partition(SEP)
    return (path, tuple(rest.split(SEP)) if rest else ())


def intention_for(mode: LeaseMode) -> LeaseMode:
    """The intention mode ancestors take for a lease of ``mode``."""
    return "IX" if mode in ("X", "IX") else "IS"


def join_modes(a: LeaseMode, b: LeaseMode) -> LeaseMode:
    """The weakest single mode covering both (no SIX: ``S`` + ``IX`` is promoted to ``X``)."""
    if a == b:
        return a
    if "X" in (a, b) or {a, b} == {"S", "IX"}:
        return "X"
    return a if _STRENGTH[a] >= _STRENGTH[b] else b


def age_key(owner: Owner) -> tuple[float, str, str]:
    """Total order on owners: smaller is older."""
    return (owner.born_at, owner.session_id, owner.agent_id or "")


# --------------------------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Lease:
    owner: Owner
    node: RegionId
    mode: LeaseMode
    explicit: bool
    held_since: float
    last_active: float
    ttl_deadline: float | None  # explicit claims only

    def deadline(self, limits: BufferLimits) -> float:
        if not self.explicit:
            return self.last_active + limits.idle_release_s
        cap = self.last_active + limits.hold_cap_s
        return cap if self.ttl_deadline is None else min(cap, self.ttl_deadline)

    def contributions(self) -> list[tuple[RegionId, LeaseMode]]:
        intent = intention_for(self.mode)
        return [(self.node, self.mode), *((a, intent) for a in ancestors(self.node))]


Targets = Mapping[str, LeaseMode] | Iterable[str]


class LockManager:
    """Thread-safe lease table. One instance per buffer registry (process-global in practice)."""

    def __init__(
        self,
        limits: BufferLimits | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        metrics: RuntimeMetricsSink = NULL_METRICS,
        root_of: Callable[[str], str] | None = None,
    ) -> None:
        self.limits = limits or BufferLimits()
        self._clock = clock
        self._metrics = metrics
        self._root_of = root_of or (lambda _node: "")
        self._cv = threading.Condition(threading.Lock())
        self._leases: dict[tuple[Owner, RegionId], _Lease] = {}
        self._held: dict[RegionId, dict[Owner, Counter[str]]] = {}
        self._next_deadline = float("inf")

    # ---- public API ------------------------------------------------------------------------

    def acquire(
        self,
        owner: Owner,
        targets: Targets,
        mode: LeaseMode = "X",
        *,
        wait_s: float | None = None,
    ) -> LeaseResult:
        """Implicit (sticky) leases for a write: all of ``targets`` or nothing.

        ``targets`` is a node -> mode mapping, or nodes that all take ``mode``. Leases the owner
        already holds are renewed (and upgraded if the new mode is stronger)."""
        return self._request(owner, self._normalize(targets, mode), explicit=False, ttl_s=None, wait_s=wait_s)

    def claim(
        self,
        ids: Iterable[str],
        owner: Owner,
        mode: LeaseMode = "X",
        ttl_s: float | None = None,
        *,
        wait_s: float | None = None,
    ) -> LeaseResult:
        """Explicit leases (``X`` or ``S``) for planned multi-step work; same wait-die rules."""
        if mode not in ("X", "S"):
            raise ValueError(f"claim mode must be 'X' or 'S': {mode!r}")
        if ttl_s is not None and ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        return self._request(owner, self._normalize(ids, mode), explicit=True, ttl_s=ttl_s, wait_s=wait_s)

    def touch(self, owner: Owner, ids: Iterable[str]) -> int:
        """Renew activity on the owner's leases at ``ids``; returns how many were renewed."""
        now = self._clock()
        n = 0
        with self._cv:
            for node in ids:
                lease = self._leases.get((owner, _check_node(str(node))))
                if lease is not None:
                    lease.last_active = now
                    n += 1
        return n

    def release(self, ids: Iterable[str], owner: Owner) -> int:
        with self._cv:
            n = sum(self._drop((owner, _check_node(str(node)))) for node in ids)
            if n:
                self._cv.notify_all()
        return n

    def release_owner(self, owner: Owner) -> int:
        """Drop every lease of ``owner`` (turn end, agent or session death)."""
        with self._cv:
            n = sum(self._drop(key) for key in [k for k in self._leases if k[0] == owner])
            if n:
                self._cv.notify_all()
        return n

    def drop_nodes(self, nodes: Iterable[str]) -> list[LeaseHolder]:
        """Drop all owners' leases at or below ``nodes`` (vanished regions, deleted files).
        Returns what was dropped so the store can report ``FILE_GONE`` to the owners."""
        tops = [_check_node(str(n)) for n in nodes]
        now = self._clock()
        with self._cv:
            hit = [k for k, lease in self._leases.items() if any(_is_at_or_below(lease.node, t) for t in tops)]
            out = [self._holder(self._leases[k], now) for k in hit]
            for k in hit:
                self._drop(k)
            if hit:
                self._cv.notify_all()
        return out

    def rekey(self, mapping: Mapping[str, str]) -> int:
        """Move leases (and their descendants') from old to new node ids, keeping owners and
        timestamps: a rename or move keeps lock ownership. No conflict check: the caller holds
        ``X`` on the affected shells while it restructures."""
        with self._cv:
            moved = 0
            for raw_old, raw_new in mapping.items():
                old, new = _check_node(str(raw_old)), _check_node(str(raw_new))
                for key in [k for k, ls in self._leases.items() if _is_at_or_below(ls.node, old)]:
                    lease = self._leases[key]
                    self._unindex(lease)
                    del self._leases[key]
                    lease.node = RegionId(new + lease.node[len(old) :])
                    prior = self._leases.get((lease.owner, lease.node))
                    if prior is not None:
                        self._unindex(prior)
                        lease.mode = join_modes(prior.mode, lease.mode)
                        lease.explicit = lease.explicit or prior.explicit
                    self._leases[(lease.owner, lease.node)] = lease
                    self._index(lease)
                    moved += 1
            if moved:
                self._cv.notify_all()
        return moved

    def expire(self) -> int:
        """Drop every lease past its deadline now; returns the count."""
        with self._cv:
            return self._expire(self._clock(), force=True)

    def holders(self, node: str) -> tuple[LeaseHolder, ...]:
        """Leases at or below ``node`` (live ones only)."""
        with self._cv:
            now = self._clock()
            self._expire(now)
            return tuple(
                self._holder(ls, now) for ls in self._sorted(self._leases.values()) if _is_at_or_below(ls.node, node)
            )

    def leases_of(self, owner: Owner) -> tuple[LeaseHolder, ...]:
        with self._cv:
            now = self._clock()
            self._expire(now)
            return tuple(self._holder(ls, now) for ls in self._sorted(self._leases.values()) if ls.owner == owner)

    def has_leases(self, path: str) -> bool:
        """Whether any live lease touches the file (eviction must skip leased files)."""
        fnode = file_node(path)
        with self._cv:
            self._expire(self._clock())
            return fnode in self._held

    def check_invariants(self) -> None:
        """Debug/test aid: no two owners hold incompatible modes on one node, and the per-node
        index equals the sum of lease contributions."""
        with self._cv:
            expect: dict[RegionId, dict[Owner, Counter[str]]] = {}
            for lease in self._leases.values():
                for node, m in lease.contributions():
                    expect.setdefault(node, {}).setdefault(lease.owner, Counter())[m] += 1
            assert expect == self._held, "lock index out of sync with leases"
            for node, by_owner in self._held.items():
                owners = list(by_owner.items())
                for i, (o1, c1) in enumerate(owners):
                    for o2, c2 in owners[i + 1 :]:
                        for h in c1:
                            for r in c2:
                                assert compatible(h, r) and compatible(r, h), f"{node}: {o1} {h} vs {o2} {r}"

    async def aacquire(self, owner: Owner, targets: Targets, mode: LeaseMode = "X", **kw: Any) -> LeaseResult:
        """Async wrapper: a possible wait-die wait runs off the event loop."""
        return await asyncio.to_thread(self.acquire, owner, targets, mode, **kw)

    # ---- request path ----------------------------------------------------------------------

    @staticmethod
    def _normalize(targets: Targets, mode: LeaseMode) -> dict[RegionId, LeaseMode]:
        items = targets.items() if isinstance(targets, Mapping) else ((t, mode) for t in targets)
        out: dict[RegionId, LeaseMode] = {}
        for node, m in items:
            if m not in _MODES:
                raise ValueError(f"bad lease mode: {m!r}")
            key = _check_node(str(node))
            out[key] = join_modes(out[key], m) if key in out else m
        if not out:
            raise ValueError("lock request needs at least one node")
        return dict(sorted(out.items(), key=lambda kv: _order_key(kv[0])))

    def _request(
        self,
        owner: Owner,
        targets: dict[RegionId, LeaseMode],
        *,
        explicit: bool,
        ttl_s: float | None,
        wait_s: float | None,
    ) -> LeaseResult:
        budget = self.limits.lock_wait_s if wait_s is None else max(0.0, wait_s)
        start = self._clock()
        give_up = start + budget
        waited = False
        with self._cv:
            while True:
                now = self._clock()
                self._expire(now)
                wanted = self._wanted(owner, targets)
                conflicts = self._conflicts(owner, wanted)
                if not conflicts:
                    self._grant(owner, targets, explicit, ttl_s, now)
                    if waited:
                        self._report_wait(targets, now - start)
                    return LeaseResult(ok=True, code=BufferErrorCode.OK, granted=tuple(targets))
                me = age_key(owner)
                younger = any(age_key(o) < me for o in conflicts)
                if younger or now >= give_up:
                    if waited:
                        self._report_wait(targets, now - start)
                    return self._busy(
                        conflicts, now, "younger" if younger else "timeout", now - start if waited else 0.0
                    )
                waited = True
                horizon = min([give_up, *self._deadlines_of(conflicts)])
                self._cv.wait(timeout=max(0.001, horizon - now))

    def _wanted(self, owner: Owner, targets: Mapping[RegionId, LeaseMode]) -> dict[RegionId, LeaseMode]:
        """Every (node, mode) the request needs, counting upgrades of the owner's own leases."""
        need: dict[RegionId, LeaseMode] = {}
        for node, m in targets.items():
            prior = self._leases.get((owner, node))
            eff = join_modes(prior.mode, m) if prior is not None else m
            for n, mm in ((node, eff), *((a, intention_for(eff)) for a in ancestors(node))):
                need[n] = join_modes(need[n], mm) if n in need else mm
        return need

    def _conflicts(self, owner: Owner, wanted: Mapping[RegionId, LeaseMode]) -> dict[Owner, set[RegionId]]:
        out: dict[Owner, set[RegionId]] = {}
        for node, m in wanted.items():
            for other, modes in self._held.get(node, {}).items():
                if other != owner and any(not compatible(h, m) for h in modes):
                    out.setdefault(other, set()).add(node)
        return out

    def _grant(
        self, owner: Owner, targets: Mapping[RegionId, LeaseMode], explicit: bool, ttl_s: float | None, now: float
    ) -> None:
        for node, m in targets.items():
            prior = self._leases.get((owner, node))
            ttl_deadline = now + ttl_s if ttl_s is not None else None
            if prior is None:
                lease = _Lease(owner, node, m, explicit, now, now, ttl_deadline if explicit else None)
            else:
                self._unindex(prior)
                lease = prior
                lease.mode = join_modes(prior.mode, m)
                lease.last_active = now
                if explicit:
                    lease.explicit = True
                    lease.ttl_deadline = ttl_deadline
            self._leases[(owner, node)] = lease
            self._index(lease)
            self._next_deadline = min(self._next_deadline, lease.deadline(self.limits))

    def _busy(self, conflicts: Mapping[Owner, set[RegionId]], now: float, reason: str, waited_s: float) -> LeaseResult:
        holders: list[LeaseHolder] = []
        for other, nodes in conflicts.items():
            for lease in self._sorted(ls for (o, _), ls in self._leases.items() if o == other):
                if any(_is_at_or_below(lease.node, n) or _is_at_or_below(n, lease.node) for n in nodes):
                    holders.append(self._holder(lease, now))
        detail = {
            "holders": [
                {"session_id": h.owner.session_id, "agent_id": h.owner.agent_id, "node": h.node, "mode": h.mode}
                for h in holders
            ],
            "held_since": min((h.held_since for h in holders), default=now),
            "idle_for": min((h.idle_for for h in holders), default=0.0),
            "reason": reason,
            "waited_s": round(waited_s, 6),
        }
        return LeaseResult(ok=False, code=BufferErrorCode.BUSY, holders=tuple(holders), detail=detail)

    def _report_wait(self, targets: Mapping[RegionId, LeaseMode], seconds: float) -> None:
        node = next(iter(targets))
        try:
            self._metrics.lock_wait(self._root_of(node), node, seconds * 1000.0)
        except Exception:  # noqa: BLE001 - metrics must never break locking
            pass

    # ---- bookkeeping -----------------------------------------------------------------------

    def _index(self, lease: _Lease) -> None:
        for node, m in lease.contributions():
            self._held.setdefault(node, {}).setdefault(lease.owner, Counter())[m] += 1

    def _unindex(self, lease: _Lease) -> None:
        for node, m in lease.contributions():
            by_owner = self._held[node]
            counts = by_owner[lease.owner]
            counts[m] -= 1
            if counts[m] <= 0:
                del counts[m]
            if not counts:
                del by_owner[lease.owner]
            if not by_owner:
                del self._held[node]

    def _drop(self, key: tuple[Owner, RegionId]) -> int:
        lease = self._leases.pop(key, None)
        if lease is None:
            return 0
        self._unindex(lease)
        return 1

    def _expire(self, now: float, *, force: bool = False) -> int:
        if not force and now < self._next_deadline:
            return 0
        dead = [k for k, ls in self._leases.items() if ls.deadline(self.limits) <= now]
        for k in dead:
            self._drop(k)
        self._next_deadline = min((ls.deadline(self.limits) for ls in self._leases.values()), default=float("inf"))
        if dead:
            self._cv.notify_all()
        return len(dead)

    def _deadlines_of(self, owners: Iterable[Owner]) -> list[float]:
        wanted = set(owners)
        return [ls.deadline(self.limits) for (o, _), ls in self._leases.items() if o in wanted]

    def _holder(self, lease: _Lease, now: float) -> LeaseHolder:
        return LeaseHolder(
            owner=lease.owner,
            node=lease.node,
            mode=lease.mode,
            held_since=lease.held_since,
            idle_for=max(0.0, now - lease.last_active),
        )

    @staticmethod
    def _sorted(leases: Iterable[_Lease]) -> list[_Lease]:
        return sorted(leases, key=lambda ls: (_order_key(ls.node), age_key(ls.owner)))
