#!/usr/bin/env python3
"""Replay a recorded devd trace through the autoscaler and grid-search its constants (DV7).

Plan 03 section 3.7 step 3: a discrete-event replay of a recorded trace through
:func:`scigent.workspace.daemons.autoscale.decide` under candidate parameters. No model calls, no
clock, no I/O beyond reading the trace: the same trace and grid always give the same answer, so
the fixture run doubles as a CI regression check (``--check``).

Trace format (JSONL, one object per line; blank lines and ``#`` comment lines are skipped):

``{"type": "meta", "version": 1, ...}``
    Optional, first. Keys: ``name``; ``tick_s`` (devd loop tick, default 0.25); ``duration_s``
    (least replay horizon; the replay always runs on until every pool is back at ``min``);
    ``decide_on_submit`` (also run ``decide`` on each arrival, default false: tick only); ``cores`` (for ``policy_max``, default 8);
    ``ram_policy`` (default ``HIGH_FANOUT``); ``spawn_s`` (per-kind worker start latency);
    ``cost_per_worker_s`` (per-kind ``c_k`` override); ``chosen`` (per-kind expected best
    ``{a, b, window_s, down_hold_s}``, what ``--check`` compares against).
``{"type": "request", "t": 12.5, "kind": "bash", "group": "g1", "service_s": 1.9}``
    One real ``submit`` (an arrival) and how long serving it took. ``group`` defaults to
    ``"default"``; each (group, kind) is its own pool.

Any other ``type`` (gauges, spans recorded alongside) is ignored, so production traces replay as-is.

Model of one pool: requests queue FIFO; ``decide`` runs on every devd loop tick (plan 03:
every 250 ms), and on arrivals too when the trace sets ``decide_on_submit``; growing adds workers that become ready after ``spawn_s``; shrinking
retires workers that are not ready yet, then idle ones, never busy ones. For writers every queued or
in-service request is an outstanding flush.

Objective per kind (plan 03 3.7): ``p95(queue_wait) + c_k * worker_seconds``. ``c_k`` makes one bash
shell-minute cost about 200 ms of p95 wait; readers and writers are near-free (a hundred times cheaper).
Ties (costs equal to 1e-9) go to the candidate that changes the fewest of the incumbent constants in
``DEFAULT_PARAMS``, so tuning never churns a constant without evidence; then to the smallest
``(a, b, window_s, down_hold_s)``.

Step 4 of the tuning plan is here too: :func:`calibrate_b` gives the initial ``b`` from the trace's
median service time, ``S_median / rho`` with ``rho`` 0.7 for readers and writers and 0.8 for bash.
"""

from __future__ import annotations

import argparse
import heapq
import itertools
import json
import math
import sys
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

if __package__ in (None, "") and str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run as a file from a checkout

from scigent.workspace.daemons.autoscale import (  # noqa: E402
    DEFAULT_PARAMS,
    AutoscaleParams,
    AutoscaleState,
    RateWindow,
    WaitWindow,
    decide,
    default_params,
)
from scigent.workspace.interfaces import DAEMON_KINDS, DaemonKind  # noqa: E402

TRACE_VERSION = 1
TUNED_FIELDS: tuple[str, ...] = ("a", "b", "window_s", "down_hold_s")

# c_k in seconds of p95 wait per worker-second.
COST_PER_WORKER_S: Mapping[DaemonKind, float] = {
    "bash": 0.2 / 60.0,
    "reader": 0.2 / 6000.0,
    "writer": 0.2 / 6000.0,
}

DEFAULT_GRID: Mapping[DaemonKind, Mapping[str, tuple[float, ...]]] = {
    "reader": {
        "a": (0.0, 1.0, 2.0),
        "b": (0.005, 0.01, 0.02, 0.05),
        "window_s": (1.0, 2.0, 5.0),
        "down_hold_s": (5.0, 10.0, 30.0),
    },
    "writer": {
        "a": (0.0, 1.0, 2.0),
        "b": (0.01, 0.03, 0.06, 0.1),
        "window_s": (1.0, 2.0, 5.0),
        "down_hold_s": (5.0, 10.0, 30.0),
    },
    "bash": {
        "a": (0.0, 1.0, 2.0),
        "b": (1.0, 2.5, 4.0, 6.0),
        "window_s": (10.0, 20.0, 40.0),
        "down_hold_s": (30.0, 60.0, 120.0),
    },
}

