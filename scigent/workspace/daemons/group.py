"""One daemon group: the reader, writer and bash pools of one directory root (plan 03 3.2, DV5).

A :class:`DaemonGroup` is created by :class:`~scigent.workspace.daemons.registry.DaemonRegistry` and
lives on the devd event loop; nothing here is thread-safe and every method runs on that loop.

- **Holders** keep the group alive: a refcount per ``(holder fair_key, attached dir key)``. Holding
  is not load: a new group has three pools with zero workers.
- **Arrivals** (real submits only) feed one :class:`~scigent.workspace.daemons.autoscale.RateWindow`
  per kind; queue waits feed a :class:`~scigent.workspace.daemons.autoscale.WaitWindow`. An arrival
  ticks its pool at once, so scale-up is immediate (the first request never waits a tick period);
  the periodic tick handles scale-down and congestion.
- **Absorb** (:meth:`DaemonGroup.absorb`): a group created at an ancestor takes over this one's
  queued requests, idle workers' resources (warm shells), rate and wait histories, autoscale
  state, holders, active callers and outstanding flushes. It records no arrival and spawns nothing
  that needs a new resource: the adopted worker count is re-created as cheap tasks that pick up the
  absorbed shells as spares.
- **Idle**: no holders, no queued or running request, no outstanding flush. The registry retires a
  group that stayed idle for ``group_idle_ttl_s``.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from scigent.workspace import events as _events
from scigent.workspace.active_dir import DirKey
from scigent.workspace.daemons.autoscale import AutoscaleParams, AutoscaleState, RateWindow, WaitWindow, decide
from scigent.workspace.daemons.pool import Pool
from scigent.workspace.interfaces import DAEMON_KINDS, DaemonHandler, DaemonKind

__all__ = ["DaemonGroup", "HolderKey", "ParamsFn", "ResourceHooks"]

log = logging.getLogger(__name__)

HolderKey = tuple[str, DirKey]
"""``(Owner.fair_key, attached ActiveDir.key)``: one refcount entry."""

ParamsFn = Callable[[DaemonKind, "DaemonGroup"], AutoscaleParams]
"""Effective autoscale params of a pool, given its group (the registry applies policy caps)."""

ResourceHooks = tuple[Callable[[], Any], Callable[[Any], None] | None]
"""``(factory, close)`` of a per-worker resource (bash: one persistent shell per worker)."""


class DaemonGroup:
    """The pools of one root. Implements :class:`~scigent.workspace.interfaces.DaemonGroupView`."""

    def __init__(
        self,
        root: DirKey,
        *,
        logical: str,
        handler_for: Callable[[DaemonKind, str], DaemonHandler | None],
        params_for: ParamsFn,
        clock: Callable[[], float],
        executor: Any = None,
        resources: Mapping[DaemonKind, ResourceHooks] | None = None,
    ) -> None:
        self._root = root
        self.logical = logical
        self._params_for = params_for
        self._clock = clock
        self._holders: Counter[HolderKey] = Counter()
        self.active_callers: Counter[str] = Counter()  # session ids with a request queued or running
        self.flush_outstanding = 0
        self.idle_since: float | None = None
        self.absorbed_into: DaemonGroup | None = None
        self.closed = False
        self._states: dict[DaemonKind, AutoscaleState] = {}
        self._rates: dict[DaemonKind, RateWindow] = {}
        self._waits: dict[DaemonKind, WaitWindow] = {}
        self.pools: dict[DaemonKind, Pool] = {}
        resources = resources or {}
        for kind in DAEMON_KINDS:
            p = params_for(kind, self)
            self._states[kind] = AutoscaleState()
            self._rates[kind] = RateWindow(p.window_s)
            self._waits[kind] = WaitWindow(p.congestion_window_s)
            factory, close = resources.get(kind, (None, None))
            self.pools[kind] = Pool(
                kind,
                (lambda op, _k=kind: handler_for(_k, op)),
                executor=executor,
                resource_factory=factory,
                resource_close=close,
                on_arrival=(lambda now, _k=kind: self._on_arrival(_k, now)),
                on_start=(lambda now, wait, _k=kind: self._waits[_k].record(now, wait)),
                clock=clock,
            )

    # -- DaemonGroupView ---------------------------------------------------------------------

    @property
    def root(self) -> DirKey:
        return self._root

    @property
    def holders(self) -> int:
        return sum(self._holders.values())

    def workers(self, kind: DaemonKind) -> int:
        return self.pools[kind].workers

    # -- holders -----------------------------------------------------------------------------

    def holder_keys(self) -> Counter[HolderKey]:
        return Counter(self._holders)

    def add_holder(self, key: HolderKey) -> int:
        self._holders[key] += 1
        self.idle_since = None
        return self.holders

    def remove_holder(self, key: HolderKey) -> bool:
        if self._holders.get(key, 0) <= 0:
            return False
        self._holders[key] -= 1
        if self._holders[key] <= 0:
            del self._holders[key]
        return True

    def sessions(self) -> set[str]:
        """Session ids holding the group or with a request in it (for per-tree policy caps)."""
        out = {fair_key.rsplit("/", 1)[0] for fair_key, _ in self._holders}
        out.update(s for s, n in self.active_callers.items() if n > 0)
        return out

    def live(self) -> DaemonGroup:
        """This group, or the group that (transitively) absorbed it."""
        g = self
        while g.absorbed_into is not None:
            g = g.absorbed_into
        return g

    # -- load and scaling --------------------------------------------------------------------

    def _on_arrival(self, kind: DaemonKind, now: float) -> None:
        self._rates[kind].record(now)
        self.idle_since = None
        self.tick_kind(kind, now)

    def rate(self, kind: DaemonKind, now: float) -> float:
        return self._rates[kind].rate(now)

    def state(self, kind: DaemonKind) -> AutoscaleState:
        return self._states[kind]

    def tick_kind(self, kind: DaemonKind, now: float) -> int:
        """Run the autoscaler for one pool and apply its decision. Returns the new worker count."""
        if self.closed:
            return 0
        pool = self.pools[kind]
        p = self._params_for(kind, self)
        st = pool.stats()
        rates = self._rates[kind]
        rate = rates.rate(now)
        wait = max(st.oldest_wait_s, self._waits[kind].peak(now))
        n, state = decide(
            p,
            self._states[kind],
            now=now,
            rate=rate,
            busy=st.busy,
            queued=st.queued,
            queue_wait_s=wait,
            outstanding_flushes=self.flush_outstanding if kind == "writer" else 0,
            last_arrival=rates.last_arrival,
        )
        self._states[kind] = state
        before = pool.workers
        if n != before:
            pool.scale_to(n)
            reason = "up" if n > before else "down"
            _events.emit_daemon_scale(root=self._root, kind=kind, from_n=before, to_n=n, rate=rate, reason=reason)
        return n

    def tick(self, now: float) -> None:
        for kind in DAEMON_KINDS:
            self.tick_kind(kind, now)
        if self.is_idle():
            if self.idle_since is None:
                self.idle_since = now
        else:
            self.idle_since = None

    def shed_idle(self, kinds: Iterable[DaemonKind] = ("bash",)) -> None:
        """Retire idle workers of ``kinds`` at once (red memory pressure). Busy ones stay."""
        for kind in kinds:
            pool = self.pools[kind]
            busy = pool.stats().busy
            if pool.workers > busy:
                pool.scale_to(busy)
            s = self._states[kind]
            self._states[kind] = AutoscaleState(
                n=busy, last_up=s.last_up, below_since=None, last_arrival=s.last_arrival
            )

    def is_idle(self) -> bool:
        if self.holders or self.flush_outstanding > 0 or any(n > 0 for n in self.active_callers.values()):
            return False
        for pool in self.pools.values():
            st = pool.stats()
            if st.queued or st.busy:
                return False
        return True

    # -- absorb and close --------------------------------------------------------------------

    def absorb(self, other: DaemonGroup) -> None:
        """Take ``other`` over (it lies strictly under this root). Records no arrival."""
        if other is self:
            raise ValueError("a group cannot absorb itself")
        for kind in DAEMON_KINDS:
            self.pools[kind].absorb(other.pools[kind])
            self._rates[kind].merge(other._rates[kind])
            self._waits[kind].merge(other._waits[kind])
            self._states[kind] = self._states[kind].absorb(other._states[kind])
            self.pools[kind].scale_to(self._states[kind].n)
        self._holders.update(other._holders)
        self.active_callers.update(other.active_callers)
        self.flush_outstanding += other.flush_outstanding
        other._holders.clear()
        other.active_callers.clear()
        other.flush_outstanding = 0
        other.absorbed_into = self
        other.closed = True
        self.idle_since = None

    async def aclose(self, *, timeout_s: float) -> None:
        """Close every pool: queued requests fail, busy workers get ``timeout_s``, resources
        (shells) are closed."""
        self.closed = True
        for pool in self.pools.values():
            try:
                await pool.aclose(timeout_s=timeout_s)
            except Exception:  # noqa: BLE001 - closing one pool never blocks the others
                log.warning("devd group %s: closing a pool failed", self._root, exc_info=True)

    # -- gauges ------------------------------------------------------------------------------

    def gauges(self, now: float) -> dict[str, object]:
        kinds: dict[str, object] = {}
        for kind in DAEMON_KINDS:
            st = self.pools[kind].stats()
            kinds[kind] = {
                "workers": st.workers,
                "busy": st.busy,
                "queued": st.queued,
                "rate": round(self._rates[kind].rate(now), 4),
                "completed": st.completed,
                "timeouts": st.timeouts,
                "queue_wait_p95_ms": st.queue_wait.get("p95_ms", 0.0),
            }
        return {
            "logical": self.logical,
            "holders": self.holders,
            "flush_outstanding": self.flush_outstanding,
            "idle_s": 0.0 if self.idle_since is None else max(0.0, now - self.idle_since),
            "kinds": kinds,
        }
