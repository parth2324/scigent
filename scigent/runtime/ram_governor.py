"""RAM governor (throttling plan layer A): fan-out policy, measured costs, tree admission, park order.

The pieces the :class:`scigent.runtime.capacity.CapacityManager` composes when a fan-out policy is
set (``SCIGENT_FANOUT_POLICY``):

* **Policy.** ``high`` (HIGH_FANOUT) keeps :data:`HIGH_FANOUT_RESERVE_MB` (256 MB) free; ``custom``
  (CUSTOM_FANOUT) keeps ``SCIGENT_FANOUT_RESERVE_GB`` free (default 2); ``none`` (NO_FANOUT) keeps
  the same reserve as ``custom`` but runs every delegation tree sequentially, depth-first, with one
  active child at a time across every level.
* **Measured costs.** :class:`CostTracker` keeps an EWMA of private memory per process kind (host
  CLI, fan-out process, in-process child = the increment one child adds to its process, local
  script), seeded with the constants from ``claude_process_internals.md`` §5. Admission charges a
  request its kind's EWMA × :data:`ADMISSION_SAFETY`.
* **Budget.** ``budget = ours + avail − reserve``; the CLI semaphore gets the part of it not used by
  our non-CLI processes: ``cli_budget = ours_cli + avail − reserve`` (clamped to one host process).
  Counting the memory our CLIs already use fixes the double count of held permits.
  :func:`compute_policy_caps` is pure: same (policy, snapshot, costs) → same caps.
* **Tree admission and park order.** :class:`DelegationTree` records every admitted node of every
  delegation tree (any depth). Under ``none`` it enforces the depth-first rule; under every policy it
  answers "what to park, bottom-up" for the park-instead-of-kill path.

No kernel, gateway or provider imports (the provider layer imports the capacity module).
"""

from __future__ import annotations

import itertools
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from scigent.runtime.capacity import CapOverrides, Caps, CostModel

logger = logging.getLogger(__name__)

FanoutPolicy = Literal["high", "custom", "none"]

#: Owner names (decisions 2026-12-24) → the knob's canonical values.
HIGH_FANOUT: FanoutPolicy = "high"
CUSTOM_FANOUT: FanoutPolicy = "custom"
NO_FANOUT: FanoutPolicy = "none"

_POLICY_ALIASES: dict[str, FanoutPolicy] = {
    "high": "high",
    "high_fanout": "high",
    "custom": "custom",
    "custom_fanout": "custom",
    "none": "none",
    "no_fanout": "none",
}
#: Values accepted by ``SCIGENT_FANOUT_POLICY`` (blank = no policy: today's behaviour).
FANOUT_POLICY_CHOICES = tuple(_POLICY_ALIASES)

#: HIGH_FANOUT keeps this much RAM free; it is also the hard-kill floor for every policy.
HIGH_FANOUT_RESERVE_MB = 256.0
HARD_FLOOR_MB = 256.0
#: CUSTOM_FANOUT / NO_FANOUT default reserve.
DEFAULT_RESERVE_GB = 2.0
#: Admission charges a request its kind's measured EWMA times this.
ADMISSION_SAFETY = 1.15
#: EWMA weight of a new sample.
EWMA_ALPHA = 0.2

#: Process kinds the tracker measures.
KIND_HOST = "host"
KIND_FANOUT = "fanout"
KIND_CHILD = "in_process_child"
KIND_LOCAL_SCRIPT = "local_script"
#: Starting values (MB private): ~300 per CLI process, ~13 per in-process subagent.
SEED_COSTS_MB: Mapping[str, float] = {
    KIND_HOST: 300.0,
    KIND_FANOUT: 300.0,
    KIND_CHILD: 13.0,
    KIND_LOCAL_SCRIPT: 100.0,
}
#: Sanity bounds for one measured observation (MB); outside → ignored as noise.
_MIN_OBS_MB = 1.0
_MAX_OBS_MB = 32768.0

_MB = 1024 * 1024


