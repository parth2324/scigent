"""The data contract between the Qt UI and its core (``FakeCore`` or ``RealCore``).

Everything here is a frozen, Qt-free dataclass so it can be built on any thread and handed to the
GUI thread through :class:`scigent.platforms.qt.events.EventHub` signals. Widgets render ONLY these
types — never host frame dicts, ORM rows or pydantic models — so the chat / delegation / workspace
workstreams can be built and tested against ``FakeCore`` while ``RealCore`` maps the real gateway
and StateDB onto the same shapes.

``CoreFacade`` is the method contract. Its methods are BLOCKING but BOUNDED (a DB read, a file read,
an admission check): they may be called from any thread except the GUI thread, which reaches them
through :func:`scigent.platforms.qt.workers.run_async`. Long-running work (a model turn, a fan-out) is
started by a facade call and runs on threads the core owns; its progress arrives
as EventHub signals.

Mapping to the session host / StateDB (for RealCore): see ARCHITECTURE.md next to this file.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypeAlias, TypeVar, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover - import only for typing; keeps this module Qt-free at runtime
    from scigent.platforms.qt.events import EventHub

# --------------------------------------------------------------------------------------------------
# Vocabularies
# --------------------------------------------------------------------------------------------------

SessionStatus: TypeAlias = Literal["idle", "running", "failed"]
TurnState: TypeAlias = Literal["idle", "running", "interrupting", "failed"]
ToolStatus: TypeAlias = Literal["in_progress", "completed", "failed"]
NoticeLevel: TypeAlias = Literal["info", "warning", "error"]
# Mirrors the ChildSessionSummary.current_task_status vocabulary plus the fan-out "launching"
# state (delegation plan §3.3) and "running"/"idle" from live_status.
ChildStatus: TypeAlias = Literal["launching", "running", "idle", "completed", "failed", "stopped", "interrupted"]
ChildKind: TypeAlias = Literal["delegate", "local_script"]
FileKind: TypeAlias = Literal["dir", "text", "code", "markdown", "image", "svg", "pdf", "html", "binary"]
CoreState: TypeAlias = Literal["starting", "ready", "degraded", "stopping", "stopped", "error"]
WorkspaceAspect: TypeAlias = Literal["files", "artifacts", "ledger"]
DeltaKind: TypeAlias = Literal["text", "thinking"]
#: A code session's buffer as the active-dir chip shows it (:attr:`CodeDevStatus.state`): every edit
#: lands on disk as soon as it can (flush-ASAP), so ``pending`` means "being written", not "held back".
CodeDevState: TypeAlias = Literal["flushed", "pending", "failed", "missing"]

#: Fallback runtime-control vocabularies, plain data so this module never imports the core. The model
#: list is provider vocabulary (X1): RealCore serves the worker provider's real list per session in
#: ``RuntimeControls.models`` / ``.efforts`` (host: ``RuntimeControlsView.models`` / ``.efforts``); these
#: tuples are what FakeCore and a core that serves none fall back to (the default provider's offer).
EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
MODELS: tuple[str, ...] = ("claude-opus-5", "claude-sonnet-5")

TERMINAL_CHILD_STATUSES: frozenset[str] = frozenset({"completed", "failed", "stopped", "interrupted"})

#: The root persona of a code session (``scigent.kernel.host_session.CODE_DEV_AGENT_ID``, mirrored so
#: this module stays core-free; ``tests/qt/core/test_code_dev_surface.py`` pins the equality).
CODE_PERSONA: Final = "code_dev"

# --------------------------------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """One session-rail row (host: ``SessionListItem``)."""

    id: str
    title: str | None
    status: SessionStatus = "idle"
    archived: bool = False
    created_at: float = 0.0  # epoch seconds
    updated_at: float = 0.0
    project_name: str | None = None
    agent_id: str = "scigent_host"
    display_name: str = "Scigent"
    total_cost_usd: float | None = None
    parent_session_id: str | None = None  # set for delegate children (never shown in the rail)
    unread: bool = False
    project_id: str | None = None  # None = no project (RealCore: the user's default project)
    #: tokens spent in this session (input + output + cache), on the same scope as ``total_cost_usd``;
    #: None = unknown (the rail shows nothing)
    tokens_total: int | None = None
    #: the user's manual rail position WITHIN the session's project bucket (lower = higher up), set
    #: by ``reorder_sessions`` / an indexed ``move_session_to_project``; None = never placed (listed
    #: BEFORE every placed row, in the core's natural newest-first order, so a new, forked or
    #: index-less moved session lands on top of its group). Persisted core-side; see
    #: :func:`sorted_by_sort_key`, the one ordering rule.
    sort_key: float | None = None
    #: a code session's directory (absolute logical path; moves with the session's ``cd``); None for
    #: every other session. Changed by the user only through :meth:`CoreFacade.set_active_dir`.
    active_dir: str | None = None
    #: where a code session's writes are pre-approved (absolute; the creation directory by default);
    #: None when unknown or not a code session. Changed by the user only (:meth:`CoreFacade.set_write_root`).
    write_root: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectSummary:
    """One user project (a rail group). ``id`` is opaque to the UI. The default/unfiled bucket is
    never a ProjectSummary: sessions in it carry ``project_id=None``."""

    id: str
    name: str  # the user-facing label
    created_at: float = 0.0
    #: the user's manual position among projects (``reorder_projects``); None = never placed (listed
    #: BEFORE every placed project, in the core's creation order, so a new project is not buried
    #: under a manual order). Persisted core-side; see :func:`sorted_by_sort_key`.
    sort_key: float | None = None


_Keyed = TypeVar("_Keyed", SessionSummary, ProjectSummary)

#: Longest project label accepted by :func:`normalize_project_name`.
PROJECT_NAME_MAX: Final = 80


def normalize_project_name(name: str) -> str:
    """Strip ``name`` and validate it as a project label (1..80 chars, one line); else :class:`CoreError`."""
    text = (name or "").strip()
    if not text:
        raise CoreError("Project name cannot be empty")
    if "\n" in text or "\r" in text:
        raise CoreError("Project name must be a single line")
    if len(text) > PROJECT_NAME_MAX:
        raise CoreError(f"Project name is longer than {PROJECT_NAME_MAX} characters")
    return text


def manual_order_keys(current: Sequence[tuple[str, float | None]], ordered_ids: Sequence[str]) -> dict[str, float]:
    """The ``sort_key`` writes that apply a manual reorder to one bucket (sessions of a project, or
    the projects themselves).

    ``current`` is the bucket's members in their CURRENT listed order as ``(id, sort_key)``. The ids of
    ``ordered_ids`` that are members (first occurrence wins) take keys ``0..n-1``; every other member
    that already has a key is renumbered after them, keeping its relative order; an unplaced member
    (key None) is left unplaced, so it still lists before every placed one (see
    :func:`sorted_by_sort_key`). Returns only the keys to write; ids outside the bucket are ignored.
    """
    members = {mid: key for mid, key in current}
    placed: list[str] = []
    for oid in ordered_ids:
        if oid in members and oid not in placed:
            placed.append(oid)
    rest = [mid for mid, key in current if key is not None and mid not in placed]
    return {mid: float(i) for i, mid in enumerate(placed + rest)}


def sorted_by_sort_key(rows: Sequence[_Keyed]) -> list[_Keyed]:
    """THE manual-order rule, used by both cores and the rail: ``rows`` with the UNPLACED ones
    (``sort_key`` None) first, in their incoming (natural) order, then the placed ones by ascending
    ``sort_key`` (ties keep their incoming order). A row the user never placed — a new or forked
    session, a session moved without an index, a new project — therefore lists at the TOP of its
    bucket instead of sinking under an existing manual order. Pass rows already in the natural order
    (sessions newest first, projects in creation order); keys only compare within one bucket."""
    return [
        row for _, row in sorted(enumerate(rows), key=lambda p: (p[1].sort_key is not None, p[1].sort_key or 0.0, p[0]))
    ]


# --------------------------------------------------------------------------------------------------
# Transcript items. Every item has a stable ``id`` (host: ``msg_<row>`` for persisted rows, a core
# minted id for live items). Live items are first APPENDED, then UPDATED in place by id (streaming
# deltas via ``EventHub.transcriptDelta`` append text; a final ``transcriptItemUpdated`` carries the
# complete item and supersedes any accumulated deltas).
# --------------------------------------------------------------------------------------------------

#: Prefix of core-minted ids for LIVE items that have no persisted id yet. A ``transcriptReset``
#: lets a view swap such rows for their persisted twins (``TranscriptModel.reconcile``).
LIVE_ITEM_PREFIX = "live_"


def is_live_item_id(item_id: str) -> bool:
    return item_id.startswith(LIVE_ITEM_PREFIX)


@dataclass(frozen=True, slots=True)
class _ItemBase:
    id: str
    session_id: str
    response_id: str | None = None  # groups the items of one assistant turn
    created_at: float = 0.0


@dataclass(frozen=True, slots=True)
class UserText(_ItemBase):
    text: str = ""
    attachments: tuple[str, ...] = ()  # workspace-relative paths / attachment labels
    pending: bool = False  # optimistic bubble not yet consumed by the core


@dataclass(frozen=True, slots=True)
class AssistantText(_ItemBase):
    text: str = ""  # markdown (GFM tables, fenced code, images by workspace path)
    streaming: bool = False
    persona: str | None = None


@dataclass(frozen=True, slots=True)
class Thinking(_ItemBase):
    text: str = ""
    streaming: bool = False
    duration_s: float | None = None


@dataclass(frozen=True, slots=True)
class ToolCall(_ItemBase):
    call_id: str = ""
    name: str = ""
    arguments: str = ""  # JSON text, display only
    status: ToolStatus = "in_progress"
    persona: str | None = None
    title: str | None = None  # human label, e.g. "Reading results.csv"


@dataclass(frozen=True, slots=True)
class ToolResult(_ItemBase):
    call_id: str = ""
    output: str = ""
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class ImageItem(_ItemBase):
    """A figure. Exactly one of ``data`` / ``path`` is set; ``path`` is workspace-relative."""

    mime: str = "image/png"
    data: bytes | None = None
    path: str | None = None
    caption: str | None = None


@dataclass(frozen=True, slots=True)
class SystemNotice(_ItemBase):
    text: str = ""
    level: NoticeLevel = "info"
    kind: str = "notice"  # e.g. "interrupted", "turn_failed", "compressed", "child_finished"


TranscriptItem: TypeAlias = UserText | AssistantText | Thinking | ToolCall | ToolResult | ImageItem | SystemNotice
TRANSCRIPT_ITEM_TYPES: tuple[type, ...] = (
    UserText,
    AssistantText,
    Thinking,
    ToolCall,
    ToolResult,
    ImageItem,
    SystemNotice,
)


@dataclass(frozen=True, slots=True)
class TranscriptPage:
    """Items oldest-first. ``older_cursor`` pages further back (``None`` when ``has_more_older`` is False)."""

    session_id: str
    items: tuple[TranscriptItem, ...]
    has_more_older: bool = False
    older_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class TurnStatus:
    session_id: str
    state: TurnState
    phase: str | None = None  # transient label ("thinking", "compressed", "running fit_model.py"...)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SendResult:
    accepted: bool
    queued: bool = False  # delivered into an already-running turn / queued behind it
    item_id: str | None = None  # the user item id when known
    reason: str | None = None  # why not accepted (machine-driven session, busy with attachments, ...)


# --------------------------------------------------------------------------------------------------
# Runtime controls + composer
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RuntimeControls:
    """Effective selections for a session (host: ``RuntimeControlsView.effective``)."""

    host_model: str
    specialist_model: str
    host_effort: str
    specialist_effort: str
    editable: bool = True  # False for machine-driven sessions / a provider that offers no model choice
    models: tuple[str, ...] = MODELS
    efforts: tuple[str, ...] = EFFORTS


#: Keys accepted by ``CoreFacade.set_runtime_controls`` (host: ``RuntimeControlsPatch``).
RUNTIME_CONTROL_KEYS: frozenset[str] = frozenset({"host_model", "specialist_model", "host_effort", "specialist_effort"})


@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    """A named runtime-controls preset ("Balanced", "Deep", "Fast") shown by the composer's profile label.

    A ``None`` specialist field means the profile does not set it (it neither changes it when applied
    nor constrains :meth:`matches`). Applied with ``CoreFacade.set_runtime_controls(sid, changes())``.
    """

    name: str
    host_model: str
    host_effort: str
    specialist_model: str | None = None
    specialist_effort: str | None = None

    def changes(self) -> dict[str, str]:
        """The ``set_runtime_controls`` patch for this profile (``None`` fields are omitted)."""
        out = {"host_model": self.host_model, "host_effort": self.host_effort}
        if self.specialist_model is not None:
            out["specialist_model"] = self.specialist_model
        if self.specialist_effort is not None:
            out["specialist_effort"] = self.specialist_effort
        return out

    def matches(self, controls: RuntimeControls) -> bool:
        """True when every field this profile sets equals the effective control."""
        return all(getattr(controls, key) == value for key, value in self.changes().items())


#: The one authored home of the runtime profiles (UI_PHASE_B §2.6). Served per session by
#: ``CoreFacade.list_runtime_profiles``; a core-side store can replace that later without UI changes.
RUNTIME_PROFILES: tuple[RuntimeProfile, ...] = (
    RuntimeProfile("Balanced", "claude-opus-5", "high", "claude-sonnet-5", "medium"),  # == FakeCore's seed
    RuntimeProfile("Deep", "claude-opus-5", "xhigh", "claude-opus-5", "high"),
    RuntimeProfile("Fast", "claude-sonnet-5", "low", "claude-sonnet-5", "low"),
)


def match_profile(controls: RuntimeControls, profiles: Sequence[RuntimeProfile]) -> RuntimeProfile | None:
    """The first profile matching ``controls``; ``None`` means the profile label reads "Custom"."""
    return next((p for p in profiles if p.matches(controls)), None)


def profiles_for(
    controls: RuntimeControls, profiles: Sequence[RuntimeProfile] = RUNTIME_PROFILES
) -> list[RuntimeProfile]:
    """The profiles whose models and efforts are all offered by ``controls`` (what the cores serve)."""
    out: list[RuntimeProfile] = []
    for p in profiles:
        models = [m for m in (p.host_model, p.specialist_model) if m is not None]
        efforts = [e for e in (p.host_effort, p.specialist_effort) if e is not None]
        if all(m in controls.models for m in models) and all(e in controls.efforts for e in efforts):
            out.append(p)
    return out


class ThrottleMode(IntEnum):
    """The per-session autonomy ("throttle") mode, ``scigent_throttling_plan.md`` §C.

    ``label`` / ``description`` are UI text for the composer's mode picker ONLY. They are not
    model-facing: what a mode injects into a turn is authored in ``scigent/prompts/autonomy_modes.md``
    (loaded by ``scigent.runtime.autonomy``, which also persists and inherits the mode).

    The values ARE the runtime's autonomy modes (``autonomy.STEP_BY_STEP`` .. ``AUTONOMOUS``, 0..3),
    mirrored here so this module stays core-free; ``tests/runtime/test_autonomy.py`` pins the 1:1
    mapping, and both cores convert only via ``int(mode)`` / :func:`coerce_throttle_mode`.
    """

    STEP_BY_STEP = 0
    PLAN_FIRST = 1
    CHECKPOINTS = 2
    AUTONOMOUS = 3

    @property
    def label(self) -> str:
        return _THROTTLE_LABELS[self][0]

    @property
    def description(self) -> str:
        return _THROTTLE_LABELS[self][1]


_THROTTLE_LABELS: dict[int, tuple[str, str]] = {
    0: ("Step-by-step", "One step at a time, then reports and asks; never assumes."),
    1: ("Plan first", "Proposes a plan, waits for approval; stops if it changes."),
    2: ("Checkpoints", "Stops at design forks, destructive steps or ambiguity."),
    3: ("Autonomous", "Runs to completion and reports at the end."),
}

#: Today's behaviour (nothing is injected yet).
DEFAULT_THROTTLE_MODE: Final = ThrottleMode.AUTONOMOUS


def coerce_throttle_mode(mode: ThrottleMode | int) -> ThrottleMode:
    """``ThrottleMode(mode)``, raising :class:`CoreError` for anything outside 0..3 (shared by both cores)."""
    if isinstance(mode, bool) or not isinstance(mode, int):
        raise CoreError(f"Unknown throttle mode {mode!r}")
    try:
        return ThrottleMode(int(mode))
    except ValueError:
        raise CoreError(f"Unknown throttle mode {mode!r} (expected 0..3)") from None


@dataclass(frozen=True, slots=True)
class SlashCommand:
    name: str  # the token typed after "/"
    description: str = ""


@dataclass(frozen=True, slots=True)
class Notification:
    """A toast/badge nudge (host: ``session.notification``). Never rendered into the transcript."""

    session_id: str
    kind: str  # "child_finished" | "review_escalation" | "job_finished" | ...
    summary: str
    severity: str | None = None
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class PermissionPrompt:
    """A permission request (host: ``session.permission.requested``; throttling plan §D).

    ``conversation_id`` is the session the frame was published to: the request's ROOT (the host chat
    card) or the requesting node itself (its subagent-tree badge). ``routed_to`` is ``"user"`` when the
    user must answer, else the session id of the ancestor agent deciding it (show a badge, no buttons).
    ``chain`` runs root .. node. ``tool_input`` is a size-bounded copy (the answer may edit it).
    Never rendered into the transcript."""

    request_id: str
    session_id: str
    conversation_id: str
    tool_name: str
    tool_input: Mapping[str, object]
    category: str
    chain: tuple[str, ...]
    raised_at: float
    deadline_at: float
    routed_to: str
    scopes: tuple[str, ...] = ("once", "node", "subtree")
    user_only: bool = False
    #: ``pending`` (answerable) or ``parked`` (its session was parked: shown, not answerable; the
    #: resumed turn asks again).
    status: str = "pending"

    @property
    def asks_user(self) -> bool:
        return self.routed_to == "user"

    @property
    def answerable(self) -> bool:
        """The user may answer it now (routed to the user and still live)."""
        return self.asks_user and self.status == "pending"


@dataclass(frozen=True, slots=True)
class PermissionResolution:
    """A permission request left the pending set (host: ``session.permission.resolved``). ``status``:
    allowed | denied | timed_out | parked | cancelled."""

    request_id: str
    session_id: str
    conversation_id: str
    status: str
    scope: str | None = None
    answered_by: str | None = None


#: Scopes a user may answer a permission request with: this call only, "always" for the requesting
#: agent, "always" for it and every agent below it (``scigent.permissions.broker.SCOPES``).
PERMISSION_SCOPES: tuple[str, ...] = ("once", "node", "subtree")


@dataclass(frozen=True, slots=True)
class FolderContract:
    """An exclusive access contract (owner decision Q1): access to ``folder`` and every subfolder,
    outside the session's active directory. Granted and revoked ONLY by the user (Settings, Access
    contracts); ``write=False`` is read-only access. Children inherit and can only narrow (Q2)."""

    session_id: str
    folder: str
    write: bool
    granted_at: float = 0.0


@dataclass(frozen=True, slots=True)
class CodeDevStatus:
    """A code session's directory and edit buffer, for the composer's active-dir chip (host: the
    session row's ``active_dir`` / ``write_root`` + the code-dev runtime's ``BufferStatus``).

    ``root`` is the directory whose daemons serve the session (maybe an ancestor of ``active_dir``);
    the counts cover that whole root. ``failed_regions`` stays until the conflict is resolved."""

    session_id: str
    active_dir: str
    write_root: str | None = None
    root: str | None = None
    pending_regions: int = 0
    pending_bytes: int = 0
    failed_regions: int = 0
    last_flush_ts: float | None = None
    #: the directory no longer exists (tools refuse; nothing moves on its own)
    dir_missing: bool = False

    @property
    def state(self) -> CodeDevState:
        if self.dir_missing:
            return "missing"
        if self.failed_regions > 0:
            return "failed"
        if self.pending_regions > 0:
            return "pending"
        return "flushed"

    @property
    def label(self) -> str:
        """The chip text: the directory's last component (the drive / root itself when it has none)."""
        path = self.active_dir.rstrip("\\/")
        tail = path.replace("\\", "/").rsplit("/", 1)[-1]
        return tail or self.active_dir or "?"


