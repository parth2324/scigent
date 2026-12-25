"""Pinned contracts of the code-dev runtime (Wave 0, item K0).

Every code-dev subpackage (``workspace``, ``buffer``, ``devd``, ``graph``), the runtime facade and
the integration items code against the definitions here; providers implement them later and
consumers use fakes until they land. Changing a shape here is a cross-track change.

This module is pure: standard library only, no ``scigent`` imports, so any leaf module can import
it without a cycle.

Identity of a directory
-----------------------
``ActiveDir.logical`` is what is stored and shown (absolute, ``normpath``'d, symlinks unresolved);
``ActiveDir.key`` (a :data:`DirKey`, ``normcase(realpath(logical))``) is used for every identity
check, daemon-group key and lock key. :func:`dir_key` is the single definition of that key.

Write/access boundary (owner decisions Q1/Q2, 2026-12-24)
---------------------------------------------------------
A session has an active directory; writes inside it are pre-approved. Access outside it needs an
:class:`AccessContract`, granted only by the user and covering a folder and all its subfolders.
A child may reach above its spawn directory only as far as its parent's privileges allow (parent's
active dir + parent's contracts); children inherit and only narrow. System paths are always denied.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeAlias, runtime_checkable

# --------------------------------------------------------------------------------------------
# Directory identity
# --------------------------------------------------------------------------------------------

DirKey: TypeAlias = str
"""``os.path.normcase(os.path.realpath(p))``: the identity of a directory (Windows-safe)."""


def dir_key(path: str | os.PathLike[str]) -> DirKey:
    """The :data:`DirKey` of ``path``: ``normcase(realpath(abspath(path)))``. Never touches the
    directory beyond what ``realpath`` does; a missing path still yields a key."""
    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(path))))


@dataclass(frozen=True, slots=True)
class ActiveDir:
    """A session's current directory. ``logical`` is shown and stored, ``key`` compared."""

    logical: str  # absolute, os.path.normpath'd, no trailing separator, symlinks unresolved
    real: str  # os.path.realpath(logical)
    key: DirKey  # os.path.normcase(real)


@dataclass(frozen=True, slots=True)
class AccessContract:
    """A user-granted, exclusive grant to reach ``logical`` and every subfolder (Q1).

    Only the user creates one (never a tool). ``write`` False means read-only access outside the
    active dir. Children inherit their parent's contracts and may only narrow them (Q2)."""

    logical: str
    key: DirKey
    write: bool
    granted_at: float
    granted_by: Literal["user"] = "user"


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
    error: str  # an error code from this module (FLUSH_FAILED / FILE_GONE / ...) plus detail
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


# Timeouts the barrier uses (plan 3.0). The hook budget stays 5 s below the PreToolUse hook timeout
# (``delegation.fanout_gate.PRE_TOOL_USE_HOOK_TIMEOUT_S``, pinned equal by a test) because a hook past
# its timeout fails closed with a generic message.
PRE_TOOL_USE_HOOK_TIMEOUT_S = 30.0
BARRIER_TIMEOUT_TOOL_S = 30.0
BARRIER_TIMEOUT_HOOK_S = min(BARRIER_TIMEOUT_TOOL_S, PRE_TOOL_USE_HOOK_TIMEOUT_S - 5.0)


# --------------------------------------------------------------------------------------------
# Runtime facade
# --------------------------------------------------------------------------------------------

StatusCallback: TypeAlias = Callable[[str, BufferStatus], None]
Unsubscribe: TypeAlias = Callable[[], None]


@runtime_checkable
class CodeDevRuntime(Protocol):
    """The one object gateway, tools and Qt touch (implementation: ``code_dev/runtime.py``)."""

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
# Daemons (signatures pinned here; implementation in ``code_dev/devd``)
# --------------------------------------------------------------------------------------------

DaemonKind: TypeAlias = Literal["reader", "writer", "bash"]
DAEMON_KINDS: tuple[DaemonKind, ...] = ("reader", "writer", "bash")


@dataclass(frozen=True, slots=True)
class DevRequest:
    """One unit of work for a daemon pool. Routed by the dir carried on the request."""

    caller: Owner
    op: str  # "read_region", "apply", "flush_file", "bash", ...
    payload: Any = None
    deadline_s: float | None = None


@dataclass(frozen=True, slots=True)
class DevResult:
    ok: bool
    value: Any = None
    code: str | None = None  # an error code from this module when not ok
    detail: Mapping[str, Any] = field(default_factory=dict)


DevHandler: TypeAlias = Callable[[DevRequest], Awaitable[DevResult] | DevResult]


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

    async def submit(self, kind: DaemonKind, active_dir: ActiveDir, req: DevRequest) -> DevResult: ...

    def group_for(self, active_dir: ActiveDir) -> DaemonGroupView | None: ...

    def gauges(self) -> dict[str, object]: ...

    def register_handler(self, kind: DaemonKind, op: str, fn: DevHandler) -> None:
        """Buffer and graph register their reader/writer handlers; devd only executes them."""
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
    """The fence functions of ``code_dev/devd/ledger.py``, as one Protocol."""

    async def fence(self, tool_name: str, *, timeout_s: float) -> BarrierOutcome: ...

    async def pre_tool_use_fence(self, hook_input: Mapping[str, Any]) -> dict[str, Any] | None:
        """``None`` lets the normal gate proceed; a PreToolUse deny dict otherwise. Never raises."""
        ...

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