def parse_fanout_policy(raw: str | None) -> FanoutPolicy | None:
    """``high|custom|none`` (or the owner names ``HIGH_FANOUT`` ...), case-insensitive; blank → None.

    Raises ``ValueError`` on anything else (an operator knob: reject, never default)."""
    text = (raw or "").strip().lower()
    if not text:
        return None
    try:
        return _POLICY_ALIASES[text]
    except KeyError:
        raise ValueError(
            f"fanout_policy={raw!r} is not supported; use one of {FANOUT_POLICY_CHOICES} or leave it blank "
            "(env SCIGENT_FANOUT_POLICY)."
        ) from None


def policy_reserve_mb(policy: FanoutPolicy, reserve_gb: float = DEFAULT_RESERVE_GB) -> float:
    """RAM the policy keeps free for other programs."""
    if policy == "high":
        return HIGH_FANOUT_RESERVE_MB
    return float(reserve_gb) * 1024.0


# ---------- measured costs ----------


@dataclass(frozen=True)
class ProcessRecord:
    """One process we own, as a spawn path reports it. ``children`` = live in-process children."""

    key: str
    pid: int
    kind: str
    children: int = 0


@dataclass(frozen=True)
class ProcessObservation:
    key: str
    kind: str
    mem_mb: float
    children: int = 0


@dataclass(frozen=True)
class OwnedSnapshot:
    """Private memory of what we own. ``ours`` = core + every descendant; ``cli`` = reported CLIs."""

    ours_mb: float = 0.0
    core_mb: float = 0.0
    cli_mb: float = 0.0
    observations: tuple[ProcessObservation, ...] = ()


@dataclass(frozen=True)
class MeasuredCosts:
    """Frozen EWMA snapshot (MB private per kind). Charges include :data:`ADMISSION_SAFETY`."""

    ewma_mb: Mapping[str, float] = field(default_factory=lambda: dict(SEED_COSTS_MB))
    safety: float = ADMISSION_SAFETY

    def mb(self, kind: str) -> float:
        return float(self.ewma_mb.get(kind, SEED_COSTS_MB.get(kind, SEED_COSTS_MB[KIND_HOST])))

    def charge(self, kind: str) -> float:
        return self.mb(kind) * self.safety

    def fanout_charge(self, n_children: int) -> float:
        return (self.mb(KIND_FANOUT) + max(1, n_children) * self.mb(KIND_CHILD)) * self.safety

    def cost_model(self) -> CostModel:
        """The measured costs in :class:`CostModel` form, so :func:`compute_caps` can plan with them.

        ``peak`` carries the safety factor: ``fanout_mb(n) = (B + n·child)·safety``, ``h_hw`` is the
        host charge and ``ephemeral_mb`` the one-shot CLI charge."""
        from scigent.runtime.capacity import CostModel

        child = self.mb(KIND_CHILD)
        return CostModel(
            h_idle=self.mb(KIND_HOST),
            h_hw=self.charge(KIND_HOST),
            b_a=self.mb(KIND_FANOUT),
            b_b=0.0,
            c_first=child,
            c_each=child,
            peak=self.safety,
            core=0.0,
            pg=0.0,
            planning_j_mb=0.0,
        )