@dataclass(frozen=True, slots=True)
class CoreStatus:
    state: CoreState
    message: str = ""


# --------------------------------------------------------------------------------------------------
# Delegation
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChildSummary:
    """One delegated child / background run of a host session (host: ``ChildSessionSummary``).

    The fan-out tree is ``parent_id`` edges (a child may itself delegate) plus ``fanout_id``, which
    groups siblings launched by one ``delegate_parallel`` call.
    """

    id: str  # the child's own session id (its transcript loads with ``load_transcript``)
    parent_id: str
    root_id: str
    title: str
    persona: str | None = None
    kind: ChildKind = "delegate"
    status: ChildStatus = "running"
    fanout_id: str | None = None
    depth: int = 1
    current_tool: str | None = None
    progress: float | None = None  # 0..1 when known
    iterations_used: int = 0
    iterations_max: int | None = None
    cost_usd: float = 0.0
    last_message_preview: str | None = None
    error: str | None = None
    started_at: float = 0.0
    finished_at: float | None = None
    can_stop: bool = True
    can_resume: bool = False
    tokens: int | None = None  # additive (integrate): total tokens used when the core knows them
    #: a code-session child's directory (absolute) and its short form relative to its parent's
    #: (``.`` / ``./sub``; else ``~/..`` or the absolute path); None outside code sessions
    active_dir: str | None = None
    active_dir_label: str | None = None
    #: the child's open contract unit: criteria met / total of its latest criteria version
    #: (``StateDB.ledger_unit_progress``); total 0 = no criteria
    contract_met: int = 0
    contract_total: int = 0

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_CHILD_STATUSES


