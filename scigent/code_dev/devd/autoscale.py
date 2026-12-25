"""Reactive, congestion-driven autoscaler for one daemon pool (plan 03 3.5, build item DV1).

One pure function, :func:`decide`, plus a small per-(group, kind) :class:`AutoscaleState`. The devd
loop ticks it every 250 ms; nothing here reads a clock, does I/O or spawns anything. Same arguments,
same answer.

The target worker count has three load terms, and the largest wins:

``rate``
    ``ceil(a + b * rate)`` while there is any traffic (``rate > 0``), else 0. Affine in the request
    arrival rate before clamping (:func:`rate_target`). ``b`` reads as service time over target
    utilisation (Little's law); ``a`` is the warm floor while traffic flows.
``congestion`` (owner decision Q11, 2026-12-24)
    When requests are actually waiting (``queued > 0``) and the observed queue wait over a short
    window has reached ``congestion_wait_s``, the target becomes ``busy + queued``: one worker per
    waiting request on top of the ones already serving. It reacts to real peaks only; there is no
    blanket "always one more worker" and no availability-driven floor. The wait signal comes from a
    short :class:`WaitWindow`, so it clears quickly once the peak passes and scale-down resumes.
``outstanding flushes`` (writers)
    At least one worker while the group has an outstanding flush (plan 03 3.3). That is load, not
    pre-emption.

Then ``clamp(target, min, max)`` and the hysteresis rules: grow at once up to ``up_step`` per growth
event with ``up_cooldown_s`` between events; shrink one worker per ``down_hold_s`` only after
``target <= n - hysteresis`` has held continuously; drop to ``min`` after ``idle_ttl_s`` without an
arrival. Busy workers are never retired (``n >= busy``), except that a lowered ``max`` (a policy
clamp such as mode 0) applies at once to idle workers.

Only real ``submit`` calls are arrivals. Attaching a holder or absorbing a group records none:
:meth:`RateWindow.merge` adds the absorbed group's history, never new arrivals, so nothing scales
pre-emptively.

:class:`AutoscalePolicy` supplies the per-tree ``max`` override (plan 03 3.4): at autonomy mode 0 the
bash pool is clamped to the step-mode ``bash_pool`` (authored in
:mod:`scigent.code_dev.workspace.step_policy`), and external caps (throttling's fan-out policy, wired
in the integration wave) plug in as callables.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from scigent.code_dev import x4_adapters
from scigent.code_dev.interfaces import DAEMON_KINDS, DaemonKind
from scigent.code_dev.workspace.step_policy import step_limits

__all__ = [
    "DEFAULT_PARAMS",
    "RAM_POLICIES",
    "AutoscaleParams",
    "AutoscalePolicy",
    "AutoscaleState",
    "CapFn",
    "RateWindow",
    "WaitWindow",
    "decide",
    "default_params",
    "policy_max",
    "rate_target",
]

_NEG_INF = float("-inf")


# --------------------------------------------------------------------------------------------
# Parameters and state
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AutoscaleParams:
    """Constants of one (kind) pool. Starting values in :data:`DEFAULT_PARAMS`; tuned by replay."""

    window_s: float  # arrival-rate window W
    a: float  # warm floor while there is traffic
    b: float  # seconds: service time / target utilisation
    min: int
    max: int
    up_step: int  # most workers added per growth event
    up_cooldown_s: float  # least time between growth events
    hysteresis: int  # shrink only when target <= n - hysteresis
    down_hold_s: float  # ... continuously for this long; then one worker per hold
    idle_ttl_s: float  # no arrival for this long -> scale to min
    congestion_window_s: float  # short window of the queue-wait signal
    congestion_wait_s: float  # queue wait at or above this, with a backlog, is congestion

    def __post_init__(self) -> None:
        for name in ("window_s", "congestion_window_s"):
            if not getattr(self, name) > 0:
                raise ValueError(f"{name} must be > 0")
        for name in ("a", "b", "up_cooldown_s", "down_hold_s", "idle_ttl_s", "congestion_wait_s"):
            value = getattr(self, name)
            if not (value >= 0 and math.isfinite(value)):
                raise ValueError(f"{name} must be finite and >= 0")
        if self.min < 0 or self.max < 0:
            raise ValueError("min and max must be >= 0")
        if self.min > self.max:
            raise ValueError("min must be <= max")
        if self.up_step < 1:
            raise ValueError("up_step must be >= 1")
        if self.hysteresis < 1:
            raise ValueError("hysteresis must be >= 1")

    def with_max(self, cap: int | None) -> AutoscaleParams:
        """These params with ``max`` lowered to ``cap`` (never raised; ``None`` = unchanged)."""
        if cap is None or cap >= self.max:
            return self
        cap = max(0, cap)
        return replace(self, max=cap, min=min(self.min, cap))


@dataclass(frozen=True, slots=True)
class AutoscaleState:
    """Per-(group, kind) state carried between ticks. Immutable: :func:`decide` returns a new one."""

    n: int = 0  # current target worker count
    last_up: float = _NEG_INF  # time of the last growth event
    below_since: float | None = None  # since when target <= n - hysteresis held
    last_arrival: float | None = None  # newest arrival seen

    def absorb(self, other: AutoscaleState) -> AutoscaleState:
        """State of a group that absorbed ``other``: workers adopted, newest arrival kept.

        Absorbing adds no arrivals and resets the shrink timer (the merged pool is re-observed).
        """
        arrivals = [t for t in (self.last_arrival, other.last_arrival) if t is not None]
        return AutoscaleState(
            n=self.n + other.n,
            last_up=max(self.last_up, other.last_up),
            below_since=None,
            last_arrival=max(arrivals) if arrivals else None,
        )


# Starting constants (plan 03 3.5 table; replaced by tuning in 3.7). ``max`` is per RAM policy and
# core count (:func:`policy_max`); the value here is the HIGH_FANOUT cap on an 8-core box.
DEFAULT_PARAMS: Mapping[DaemonKind, AutoscaleParams] = {
    "reader": AutoscaleParams(
        window_s=2.0,
        a=1.0,
        b=0.01,
        min=0,
        max=8,
        up_step=4,
        up_cooldown_s=0.0,
        hysteresis=1,
        down_hold_s=10.0,
        idle_ttl_s=60.0,
        congestion_window_s=1.0,
        congestion_wait_s=0.05,
    ),
    "writer": AutoscaleParams(
        window_s=2.0,
        a=1.0,
        b=0.03,
        min=0,
        max=4,
        up_step=2,
        up_cooldown_s=0.0,
        hysteresis=1,
        down_hold_s=10.0,
        idle_ttl_s=60.0,
        congestion_window_s=1.0,
        congestion_wait_s=0.05,
    ),
    "bash": AutoscaleParams(
        window_s=20.0,
        a=0.0,
        b=2.5,
        min=0,
        max=8,
        up_step=1,
        up_cooldown_s=1.0,
        hysteresis=1,
        down_hold_s=60.0,
        idle_ttl_s=180.0,
        congestion_window_s=5.0,
        congestion_wait_s=1.0,
    ),
}

RAM_POLICIES: tuple[str, ...] = ("HIGH_FANOUT", "CUSTOM_FANOUT", "NO_FANOUT")
_POLICY_CEILING: Mapping[DaemonKind, int] = {"reader": 8, "writer": 4, "bash": 8}


def policy_max(kind: DaemonKind, ram_policy: str, cores: int | None) -> int:
    """Per-group ``max`` for a RAM policy (plan 03 3.1): NO_FANOUT 1, else ``min(ceiling, cores)``.

    Unknown policy names read as NO_FANOUT (the most conservative); unknown core counts as 1.
    """
    if kind not in _POLICY_CEILING:
        raise ValueError(f"unknown daemon kind: {kind!r}")
    if ram_policy not in RAM_POLICIES or ram_policy == "NO_FANOUT":
        return 1
    return max(1, min(_POLICY_CEILING[kind], cores or 1))


def default_params(kind: DaemonKind, *, ram_policy: str = "HIGH_FANOUT", cores: int | None = None) -> AutoscaleParams:
    """:data:`DEFAULT_PARAMS` for ``kind`` with ``max`` from :func:`policy_max`."""
    base = DEFAULT_PARAMS[kind]
    cap = policy_max(kind, ram_policy, cores)
    return replace(base, max=cap, min=min(base.min, cap))


# --------------------------------------------------------------------------------------------
# The pure decision
# --------------------------------------------------------------------------------------------


def rate_target(p: AutoscaleParams, rate: float) -> float:
    """Unclamped, unrounded rate term ``a + b * rate`` (0 without traffic). Affine for ``rate > 0``."""
    if not rate > 0:
        return 0.0
    return p.a + p.b * rate


def decide(
    p: AutoscaleParams,
    s: AutoscaleState,
    *,
    now: float,
    rate: float,
    busy: int,
    queued: int,
    queue_wait_s: float = 0.0,
    outstanding_flushes: int = 0,
    last_arrival: float | None = None,
) -> tuple[int, AutoscaleState]:
    """New worker count for one pool, and the state to carry to the next tick.

    ``rate``: arrivals per second over ``p.window_s`` (:meth:`RateWindow.rate`). ``busy``: workers
    serving a request now. ``queued``: requests waiting. ``queue_wait_s``: the congestion signal, the
    larger of the oldest queued request's age and :meth:`WaitWindow.peak` over
    ``p.congestion_window_s``. ``outstanding_flushes``: flushes enqueued and unresolved (writers).
    ``last_arrival``: :attr:`RateWindow.last_arrival`; when omitted, a positive ``rate`` counts as an
    arrival at ``now``.
    """
    rate = rate if (rate > 0 and math.isfinite(rate)) else 0.0
    busy = max(0, int(busy))
    queued = max(0, int(queued))

    newest = s.last_arrival
    seen = last_arrival if last_arrival is not None else (now if rate > 0 else None)
    if seen is not None and (newest is None or seen > newest):
        newest = seen

    # Load terms.
    target = math.ceil(rate_target(p, rate) - 1e-12) if rate > 0 else 0
    if queued > 0 and queue_wait_s >= p.congestion_wait_s:
        target = max(target, busy + queued)
    if outstanding_flushes > 0:
        target = max(target, 1)
    target = min(max(target, p.min), p.max)

    n = s.n
    last_up = s.last_up
    below_since = s.below_since

    if n > p.max:
        # A lowered max (policy clamp) applies at once to idle workers.
        n = max(p.max, busy)
        below_since = None

    idle = rate == 0 and queued == 0 and (newest is None or now - newest >= p.idle_ttl_s)
    if target > n:
        below_since = None
        if now - last_up >= p.up_cooldown_s:
            n = min(target, n + p.up_step)
            last_up = now
    elif idle and target < n:
        n = target
        below_since = None
    elif target <= n - p.hysteresis:
        if below_since is None:
            below_since = now
        elif now - below_since >= p.down_hold_s:
            n -= 1
            below_since = now if target <= n - p.hysteresis else None
    else:
        below_since = None

    n = max(n, busy)
    return n, AutoscaleState(n=n, last_up=last_up, below_since=below_since, last_arrival=newest)


# --------------------------------------------------------------------------------------------
# Measurement windows (deterministic: the caller passes every timestamp)
# --------------------------------------------------------------------------------------------


class RateWindow:
    """Arrival timestamps of one pool; ``rate(now) = count in (now - W, now] / W``.

    Not thread-safe: owned by the devd loop thread. Memory is bounded by pruning to the window on
    every record and by ``max_samples``.
    """

    __slots__ = ("_times", "last_arrival", "max_samples", "window_s")

    def __init__(self, window_s: float, *, max_samples: int = 65536) -> None:
        if not window_s > 0:
            raise ValueError("window_s must be > 0")
        if max_samples < 1:
            raise ValueError("max_samples must be >= 1")
        self.window_s = float(window_s)
        self.max_samples = max_samples
        self._times: list[float] = []
        self.last_arrival: float | None = None

    def record(self, t: float) -> None:
        """One real ``submit`` at time ``t``. Out-of-order timestamps are accepted."""
        bisect.insort(self._times, t)
        if self.last_arrival is None or t > self.last_arrival:
            self.last_arrival = t
        self._prune(self.last_arrival)

    def count(self, now: float) -> int:
        lo = bisect.bisect_right(self._times, now - self.window_s)
        hi = bisect.bisect_right(self._times, now)
        return hi - lo

    def rate(self, now: float) -> float:
        return self.count(now) / self.window_s

    def merge(self, other: RateWindow) -> None:
        """Absorb ``other``'s history (plan 03 3.2): the union of recorded arrivals, nothing new."""
        if not other._times:
            return
        self._times = sorted(self._times + other._times)
        if other.last_arrival is not None and (self.last_arrival is None or other.last_arrival > self.last_arrival):
            self.last_arrival = other.last_arrival
        self._prune(self.last_arrival)

    def __len__(self) -> int:
        return len(self._times)

    def _prune(self, now: float | None) -> None:
        if now is None:
            return
        cut = bisect.bisect_right(self._times, now - self.window_s)
        if cut:
            del self._times[:cut]
        excess = len(self._times) - self.max_samples
        if excess > 0:
            del self._times[:excess]