class CostTracker:
    """EWMA of measured private memory per process kind. Thread-safe.

    For a process with ``n`` in-process children the child increment is measured from consecutive
    samples of the same process whose child count changed (``Δmem / Δn``), and the process's own
    base is ``mem − n · child_ewma``. Implausible observations are ignored."""

    def __init__(self, seeds: Mapping[str, float] | None = None, *, alpha: float = EWMA_ALPHA) -> None:
        self._lock = threading.Lock()
        self._alpha = alpha
        self._ewma: dict[str, float] = dict(SEED_COSTS_MB if seeds is None else seeds)
        self._last: dict[str, ProcessObservation] = {}
        self.samples: dict[str, int] = {}

    def _update(self, kind: str, value: float) -> None:
        if not (_MIN_OBS_MB <= value <= _MAX_OBS_MB) or math.isnan(value):
            return
        prev = self._ewma.get(kind)
        self._ewma[kind] = value if prev is None else prev + self._alpha * (value - prev)
        self.samples[kind] = self.samples.get(kind, 0) + 1

    def observe(self, observations: Iterable[ProcessObservation]) -> None:
        with self._lock:
            seen: dict[str, ProcessObservation] = {}
            for obs in observations:
                seen[obs.key] = obs
                prev = self._last.get(obs.key)
                if prev is not None and prev.children != obs.children:
                    self._update(KIND_CHILD, (obs.mem_mb - prev.mem_mb) / (obs.children - prev.children))
                child = self._ewma.get(KIND_CHILD, SEED_COSTS_MB[KIND_CHILD])
                self._update(obs.kind, obs.mem_mb - max(0, obs.children) * child)
            self._last = seen

    def snapshot(self, safety: float = ADMISSION_SAFETY) -> MeasuredCosts:
        with self._lock:
            return MeasuredCosts(ewma_mb=dict(self._ewma), safety=safety)


def tree_private_mb(pid: int) -> float | None:
    """Private memory (RSS where private is unavailable) of ``pid`` and its descendants; None if gone."""
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError:
        return None
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.Error:
        return None
    total = 0
    for p in procs:
        try:
            mi = p.memory_info()
            total += getattr(mi, "private", None) or mi.rss
        except psutil.Error:
            continue
    return total / _MB


def _process_private_mb(pid: int) -> float | None:
    try:
        import psutil  # type: ignore[import-untyped]

        mi = psutil.Process(pid).memory_info()
        return (getattr(mi, "private", None) or mi.rss) / _MB
    except Exception:  # noqa: BLE001 — telemetry only
        return None


def measure_owned(
    records: Iterable[ProcessRecord],
    *,
    core_pid: int | None = None,
    measure_tree: Callable[[int], float | None] = tree_private_mb,
    measure_one: Callable[[int], float | None] = _process_private_mb,
) -> OwnedSnapshot:
    """Sample the private memory of every process we own (the core's whole process tree) and of
    each reported CLI process tree. Never raises; unmeasurable processes are skipped."""
    pid = os.getpid() if core_pid is None else core_pid
    ours = measure_tree(pid) or 0.0
    core = measure_one(pid) or 0.0
    obs: list[ProcessObservation] = []
    cli = 0.0
    seen: set[int] = set()
    for rec in records:
        if rec.pid in seen:
            continue
        seen.add(rec.pid)
        mem = measure_tree(rec.pid)
        if mem is None:
            continue
        cli += mem
        obs.append(ProcessObservation(rec.key, rec.kind, mem, max(0, rec.children)))
    return OwnedSnapshot(ours_mb=max(ours, core + cli), core_mb=core, cli_mb=cli, observations=tuple(obs))


# ---------- caps ----------


def compute_policy_caps(
    *,
    policy: FanoutPolicy,
    reserve_mb: float,
    total_mb: float,
    avail_mb: float,
    cores: int,
    cli_mb: float,
    costs: MeasuredCosts,
    profile: str,
    overrides: CapOverrides | None = None,
) -> Caps:
    """Caps under a fan-out policy. Pure: same (policy, snapshot, costs), same caps.

    ``cli_budget = ours_cli + avail − reserve`` clamped to at least one host charge (an operator's
    ``cli_memory_budget_mb`` still wins). NO_FANOUT plans one child per fan-out (the tree gate makes
    it one active child per tree). The profile supplies only internal defaults (N target, TTLs)."""
    from scigent.runtime.capacity import CapOverrides, compute_caps

    ov = overrides or CapOverrides()
    host = costs.charge(KIND_HOST)
    if ov.cli_memory_budget_mb is not None:
        cli_budget = float(ov.cli_memory_budget_mb)
    else:
        cli_budget = max(host, cli_mb + avail_mb - reserve_mb)
    children = ov.max_children_per_fanout
    if policy == "none" and children is None:
        children = 1
    planned = replace(
        ov,
        cli_memory_budget_mb=math.floor(cli_budget),
        memory_reserve_mb=round(reserve_mb),
        max_children_per_fanout=children,
        capacity_appetite_pct=None,
    )
    caps = compute_caps(
        total_mb=total_mb,
        avail_mb=avail_mb,
        cores=cores,
        profile=profile,
        cost=costs.cost_model(),
        overrides=planned,
    )
    return replace(caps, reserve_mb=float(reserve_mb), policy=policy)


