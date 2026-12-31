"""Pinned workspace contracts: the tool names, the acting owner, flush and barrier results, the runtime and daemon protocols."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeAlias, runtime_checkable

from scigent.workspace.active_dir import ActiveDir, DirKey
from scigent.workspace.errors import BARRIER_TIMEOUT, FLUSH_FAILED

# --------------------------------------------------------------------------------------------
# Tool names (bare; the worker sees ``mcp__scigent_tools__<name>``)
# --------------------------------------------------------------------------------------------

CONTRACT_READ = "contract_read"
CONTRACT_SEARCH = "contract_search"
CONTRACT_LIST_DIR = "contract_list_dir"
CONTRACT_WRITE_FILE = "contract_write_file"
CONTRACT_CREATE = "contract_create"
CONTRACT_EDIT = "contract_edit"
CONTRACT_REPLACE = "contract_replace"
CONTRACT_INSERT = "contract_insert"
CONTRACT_DELETE = "contract_delete"
CONTRACT_BASH = "contract_bash"

READ_TOOLS: frozenset[str] = frozenset({CONTRACT_READ, CONTRACT_SEARCH, CONTRACT_LIST_DIR})
WRITE_TOOLS: frozenset[str] = frozenset(
    {CONTRACT_WRITE_FILE, CONTRACT_CREATE, CONTRACT_EDIT, CONTRACT_REPLACE, CONTRACT_INSERT, CONTRACT_DELETE}
)
SHELL_TOOLS: frozenset[str] = frozenset({CONTRACT_BASH})
WORKSPACE_TOOLS: frozenset[str] = READ_TOOLS | WRITE_TOOLS | SHELL_TOOLS


@dataclass(frozen=True, slots=True)
class Owner:
    """Who performs a buffer op or holds a daemon group alive.

    ``agent_id`` is ``None`` for the session's main thread, else the native subagent's id.
    ``born_at`` orders requesters for wait-die deadlock avoidance (older waits, younger is told
    ``BUSY``)."""

    session_id: str
    agent_id: str | None
    born_at: float

    @property
    def fair_key(self) -> str:
        """Queue-fairness key: one deficit-round-robin lane per (session, agent)."""
        return f"{self.session_id}/{self.agent_id or '-'}"


# --------------------------------------------------------------------------------------------
# Flush ledger and barrier results
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FlushTicket:
    """Returned by :meth:`FlushLedger.enqueue`: the global monotonic sequence number."""

    seq: int


@dataclass(frozen=True, slots=True)
class FlushFailure:
    path: str
    seq: int
    error: str  # a workspace error code (FLUSH_FAILED / FILE_GONE / ...) plus detail
    region_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BarrierOutcome:
    """Result of a fence: did every flush up to the epoch snapshot resolve?"""

    waited_ms: int
    flushed: int
    failed: tuple[FlushFailure, ...] = ()
    timed_out: bool = False
    pending: tuple[str, ...] = ()  # paths still unresolved at timeout (at most 10 listed)

    @property
    def ok(self) -> bool:
        return not self.timed_out and not self.failed

    @property
    def code(self) -> str | None:
        """``None`` when ok, else :data:`BARRIER_TIMEOUT` or :data:`FLUSH_FAILED`."""
        if self.timed_out:
            return BARRIER_TIMEOUT
        if self.failed:
            return FLUSH_FAILED
        return None


@dataclass(frozen=True, slots=True)
class BufferStatus:
    """Per-session view of the buffer of its owning root (for the UI dot)."""

    root: DirKey  # the daemon-owning directory (maybe an ancestor of the session's dir)
    pending_regions: int
    pending_bytes: int
    failed_regions: int  # flush failed (conflict / IO); sticky until resolved
    last_flush_ts: float | None


@dataclass(frozen=True, slots=True)
class ShutdownReport:
    flushed: int
    failed: int
    abandoned: int
    failed_paths: tuple[str, ...] = ()


# The barrier's tool-side budget (plan 3.0).
BARRIER_TIMEOUT_TOOL_S = 30.0


# --------------------------------------------------------------------------------------------
# Runtime facade
# --------------------------------------------------------------------------------------------

StatusCallback: TypeAlias = Callable[[str, BufferStatus], None]
Unsubscribe: TypeAlias = Callable[[], None]


@runtime_checkable
class WorkspaceRuntime(Protocol):
    """The one object gateway, tools and Qt touch (implementation: ``workspace/runtime.py``)."""

    def attach(self, session_id: str, active_dir: ActiveDir) -> DirKey:
        """Refcount only, NEVER spawns daemons (reactive scaling). Returns the owning root."""
        ...

    def move(self, session_id: str, new_dir: ActiveDir) -> DirKey:
        """The session's ``cd``: detach from the old dir, attach to the new one."""
        ...

    def detach(self, session_id: str) -> None: ...

    async def barrier(self, session_id: str, *, timeout_s: float) -> BarrierOutcome:
        """Global epoch fence (waits for every flush enqueued before the call)."""
        ...

    async def flush_session(self, session_id: str, *, timeout_s: float) -> BarrierOutcome:
        """Flush the session's pending regions (before park / stop)."""
        ...

    def status(self, session_id: str) -> BufferStatus | None: ...

    def subscribe(self, cb: StatusCallback) -> Unsubscribe:
        """``cb(session_id, status)`` off the UI thread, coalesced to at most every 250 ms."""
        ...

    def shutdown(self, *, flush_timeout_s: float) -> ShutdownReport: ...


