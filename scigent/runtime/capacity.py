"""Capacity manager: system probe, cost model, deterministic caps, process admission.

One runtime object (not frozen config) that every Claude Code CLI spawn path consults:

* :func:`probe_system` — RAM total/available, swap, cores, platform, free disk (psutil, with
  ``GlobalMemoryStatusEx`` / ``/proc/meminfo`` / ``sysctl`` fallbacks when psutil is missing).
* :class:`CostModel` — planning constants in MB of private memory per process kind.
* :func:`compute_caps` — the deterministic cap algorithm (pure; recomputed every 60 s by the
  manager, with 2-recompute hysteresis).
* :class:`WeightedProcessSemaphore` — one global weighted semaphore, ``capacity = cli_budget``.
  Strict FIFO (a large request at the head is never starved by small ones behind it); under red
  memory pressure it stops granting and requests QUEUE — there is no fallback to another path.
* :class:`AimdLimiter` — halves the children-per-fan-out factor on an API 429/overloaded signal,
  pauses new child dispatch for 30 s, and adds ``1/N`` back every quiet 60 s.
* :class:`CapacityManager` — ties the above together with the 5 s pressure loop and gauges.

Kill switch: ``ScigentConfig.capacity_manager`` (``SCIGENT_CAPACITY_MANAGER``, default off). Off =
static caps (live 4, fan-out processes 1, children 4) and a :class:`NullProcessSemaphore` that
never blocks, so existing behaviour is unchanged. Operator overrides on ``ScigentConfig`` win in
both modes.

RAM governor (throttling plan layer A): setting ``SCIGENT_FANOUT_POLICY`` (``high|custom|none``)
turns the manager on and replaces the profile appetite with the policy budget
(:mod:`scigent.runtime.ram_governor`): measured per-kind costs, ``ours + avail − reserve``, the
NO_FANOUT depth-first tree gate, and park-instead-of-kill under sustained red (a hard kill stays the
fallback below 256 MB available). With no policy, behaviour is the profile behaviour above.

This module must not import the kernel, gateway or providers: the provider layer imports it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import platform
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from scigent.runtime import ram_governor as rg

if TYPE_CHECKING:
    from scigent.config import ScigentConfig

logger = logging.getLogger(__name__)

Profile = Literal["desktop", "server"]
PressureState = Literal["green", "yellow", "red"]

_MB = 1024 * 1024

#: Cap recompute period and pressure sampling period (§4.3 / §4.4).
RECOMPUTE_INTERVAL_S = 60.0
PRESSURE_INTERVAL_S = 5.0
#: Consecutive differing recomputes / consecutive pressure samples needed before a change applies.
CAP_HYSTERESIS_RECOMPUTES = 2
PRESSURE_HYSTERESIS_SAMPLES = 2
#: Seconds of continuous red before the sustained-red listeners fire (kill the newest B), and the
#: period at which they fire again while red persists.
SUSTAINED_RED_S = 30.0
#: Policy mode: below the hard floor a park is issued at once; if the floor persists this long after
#: it (or no park is possible), the hard-kill fallback (the sustained-red listeners) fires, and again
#: every period while the floor persists.
PARK_GRACE_S = 15.0

#: Static caps used when the capacity manager is off.
STATIC_MAX_LIVE_SESSIONS = 4
STATIC_MAX_FANOUT_PROCESSES = 1
STATIC_MAX_CHILDREN_PER_FANOUT = 4

#: Per-profile constants: N_target, reserve floor MB, reserve fraction, appetite fraction, idle TTL.
_PROFILE_N_TARGET: dict[str, int] = {"desktop": 8, "server": 12}
_PROFILE_RESERVE_FLOOR_MB: dict[str, float] = {"desktop": 2048.0, "server": 1024.0}
_PROFILE_RESERVE_FRAC: dict[str, float] = {"desktop": 0.20, "server": 0.10}
_PROFILE_APPETITE_FRAC: dict[str, float] = {"desktop": 0.40, "server": 0.75}
_PROFILE_IDLE_TTL_S: dict[str, int] = {"desktop": 900, "server": 1800}
#: Share of the CLI budget the fan-out processes may plan for, and the small-machine fallback share.
FANOUT_SHARE = 0.35
SMALL_MACHINE_SHARE = 0.5


# ---------- probe ----------


@dataclass(frozen=True)
class SystemSample:
    """One system probe. Memory in MB (MiB)."""

    total_mb: float
    avail_mb: float
    cores_logical: int
    cores_physical: int | None = None
    platform: str = ""
    swap_total_mb: float = 0.0
    swap_used_mb: float = 0.0
    disk_free_mb: dict[str, float] = field(default_factory=dict)
    source: str = "psutil"


def _platform_tag() -> str:
    return f"{sys.platform}-{platform.machine().lower() or 'unknown'}"


def _disk_free(paths: Iterable[Path | str], disk_usage: Callable[[str], object] | None) -> dict[str, float]:
    import shutil

    usage = disk_usage or shutil.disk_usage
    out: dict[str, float] = {}
    for p in paths:
        try:
            out[str(p)] = usage(str(p)).free / _MB  # type: ignore[attr-defined]
        except OSError:
            continue
    return out


def _fallback_memory() -> tuple[float, float, str]:
    """(total_mb, avail_mb, source) without psutil."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
            raise OSError("GlobalMemoryStatusEx failed")
        return stat.ullTotalPhys / _MB, stat.ullAvailPhys / _MB, "GlobalMemoryStatusEx"
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        values: dict[str, float] = {}
        for line in meminfo.read_text().splitlines():
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts:
                values[key] = float(parts[0]) / 1024.0  # kB -> MB
        total = values["MemTotal"]
        avail = values.get("MemAvailable", values.get("MemFree", 0.0))
        return total, avail, "/proc/meminfo"
    if sys.platform == "darwin":
        total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=True).stdout)
        page = int(subprocess.run(["sysctl", "-n", "hw.pagesize"], capture_output=True, text=True, check=True).stdout)
        vm = subprocess.run(["vm_stat"], capture_output=True, text=True, check=True).stdout
        pages = 0
        for line in vm.splitlines():
            if line.startswith(("Pages free", "Pages inactive", "Pages speculative")):
                pages += int(line.split(":")[1].strip().rstrip("."))
        return total / _MB, pages * page / _MB, "sysctl"
    raise OSError(f"no memory probe for platform {sys.platform}")