@dataclass(frozen=True, slots=True)
class ChildProgress:
    """A light per-child tick between full upserts (tool started, iteration done, cost delta)."""

    child_id: str
    parent_id: str
    progress: float | None = None
    current_tool: str | None = None
    iterations_used: int | None = None
    cost_usd: float | None = None
    message: str | None = None
    tokens: int | None = None  # additive (integrate)


# --------------------------------------------------------------------------------------------------
# Workspace
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FileEntry:
    path: str  # workspace-relative POSIX path ("" is the root)
    name: str
    kind: FileKind
    size: int = 0
    mtime: float = 0.0

    @property
    def is_dir(self) -> bool:
        return self.kind == "dir"


@dataclass(frozen=True, slots=True)
class FileContent:
    """A file read. Text kinds carry ``text``; image/svg/pdf/binary carry ``data``."""

    path: str
    kind: FileKind
    size: int
    text: str | None = None
    data: bytes | None = None
    truncated: bool = False
    language: str | None = None  # pygments lexer alias for code
    mime: str | None = None


@dataclass(frozen=True, slots=True)
class Artifact:
    """A session-ledger ``artifact`` node whose path is a workspace file — usually a figure or table."""

    ref: str
    label: str
    path: str  # workspace-relative when inside the workspace, else absolute
    kind: FileKind = "binary"
    updated_at: float = 0.0
    caption: str | None = None