class WaitWindow:
    """Queue-wait samples of one pool over a short window; ``peak(now)`` is the largest in
    ``(now - W, now]``. The congestion signal of :func:`decide` (Q11). Owned by the devd loop."""

    __slots__ = ("_samples", "window_s")

    def __init__(self, window_s: float) -> None:
        if not window_s > 0:
            raise ValueError("window_s must be > 0")
        self.window_s = float(window_s)
        self._samples: list[tuple[float, float]] = []  # (dequeue time, wait seconds), sorted

    def record(self, t: float, wait_s: float) -> None:
        """A request left the queue at ``t`` after waiting ``wait_s``."""
        bisect.insort(self._samples, (t, max(0.0, wait_s)))
        cut = bisect.bisect_right(self._samples, (self._samples[-1][0] - self.window_s, math.inf))
        if cut:
            del self._samples[:cut]

    def peak(self, now: float) -> float:
        lo = bisect.bisect_right(self._samples, (now - self.window_s, math.inf))
        hi = bisect.bisect_right(self._samples, (now, math.inf))
        return max((w for _, w in self._samples[lo:hi]), default=0.0)

    def merge(self, other: WaitWindow) -> None:
        if other._samples:
            self._samples = sorted(self._samples + other._samples)


# --------------------------------------------------------------------------------------------
# Per-tree max override
# --------------------------------------------------------------------------------------------