# --------------------------------------------------------------------------------------------
# Daemons (signatures pinned here; implementation in ``workspace/daemons``)
# --------------------------------------------------------------------------------------------

DaemonKind: TypeAlias = Literal["reader", "writer", "bash"]
DAEMON_KINDS: tuple[DaemonKind, ...] = ("reader", "writer", "bash")


@dataclass(frozen=True, slots=True)
class DaemonRequest:
    """One unit of work for a daemon pool. Routed by the dir carried on the request."""

    caller: Owner
    op: str  # "read_region", "apply", "flush_file", "bash", ...
    payload: Any = None
    deadline_s: float | None = None


@dataclass(frozen=True, slots=True)
class DaemonResult:
    ok: bool
    value: Any = None
    code: str | None = None  # a workspace error code when not ok
    detail: Mapping[str, Any] = field(default_factory=dict)


DaemonHandler: TypeAlias = Callable[[DaemonRequest], Awaitable[DaemonResult] | DaemonResult]


@runtime_checkable
class DaemonGroupView(Protocol):
    """Read-only view of a daemon group (UI and tests)."""

    @property
    def root(self) -> DirKey: ...

    @property
    def holders(self) -> int: ...

    def workers(self, kind: DaemonKind) -> int: ...


@runtime_checkable
class DaemonRegistry(Protocol):
    def attach(self, active_dir: ActiveDir, holder: Owner) -> DirKey:
        """Lifetime only: bumps a refcount and spawns no workers. Returns the group root."""
        ...

    def detach(self, active_dir: ActiveDir, holder: Owner) -> None: ...

    async def submit(self, kind: DaemonKind, active_dir: ActiveDir, req: DaemonRequest) -> DaemonResult: ...

    def group_for(self, active_dir: ActiveDir) -> DaemonGroupView | None: ...

    def gauges(self) -> dict[str, object]: ...

    def register_handler(self, kind: DaemonKind, op: str, fn: DaemonHandler) -> None:
        """Buffer and graph register their reader/writer handlers; the daemons only execute them."""
        ...


SnapshotFn: TypeAlias = Callable[[], bytes]


@runtime_checkable
class FlushLedger(Protocol):
    def enqueue(self, path: str, snapshot_fn: SnapshotFn) -> FlushTicket: ...

    def last_seq(self) -> int: ...

    def resolved_through(self) -> int:
        """Low watermark: every seq ``<=`` it is resolved (flushed, coalesced or failed)."""
        ...

    async def wait_resolved(self, target: int, timeout_s: float) -> BarrierOutcome: ...


@runtime_checkable
class BarrierPort(Protocol):
    """The fence functions of ``workspace/ledger.py``, as one Protocol."""

    async def fence(self, tool_name: str, *, timeout_s: float) -> BarrierOutcome: ...

    def after_external_op(self, scope_hint: str | None) -> None:
        """Re-stat resident files after an external op (``None`` = unknown scope, check all)."""
        ...

    def pause_flush(self, scope: DirKey) -> AbstractContextManager[None]: ...


# --------------------------------------------------------------------------------------------
# Metrics sink (Track R); no-op default
# --------------------------------------------------------------------------------------------


@runtime_checkable
class RuntimeMetricsSink(Protocol):
    def ack(self, root: DirKey, op: str, ms: float) -> None: ...

    def flush_start(self, root: DirKey, path: str, seq: int) -> None: ...

    def flush_done(self, root: DirKey, path: str, seq: int, ok: bool, ms: float) -> None: ...

    def lock_wait(self, root: DirKey, region_id: str, ms: float) -> None: ...

    def barrier_wait(self, session_id: str, ms: float, ok: bool) -> None: ...


class NullMetricsSink:
    """The default sink: records nothing."""

    def ack(self, root: DirKey, op: str, ms: float) -> None:
        return None

    def flush_start(self, root: DirKey, path: str, seq: int) -> None:
        return None

    def flush_done(self, root: DirKey, path: str, seq: int, ok: bool, ms: float) -> None:
        return None

    def lock_wait(self, root: DirKey, region_id: str, ms: float) -> None:
        return None

    def barrier_wait(self, session_id: str, ms: float, ok: bool) -> None:
        return None


NULL_METRICS: RuntimeMetricsSink = NullMetricsSink()