#: The session-ledger vocabularies (``scigent.state.session_ledger``), duplicated as plain data so this
#: module never imports the core; ``tests/qt/core`` asserts they match.
LEDGER_NODE_KINDS: tuple[str, ...] = (
    "goal",
    "question",
    "decision",
    "fact",
    "result",
    "artifact",
    "note",
    "group",
    "contract",
    "criteria",
    "criterion",
    "sub_result",
    "update",
    "issue",
    "verdict",
    "unit",
)
#: The kinds a writer (the agent's ``ledger`` tool, the user) may create: exactly these seven. ``group``
#: is minted only by the fold pass; the contract-unit kinds only by the reply-envelope machinery.
AUTHORED_LEDGER_NODE_KINDS: tuple[str, ...] = ("goal", "question", "decision", "fact", "result", "artifact", "note")
LEDGER_SOURCE_KINDS: tuple[str, ...] = ("turn", "tool", "delegation", "user", "file", "fold", "envelope", "check")
LEDGER_NODE_STATUSES: tuple[str, ...] = ("active", "resolved", "superseded")
#: Kinds drawn / rendered collapsed (one card); their members point at them via ``folded_into``.
COLLAPSED_LEDGER_KINDS: tuple[str, ...] = ("group", "unit")
#: A stored ``verdict`` node's title.
LEDGER_VERDICTS: tuple[str, ...] = ("met", "unmet", "unknown")
#: ``LedgerNode.verdict`` values: a stored verdict, or ``pending`` while a criterion has none yet.
LEDGER_VERDICT_STATES: tuple[str, ...] = ("met", "unmet", "unknown", "pending")
#: Graph-visibility data (``state.session_ledger.ledger_graph_visible``): these kinds / sources never
#: draw — verdicts show as a dot on their criterion; tool and delegation nodes are legacy machine
#: history (delegations live in the Subagents tab).
LEDGER_GRAPH_HIDDEN_KINDS: tuple[str, ...] = ("verdict",)
LEDGER_GRAPH_HIDDEN_SOURCES: tuple[str, ...] = ("tool", "delegation")
#: A legacy tool-step fold group's ``source_ref`` prefix (hidden with the tool nodes it folds).
_LEDGER_LEAF_FOLD_PREFIX = "fold:leaf:"
#: The statuses a user may set from the UI (superseding needs a replacement node; the agent does it).
LEDGER_USER_STATUSES: tuple[str, ...] = ("active", "resolved")
#: ``@ledger:<node_id>`` — how a composer message references a ledger node of its own session
#: (resolved by ``kernel.ledger_refs``; ``state.session_ledger.LEDGER_REF_TOKEN_RE`` is the parser).
LEDGER_REF_PREFIX = "@ledger:"
#: Shown on a disabled "Fork from here" in a delegated worker's ledger (``branch_session`` refuses them).
LEDGER_FORK_BLOCK_DELEGATE = "A delegated worker session cannot be forked; fork its parent session instead."


def ledger_ref_token(node_id: str) -> str:
    """The composer token that makes a message carry ledger node ``node_id`` (and its subtree)."""
    return f"{LEDGER_REF_PREFIX}{node_id}"


@dataclass(frozen=True, slots=True)
class LedgerNode:
    """One session-ledger node (``state.session_ledger.LedgerNode``, anchor flattened).

    ``session_id`` / ``turn_id`` / ``message_id`` / ``message_uuid`` are the node's SOURCE ANCHOR:
    "Fork from here" cuts the session there, "Jump to turn" scrolls the transcript to
    ``message_id`` (the persisted item ``msg_<message_id>``). Timestamps are epoch seconds.

    ``folded_into`` names the ``group`` node this node is folded under (LEDGER_ONLY.md 4.3): a member
    keeps its structural ``parent_id`` but is DISPLAYED under its group, its subtree with it.
    ``title_pinned`` is set on a group the model (or user) retitled. A closed contract unit works the
    same way: its ``contract`` node is folded into a ``unit`` node.

    ``verdict`` (``LEDGER_VERDICT_STATES``) is projected, never authored here: a ``criterion`` carries
    its newest verdict (``verdict_reason`` is that verdict's detail); a ``contract`` / ``unit`` carries
    its unit's aggregate. Every other kind has ``None``.
    """

    node_id: str
    parent_id: str | None
    kind: str  # LEDGER_NODE_KINDS
    status: str  # LEDGER_NODE_STATUSES
    title: str
    detail: str
    source_kind: str  # LEDGER_SOURCE_KINDS
    source_ref: str | None
    session_id: str
    turn_id: int | None
    message_id: int | None
    message_uuid: str | None
    created_at: float
    updated_at: float
    superseded_by: str | None = None
    folded_into: str | None = None
    title_pinned: bool = False
    verdict: str | None = None  # LEDGER_VERDICT_STATES
    verdict_reason: str = ""

    @property
    def is_group(self) -> bool:
        return self.kind == "group"

    @property
    def anchored(self) -> bool:
        """True when the node has a source point to fork at / jump to."""
        return self.turn_id is not None or self.message_id is not None