def probe_system(disk_paths: Iterable[Path | str] = ()) -> SystemSample:
    """Probe the host. Uses psutil when importable, else the OS fallbacks above."""
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError:
        psutil = None  # type: ignore[assignment]
    if psutil is not None:
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        return SystemSample(
            total_mb=vm.total / _MB,
            avail_mb=vm.available / _MB,
            cores_logical=psutil.cpu_count(logical=True) or os.cpu_count() or 1,
            cores_physical=psutil.cpu_count(logical=False),
            platform=_platform_tag(),
            swap_total_mb=sw.total / _MB,
            swap_used_mb=sw.used / _MB,
            disk_free_mb=_disk_free(disk_paths, psutil.disk_usage),
            source="psutil",
        )
    total, avail, source = _fallback_memory()
    return SystemSample(
        total_mb=total,
        avail_mb=avail,
        cores_logical=os.cpu_count() or 1,
        platform=_platform_tag(),
        disk_free_mb=_disk_free(disk_paths, None),
        source=source,
    )


def measure_core_rss_mb() -> float | None:
    """RSS of this scigent process (calibrates the ``core`` constant); None without psutil."""
    try:
        import psutil  # type: ignore[import-untyped]

        return psutil.Process().memory_info().rss / _MB
    except Exception:  # noqa: BLE001 — telemetry only
        return None


# ---------- cost model ----------


@dataclass(frozen=True)
class CostModel:
    """Planning constants, MB private (§4.2). ``b`` and ``core``/``pg`` are assumptions to calibrate."""

    h_idle: float = 300.0  # hermetic idle CLI
    h_hw: float = 420.0  # budget per live host (plateau before recycle)
    b_a: float = 300.0  # B_base(j) = a + b·j
    b_b: float = 30.0  # per MB of inherited JSONL
    c_first: float = 70.0  # first in-process subagent
    c_each: float = 25.0  # each further subagent
    peak: float = 1.2  # GC high-water multiplier
    core: float = 600.0  # scigent core process
    pg: float = 250.0  # bundled Postgres
    planning_j_mb: float = 1.0  # caps are planned for fork mode with j = 1 MB
    bash_shell: float = 40.0  # one persistent code-dev shell (devd bash pool) with its process tree

    def b_base(self, j_mb: float = 0.0) -> float:
        return self.b_a + self.b_b * j_mb

    def fanout_mb(self, n: int, j_mb: float | None = None) -> float:
        """``B(N, j) = (B_base(j) + C_first + (N−1)·C_each) · peak``; ``j=None`` = planning j."""
        j = self.planning_j_mb if j_mb is None else j_mb
        return (self.b_base(j) + self.c_first + (max(1, n) - 1) * self.c_each) * self.peak

    @property
    def ephemeral_mb(self) -> float:
        """``E = H_idle · peak``: one-shot, text-only, legacy child turn, single delegate."""
        return self.h_idle * self.peak


# ---------- caps ----------


@dataclass(frozen=True)
class Caps:
    """Derived caps. Memory figures in MB; ``static`` = capacity manager off."""

    profile: str
    static: bool
    total_mb: float
    avail_mb: float
    cores: int
    reserve_mb: float
    cli_budget_mb: float
    share_mb: float
    small_machine: bool
    max_children_per_fanout: int
    max_fanout_processes: int
    max_live_sessions: int
    max_concurrent_connects: int
    semaphore_capacity_mb: int
    db_pool_size: int | None
    session_idle_ttl_s: int
    #: Fan-out policy the caps were planned under (``high|custom|none``); None = profile caps.
    policy: str | None = None


#: Caps fields gated by recompute hysteresis (the rest are informational and always refreshed).
_HYSTERESIS_FIELDS = (
    "max_children_per_fanout",
    "max_fanout_processes",
    "max_live_sessions",
    "max_concurrent_connects",
    "semaphore_capacity_mb",
    "db_pool_size",
)


@dataclass(frozen=True)
class CapOverrides:
    """Operator overrides (``None`` = derive). Mirrors the ``ScigentConfig`` fields."""

    max_live_sessions: int | None = None
    max_fanout_processes: int | None = None
    max_children_per_fanout: int | None = None
    cli_memory_budget_mb: int | None = None
    memory_reserve_mb: int | None = None
    capacity_appetite_pct: int | None = None
    session_idle_ttl_s: int | None = None

    @classmethod
    def from_config(cls, cfg: ScigentConfig) -> CapOverrides:
        return cls(
            max_live_sessions=cfg.max_live_sessions,
            max_fanout_processes=cfg.max_fanout_processes,
            max_children_per_fanout=cfg.max_children_per_fanout,
            cli_memory_budget_mb=cfg.cli_memory_budget_mb,
            memory_reserve_mb=cfg.memory_reserve_mb,
            capacity_appetite_pct=cfg.capacity_appetite_pct,
            session_idle_ttl_s=cfg.session_idle_ttl_s,
        )


def resolve_profile(configured: str) -> Profile:
    """``auto`` → ``desktop`` (the conservative appetite) unless the operator says ``server``."""
    return "server" if configured == "server" else "desktop"


def reserve_mb_for(total_mb: float, profile: str, overrides: CapOverrides | None = None) -> float:
    if overrides is not None and overrides.memory_reserve_mb is not None:
        return float(overrides.memory_reserve_mb)
    return max(_PROFILE_RESERVE_FLOOR_MB[profile], _PROFILE_RESERVE_FRAC[profile] * total_mb)