# --------------------------------------------------------------------------------------------
# Canonical tool surface (plan 3.6). Bare names; the worker sees ``mcp__scigent_tools__<name>``.
# --------------------------------------------------------------------------------------------

CHANGE_DIRECTORY = "change_directory"
CODE_READ = "code_read"
CODE_SEARCH = "code_search"
LIST_DIR = "list_dir"
CODE_WRITE_FILE = "code_write_file"
CODE_CREATE = "code_create"
CODE_OPEN = "code_open"
CODE_REL = "code_rel"
CODE_FIND = "code_find"
CODE_EDIT = "code_edit"
CODE_REPLACE = "code_replace"
CODE_INSERT = "code_insert"
CODE_DELETE = "code_delete"
BASH = "bash"

WORKSPACE_TOOLS: frozenset[str] = frozenset({CHANGE_DIRECTORY})
FILE_READ_TOOLS: frozenset[str] = frozenset({CODE_READ, CODE_SEARCH, LIST_DIR})
FILE_WRITE_TOOLS: frozenset[str] = frozenset({CODE_WRITE_FILE, CODE_CREATE})
GRAPH_READ_TOOLS: frozenset[str] = frozenset({CODE_OPEN, CODE_REL, CODE_FIND})
GRAPH_EDIT_TOOLS: frozenset[str] = frozenset({CODE_EDIT, CODE_REPLACE, CODE_INSERT, CODE_DELETE})
SHELL_TOOLS: frozenset[str] = frozenset({BASH})

READ_TOOLS: frozenset[str] = FILE_READ_TOOLS | GRAPH_READ_TOOLS
WRITE_TOOLS: frozenset[str] = FILE_WRITE_TOOLS | GRAPH_EDIT_TOOLS
CODE_DEV_TOOLS: frozenset[str] = WORKSPACE_TOOLS | READ_TOOLS | WRITE_TOOLS | SHELL_TOOLS


# --------------------------------------------------------------------------------------------
# Error codes: stable strings tool wrappers render. Codes only; the model-facing wording lives with
# the tool that renders it.
# --------------------------------------------------------------------------------------------

# Buffer (plan 02 3.14)
SYNTAX = "SYNTAX"
NOT_FOUND = "NOT_FOUND"
AMBIGUOUS = "AMBIGUOUS"
ANCHOR_CONFLICT = "ANCHOR_CONFLICT"
STALE = "STALE"
BUSY = "BUSY"
NEEDS_LOCK = "NEEDS_LOCK"
RENAMED = "RENAMED"
LOST_TO_EXTERNAL = "LOST_TO_EXTERNAL"
FILE_GONE = "FILE_GONE"
UNBUFFERABLE = "UNBUFFERABLE"
FLUSH_FAILED = "FLUSH_FAILED"
TIMEOUT = "TIMEOUT"

# Daemons and barrier (plan 03 3.4/3.6)
BARRIER_TIMEOUT = "BARRIER_TIMEOUT"
SHELL_DIED = "SHELL_DIED"
SHELL_UNAVAILABLE = "SHELL_UNAVAILABLE"

# Workspace and authority (plan 01, 06; owner decisions Q1/Q2/Q5)
ACTIVE_DIR_MISSING = "ACTIVE_DIR_MISSING"
INVALID_PATH = "INVALID_PATH"
PROTECTED_PATH = "PROTECTED_PATH"
ACCESS_CONTRACT_REQUIRED = "ACCESS_CONTRACT_REQUIRED"
OUTSIDE_PARENT_SCOPE = "OUTSIDE_PARENT_SCOPE"
BROKER_DENIED = "BROKER_DENIED"
STEP_MODE_LIMIT = "STEP_MODE_LIMIT"
STEP_MODE_NO_CHILDREN = "STEP_MODE_NO_CHILDREN"
DEPTH_LIMIT = "DEPTH_LIMIT"

BUFFER_ERROR_CODES: frozenset[str] = frozenset(
    {
        SYNTAX,
        NOT_FOUND,
        AMBIGUOUS,
        ANCHOR_CONFLICT,
        STALE,
        BUSY,
        NEEDS_LOCK,
        RENAMED,
        LOST_TO_EXTERNAL,
        FILE_GONE,
        UNBUFFERABLE,
        FLUSH_FAILED,
        TIMEOUT,
    }
)
DEVD_ERROR_CODES: frozenset[str] = frozenset({BARRIER_TIMEOUT, FLUSH_FAILED, SHELL_DIED, SHELL_UNAVAILABLE})
WORKSPACE_ERROR_CODES: frozenset[str] = frozenset(
    {
        ACTIVE_DIR_MISSING,
        INVALID_PATH,
        PROTECTED_PATH,
        ACCESS_CONTRACT_REQUIRED,
        OUTSIDE_PARENT_SCOPE,
        BROKER_DENIED,
        STEP_MODE_LIMIT,
        STEP_MODE_NO_CHILDREN,
        DEPTH_LIMIT,
    }
)
ERROR_CODES: frozenset[str] = BUFFER_ERROR_CODES | DEVD_ERROR_CODES | WORKSPACE_ERROR_CODES