@dataclass(frozen=True, slots=True)
class Ledger:
    """A session's ledger. EVERY session has one (possibly empty: ``revision == 0``).

    ``nodes`` are in seq (insertion) order; ``total`` counts every node even when the view is
    ``truncated``. ``forkable`` is False for sessions that cannot be branched (delegated workers);
    ``fork_block_reason`` then says why (shown on the disabled "Fork from here").

    ``nodes`` holds the full stored set, fold groups AND their members; :meth:`top_level` is the
    folded view (what the graph draws) and :meth:`members` a group's ordered sequence.
    """

    session_id: str
    revision: int
    nodes: tuple[LedgerNode, ...]
    total: int = 0
    active_total: int = 0
    truncated: bool = False
    forkable: bool = True
    fork_block_reason: str | None = None

    def node(self, node_id: str) -> LedgerNode | None:
        return next((n for n in self.nodes if n.node_id == node_id), None)

    def children_of(self, node_id: str | None) -> tuple[LedgerNode, ...]:
        return tuple(n for n in self.nodes if n.parent_id == node_id)

    def subtree(self, node_id: str) -> tuple[tuple[LedgerNode, int], ...]:
        """Every descendant of ``node_id`` with its depth below it (1 = child), depth-first, seq order."""
        kids: dict[str | None, list[LedgerNode]] = {}
        for n in self.nodes:
            kids.setdefault(n.parent_id, []).append(n)
        out: list[tuple[LedgerNode, int]] = []
        seen: set[str] = {node_id}
        stack = [(n, 1) for n in reversed(kids.get(node_id, []))]
        while stack:
            n, depth = stack.pop()
            if n.node_id in seen:  # defensive: the store forbids cycles
                continue
            seen.add(n.node_id)
            out.append((n, depth))
            stack.extend((c, depth + 1) for c in reversed(kids.get(n.node_id, [])))
        return tuple(out)

    def _hidden_by_fold(self, node: LedgerNode, by_id: Mapping[str, LedgerNode]) -> bool:
        """True when ``node`` or a structural ancestor is folded into a (known) group."""
        current: LedgerNode | None = node
        hops = 0
        while current is not None and hops <= 64:
            if current.folded_into is not None and current.folded_into in by_id:
                return True
            current = by_id.get(current.parent_id) if current.parent_id is not None else None
            hops += 1
        return False

    @staticmethod
    def graph_visible(node: LedgerNode) -> bool:
        """Whether ``node`` is drawn at all (the data mirror of ``state.session_ledger.ledger_graph_visible``).

        Hidden: tool / delegation nodes (legacy machine history), ``verdict`` nodes (a dot on their
        criterion), a root ``artifact`` (it lives in the Artifacts tab) and a legacy tool-step fold
        group (``fold:leaf:``). Everything else is visible (legacy goals stay as history).
        """
        if node.source_kind in LEDGER_GRAPH_HIDDEN_SOURCES or node.kind in LEDGER_GRAPH_HIDDEN_KINDS:
            return False
        if node.kind == "artifact" and node.parent_id is None:
            return False
        return not (node.kind == "group" and (node.source_ref or "").startswith(_LEDGER_LEAF_FOLD_PREFIX))

    @staticmethod
    def is_collapsed(node: LedgerNode) -> bool:
        """True for a node drawn as one collapsed card (a fold ``group`` or a closed ``unit``)."""
        return node.kind in COLLAPSED_LEDGER_KINDS

    def top_level(self, *, include_superseded: bool = False) -> tuple[LedgerNode, ...]:
        """The folded top level (``state.session_ledger.top_level_nodes``): graph-visible nodes that are
        not folded and have no folded ancestor — a group or a closed unit counts as one node — in seq
        order, a collapsed node placed at its first member's seq. Superseded nodes are left out unless
        ``include_superseded`` (the graph's "Show superseded")."""
        by_id = {n.node_id: n for n in self.nodes}
        order = {n.node_id: i for i, n in enumerate(self.nodes)}
        first_member: dict[str, int] = {}
        for i, n in enumerate(self.nodes):
            if n.folded_into is not None:
                first_member.setdefault(n.folded_into, i)
        shown = [
            n
            for n in self.nodes
            if (include_superseded or n.status != "superseded")
            and self.graph_visible(n)
            and not self._hidden_by_fold(n, by_id)
        ]
        # A group sorts at its FIRST MEMBER's seq (``render_ledger``): the store mints it later.
        shown.sort(key=lambda n: (first_member.get(n.node_id, order[n.node_id]), order[n.node_id]))
        return tuple(shown)

    def members(self, group_id: str) -> tuple[LedgerNode, ...]:
        """The direct members of group ``group_id`` in seq order (``state.session_ledger.fold_members``:
        superseded members included — they stay in their group)."""
        return tuple(n for n in self.nodes if n.folded_into == group_id)

    def unit_contract(self, unit_id: str) -> LedgerNode | None:
        """The ``contract`` node of a closed unit (the one folded into it); for an OPEN contract id, the
        contract itself. ``None`` when ``unit_id`` names neither."""
        node = self.node(unit_id)
        if node is None:
            return None
        if node.kind == "contract":
            return node
        if node.kind != "unit":
            return None
        return next((n for n in self.nodes if n.folded_into == unit_id and n.kind == "contract"), None)

    def unit_nodes(self, unit_id: str) -> tuple[LedgerNode, ...]:
        """A unit's contract plus its graph-visible descendants, in seq order, superseded included (the
        drill-in pane's "Show superseded" filters them). ``folded_into`` is cleared on every returned
        node so the set lays out as an ordinary tree rooted at the contract. Accepts a ``unit`` id or a
        ``contract`` id (an open unit); empty when neither resolves."""
        contract = self.unit_contract(unit_id)
        if contract is None:
            return ()
        wanted = {contract.node_id} | {n.node_id for n, _depth in self.subtree(contract.node_id)}
        return tuple(
            replace(n, folded_into=None) if n.folded_into is not None else n
            for n in self.nodes
            if n.node_id in wanted and (n.node_id == contract.node_id or self.graph_visible(n))
        )

    def unit_tally(self, unit_id: str) -> tuple[int, int, int, int]:
        """``(met, unmet, unknown, pending)`` over the ACTIVE ``criterion`` nodes of :meth:`unit_nodes`,
        counting their projected ``verdict`` (``None`` counts as pending). Pure counting: the aggregate
        rule lives in ``state.session_ledger.aggregate_verdict``."""
        counts = dict.fromkeys(LEDGER_VERDICT_STATES, 0)
        for n in self.unit_nodes(unit_id):
            if n.kind == "criterion" and n.status == "active":
                state = n.verdict if n.verdict in counts else "pending"
                counts[state] += 1
        return counts["met"], counts["unmet"], counts["unknown"], counts["pending"]

    def folded_count(self, group_id: str) -> int:
        """How many nodes a group hides: its non-superseded, non-group members plus their non-superseded
        descendants (the ``(+n folded)`` of ``render_ledger``)."""
        kids: dict[str, list[LedgerNode]] = {}
        for n in self.nodes:
            if n.parent_id is not None:
                kids.setdefault(n.parent_id, []).append(n)
        seen: set[str] = set()
        stack = list(self.members(group_id))
        count = 0
        while stack:
            n = stack.pop()
            if n.node_id in seen:
                continue
            seen.add(n.node_id)
            if n.status != "superseded" and n.kind != "group":
                count += 1
            stack.extend(kids.get(n.node_id, ()))
        return count

    def ancestors(self, node_id: str) -> tuple[LedgerNode, ...]:
        """Root-first chain of ``node_id``'s ancestors (excluding the node)."""
        by_id = {n.node_id: n for n in self.nodes}
        chain: list[LedgerNode] = []
        cur = by_id.get(node_id)
        seen: set[str] = set()
        while cur is not None and cur.parent_id is not None and cur.parent_id not in seen:
            seen.add(cur.parent_id)
            cur = by_id.get(cur.parent_id)
            if cur is not None:
                chain.append(cur)
        return tuple(reversed(chain))