def compute_caps(
    *,
    total_mb: float,
    avail_mb: float,
    cores: int,
    profile: str,
    cost: CostModel | None = None,
    overrides: CapOverrides | None = None,
) -> Caps:
    """The deterministic cap algorithm (§4.3). Pure: same inputs, same caps."""
    cost = cost or CostModel()
    ov = overrides or CapOverrides()
    cores = max(1, cores)
    reserve = reserve_mb_for(total_mb, profile, ov)
    frac = (ov.capacity_appetite_pct / 100.0) if ov.capacity_appetite_pct is not None else _PROFILE_APPETITE_FRAC[profile]
    if ov.cli_memory_budget_mb is not None:
        cli_budget = float(ov.cli_memory_budget_mb)
    else:
        cli_budget = max(0.0, min(frac * total_mb, avail_mb - reserve) - cost.core - cost.pg)
    share = FANOUT_SHARE * cli_budget
    n_target = _PROFILE_N_TARGET[profile]

    def b(n: int) -> float:
        return cost.fanout_mb(n)

    small = False
    if ov.max_children_per_fanout is not None:
        n = ov.max_children_per_fanout
        small = b(n) > share
    else:
        n = n_target  # API-bound; deliberately not tied to cores
        while n > 2 and b(n) > share:
            n -= 1
        if b(n) > share:
            small = True
            fitting = [k for k in range(2, n_target + 1) if b(k) <= SMALL_MACHINE_SHARE * cli_budget]
            n = max(fitting) if fitting else 2
    if ov.max_fanout_processes is not None:
        f = ov.max_fanout_processes
    elif small:
        f = 1
    else:
        f = max(1, min(math.floor(share / b(n)), max(1, cores // 2)))
    if ov.max_live_sessions is not None:
        live = ov.max_live_sessions
    else:
        live = max(1, min(4 * cores, math.floor((cli_budget - f * b(n)) / cost.h_hw)))
    idle_ttl = ov.session_idle_ttl_s if ov.session_idle_ttl_s is not None else _PROFILE_IDLE_TTL_S[profile]
    return Caps(
        profile=profile,
        static=False,
        total_mb=total_mb,
        avail_mb=avail_mb,
        cores=cores,
        reserve_mb=reserve,
        cli_budget_mb=cli_budget,
        share_mb=share,
        small_machine=small,
        max_children_per_fanout=n,
        max_fanout_processes=f,
        max_live_sessions=live,
        max_concurrent_connects=max(2, cores // 2),
        semaphore_capacity_mb=math.floor(cli_budget),
        db_pool_size=min(20, 5 + live + 2 * f),
        session_idle_ttl_s=idle_ttl,
    )


def static_caps(
    *, total_mb: float, avail_mb: float, cores: int, profile: str, overrides: CapOverrides | None = None
) -> Caps:
    """Caps with the capacity manager OFF: today's fixed numbers (operator overrides still win).

    ``db_pool_size=None`` means "leave the existing pool sizing alone"; the semaphore is disabled.
    """
    ov = overrides or CapOverrides()
    cores = max(1, cores)
    idle_ttl = ov.session_idle_ttl_s if ov.session_idle_ttl_s is not None else _PROFILE_IDLE_TTL_S[profile]
    return Caps(
        profile=profile,
        static=True,
        total_mb=total_mb,
        avail_mb=avail_mb,
        cores=cores,
        reserve_mb=reserve_mb_for(total_mb, profile, ov),
        cli_budget_mb=0.0,
        share_mb=0.0,
        small_machine=False,
        max_children_per_fanout=ov.max_children_per_fanout or STATIC_MAX_CHILDREN_PER_FANOUT,
        max_fanout_processes=ov.max_fanout_processes or STATIC_MAX_FANOUT_PROCESSES,
        max_live_sessions=ov.max_live_sessions or STATIC_MAX_LIVE_SESSIONS,
        max_concurrent_connects=max(2, cores // 2),
        semaphore_capacity_mb=0,
        db_pool_size=None,
        session_idle_ttl_s=idle_ttl,
    )


def classify_pressure(avail_mb: float, reserve_mb: float) -> PressureState:
    """green: avail > 1.5·reserve; red: avail ≤ reserve; yellow in between (§4.4)."""
    if avail_mb <= reserve_mb:
        return "red"
    if avail_mb > 1.5 * reserve_mb:
        return "green"
    return "yellow"


# ---------- global weighted process semaphore ----------


class CapacityTimeout(Exception):
    """A semaphore wait passed its deadline. ``code`` is the stable refusal code for the caller:
    ``fanout_capacity_full`` for fan-outs, ``capacity_busy`` (retriable) for everything else."""

    def __init__(self, *, kind: str, weight_mb: float, waited_s: float) -> None:
        self.kind = kind
        self.weight_mb = weight_mb
        self.waited_s = waited_s
        self.code = "fanout_capacity_full" if kind == "fanout" else "capacity_busy"
        super().__init__(f"{self.code}: no capacity for {kind} ({weight_mb:.0f} MB) after {waited_s:.1f}s")


class ProcessPermit:
    """A held slice of the process budget; release it when the process exits. Idempotent."""

    __slots__ = ("weight_mb", "kind", "label", "_sem", "_released")

    def __init__(self, sem: ProcessSemaphore, weight_mb: float, kind: str, label: str) -> None:
        self._sem = sem
        self.weight_mb = weight_mb
        self.kind = kind
        self.label = label
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        self._sem.release(self)

    def __enter__(self) -> ProcessPermit:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    def __repr__(self) -> str:
        return f"ProcessPermit({self.kind!r}, {self.weight_mb:.0f}MB, {self.label!r}, released={self._released})"


@runtime_checkable
class ProcessSemaphore(Protocol):
    """What every CLI spawn path calls before spawning and after the process exits.

    ``kind`` ∈ {host, fanout, legacy_child, text_only, one_shot, single_delegate, local_script,
    bash_shell}; it only selects the timeout refusal code and labels gauges.
    """

    def acquire(
        self, weight_mb: float, *, kind: str = "host", label: str = "", timeout: float | None = None
    ) -> ProcessPermit: ...

    async def acquire_async(
        self, weight_mb: float, *, kind: str = "host", label: str = "", timeout: float | None = None
    ) -> ProcessPermit: ...

    def try_acquire(self, weight_mb: float, *, kind: str = "host", label: str = "") -> ProcessPermit | None: ...

    def release(self, permit: ProcessPermit) -> None: ...


class _Waiter:
    __slots__ = ("weight_mb", "kind", "label", "notify", "permit", "cancelled")

    def __init__(self, weight_mb: float, kind: str, label: str, notify: Callable[[], None]) -> None:
        self.weight_mb = weight_mb
        self.kind = kind
        self.label = label
        self.notify = notify
        self.permit: ProcessPermit | None = None
        self.cancelled = False


class WeightedProcessSemaphore:
    """Global weighted MB semaphore, thread- and asyncio-safe, strict FIFO.

    * A request is granted when it is at the head of the queue and fits (``in_use + w ≤ capacity``),
      or when nothing is held at all (so a single request larger than the whole budget still runs,
      alone, instead of deadlocking).
    * No barging: ``try_acquire`` and the fast path succeed only when nobody is queued.
    * ``set_paused(True)`` (red pressure) stops all grants; requests queue until it lifts or their
      deadline passes (:class:`CapacityTimeout`). Releases are always accepted.
    * ``set_capacity`` never revokes held permits; lowering it only stops new grants.
    """

    def __init__(
        self, capacity_mb: float, *, default_timeout_s: float = 120.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._lock = threading.Lock()
        self._capacity = float(capacity_mb)
        self._in_use = 0.0
        self._held = 0
        self._queue: deque[_Waiter] = deque()
        self._paused = False
        self._default_timeout_s = default_timeout_s
        self._clock = clock
        self.granted_total = 0
        self.timeouts_total = 0

    # -- introspection --
    @property
    def capacity_mb(self) -> float:
        return self._capacity

    @property
    def in_use_mb(self) -> float:
        return self._in_use

    @property
    def queue_length(self) -> int:
        with self._lock:
            return sum(1 for w in self._queue if not w.cancelled)

    @property
    def paused(self) -> bool:
        return self._paused

    def snapshot(self) -> dict[str, float | int | bool]:
        with self._lock:
            return {
                "capacity_mb": self._capacity,
                "in_use_mb": self._in_use,
                "held": self._held,
                "queued": sum(1 for w in self._queue if not w.cancelled),
                "paused": self._paused,
                "granted_total": self.granted_total,
                "timeouts_total": self.timeouts_total,
            }

    # -- control --
    def set_capacity(self, capacity_mb: float) -> None:
        with self._lock:
            self._capacity = float(capacity_mb)
            self._pump()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            self._pump()

    # -- core (call with the lock held) --
    def _fits(self, weight_mb: float) -> bool:
        return self._held == 0 or self._in_use + weight_mb <= self._capacity

    def _grant(self, weight_mb: float, kind: str, label: str) -> ProcessPermit:
        self._in_use += weight_mb
        self._held += 1
        self.granted_total += 1
        return ProcessPermit(self, weight_mb, kind, label)

    def _pump(self) -> None:
        while self._queue and not self._paused:
            head = self._queue[0]
            if head.cancelled:
                self._queue.popleft()
                continue
            if not self._fits(head.weight_mb):
                break
            self._queue.popleft()
            head.permit = self._grant(head.weight_mb, head.kind, head.label)
            head.notify()

    def _fast_path(self, weight_mb: float, kind: str, label: str) -> ProcessPermit | None:
        if self._paused or any(not w.cancelled for w in self._queue) or not self._fits(weight_mb):
            return None
        return self._grant(weight_mb, kind, label)

    def _abandon(self, waiter: _Waiter) -> ProcessPermit | None:
        """Withdraw a waiter (timeout/cancel). Returns its permit if the grant raced the withdrawal."""
        with self._lock:
            if waiter.permit is not None:
                return waiter.permit
            waiter.cancelled = True
            with contextlib.suppress(ValueError):
                self._queue.remove(waiter)
            self.timeouts_total += 1
            self._pump()  # a withdrawn head may have been blocking smaller requests behind it
            return None

    # -- public API --
    def try_acquire(self, weight_mb: float, *, kind: str = "host", label: str = "") -> ProcessPermit | None:
        with self._lock:
            return self._fast_path(weight_mb, kind, label)

    def acquire(
        self, weight_mb: float, *, kind: str = "host", label: str = "", timeout: float | None = None
    ) -> ProcessPermit:
        deadline_s = self._default_timeout_s if timeout is None else timeout
        event = threading.Event()
        waiter = _Waiter(weight_mb, kind, label, event.set)
        with self._lock:
            permit = self._fast_path(weight_mb, kind, label)
            if permit is not None:
                return permit
            self._queue.append(waiter)
        start = self._clock()
        event.wait(deadline_s)
        permit = self._abandon(waiter)
        if permit is not None:
            return permit
        raise CapacityTimeout(kind=kind, weight_mb=weight_mb, waited_s=self._clock() - start)

    async def acquire_async(
        self, weight_mb: float, *, kind: str = "host", label: str = "", timeout: float | None = None
    ) -> ProcessPermit:
        deadline_s = self._default_timeout_s if timeout is None else timeout
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()

        def _set() -> None:
            if not fut.done():
                fut.set_result(None)

        waiter = _Waiter(weight_mb, kind, label, lambda: loop.call_soon_threadsafe(_set))
        with self._lock:
            permit = self._fast_path(weight_mb, kind, label)
            if permit is not None:
                return permit
            self._queue.append(waiter)
        start = self._clock()
        try:
            await asyncio.wait_for(fut, deadline_s)
        except asyncio.CancelledError:
            raced = self._abandon(waiter)
            if raced is not None:
                raced.release()  # the caller is gone; give the slice straight back
            raise
        except (asyncio.TimeoutError, TimeoutError):
            pass
        permit = self._abandon(waiter)
        if permit is not None:
            return permit
        raise CapacityTimeout(kind=kind, weight_mb=weight_mb, waited_s=self._clock() - start)

    def release(self, permit: ProcessPermit) -> None:
        with self._lock:
            if permit._released:
                return
            permit._released = True
            self._in_use = max(0.0, self._in_use - permit.weight_mb)
            self._held -= 1
            self._pump()


class NullProcessSemaphore:
    """The semaphore with the capacity manager OFF: never blocks, only counts (for gauges)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_use = 0.0
        self._held = 0
        self.granted_total = 0

    capacity_mb = math.inf
    paused = False
    queue_length = 0

    @property
    def in_use_mb(self) -> float:
        return self._in_use

    def snapshot(self) -> dict[str, float | int | bool]:
        with self._lock:
            return {"capacity_mb": math.inf, "in_use_mb": self._in_use, "held": self._held, "queued": 0, "paused": False,
                    "granted_total": self.granted_total, "timeouts_total": 0}  # fmt: skip

    def set_capacity(self, capacity_mb: float) -> None:
        return None

    def set_paused(self, paused: bool) -> None:
        return None

    def try_acquire(self, weight_mb: float, *, kind: str = "host", label: str = "") -> ProcessPermit:
        with self._lock:
            self._in_use += weight_mb
            self._held += 1
            self.granted_total += 1
        return ProcessPermit(self, weight_mb, kind, label)

    def acquire(
        self, weight_mb: float, *, kind: str = "host", label: str = "", timeout: float | None = None
    ) -> ProcessPermit:
        return self.try_acquire(weight_mb, kind=kind, label=label)

    async def acquire_async(
        self, weight_mb: float, *, kind: str = "host", label: str = "", timeout: float | None = None
    ) -> ProcessPermit:
        return self.try_acquire(weight_mb, kind=kind, label=label)

    def release(self, permit: ProcessPermit) -> None:
        with self._lock:
            if permit._released:
                return
            permit._released = True
            self._in_use = max(0.0, self._in_use - permit.weight_mb)
            self._held -= 1


class WeightCapacityAdapter:
    """Weight-paired view of a :class:`ProcessSemaphore` for callers that release by weight.

    Satisfies ``scigent.model.providers.worker_process.CapacitySemaphore`` (``acquire(weight_mb)``
    / ``release(weight_mb)``, sync, caller threads). Each ``release(w)`` returns the most recent
    still-held permit of weight ``w``; an unmatched release is logged and ignored, never negative.
    ``acquire`` blocks in the FIFO queue (red pressure included) and raises
    :class:`CapacityTimeout` at the admission deadline.
    """

    def __init__(self, sem: ProcessSemaphore, *, kind: str = "host", label: str = "") -> None:
        self._sem = sem
        self._kind = kind
        self._label = label
        self._lock = threading.Lock()
        self._held: dict[float, list[ProcessPermit]] = {}

    def acquire(self, weight_mb: float) -> None:
        permit = self._sem.acquire(weight_mb, kind=self._kind, label=self._label)
        with self._lock:
            self._held.setdefault(float(weight_mb), []).append(permit)

    def release(self, weight_mb: float) -> None:
        with self._lock:
            stack = self._held.get(float(weight_mb))
            permit = stack.pop() if stack else None
        if permit is None:
            logger.warning("capacity: release(%s MB, kind=%s) with no matching acquire", weight_mb, self._kind)
            return
        permit.release()


# ---------- AIMD API limiter ----------


class AimdLimiter:
    """Global children-per-fan-out factor ``α ∈ [1/N, 1]`` (§4.4).

    On a 429/overloaded signal: ``α ← α/2`` and no new child dispatch for ``cooldown_s``. Every
    ``increase_interval_s`` without one: ``α ← min(1, α + 1/N)``. Effective children per fan-out =
    ``max(1, floor(α·N))``. Already-running children are never stopped.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        cooldown_s: float = 30.0,
        increase_interval_s: float = 60.0,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._cooldown_s = cooldown_s
        self._interval_s = increase_interval_s
        self._alpha = 1.0
        self._mark = clock()  # start of the current quiet window
        self._cooldown_until = -math.inf
        self.overloads_total = 0

    def _advance(self, now: float, n: int) -> None:
        steps = int((now - self._mark) // self._interval_s)
        if steps > 0:
            self._alpha = min(1.0, self._alpha + steps / max(1, n))
            self._mark += steps * self._interval_s

    def record_overload(self, n: int, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        with self._lock:
            self._advance(now, n)
            self._alpha = max(1.0 / max(1, n), self._alpha / 2.0)
            self._cooldown_until = now + self._cooldown_s
            self._mark = now
            self.overloads_total += 1

    def alpha(self, n: int, now: float | None = None) -> float:
        now = self._clock() if now is None else now
        with self._lock:
            self._advance(now, n)
            return max(1.0 / max(1, n), self._alpha)

    def effective_children(self, n: int, now: float | None = None) -> int:
        return max(1, math.floor(self.alpha(n, now) * n + 1e-9))

    def dispatch_allowed(self, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        with self._lock:
            return now >= self._cooldown_until


# ---------- manager ----------

PressureListener = Callable[[str, str], None]

#: Code-dev (plan 3.3): one persistent shell of a devd ``bash`` pool. Every bash scale-up is admitted
#: through the semaphore under this kind (:meth:`CapacityManager.admit_bash_shell`, never blocking: a
#: refused scale-up just keeps the current shells), and red pressure retires idle shells
#: (:meth:`CapacityManager.add_devd_pressure_listener`).
KIND_BASH_SHELL = "bash_shell"
SustainedRedListener = Callable[[], None]
ParkListener = Callable[[rg.ParkRequest], None]
ProcessSource = Callable[[], Iterable[rg.ProcessRecord]]


class ChildAdmission:
    """A delegated node's admission: its tree slot (NO_FANOUT order, park bookkeeping) plus its
    memory permit. Release when the node's process stops (also after a park). Idempotent."""

    __slots__ = ("node_id", "slot", "permit")

    def __init__(self, node_id: str, slot: rg.TreeSlot, permit: ProcessPermit | None) -> None:
        self.node_id = node_id
        self.slot = slot
        self.permit = permit

    def release(self) -> None:
        if self.permit is not None:
            self.permit.release()
        self.slot.release()

    def __enter__(self) -> ChildAdmission:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class CapacityManager:
    """Process-wide capacity state. Construct via :func:`get_capacity_manager` in production.

    Everything time- or system-dependent is injectable (``probe``, ``clock``) so tests can drive
    exact sequences. ``start()`` runs the background loop (pressure every 5 s, caps every 60 s);
    callers may also drive :meth:`sample_pressure` / :meth:`recompute` directly.
    """

    def __init__(
        self,
        cfg: ScigentConfig,
        *,
        probe: Callable[[], SystemSample] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cost: CostModel | None = None,
        owned_sampler: Callable[[list[rg.ProcessRecord]], rg.OwnedSnapshot] | None = None,
    ) -> None:
        self.enabled = bool(cfg.capacity_manager)
        # RAM governor: the policy applies only while the manager is on (its kill switch wins).
        policy = rg.parse_fanout_policy(getattr(cfg, "fanout_policy", None))
        self.policy: rg.FanoutPolicy | None = policy if self.enabled else None
        reserve_gb = float(getattr(cfg, "fanout_reserve_gb", rg.DEFAULT_RESERVE_GB))
        self.policy_reserve_mb: float | None = (
            rg.policy_reserve_mb(self.policy, reserve_gb) if self.policy is not None else None
        )
        self.costs = rg.CostTracker()
        self.tree = rg.DelegationTree(sequential=self.policy == "none", clock=clock)
        self._owned_sampler = owned_sampler or (lambda records: rg.measure_owned(records))
        self._process_sources: list[ProcessSource] = []
        self.owned: rg.OwnedSnapshot | None = None
        self._park_listeners: list[ParkListener] = []
        self._floor_n = 0
        self._floor_parked_at: float | None = None
        self._floor_killed_at: float | None = None
        self.parks_total = 0
        self.hard_kills_total = 0
        self.profile: Profile = resolve_profile(cfg.capacity_profile)
        self.cost = cost or CostModel()
        self.overrides = CapOverrides.from_config(cfg)
        self.admission_wait_s = float(cfg.capacity_admission_wait_s)
        disk_paths = (cfg.scigent_home, cfg.artifacts_root, cfg.claude_worker_config_dir)
        self._probe = probe or (lambda: probe_system(disk_paths))
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, int] = {}  # field -> consecutive differing recomputes
        self._pressure: PressureState = "green"
        self._pressure_candidate: PressureState | None = None
        self._pressure_candidate_n = 0
        self._red_since: float | None = None
        self._last_sustained_fire: float | None = None
        self._pressure_listeners: list[PressureListener] = []
        self._sustained_red_listeners: list[SustainedRedListener] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_sample: SystemSample | None = None
        self.core_rss_mb: float | None = None
        self.recomputes = 0
        self.aimd = AimdLimiter(clock=clock)
        self.semaphore: WeightedProcessSemaphore | NullProcessSemaphore
        if self.policy is not None:
            self.refresh_costs()
        sample = self._probe()
        self.last_sample = sample
        self.caps = self._derive(sample)
        if self.enabled:
            self.semaphore = WeightedProcessSemaphore(
                self.caps.semaphore_capacity_mb, default_timeout_s=self.admission_wait_s, clock=clock
            )
            self._pressure = classify_pressure(sample.avail_mb, self.caps.reserve_mb)
            self.semaphore.set_paused(self._pressure == "red")
            if self._pressure == "red":
                self._red_since = clock()
        else:
            self.semaphore = NullProcessSemaphore()

    # -- caps --
    def _derive(self, sample: SystemSample) -> Caps:
        if not self.enabled:
            return static_caps(
                total_mb=sample.total_mb,
                avail_mb=sample.avail_mb,
                cores=sample.cores_logical,
                profile=self.profile,
                overrides=self.overrides,
            )
        if self.policy is not None and self.policy_reserve_mb is not None:
            return rg.compute_policy_caps(
                policy=self.policy,
                reserve_mb=self.policy_reserve_mb,
                total_mb=sample.total_mb,
                avail_mb=sample.avail_mb,
                cores=sample.cores_logical,
                cli_mb=self.owned.cli_mb if self.owned is not None else 0.0,
                costs=self.costs.snapshot(),
                profile=self.profile,
                overrides=self.overrides,
            )
        return compute_caps(
            total_mb=sample.total_mb,
            avail_mb=sample.avail_mb,
            cores=sample.cores_logical,
            profile=self.profile,
            cost=self.cost,
            overrides=self.overrides,
        )

    def recompute(self, sample: SystemSample | None = None) -> Caps:
        """Recompute caps from a fresh sample; a changed cap applies only after it differs on
        ``CAP_HYSTERESIS_RECOMPUTES`` consecutive recomputes (then the latest value applies)."""
        sample = sample or self._probe()
        candidate = self._derive(sample)
        with self._lock:
            self.last_sample = sample
            self.recomputes += 1
            applied: dict[str, object] = {}
            for name in _HYSTERESIS_FIELDS:
                cur, new = getattr(self.caps, name), getattr(candidate, name)
                if new == cur:
                    self._pending.pop(name, None)
                    applied[name] = cur
                    continue
                count = self._pending.get(name, 0) + 1
                if count >= CAP_HYSTERESIS_RECOMPUTES:
                    self._pending.pop(name, None)
                    applied[name] = new
                    logger.info("capacity: %s %s -> %s", name, cur, new)
                else:
                    self._pending[name] = count
                    applied[name] = cur
            self.caps = replace(candidate, **applied)
            capacity = self.caps.semaphore_capacity_mb
        self.semaphore.set_capacity(capacity)
        return self.caps

    # -- pressure --
    @property
    def pressure(self) -> PressureState:
        return self._pressure

    def add_pressure_listener(self, fn: PressureListener) -> None:
        """``fn(old, new)`` on every applied pressure-state change (evict/recycle idle hosts, etc.)."""
        self._pressure_listeners.append(fn)

    def add_sustained_red_listener(self, fn: SustainedRedListener) -> None:
        """``fn()`` once red has lasted ``SUSTAINED_RED_S``, then again every ``SUSTAINED_RED_S``
        while it persists (the fan-out supervisor kills the newest B: ``fanout_memory_pressure``).

        Under a fan-out policy these are the hard-kill FALLBACK: sustained red parks instead
        (:meth:`add_park_listener`); they fire only when nothing can be parked, or when available
        memory stays below the 256 MB hard floor ``PARK_GRACE_S`` after a park."""
        self._sustained_red_listeners.append(fn)

    def sample_pressure(self, sample: SystemSample | None = None) -> PressureState:
        """Classify a sample; the state changes after ``PRESSURE_HYSTERESIS_SAMPLES`` consecutive
        samples agree on the new class. Red pauses the semaphore (requests queue, never reroute)."""
        if not self.enabled:
            return self._pressure
        sample = sample or self._probe()
        now = self._clock()
        cls = classify_pressure(sample.avail_mb, self.caps.reserve_mb)
        changed: tuple[str, str] | None = None
        fire_red = False
        with self._lock:
            self.last_sample = sample
            if cls == self._pressure:
                self._pressure_candidate, self._pressure_candidate_n = None, 0
            elif cls == self._pressure_candidate:
                self._pressure_candidate_n += 1
            else:
                self._pressure_candidate, self._pressure_candidate_n = cls, 1
            if self._pressure_candidate is not None and self._pressure_candidate_n >= PRESSURE_HYSTERESIS_SAMPLES:
                changed = (self._pressure, cls)
                self._pressure = cls
                self._pressure_candidate, self._pressure_candidate_n = None, 0
                self._red_since = now if cls == "red" else None
                self._last_sustained_fire = None
            if self._pressure == "red" and self._red_since is not None:
                since = self._last_sustained_fire if self._last_sustained_fire is not None else self._red_since
                if now - since >= SUSTAINED_RED_S:
                    self._last_sustained_fire = now
                    fire_red = True
            state = self._pressure
            floor_action = self._floor_step(sample.avail_mb, now) if self.policy is not None else None
        self.semaphore.set_paused(state == "red")
        if changed is not None:
            logger.info("capacity pressure: %s -> %s (avail %.0f MB)", changed[0], changed[1], sample.avail_mb)
            for fn in list(self._pressure_listeners):
                try:
                    fn(*changed)
                except Exception:  # noqa: BLE001 — a listener must not break the loop
                    logger.exception("capacity pressure listener failed")
        if floor_action == "park":
            if not self._issue_park("hard_floor"):
                self._hard_kill()
        elif floor_action == "kill":
            self._hard_kill()
        elif fire_red:
            # Policy mode: sustained red parks (resumable) instead of killing; the kill listeners
            # run only when nothing can be parked. Profile mode: today's kill-newest-B listeners.
            if self.policy is None or not self._issue_park("sustained_red"):
                self._fire_sustained_red()
        return state

    def _fire_sustained_red(self) -> None:
        for red_fn in list(self._sustained_red_listeners):
            try:
                red_fn()
            except Exception:  # noqa: BLE001
                logger.exception("capacity sustained-red listener failed")

    def _hard_kill(self) -> None:
        self.hard_kills_total += 1
        logger.warning("capacity: below the %.0f MB hard floor; hard-kill fallback", rg.HARD_FLOOR_MB)
        self._fire_sustained_red()

    def _floor_step(self, avail_mb: float, now: float) -> str | None:
        """Hard-floor episode bookkeeping (lock held). Returns ``park``, ``kill`` or None."""
        if avail_mb >= rg.HARD_FLOOR_MB:
            self._floor_n = 0
            self._floor_parked_at = self._floor_killed_at = None
            return None
        self._floor_n += 1
        if self._floor_n < PRESSURE_HYSTERESIS_SAMPLES:
            return None
        if self._floor_parked_at is None:
            self._floor_parked_at = now
            return "park"
        last = self._floor_killed_at if self._floor_killed_at is not None else self._floor_parked_at
        if now - last >= PARK_GRACE_S:
            self._floor_killed_at = now
            return "kill"
        return None

    # -- park (layer A uses the shared park path; nothing auto-resumes) --
    def add_park_listener(self, fn: ParkListener) -> None:
        """``fn(ParkRequest)``: park these nodes in order, children before parents (checkpoint →
        park → stop, status ``paused_memory``). The parker releases each node's
        :class:`ChildAdmission` once its process has stopped; resume re-admits."""
        self._park_listeners.append(fn)

    def _issue_park(self, trigger: str) -> bool:
        """Park the deterministic victim (:meth:`DelegationTree.park_victim`). False when no park
        listener is registered or nothing is parkable (the caller falls back to the kill path)."""
        if not self._park_listeners:
            return False
        request = self.tree.park_victim(trigger)
        if request is None or not request.node_ids:
            return False
        self.tree.mark_parked(request.node_ids)
        self.parks_total += 1
        logger.warning("capacity: memory park (%s) of %s, bottom-up %s", trigger, request.root_id, request.node_ids)
        delivered = False
        for fn in list(self._park_listeners):
            try:
                fn(request)
                delivered = True
            except Exception:  # noqa: BLE001
                logger.exception("capacity park listener failed")
        return delivered

    # -- measured costs --
    def add_process_source(self, fn: ProcessSource) -> None:
        """``fn()`` → the CLI processes a spawn path owns right now (:class:`ProcessRecord`); their
        measured private memory feeds the per-kind EWMAs and ``ours_cli`` in the policy budget."""
        self._process_sources.append(fn)

    def refresh_costs(self) -> rg.OwnedSnapshot:
        """Sample owned processes and fold them into the cost EWMAs. Never raises."""
        records: list[rg.ProcessRecord] = []
        for src in list(self._process_sources):
            try:
                records.extend(src())
            except Exception:  # noqa: BLE001 — a source must not break the loop
                logger.exception("capacity process source failed")
        try:
            snap = self._owned_sampler(records)
        except Exception:  # noqa: BLE001
            logger.exception("capacity owned-memory sample failed")
            return self.owned or rg.OwnedSnapshot()
        self.costs.observe(snap.observations)
        self.owned = snap
        return snap

    # -- tree admission --
    def admit_child(
        self,
        node_id: str,
        parent_id: str | None = None,
        *,
        kind: str = "fanout",
        weight_mb: float | None = None,
        timeout: float | None = None,
    ) -> ChildAdmission:
        """Admit one delegated node (any depth): the tree slot first (NO_FANOUT waits for its turn
        depth-first), then its memory permit (``weight_mb`` default: its kind's measured charge).
        Raises :class:`ram_governor.TreeAdmissionTimeout` / :class:`CapacityTimeout`; on a permit
        timeout the slot is given back."""
        start = self._clock()
        slot = self.tree.admit(node_id, parent_id, timeout=timeout)
        weight = self.weight_for(kind) if weight_mb is None else weight_mb
        remaining = None if timeout is None else max(0.0, timeout - (self._clock() - start))
        try:
            permit = self.semaphore.acquire(weight, kind=kind, label=node_id, timeout=remaining)
        except BaseException:
            slot.release()
            raise
        return ChildAdmission(node_id, slot, permit)

    def weight_for(self, kind: str) -> float:
        """Admission weight for a semaphore ``kind`` (measured under a policy, constants otherwise)."""
        if kind == "fanout":
            return self.fanout_weight_mb(self.caps.max_children_per_fanout)
        if kind in ("single_delegate", rg.KIND_CHILD):
            return self.in_host_subagent_weight_mb(first=False)
        if kind == "host":
            return self.host_weight_mb()
        if kind == rg.KIND_LOCAL_SCRIPT and self.policy is not None:
            return self.costs.snapshot().charge(rg.KIND_LOCAL_SCRIPT)
        if kind == KIND_BASH_SHELL:
            return self.bash_shell_weight_mb()
        return self.ephemeral_weight_mb()

    def bash_shell_weight_mb(self) -> float:
        """One devd shell: its measured EWMA when the RAM governor tracks the kind, else the planning
        constant (with the policy's admission safety, or the GC peak multiplier without a policy)."""
        if self.policy is not None:
            costs = self.costs.snapshot()
            if KIND_BASH_SHELL in costs.ewma_mb:
                return costs.charge(KIND_BASH_SHELL)
            return self.cost.bash_shell * costs.safety
        return self.cost.bash_shell * self.cost.peak

    def admit_bash_shell(self, label: str = "") -> ProcessPermit | None:
        """Admit one more devd shell now, or ``None`` (never blocks: the autoscaler retries next tick).
        Release the permit when the shell exits or is retired."""
        return self.semaphore.try_acquire(self.weight_for(KIND_BASH_SHELL), kind=KIND_BASH_SHELL, label=label)

    def add_devd_pressure_listener(self, shed_idle: Callable[[], object]) -> PressureListener:
        """Register ``shed_idle()`` (``DaemonRegistry.shed_idle``: retire idle shells, busy ones stay)
        to run whenever pressure turns red. Returns the registered listener."""

        def _on_change(_old: str, new: str) -> None:
            if new == "red":
                shed_idle()

        self.add_pressure_listener(_on_change)
        return _on_change

    # -- admission helpers --
    # Under a fan-out policy every weight is the kind's measured EWMA × ``ADMISSION_SAFETY``
    # (deterministic given the cost snapshot); otherwise the planning constants of ``CostModel``.
    def host_weight_mb(self) -> float:
        if self.policy is not None:
            return self.costs.snapshot().charge(rg.KIND_HOST)
        return self.cost.h_hw

    def fanout_weight_mb(self, n: int, j_mb: float = 0.0) -> float:
        """Actual ``B(N, j)`` at admission (fresh fan-outs pass ``j_mb=0``)."""
        if self.policy is not None:
            costs = self.costs.snapshot()
            return costs.fanout_charge(n) + self.cost.b_b * j_mb * costs.safety
        return self.cost.fanout_mb(n, j_mb)

    def ephemeral_weight_mb(self) -> float:
        if self.policy is not None:
            return self.costs.snapshot().charge(rg.KIND_HOST)
        return self.cost.ephemeral_mb

    def in_host_subagent_weight_mb(self, *, first: bool) -> float:
        """Q-11 (§4.2): one in-process background subagent inside a live host, ``C_first · peak`` for
        the host's first live one and ``C_each · peak`` for each further one (``kind="single_delegate"``)."""
        if self.policy is not None:
            return self.costs.snapshot().charge(rg.KIND_CHILD)
        return (self.cost.c_first if first else self.cost.c_each) * self.cost.peak

    def weight_semaphore(self, kind: str = "host") -> WeightCapacityAdapter:
        """The semaphore as ``acquire(weight_mb)`` / ``release(weight_mb)`` (``worker_process.CapacitySemaphore``)."""
        return WeightCapacityAdapter(self.semaphore, kind=kind)

    def admits_new_fanouts(self) -> bool:
        """Yellow and red stop admitting new fan-outs (they queue)."""
        return not self.enabled or self._pressure == "green"

    def live_session_target(self) -> int:
        """Live-host target: halved under yellow, 0 new under red (idle hosts are evicted)."""
        cap = self.caps.max_live_sessions
        if not self.enabled or self._pressure == "green":
            return cap
        return max(1, cap // 2) if self._pressure == "yellow" else 0

    def record_api_overload(self) -> None:
        """Feed a 429/overloaded signal from an A or B stream into the AIMD limiter."""
        self.aimd.record_overload(self.caps.max_children_per_fanout)

    def effective_children_per_fanout(self) -> int:
        return self.aimd.effective_children(self.caps.max_children_per_fanout)

    def child_dispatch_allowed(self) -> bool:
        return self.aimd.dispatch_allowed()

    @property
    def session_idle_ttl_s(self) -> int:
        return self.caps.session_idle_ttl_s

    # -- loop --
    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="scigent-capacity", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)

    def _run(self) -> None:
        last_recompute = self._clock()
        while not self._stop.wait(PRESSURE_INTERVAL_S):
            try:
                if self.policy is not None:
                    self.refresh_costs()
                sample = self._probe()
                self.core_rss_mb = measure_core_rss_mb()
                if self._clock() - last_recompute >= RECOMPUTE_INTERVAL_S:
                    self.recompute(sample)
                    last_recompute = self._clock()
                self.sample_pressure(sample)
            except Exception:  # noqa: BLE001 — the loop must survive a failed probe
                logger.exception("capacity loop iteration failed")

    # -- telemetry --
    def gauges(self) -> dict[str, object]:
        caps = self.caps
        return {
            "enabled": self.enabled,
            "profile": self.profile,
            "pressure": self._pressure,
            "avail_mb": round(self.last_sample.avail_mb) if self.last_sample else None,
            "total_mb": round(caps.total_mb),
            "reserve_mb": round(caps.reserve_mb),
            "cli_budget_mb": round(caps.cli_budget_mb),
            "max_live_sessions": caps.max_live_sessions,
            "max_fanout_processes": caps.max_fanout_processes,
            "max_children_per_fanout": caps.max_children_per_fanout,
            "effective_children_per_fanout": self.effective_children_per_fanout(),
            "alpha": round(self.aimd.alpha(caps.max_children_per_fanout), 4),
            "semaphore": self.semaphore.snapshot(),
            "core_rss_mb": round(self.core_rss_mb) if self.core_rss_mb is not None else None,
            "recomputes": self.recomputes,
            "policy": self.policy,
            "ours_mb": round(self.owned.ours_mb) if self.owned is not None else None,
            "ours_cli_mb": round(self.owned.cli_mb) if self.owned is not None else None,
            "measured_cost_mb": (
                {k: round(v, 1) for k, v in sorted(self.costs.snapshot().ewma_mb.items())}
                if self.policy is not None
                else None
            ),
            "tree": self.tree.snapshot(),
            "parks_total": self.parks_total,
            "hard_kills_total": self.hard_kills_total,
        }


_MANAGER: CapacityManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_capacity_manager(cfg: ScigentConfig | None = None) -> CapacityManager:
    """The memoized process-wide manager (built from ``cfg`` or ``ScigentConfig.from_env()``)."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            if cfg is None:
                from scigent.config import ScigentConfig

                cfg = ScigentConfig.from_env()
            _MANAGER = CapacityManager(cfg)
        return _MANAGER


def reset_capacity_manager() -> None:
    """Stop and drop the memoized manager (tests, config reload)."""
    global _MANAGER
    with _MANAGER_LOCK:
        mgr, _MANAGER = _MANAGER, None
    if mgr is not None:
        mgr.stop()