_TIE_EPS = 1e-9

# Target utilisation rho per kind (plan 03 3.7 step 4): b = S_median / rho.
TARGET_UTILISATION: Mapping[DaemonKind, float] = {"reader": 0.7, "writer": 0.7, "bash": 0.8}


class TraceError(ValueError):
    """The trace is malformed (bad JSON, unknown kind, negative service time, ...)."""


@dataclass(frozen=True, slots=True)
class Request:
    t: float
    kind: DaemonKind
    group: str
    service_s: float


@dataclass(frozen=True, slots=True)
class Trace:
    meta: Mapping[str, object]
    requests: tuple[Request, ...]

    @property
    def tick_s(self) -> float:
        return float(self.meta.get("tick_s", 0.25))  # type: ignore[arg-type]

    def kinds(self) -> tuple[DaemonKind, ...]:
        present = {r.kind for r in self.requests}
        return tuple(k for k in DAEMON_KINDS if k in present)

    def chosen(self, kind: DaemonKind) -> dict[str, float] | None:
        chosen = self.meta.get("chosen")
        if isinstance(chosen, Mapping) and isinstance(chosen.get(kind), Mapping):
            return {f: float(chosen[kind][f]) for f in TUNED_FIELDS}
        return None


@dataclass(frozen=True, slots=True)
class SimResult:
    kind: DaemonKind
    params: AutoscaleParams
    requests: int
    p95_wait_s: float
    mean_wait_s: float
    max_wait_s: float
    worker_seconds: float
    peak_workers: int
    cost: float

    def tuned(self) -> dict[str, float]:
        return {f: getattr(self.params, f) for f in TUNED_FIELDS}


@dataclass(slots=True)
class TuneResult:
    kind: DaemonKind
    best: SimResult
    incumbent: SimResult
    evaluated: int
    ranking: list[SimResult] = field(default_factory=list)


# --------------------------------------------------------------------------------------------
# Trace loading
# --------------------------------------------------------------------------------------------


def parse_trace(lines: Iterable[str]) -> Trace:
    meta: dict[str, object] = {}
    requests: list[Request] = []
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise TraceError(f"line {lineno}: invalid JSON ({exc.msg})") from None
        if not isinstance(rec, dict):
            raise TraceError(f"line {lineno}: expected an object")
        rtype = rec.get("type")
        if rtype == "meta":
            version = rec.get("version", TRACE_VERSION)
            if version != TRACE_VERSION:
                raise TraceError(f"line {lineno}: unsupported trace version {version!r}")
            meta.update(rec)
        elif rtype == "request":
            kind = rec.get("kind")
            if kind not in DAEMON_KINDS:
                raise TraceError(f"line {lineno}: unknown kind {kind!r}")
            try:
                t = float(rec["t"])
                service = float(rec["service_s"])
            except (KeyError, TypeError, ValueError):
                raise TraceError(f"line {lineno}: request needs numeric t and service_s") from None
            if not (math.isfinite(t) and math.isfinite(service)) or service < 0:
                raise TraceError(f"line {lineno}: t must be finite and service_s finite and >= 0")
            requests.append(Request(t=t, kind=kind, group=str(rec.get("group", "default")), service_s=service))
    requests.sort(key=lambda r: (r.t, r.kind, r.group))
    return Trace(meta=meta, requests=tuple(requests))


def load_trace(path: str | Path) -> Trace:
    with open(path, encoding="utf-8") as fh:
        return parse_trace(fh)


# --------------------------------------------------------------------------------------------
# Simulation
# --------------------------------------------------------------------------------------------

# Event order at equal times: completions free workers, then workers become ready, then arrivals,
# then the loop tick decides on the settled state.
_DONE, _READY, _ARRIVE, _TICK = 0, 1, 2, 3