# ---------- delegation tree ----------


class TreeAdmissionTimeout(Exception):
    """A NO_FANOUT tree wait passed its deadline (refusal code ``capacity_busy``, retriable)."""

    code = "capacity_busy"

    def __init__(self, node_id: str, waited_s: float) -> None:
        self.node_id = node_id
        self.waited_s = waited_s
        super().__init__(f"capacity_busy: {node_id} waited {waited_s:.1f}s for its turn in a sequential tree")


NodeState = Literal["waiting", "active", "parked"]


@dataclass
class _Node:
    node_id: str
    parent_id: str | None
    root_id: str
    depth: int
    seq: int
    state: NodeState
    implicit: bool = False
    children: list[str] = field(default_factory=list)


class TreeSlot:
    """A node's place in its delegation tree; release when the node's process stops. Idempotent."""

    __slots__ = ("node_id", "_tree", "_released")

    def __init__(self, tree: DelegationTree, node_id: str) -> None:
        self._tree = tree
        self.node_id = node_id
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._tree.release(self.node_id)


@dataclass(frozen=True)
class ParkRequest:
    """Park these nodes, in order (children before parents). ``reason`` is the paused status."""

    node_ids: tuple[str, ...]
    root_id: str
    trigger: str
    reason: str = "paused_memory"