CapFn = Callable[[DaemonKind, str], "int | None"]
"""``(kind, tree_root_session) -> cap or None``: an extra ceiling on a pool (e.g. throttling's
fan-out policy). A raising cap function is ignored (no cap), never fatal."""

ModeLookup = Callable[[str], "int | None"]


def _step_mode_bash_cap(mode: int | None, config: object) -> int | None:
    limits = step_limits(mode, config)
    return None if limits is None else limits.bash_pool


class AutoscalePolicy:
    """Per-tree ``max`` overrides for a pool (plan 03 3.4).

    At autonomy mode 0 the tree's bash pool is clamped to the step-mode ``bash_pool`` (calls from
    different callers then serialise). Readers and writers have no mode clamp. Extra caps compose by
    taking the smallest.
    """

    def __init__(
        self,
        *,
        config: object = None,
        caps: Iterable[CapFn] = (),
        mode_of: ModeLookup | None = None,
    ) -> None:
        self._config = config
        self._caps: Sequence[CapFn] = tuple(caps)
        self._mode_of = mode_of if mode_of is not None else x4_adapters.get_mode

    def override_max(self, kind: DaemonKind, tree_root: str) -> int | None:
        """The ceiling for ``kind`` in the tree rooted at session ``tree_root``, or ``None``."""
        if kind not in DAEMON_KINDS:
            raise ValueError(f"unknown daemon kind: {kind!r}")
        found: list[int] = []
        if kind == "bash":
            try:
                mode = self._mode_of(tree_root)
            except Exception:  # noqa: BLE001 - an unreadable mode applies no mode limit
                mode = None
            cap = _step_mode_bash_cap(mode, self._config)
            if cap is not None:
                found.append(cap)
        for fn in self._caps:
            try:
                cap = fn(kind, tree_root)
            except Exception:  # noqa: BLE001 - see CapFn
                continue
            if isinstance(cap, int) and not isinstance(cap, bool):
                found.append(max(0, cap))
        return min(found) if found else None

    def effective(self, params: AutoscaleParams, kind: DaemonKind, tree_root: str) -> AutoscaleParams:
        """``params`` with :meth:`override_max` applied."""
        return params.with_max(self.override_max(kind, tree_root))