class _Pool:
    """One (group, kind) pool under simulation."""

    def __init__(self, group: str, p: AutoscaleParams, kind: DaemonKind, spawn_s: float) -> None:
        self.group = group
        self.p = p
        self.kind = kind
        self.spawn_s = spawn_s
        self.state = AutoscaleState()
        self.rate = RateWindow(p.window_s)
        self.waits = WaitWindow(p.congestion_window_s)
        self.queue: deque[Request] = deque()
        self.ready_at: list[float] = []  # one entry per worker that is not busy
        self.busy = 0
        self.waited: list[float] = []
        self.peak = 0

    @property
    def workers(self) -> int:
        return len(self.ready_at) + self.busy

    def quiescent(self, now: float) -> bool:
        """True when a tick at ``now`` would change nothing (no load, no workers above ``min``)."""
        return (
            not self.queue
            and self.busy == 0
            and self.workers == self.p.min
            and self.state.n == self.p.min
            and self.state.below_since is None
            and self.rate.count(now) == 0
        )

    def decide(self, now: float) -> list[float]:
        """Run the autoscaler; returns ready times of newly spawned workers."""
        oldest = now - self.queue[0].t if self.queue else 0.0
        queued = len(self.queue)
        n, self.state = decide(
            self.p,
            self.state,
            now=now,
            rate=self.rate.rate(now),
            busy=self.busy,
            queued=queued,
            queue_wait_s=max(oldest, self.waits.peak(now)),
            outstanding_flushes=(self.busy + queued) if self.kind == "writer" else 0,
            last_arrival=self.rate.last_arrival,
        )
        spawned: list[float] = []
        while self.workers < n:
            self.ready_at.append(now + self.spawn_s)
            spawned.append(now + self.spawn_s)
        if self.workers > n:
            # Retire not-yet-ready workers first (latest first), then idle ones; never busy ones.
            self.ready_at.sort()
            while self.workers > n and self.ready_at:
                self.ready_at.pop()
        self.peak = max(self.peak, self.workers)
        return spawned

    def dispatch(self, now: float) -> list[float]:
        """Start queued requests on ready idle workers; returns their completion times."""
        done: list[float] = []
        self.ready_at.sort()
        while self.queue and self.ready_at and self.ready_at[0] <= now:
            self.ready_at.pop(0)
            req = self.queue.popleft()
            wait = now - req.t
            self.waited.append(wait)
            self.waits.record(now, wait)
            self.busy += 1
            done.append(now + req.service_s)
        return done

    def complete(self, now: float) -> None:
        self.busy -= 1
        self.ready_at.append(now)


def p95(values: Sequence[float]) -> float:
    """Nearest-rank 95th percentile (0 for no values)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def _spawn_s(trace: Trace, kind: DaemonKind) -> float:
    spawn = trace.meta.get("spawn_s")
    if isinstance(spawn, Mapping) and kind in spawn:
        return max(0.0, float(spawn[kind]))
    return 0.0


def cost_per_worker_s(trace: Trace, kind: DaemonKind) -> float:
    override = trace.meta.get("cost_per_worker_s")
    if isinstance(override, Mapping) and kind in override:
        return float(override[kind])
    return COST_PER_WORKER_S[kind]


def base_params(trace: Trace, kind: DaemonKind) -> AutoscaleParams:
    """``DEFAULT_PARAMS[kind]`` with ``max`` from the trace's RAM policy and core count."""
    cores = trace.meta.get("cores", 8)
    ram_policy = str(trace.meta.get("ram_policy", "HIGH_FANOUT"))
    return default_params(kind, ram_policy=ram_policy, cores=int(cores))  # type: ignore[arg-type]