@dataclass(frozen=True, slots=True)
class SessionUsage:
    """Cumulative token / cost totals of one session (the cost ledger, host + its own children)."""

    session_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_create_tokens: int = 0
    cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_create_tokens


@dataclass(frozen=True, slots=True)
class CapacitySnapshot:
    """Read-only view of the process-wide capacity manager (``scigent.runtime.capacity``)."""

    enabled: bool
    pressure: str | None = None  # "green" | "yellow" | "red" (memory pressure), None when unknown
    in_use_mb: float = 0.0  # weighted process slots in use
    capacity_mb: float = 0.0
    held: int = 0  # live claude processes holding a permit
    queued: int = 0  # processes waiting for a permit
    paused: bool = False  # admission paused (sustained red pressure)
    max_live_sessions: int | None = None
    max_children_per_fanout: int | None = None
    effective_children_per_fanout: int | None = None  # below max while rate-limit back-off is active
    backoff_alpha: float | None = None  # AIMD factor: 1.0 = no back-off, < 1 = backing off

    @property
    def backing_off(self) -> bool:
        return self.backoff_alpha is not None and self.backoff_alpha < 0.999


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """``CoreFacade.usage_snapshot``: per-session tokens + the capacity manager's live state."""

    sessions: tuple[SessionUsage, ...] = ()
    capacity: CapacitySnapshot | None = None
    taken_at: float = 0.0


#: Plan-usage thresholds (throttling plan layer B): soft = warn (amber), hard = stop (red).
PLAN_USAGE_SOFT: Final = 0.80
PLAN_USAGE_HARD: Final = 0.95


@dataclass(frozen=True, slots=True)
class PlanUsageWindow:
    """One subscription rate-limit window as last reported by the CLI (``rate_limit_event``)."""

    key: str  # "five_hour" | "seven_day"
    label: str  # "5-hour" | "Weekly"
    utilization: float  # 0..1 as reported (may exceed 1; the UI clamps)
    resets_at: float | None = None  # epoch seconds
    status: str = "allowed"  # raw CLI status word


@dataclass(frozen=True, slots=True)
class PlanUsage:
    """``CoreFacade.plan_usage``: the plan windows, ordered five_hour then seven_day."""

    windows: tuple[PlanUsageWindow, ...] = ()
    observed_at: float = 0.0


#: What the chat's usage banner shows (:attr:`UsageLimitState.banner`).
UsageBanner: TypeAlias = Literal["none", "soft", "hard", "parked"]
#: The session statuses a park writes (``scigent.runtime.park.PARK_STATUSES``), as plain data so this
#: module never imports the core (``tests/qt/core/test_real_core.py`` checks they match).
PARKED_STATUSES: frozenset[str] = frozenset({"paused_quota", "paused_memory", "paused_budget"})


@dataclass(frozen=True, slots=True)
class UsageLimitState:
    """``CoreFacade.usage_state``: the usage governor's level plus whether THIS session is parked.

    ``level`` is global (one subscription; throttling plan B): ``"ok"`` below :data:`PLAN_USAGE_SOFT`,
    ``"soft"`` (new children wait, running work is asked to wind down), ``"hard"`` from
    :data:`PLAN_USAGE_HARD` (running work is parked). ``window`` names the window that decided it
    (``"five_hour"`` | ``"seven_day"``); ``parked`` is the session's own ``paused_quota`` /
    ``paused_memory`` / ``paused_budget`` status, else None. Nothing resumes on its own: the user's next message does.
    """

    level: str = "ok"  # "ok" | "soft" | "hard"
    utilization: float | None = None  # 0..1 of ``window`` (None = no sample / a status-only signal)
    window: str | None = None
    resets_at: float | None = None  # epoch seconds
    parked: str | None = None

    @property
    def banner(self) -> UsageBanner:
        """``"parked"`` (the session's own state wins) > ``"hard"`` > ``"soft"`` > ``"none"``."""
        if self.parked in PARKED_STATUSES:
            return "parked"
        if self.level == "hard":
            return "hard"
        if self.level == "soft":
            return "soft"
        return "none"


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    """``CoreFacade.provider_usage``: one configured model provider's usage, for the rail meter.

    ``windows`` are the provider's rate-limit windows when it reports them (Claude's 5-hour / weekly
    plan windows); without them only ``tokens_today`` (cost-ledger sum since local midnight) is known.
    ``tokens_total`` is the lifetime ledger sum: a configured provider that was never used has 0 there,
    and the rail meter leaves it out (see :attr:`ever_used`).
    """

    key: str  # meter identity of a ledger provider: "claude" (claude_code / anthropic rows) | "openai" | ...
    name: str  # "Claude"
    short: str  # 1-2 letter mark: "C"
    windows: tuple[PlanUsageWindow, ...] = ()
    tokens_today: int = 0
    tokens_total: int = 0  # lifetime (every ledger row, not just today)

    @property
    def limit_known(self) -> bool:
        return bool(self.windows)

    @property
    def ever_used(self) -> bool:
        """Used at least once: lifetime or today's tokens, or plan windows (only reported after a call)."""
        return self.tokens_total > 0 or self.tokens_today > 0 or bool(self.windows)


@dataclass(frozen=True, slots=True)
class ContextFill:
    """``CoreFacade.context_fill``: how full the session's context is (the composer's ring).

    ``used`` = the prompt size of the session's latest host call (input + cache tokens); ``window`` =
    the model's real context window; ``budget`` = the effective context budget (the user's
    ``context_budget_tokens`` capped by the window) that drives compression. ``budget`` 0 = not
    reported: the window is the limit. The ring fills against :attr:`limit`. Thresholds:
    :data:`PLAN_USAGE_SOFT` (amber), :data:`PLAN_USAGE_HARD` (red).
    """

    used: int
    window: int
    budget: int = 0

    @property
    def limit(self) -> int:
        """The effective budget, never above the window; the window when no budget is reported."""
        if self.budget > 0 and (self.window <= 0 or self.budget < self.window):
            return self.budget
        return self.window

    @property
    def fraction(self) -> float:
        """``used / limit`` clamped to 0..1 (0 for an unknown window)."""
        limit = self.limit
        if self.window <= 0 or limit <= 0:
            return 0.0
        return max(0.0, min(1.0, self.used / limit))


@dataclass(frozen=True, slots=True)
class ShareExport:
    """``CoreFacade.export_share``: a static, self-contained HTML snapshot of a session (transcript +
    ledger tree, no script), ready to write to the file the user picks."""

    filename: str  # suggested file name for the save dialog
    html: str
    report_summary: str  # one line, e.g. RedactionReport.summary()


# --------------------------------------------------------------------------------------------------
# Stored data (the data browser: DECISIONS_2026-12-24 "Memory as sole truth, and a data browser")
# --------------------------------------------------------------------------------------------------

#: Rows per page of the data browser's table view (``CoreFacade.read_data_page``).
DATA_PAGE_SIZE: Final = 200
MemoryScope: TypeAlias = Literal["project", "user"]
DataColumnKind: TypeAlias = Literal["text", "json", "number", "bool", "time", "binary", "other"]


@dataclass(frozen=True, slots=True)
class DataColumn:
    name: str
    type_name: str = ""
    kind: DataColumnKind = "other"
    primary_key: bool = False


@dataclass(frozen=True, slots=True)
class DataTable:
    """One browsable table of the state DB (``CoreFacade.list_data_tables``): its NAME only. Columns
    arrive with the table's first page; rows are counted only on request (``read_data_row_count``)."""

    name: str