class DelegationTree:
    """Every admitted node of every delegation tree, at any depth. Thread-safe.

    * A node with ``parent_id=None`` is a root (a user's session) and is always admitted.
    * An unknown parent is registered as an implicit root (dropped when its last child leaves).
    * ``sequential`` (NO_FANOUT): a child is admitted only when its parent is active and has no
      active or parked child, FIFO among its siblings — a depth-first walk with one active child at
      a time across every level of the tree.
    """

    def __init__(self, *, sequential: bool = False, clock: Callable[[], float] = time.monotonic) -> None:
        self.sequential = sequential
        self._clock = clock
        self._cond = threading.Condition()
        self._nodes: dict[str, _Node] = {}
        self._seq = itertools.count(1)

    # -- internals (lock held) --
    def _ensure_parent(self, parent_id: str) -> _Node:
        parent = self._nodes.get(parent_id)
        if parent is None:
            parent = _Node(parent_id, None, parent_id, 0, next(self._seq), "active", implicit=True)
            self._nodes[parent_id] = parent
        return parent

    def _may_start(self, node: _Node) -> bool:
        if not self.sequential or node.parent_id is None:
            return True
        parent = self._nodes.get(node.parent_id)
        if parent is None or parent.state != "active":
            return False
        siblings = [self._nodes[c] for c in parent.children if c in self._nodes]
        if any(s.state in ("active", "parked") for s in siblings):
            return False
        first_waiting = next((s for s in siblings if s.state == "waiting"), None)
        return first_waiting is node  # FIFO: the earliest waiting sibling goes first

    def _register(self, node_id: str, parent_id: str | None) -> _Node:
        if node_id in self._nodes:
            raise ValueError(f"delegation node {node_id!r} is already admitted")
        if parent_id is None:
            node = _Node(node_id, None, node_id, 0, next(self._seq), "waiting")
        else:
            parent = self._ensure_parent(parent_id)
            node = _Node(node_id, parent_id, parent.root_id, parent.depth + 1, next(self._seq), "waiting")
            parent.children.append(node_id)
        self._nodes[node_id] = node
        return node

    def _drop(self, node: _Node) -> None:
        self._nodes.pop(node.node_id, None)
        if node.parent_id is not None:
            parent = self._nodes.get(node.parent_id)
            if parent is not None:
                if node.node_id in parent.children:
                    parent.children.remove(node.node_id)
                if parent.implicit and not parent.children:
                    self._nodes.pop(parent.node_id, None)
        for cid in list(node.children):  # orphans become implicit-rooted under the departed node
            child = self._nodes.get(cid)
            if child is not None:
                child.parent_id = None
                child.depth = 0
                child.root_id = child.node_id
        self._cond.notify_all()

    # -- public API --
    def try_admit(self, node_id: str, parent_id: str | None = None) -> TreeSlot | None:
        with self._cond:
            node = self._register(node_id, parent_id)
            if self._may_start(node):
                node.state = "active"
                return TreeSlot(self, node_id)
            self._drop(node)
            return None

    def admit(self, node_id: str, parent_id: str | None = None, *, timeout: float | None = None) -> TreeSlot:
        """Block until the node may run (immediately unless ``sequential``). ``timeout=None`` waits
        as long as it takes; past a deadline raises :class:`TreeAdmissionTimeout`."""
        start = self._clock()
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            node = self._register(node_id, parent_id)
            while not self._may_start(node):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    self._drop(node)
                    raise TreeAdmissionTimeout(node_id, self._clock() - start)
                self._cond.wait(remaining)
            node.state = "active"
            return TreeSlot(self, node_id)

    def release(self, node_id: str) -> None:
        with self._cond:
            node = self._nodes.get(node_id)
            if node is not None and not node.implicit:
                self._drop(node)

    def mark_parked(self, node_ids: Iterable[str]) -> None:
        with self._cond:
            for nid in node_ids:
                node = self._nodes.get(nid)
                if node is not None and node.state == "active":
                    node.state = "parked"
            self._cond.notify_all()

    def depth(self, node_id: str) -> int | None:
        with self._cond:
            node = self._nodes.get(node_id)
            return None if node is None else node.depth

    def _subtree_active(self, top: _Node) -> list[_Node]:
        out: list[_Node] = []
        stack = [top]
        while stack:
            n = stack.pop()
            if n.state == "active" and not n.implicit:
                out.append(n)
            stack.extend(self._nodes[c] for c in n.children if c in self._nodes)
        return out

    def park_order(self, node_id: str) -> tuple[str, ...]:
        """Active nodes of ``node_id``'s subtree, bottom-up: deepest first, newest first per depth."""
        with self._cond:
            top = self._nodes.get(node_id)
            if top is None:
                return ()
            nodes = self._subtree_active(top)
            return tuple(n.node_id for n in sorted(nodes, key=lambda n: (-n.depth, -n.seq)))

    def park_victim(self, trigger: str = "sustained_red") -> ParkRequest | None:
        """What a memory park takes next (deterministic): the newest active depth-1 subtree (the
        analogue of "the newest fan-out"); with none, the newest active root tree. None if idle."""
        with self._cond:
            live = [n for n in self._nodes.values() if n.state == "active" and not n.implicit]
            if not live:
                return None
            firsts = [n for n in live if n.depth == 1]
            roots = [n for n in live if n.depth == 0]
            top = max(firsts or roots or live, key=lambda n: n.seq)
            order = sorted(self._subtree_active(top), key=lambda n: (-n.depth, -n.seq))
            return ParkRequest(tuple(n.node_id for n in order), top.root_id, trigger)

    def snapshot(self) -> dict[str, int]:
        with self._cond:
            states = [n.state for n in self._nodes.values() if not n.implicit]
            return {
                "nodes": len(states),
                "active": states.count("active"),
                "waiting": states.count("waiting"),
                "parked": states.count("parked"),
                "max_depth": max((n.depth for n in self._nodes.values()), default=0),
            }