def simulate(trace: Trace, kind: DaemonKind, params: AutoscaleParams) -> SimResult:
    """Replay every ``kind`` request of ``trace`` through per-group pools under ``params``."""
    reqs = [r for r in trace.requests if r.kind == kind]
    tick = trace.tick_s
    if not tick > 0:
        raise TraceError("tick_s must be > 0")
    if params.max < 1:
        raise ValueError("params.max must be >= 1 to replay (a pool that can never serve)")
    spawn = _spawn_s(trace, kind)
    pools: dict[str, _Pool] = {}
    for r in reqs:
        pools.setdefault(r.group, _Pool(r.group, params, kind, spawn))

    seq = itertools.count()
    events: list[tuple[float, int, int, str, Request | None]] = []
    for r in reqs:
        heapq.heappush(events, (r.t, _ARRIVE, next(seq), r.group, r))
    start = math.floor(reqs[0].t / tick) * tick if reqs else 0.0
    horizon = float(trace.meta.get("duration_s", 0.0))  # type: ignore[arg-type]

    worker_seconds = 0.0
    clock = start
    on_submit = bool(trace.meta.get("decide_on_submit", False))
    k = 0
    next_tick = start
    while True:
        t_ev = events[0][0] if events else math.inf
        if next_tick < t_ev and all(pl.quiescent(next_tick) for pl in pools.values()):
            # Nothing can change until the next event: skip the idle ticks (or finish).
            if not events:
                end = max(horizon, clock)
                worker_seconds += sum(pl.workers for pl in pools.values()) * (end - clock)
                break
            k = max(k, math.ceil((t_ev - start) / tick - 1e-9))
            next_tick = start + k * tick
        if next_tick < t_ev:
            now, etype = next_tick, _TICK
            k += 1
            next_tick = start + k * tick
            group, req = "", None
        else:
            now, etype, _, group, req = heapq.heappop(events)
        if now > clock:
            worker_seconds += sum(pl.workers for pl in pools.values()) * (now - clock)
            clock = now

        touched: Iterable[_Pool]
        if etype == _TICK:
            touched = pools.values()
            for pl in touched:
                for ready in pl.decide(now):
                    if ready > now:
                        heapq.heappush(events, (ready, _READY, next(seq), pl.group, None))
        else:
            pl = pools[group]
            touched = (pl,)
            if etype == _DONE:
                pl.complete(now)
            elif etype == _ARRIVE:
                assert req is not None
                pl.rate.record(now)
                pl.queue.append(req)
                if on_submit:
                    for ready in pl.decide(now):
                        if ready > now:
                            heapq.heappush(events, (ready, _READY, next(seq), group, None))
        for pl in touched:
            for t_done in pl.dispatch(now):
                heapq.heappush(events, (t_done, _DONE, next(seq), pl.group, None))

    waits = [w for pl in pools.values() for w in pl.waited]
    p95_wait = p95(waits)
    cost = p95_wait + cost_per_worker_s(trace, kind) * worker_seconds
    return SimResult(
        kind=kind,
        params=params,
        requests=len(waits),
        p95_wait_s=p95_wait,
        mean_wait_s=(sum(waits) / len(waits)) if waits else 0.0,
        max_wait_s=max(waits, default=0.0),
        worker_seconds=worker_seconds,
        peak_workers=sum(pl.peak for pl in pools.values()),
        cost=cost,
    )