@dataclass(frozen=True, slots=True)
class DataPage:
    """One read-only page of a table (``CoreFacade.read_data_page``). ``rows`` hold display strings
    ALREADY secret-redacted by the core (JSON pretty-printed); None = SQL NULL. ``has_more`` = a row
    exists past this page (the core fetched one extra row; it never counts the table for a page)."""

    table: str
    columns: tuple[DataColumn, ...]
    rows: tuple[tuple[str | None, ...], ...]
    offset: int = 0
    limit: int = DATA_PAGE_SIZE
    has_more: bool = False
    query: str = ""


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    """One standing-context memory entry (``CoreFacade.list_memory_entries``): a project fact
    (``scope="project"``) or a USER.md preference (``scope="user"``). ``content`` is redacted.

    Project facts only: ``pinned`` and ``reinforcement_count`` are the fact's standing, and ``in_prompt``
    says it fits its project's L5 block (the ~2k-token budget the session snapshot applies)."""

    scope: MemoryScope
    id: int
    content: str
    category: str = ""
    updated_at: str = ""
    project_name: str | None = None
    pinned: bool = False
    reinforcement_count: int = 0
    in_prompt: bool = False


# --------------------------------------------------------------------------------------------------
# The facade
# --------------------------------------------------------------------------------------------------


class CoreError(RuntimeError):
    """A facade call failed in a way the UI should show (message is user-presentable)."""


class SessionNotFound(CoreError):
    pass