def calibrate_b(trace: Trace, kind: DaemonKind) -> float | None:
    """Initial ``b`` for ``kind``: the (low) median service time over the target utilisation."""
    services = sorted(r.service_s for r in trace.requests if r.kind == kind)
    if not services:
        return None
    return services[(len(services) - 1) // 2] / TARGET_UTILISATION[kind]


# --------------------------------------------------------------------------------------------
# Grid search
# --------------------------------------------------------------------------------------------


def candidates(base: AutoscaleParams, grid: Mapping[str, Sequence[float]]) -> list[AutoscaleParams]:
    unknown = set(grid) - set(TUNED_FIELDS)
    if unknown:
        raise ValueError(f"grid has untuned fields: {sorted(unknown)}")
    axes = [tuple(grid.get(f, (getattr(base, f),))) for f in TUNED_FIELDS]
    return [replace(base, **dict(zip(TUNED_FIELDS, combo, strict=True))) for combo in itertools.product(*axes)]


def _key(params: AutoscaleParams) -> tuple[float, ...]:
    return tuple(getattr(params, f) for f in TUNED_FIELDS)


def tune(trace: Trace, kind: DaemonKind, grid: Mapping[str, Sequence[float]] | None = None) -> TuneResult:
    """Grid-search ``TUNED_FIELDS`` for ``kind``; ties go to the fewest changed constants, then the
    smallest key."""
    base = base_params(trace, kind)
    grid = DEFAULT_GRID[kind] if grid is None else grid
    incumbent_key = _key(replace(base, **{f: getattr(DEFAULT_PARAMS[kind], f) for f in TUNED_FIELDS}))
    results = [simulate(trace, kind, p) for p in candidates(base, grid)]
    by_key = {_key(r.params): r for r in results}
    incumbent = by_key.get(incumbent_key) or simulate(
        trace, kind, replace(base, **dict(zip(TUNED_FIELDS, incumbent_key, strict=True)))
    )
    ranking = sorted(
        results,
        key=lambda r: (
            round(r.cost / _TIE_EPS),
            sum(x != y for x, y in zip(_key(r.params), incumbent_key, strict=True)),
            _key(r.params),
        ),
    )
    return TuneResult(kind=kind, best=ranking[0], incumbent=incumbent, evaluated=len(results), ranking=ranking)


# --------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------


def _summary(r: SimResult) -> dict[str, object]:
    return {
        "params": r.tuned(),
        "cost": round(r.cost, 6),
        "p95_wait_s": round(r.p95_wait_s, 6),
        "mean_wait_s": round(r.mean_wait_s, 6),
        "max_wait_s": round(r.max_wait_s, 6),
        "worker_seconds": round(r.worker_seconds, 3),
        "peak_workers": r.peak_workers,
        "requests": r.requests,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("trace", type=Path, help="devd trace JSONL")
    ap.add_argument("--kind", choices=DAEMON_KINDS, action="append", help="kind(s) to tune (default: all present)")
    ap.add_argument("--grid", type=Path, help="JSON {kind: {field: [values]}} replacing the default grid")
    ap.add_argument("--top", type=int, default=3, help="also list this many best candidates")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--check", action="store_true", help="exit 1 unless the best equals the trace's meta.chosen")
    args = ap.parse_args(argv)

    trace = load_trace(args.trace)
    grids: Mapping[str, Mapping[str, Sequence[float]]] = DEFAULT_GRID
    if args.grid:
        grids = {**DEFAULT_GRID, **json.loads(args.grid.read_text(encoding="utf-8"))}
    kinds = tuple(args.kind) if args.kind else trace.kinds()

    report: dict[str, object] = {}
    failures: list[str] = []
    for kind in kinds:
        res = tune(trace, kind, grids.get(kind))
        calibrated = calibrate_b(trace, kind)
        entry = {
            "evaluated": res.evaluated,
            "calibrated_b": None if calibrated is None else round(calibrated, 6),
            "best": _summary(res.best),
            "incumbent": _summary(res.incumbent),
            "top": [_summary(r) for r in res.ranking[: max(0, args.top)]],
        }
        expected = trace.chosen(kind)
        if expected is not None:
            entry["chosen"] = expected
            entry["matches_chosen"] = res.best.tuned() == expected
            if args.check and not entry["matches_chosen"]:
                failures.append(kind)
        elif args.check:
            failures.append(kind)
        report[kind] = entry

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for kind, entry in report.items():
            assert isinstance(entry, dict)
            best, inc = entry["best"], entry["incumbent"]
            print(f"[{kind}] {entry['evaluated']} candidates, calibrated b={entry['calibrated_b']}")
            print(
                f"  best      {best['params']}  cost={best['cost']}  p95={best['p95_wait_s']}s  "
                f"worker_s={best['worker_seconds']}"
            )
            print(
                f"  incumbent {inc['params']}  cost={inc['cost']}  p95={inc['p95_wait_s']}s  "
                f"worker_s={inc['worker_seconds']}"
            )
            if "chosen" in entry:
                print(f"  chosen    {entry['chosen']}  match={entry['matches_chosen']}")
    if failures:
        print(f"check failed for: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