@runtime_checkable
class CoreFacade(Protocol):
    """Everything the Qt UI may ask of the core. See the module docstring for threading rules.

    Lifecycle: ``start(hub)`` is called once on a worker thread after the splash is shown; it must
    post ``coreStatusChanged(ready)`` (or raise). ``shutdown()`` is called once after the event loop
    exits. All other methods may raise :class:`CoreError` (shown to the user) or
    :class:`SessionNotFound`.
    """

    # lifecycle ---------------------------------------------------------------------------------
    def start(self, hub: EventHub) -> None: ...
    def shutdown(self) -> None: ...

    # sessions ----------------------------------------------------------------------------------
    def list_sessions(self, *, include_archived: bool = False, limit: int = 100) -> list[SessionSummary]:
        """The newest ``limit`` sessions in :func:`sorted_by_sort_key` order: the unplaced rows
        first, newest first, then the placed ones by ascending ``sort_key`` (keys are per project
        bucket, so the order WITHIN a bucket is the manual one)."""
        ...

    def create_session(
        self,
        *,
        runtime: Mapping[str, object] | None = None,
        persona: str | None = None,
        active_dir: str | None = None,
    ) -> SessionSummary:
        """A new root session. ``persona`` None = the default host; :data:`CODE_PERSONA` starts a code
        session and REQUIRES ``active_dir`` (an existing absolute directory the user picked), which is
        refused for any other persona. :class:`CoreError` when refused. Posts ``sessionUpserted``."""
        ...

    def archive_session(self, session_id: str, archived: bool = True) -> SessionSummary: ...
    def rename_session(self, session_id: str, title: str) -> SessionSummary: ...

    # projects ----------------------------------------------------------------------------------
    def list_projects(self) -> list[ProjectSummary]:
        """The user's projects in :func:`sorted_by_sort_key` order: the unplaced ones first, in
        creation order, then the placed ones by ascending ``sort_key`` (never the default/unfiled
        bucket)."""
        ...

    def create_project(self, name: str) -> ProjectSummary:
        """:class:`CoreError` for an empty / over-long / duplicate (casefolded) label. Posts ``projectsChanged``."""
        ...

    def rename_project(self, project_id: str, name: str) -> ProjectSummary:
        """:class:`CoreError` as for create, or when not found. Posts ``projectsChanged`` + ``sessionsChanged``."""
        ...

    def delete_project(self, project_id: str) -> list[str]:
        """Delete the project; its sessions move to no project (never deleted). Returns the moved
        session ids. :class:`CoreError` ("busy") while a member runs. Posts ``projectsChanged`` +
        ``sessionsChanged``."""
        ...

    def move_session_to_project(
        self, session_id: str, project_id: str | None, index: int | None = None
    ) -> SessionSummary:
        """File the session under ``project_id`` (None = no project). With ``index``, also place it
        at that position of the target bucket's listed (non-archived) sessions, clamped to the
        bucket's length; the bucket's manual order persists (see :meth:`reorder_sessions`). Without
        it, a session that changes bucket keeps no manual position there (it lists at the top, see
        :func:`sorted_by_sort_key`); one that stays in its bucket keeps its position. Posts
        ``sessionUpserted`` (and ``sessionsChanged`` when ``index`` reorders the bucket)."""
        ...

    def reorder_sessions(self, project_id: str | None, ordered_ids: list[str]) -> None:
        """Persist the manual order of the sessions in bucket ``project_id`` (None = no project):
        ``ordered_ids`` take positions 0..n-1 in that order; bucket members not named keep their
        relative order after them (an unplaced one stays unplaced, so it lists first). Ids not in the bucket are
        ignored. :class:`CoreError` for an unknown project. Posts ``sessionsChanged``."""
        ...

    def reorder_projects(self, ordered_ids: list[str]) -> None:
        """Persist the manual order of the user's projects, with the same rules as
        :meth:`reorder_sessions` (unknown ids ignored). Posts ``projectsChanged``."""
        ...

    # chat --------------------------------------------------------------------------------------
    def load_transcript(self, session_id: str, *, before: str | None = None, limit: int = 50) -> TranscriptPage: ...
    def turn_status(self, session_id: str) -> TurnStatus: ...
    def send_message(self, session_id: str, text: str, *, attachments: Sequence[str] = ()) -> SendResult: ...
    def run_slash_command(self, session_id: str, name: str, arguments: str = "") -> SendResult: ...
    def interrupt(self, session_id: str) -> bool: ...
    def list_slash_commands(self, session_id: str | None = None) -> list[SlashCommand]: ...
    def get_runtime_controls(self, session_id: str) -> RuntimeControls: ...
    def set_runtime_controls(self, session_id: str, changes: Mapping[str, object]) -> RuntimeControls: ...
    def list_runtime_profiles(self, session_id: str) -> list[RuntimeProfile]:
        """The runtime profiles offered for the session (``RUNTIME_PROFILES`` whose models it offers)."""
        ...

    def get_throttle_mode(self, session_id: str) -> ThrottleMode:
        """The session's throttle mode (``DEFAULT_THROTTLE_MODE`` until one is set)."""
        ...

    def set_throttle_mode(self, session_id: str, mode: ThrottleMode | int) -> ThrottleMode:
        """Store the session's throttle mode; :class:`CoreError` for an int outside 0..3."""
        ...

    # delegation --------------------------------------------------------------------------------
    def list_children(self, session_id: str) -> list[ChildSummary]: ...
    def stop_child(self, child_id: str) -> bool: ...
    def resume_child(self, child_id: str) -> bool: ...
    def load_child_transcript(self, child_id: str, *, before: str | None = None, limit: int = 50) -> TranscriptPage: ...

    # workspace ---------------------------------------------------------------------------------
    def list_files(self, session_id: str, path: str = "") -> list[FileEntry]: ...
    def search_files(self, session_id: str, query: str, *, limit: int = 50) -> list[FileEntry]: ...
    def read_file(self, session_id: str, path: str, *, max_bytes: int = 8_000_000) -> FileContent: ...
    def file_path(self, session_id: str, path: str) -> Path | None: ...
    def list_artifacts(self, session_id: str) -> list[Artifact]:
        """Non-superseded ledger ``artifact`` nodes whose detail line 1 is a path inside the session
        workspace, in seq order (ref = node_id, label = title, path = workspace-relative)."""
        ...

    def get_ledger(self, session_id: str) -> Ledger: ...
    def get_ledger_node(self, session_id: str, node_id: str) -> LedgerNode | None: ...
    def add_ledger_node(
        self, session_id: str, *, title: str, detail: str = "", kind: str = "note", parent_id: str | None = None
    ) -> LedgerNode:
        """A USER-written node (``source_kind='user'``). Anchored at the parent's anchor when given,
        else at the session's latest user message. Posts ``workspaceChanged(sid, "ledger")``."""
        ...

    def set_ledger_node_status(self, session_id: str, node_id: str, status: str) -> LedgerNode:
        """Set a node ``active`` / ``resolved`` (LEDGER_USER_STATUSES). Posts ``workspaceChanged``."""
        ...

    def fork_from_ledger_node(self, session_id: str, node_id: str) -> str:
        """ "Fork from here": a user-initiated branch of ``session_id`` cut at the node's source
        anchor. Returns the new session id (already in the rail: ``sessionUpserted`` is posted)."""
        ...

    # share -------------------------------------------------------------------------------------
    def export_share(self, session_id: str, *, include_tool_results: bool = False) -> ShareExport:
        """Build the session's static HTML share export (CPU-heavy: call off the GUI thread). Writes
        nothing; the caller saves ``html``. ``SessionNotFound`` for a missing/foreign session."""
        ...

    # usage -------------------------------------------------------------------------------------
    def usage_snapshot(self, session_ids: Sequence[str] = ()) -> UsageSnapshot | None:
        """Tokens for ``session_ids`` + capacity state (read-only; None = this core cannot report)."""
        ...

    def plan_usage(self) -> PlanUsage | None:
        """The latest plan-window utilisation (cheap, non-blocking; None = no data yet)."""
        ...

    def provider_usage(self) -> tuple[ProviderUsage, ...]:
        """Every configured (or ever-used) model provider's usage, Claude first. Never raises."""
        ...

    def context_fill(self, session_id: str) -> ContextFill | None:
        """How full the session's context budget is, with the real window (None = unknown / no turn yet).
        Cheap read."""
        ...

    # permissions (throttling plan §D; owner decisions Q1/Q2) ----------------------------------------
    def pending_permissions(self, session_id: str) -> list[PermissionPrompt]:
        """Open permission requests in ``session_id``'s subtree, oldest first (re-shown after a reload,
        a session switch or a park). Live ones arrive as ``permissionRequested``. Never raises."""
        ...

    def answer_permission(
        self,
        request_id: str,
        *,
        allow: bool,
        scope: str = "once",
        edited_input: Mapping[str, object] | None = None,
        reason: str = "",
    ) -> bool:
        """The USER's answer to a ``permissionRequested`` card (``scope`` in :data:`PERMISSION_SCOPES`).
        False when the request is no longer pending (answered, timed out, parked)."""
        ...

    def list_access_contracts(self, session_id: str) -> list[FolderContract]:
        """The session's own user-granted folder contracts, sorted by folder. Never raises."""
        ...

    def grant_access_contract(self, session_id: str, folder: str, *, write: bool = False) -> FolderContract:
        """USER-ONLY: grant ``session_id`` access to the absolute ``folder`` and its subfolders. Only the
        UI calls this (never an agent). :class:`CoreError` when refused (relative path, a system path for
        writing, outside the parent's reach for a child)."""
        ...

    def revoke_access_contract(self, session_id: str, folder: str) -> bool:
        """USER-ONLY: drop the session's contract over ``folder``. False when there was none."""
        ...

    def usage_state(self, session_id: str) -> UsageLimitState:
        """The usage governor's level and whether ``session_id`` is parked (the chat's usage banner).
        Cheap; never raises (nothing known = ``UsageLimitState()``)."""
        ...

    # code sessions (code-dev plan I8; owner decisions Q1/Q2) -------------------------------------
    def get_code_dev_status(self, session_id: str) -> CodeDevStatus | None:
        """The code session's directory and buffer (None for a session that is not a code session).
        Cheap; live changes arrive as ``codeDevStatusChanged``."""
        ...

    def set_active_dir(self, session_id: str, path: str) -> SessionSummary:
        """USER-ONLY: move a code session to the existing absolute directory ``path`` (the chip's folder
        chooser). :class:`CoreError` while a turn runs, on a non-code or delegated session, or for an
        unusable directory. Posts ``sessionUpserted`` + ``codeDevStatusChanged``."""
        ...

    def set_write_root(self, session_id: str, path: str) -> SessionSummary:
        """USER-ONLY (never a tool): set where the code session's writes are pre-approved. A child's may
        only narrow its parent's. :class:`CoreError` when refused. Posts ``sessionUpserted`` +
        ``codeDevStatusChanged``."""
        ...

    # stored data (the data browser; READ-ONLY except the memory edits) ---------------------------
    def list_data_tables(self) -> list[DataTable]:
        """The browsable tables of the state DB by NAME only (no columns, no counts; the excluded
        tables such as ``messages`` never appear), read on a read-only connection."""
        ...

    def read_data_page(self, table: str, *, offset: int = 0, limit: int = DATA_PAGE_SIZE, query: str = "") -> DataPage:
        """One read-only page of ``table`` with its columns (no row count: ``has_more`` instead);
        ``query`` = case-insensitive substring over its text / JSON columns. Values are secret-redacted.
        :class:`CoreError` for an unknown or excluded table."""
        ...

    def read_data_row_count(self, table: str, *, query: str = "") -> int:
        """The rows of ``table`` matching ``query`` (all without one): a ``count(*)``, run only when the
        user asks for it. :class:`CoreError` for an unknown or excluded table."""
        ...

    def list_memory_entries(self) -> list[MemoryEntry]:
        """The user's memory: USER.md preferences first, then project facts grouped by project, each
        project's in L5 selection order (pinned, reinforcement, recency) with ``in_prompt`` set."""
        ...

    def edit_memory_entry(self, scope: MemoryScope, entry_id: int, content: str) -> None:
        """USER-ONLY: supersede one memory entry through the memory API (never raw SQL).
        :class:`CoreError` when refused (gone, not the user's, empty or unsafe text)."""
        ...

    def delete_memory_entry(self, scope: MemoryScope, entry_id: int) -> None:
        """USER-ONLY: retract one memory entry through the memory API. :class:`CoreError` when refused."""
        ...

    def set_memory_entry_pinned(self, scope: MemoryScope, entry_id: int, pinned: bool) -> None:
        """USER-ONLY: pin or unpin one project fact through the memory API. :class:`CoreError` when
        refused (a USER.md preference, gone, not the user's)."""
        ...


#: The facade method names, for structural tests (every core must implement all of them).
FACADE_METHODS: tuple[str, ...] = tuple(
    name for name in CoreFacade.__dict__ if not name.startswith("_") and callable(CoreFacade.__dict__[name])
)
