"""Session-host frame and read shapes -> Qt ``contracts`` dataclasses. Pure: no Qt, no DB, no gateway, no I/O.

RealCore reuses the session host's single implementation of turn streaming, tool cards, child
streams, wake narration and notifications (``scigent.session_host``: they publish frames through a
``FramePublisher``). This module is the other half of that assembly seam: it maps those frames, and the
host's serialized read shapes (``list_items`` flat items, ``SessionListItem``, ``ChildSessionSummary``
plus the raw ``session_activity`` row), onto the Qt contract. It never re-derives a host rule; every
decision it makes is about the *Qt* shape (item ids for live segments, which hub signal to post).

Everything here is deterministic and unit-tested in ``tests/qt/core``.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any, Protocol

from scigent.platforms.qt.contracts import (
    AssistantText,
    ChildProgress,
    ChildSummary,
    CodeDevStatus,
    FileKind,
    Notification,
    PermissionPrompt,
    PermissionResolution,
    PlanUsage,
    PlanUsageWindow,
    ProjectSummary,
    SessionSummary,
    SystemNotice,
    Thinking,
    ToolCall,
    ToolResult,
    TranscriptItem,
    TurnStatus,
    UserText,
)

logger = logging.getLogger(__name__)

# The frame vocabulary is owned by ``scigent.session_host.frames``; these mirror it so this module
# stays import-light (no session host / gateway stack). ``test_wire_vocabulary_matches_the_host`` pins
# equality.
EVT_TEXT_DELTA = "response.output_text.delta"
EVT_ITEM_DONE = "response.output_item.done"
EVT_RESPONSE_FAILED = "response.failed"
EVT_INPUT_CONSUMED = "session.input.consumed"
EVT_RESPONSE_CREATED = "response.created"
EVT_RESPONSE_COMPLETED = "response.completed"
EVT_USAGE = "session.usage"
EVT_SESSION_HEARTBEAT = "session.heartbeat"
EVT_RESPONSE_HEARTBEAT = "response.heartbeat"
EVT_SESSION_STATUS = "session.status"
EVT_REASONING_STARTED = "response.reasoning.started"
EVT_REASONING_DELTA = "response.reasoning_text.delta"
EVT_SESSION_PHASE = "session.phase"
EVT_CHILD_SESSION_UPDATED = "session.child_session.updated"
EVT_NOTIFICATION = "session.notification"
EVT_PERMISSION_REQUESTED = "session.permission.requested"
EVT_PERMISSION_RESOLVED = "session.permission.resolved"

WIRE_EVENTS: dict[str, str] = {
    "EVT_TEXT_DELTA": EVT_TEXT_DELTA,
    "EVT_ITEM_DONE": EVT_ITEM_DONE,
    "EVT_RESPONSE_FAILED": EVT_RESPONSE_FAILED,
    "EVT_INPUT_CONSUMED": EVT_INPUT_CONSUMED,
    "EVT_RESPONSE_CREATED": EVT_RESPONSE_CREATED,
    "EVT_RESPONSE_COMPLETED": EVT_RESPONSE_COMPLETED,
    "EVT_USAGE": EVT_USAGE,
    "EVT_SESSION_HEARTBEAT": EVT_SESSION_HEARTBEAT,
    "EVT_RESPONSE_HEARTBEAT": EVT_RESPONSE_HEARTBEAT,
    "EVT_SESSION_STATUS": EVT_SESSION_STATUS,
    "EVT_REASONING_STARTED": EVT_REASONING_STARTED,
    "EVT_REASONING_DELTA": EVT_REASONING_DELTA,
    "EVT_SESSION_PHASE": EVT_SESSION_PHASE,
    "EVT_CHILD_SESSION_UPDATED": EVT_CHILD_SESSION_UPDATED,
    "EVT_NOTIFICATION": EVT_NOTIFICATION,
    "EVT_PERMISSION_REQUESTED": EVT_PERMISSION_REQUESTED,
    "EVT_PERMISSION_RESOLVED": EVT_PERMISSION_RESOLVED,
}

#: Upper bound on per-session live state kept by :class:`WireTranslator` (fan-out children included).
MAX_TRACKED_STREAMS = 512


class HubLike(Protocol):
    """The two EventHub methods a core uses (keeps this module Qt-free and testable)."""

    def post(self, name: str, *args: Any) -> None: ...
    def post_delta(self, session_id: str, item_id: str, kind: str, delta: str) -> None: ...


# --------------------------------------------------------------------------------------------------
# Content blocks
# --------------------------------------------------------------------------------------------------


def blocks_text(content: Any) -> str:
    """Join the text of an omnigent content-block array (``input_text`` / ``output_text`` / ``text``)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        b["text"]
        for b in content
        if isinstance(b, Mapping)
        and b.get("type") in ("input_text", "output_text", "text")
        and isinstance(b.get("text"), str)
    ]
    return "".join(parts)


def blocks_attachments(content: Any) -> tuple[str, ...]:
    """Labels of the attachment blocks (``input_file`` / ``input_image``) merged onto a user item."""
    if not isinstance(content, list):
        return ()
    out: list[str] = []
    for b in content:
        if not isinstance(b, Mapping) or b.get("type") not in ("input_file", "input_image"):
            continue
        label = b.get("filename") or b.get("file_id") or b.get("path") or b.get("type")
        out.append(str(label))
    return tuple(out)


# --------------------------------------------------------------------------------------------------
# Persisted items (``/items`` flat wire dicts, ``ConversationItemModel.to_api_dict``) -> contracts
# --------------------------------------------------------------------------------------------------


def wire_item_to_contract(session_id: str, wire: Mapping[str, Any]) -> TranscriptItem | None:
    """One flat ``/items`` dict -> a contract item (``None`` for a shape the Qt UI does not render)."""
    item_id = str(wire.get("id") or "")
    if not item_id:
        return None
    kind = wire.get("type")
    resp = wire.get("response_id")
    if kind == "message":
        role = wire.get("role")
        content = wire.get("content")
        text = blocks_text(content)
        if role == "user":
            if item_id.endswith("_notice"):
                return SystemNotice(id=item_id, session_id=session_id, response_id=resp, text=text, kind="notice")
            return UserText(
                id=item_id,
                session_id=session_id,
                response_id=resp,
                text=text,
                attachments=blocks_attachments(content),
            )
        return AssistantText(id=item_id, session_id=session_id, response_id=resp, text=text)
    if kind == "function_call":
        return ToolCall(
            id=item_id,
            session_id=session_id,
            response_id=resp,
            call_id=str(wire.get("call_id") or ""),
            name=str(wire.get("name") or ""),
            arguments=str(wire.get("arguments") or "{}"),
            status="completed",
            persona=wire.get("model"),
        )
    if kind == "function_call_output":
        return ToolResult(
            id=item_id,
            session_id=session_id,
            response_id=resp,
            call_id=str(wire.get("call_id") or ""),
            output=str(wire.get("output") or ""),
            is_error=bool(wire.get("is_error")),
        )
    if kind == "reasoning":
        duration = wire.get("duration")
        return Thinking(
            id=item_id,
            session_id=session_id,
            response_id=resp,
            text=str(wire.get("text") or ""),
            duration_s=float(duration)
            if isinstance(duration, (int, float)) and not isinstance(duration, bool)
            else None,
        )
    if kind == "error":
        return SystemNotice(
            id=item_id,
            session_id=session_id,
            response_id=resp,
            text=str(wire.get("message") or "The turn failed."),
            level="error",
            kind="turn_failed",
        )
    return None


def wire_items_oldest_first(
    session_id: str, data: Iterable[Mapping[str, Any]], *, newest_first: bool
) -> tuple[TranscriptItem, ...]:
    """Map a page's ``data`` to contract items, oldest-first (the ``/items`` page is newest-first)."""
    rows = list(data)
    if newest_first:
        rows.reverse()
    items = (wire_item_to_contract(session_id, w) for w in rows)
    return tuple(i for i in items if i is not None)


# --------------------------------------------------------------------------------------------------
# Session rail
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProjectIndex:
    """``SessionHost.list_projects`` mapped for the facade: the user-visible projects (never the
    default bucket) plus label -> id for filing ``SessionListItem.project_name`` (labels are unique
    per user). ``default_id`` is the host's int id of the default ("no project") bucket."""

    projects: tuple[ProjectSummary, ...] = ()
    default_id: int | None = None
    default_label: str | None = None
    by_label: Mapping[str, str] = field(default_factory=dict)

    def project_id_of(self, label: str | None) -> str | None:
        """The facade id of the project labelled ``label`` (None for the default bucket / unknown)."""
        if label is None or label == self.default_label:
            return None
        return self.by_label.get(label)

    def facade_id(self, host_id: Any) -> str | None:
        """A host project int id -> facade id (None for the default bucket)."""
        if host_id is None or host_id == "" or (self.default_id is not None and int(host_id) == self.default_id):
            return None
        return str(int(host_id))


def project_index(envelope: Mapping[str, Any]) -> ProjectIndex:
    """``SessionHost.list_projects`` -> :class:`ProjectIndex` (creation order, default hidden)."""
    default_id = envelope.get("default_id")
    default_id = int(default_id) if default_id is not None else None
    projects: list[ProjectSummary] = []
    by_label: dict[str, str] = {}
    default_label: str | None = None
    for row in envelope.get("data", []):
        pid = int(row["id"])
        label = str(row.get("display_name") or row.get("name") or "")
        if row.get("is_default") or pid == default_id:
            default_label = label
            continue
        projects.append(ProjectSummary(id=str(pid), name=label))
        by_label[label] = str(pid)
    return ProjectIndex(tuple(projects), default_id, default_label, by_label)


def file_summary(summary: SessionSummary, index: ProjectIndex | None) -> SessionSummary:
    """Set ``project_id`` from the row's project label; the default bucket reads as no project."""
    if index is None:
        return summary
    pid = index.project_id_of(summary.project_name)
    return replace(summary, project_id=pid, project_name=summary.project_name if pid is not None else None)


_PLAN_WINDOW_LABELS: dict[str, str] = {"five_hour": "5-hour", "seven_day": "Weekly"}


def plan_usage_from_store(latest: Mapping[str, Any] | None) -> PlanUsage | None:
    """``scigent.runtime.plan_usage.latest()`` -> :class:`PlanUsage` (five_hour, then seven_day)."""
    if not latest:
        return None
    raw = latest.get("windows") or {}
    windows = []
    for key, label in _PLAN_WINDOW_LABELS.items():
        w = raw.get(key)
        if not isinstance(w, Mapping):
            continue
        try:
            utilization = float(w.get("utilization"))
        except (TypeError, ValueError):
            continue
        resets = w.get("resets_at")
        try:
            resets_at = float(resets) if resets is not None else None
        except (TypeError, ValueError):
            resets_at = None
        windows.append(PlanUsageWindow(key, label, utilization, resets_at, str(w.get("status") or "allowed")))
    if not windows:
        return None
    return PlanUsage(tuple(windows), observed_at=float(latest.get("observed_at") or 0.0))


def session_list_item_to_summary(wire: Mapping[str, Any], *, total_cost_usd: float | None = None) -> SessionSummary:
    """A ``SessionListItem`` dump -> ``SessionSummary`` (``project_id`` is filled by :func:`file_summary`)."""
    status = wire.get("status")
    return SessionSummary(
        id=str(wire["id"]),
        title=wire.get("title"),
        status=status if status in ("idle", "running", "failed") else "idle",
        archived=bool(wire.get("archived", False)),
        created_at=float(wire.get("created_at") or 0),
        updated_at=float(wire.get("updated_at") or 0),
        project_name=wire.get("project_name"),
        agent_id=str(wire.get("agent_id") or "scigent_host"),
        display_name=str(wire.get("display_name") or "Scigent"),
        total_cost_usd=total_cost_usd,
        active_dir=dir_or_none(wire.get("active_dir")),
    )


# --------------------------------------------------------------------------------------------------
# Code sessions
# --------------------------------------------------------------------------------------------------


def dir_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def dir_label(active_dir: str | None, parent_dir: str | None) -> str | None:
    """A child's directory as the delegation tree shows it: ``.`` / ``./sub`` under its parent's,
    else ``~/..`` or the absolute path (``code_dev.workspace.active_dir.display``, lexical only)."""
    if not active_dir:
        return None
    from scigent.code_dev.interfaces import ActiveDir
    from scigent.code_dev.workspace.active_dir import display

    parent = None
    if parent_dir:
        norm = os.path.normpath(parent_dir)
        parent = ActiveDir(logical=norm, real=norm, key=os.path.normcase(norm))
    try:
        return display(active_dir, relative_to=parent)
    except Exception:  # noqa: BLE001 - a display label never fails the tree
        return active_dir


def code_dev_status(
    session_id: str,
    *,
    active_dir: str | None,
    buffer: Any = None,
    dir_missing: bool = False,
) -> CodeDevStatus:
    """A root session's active directory + the runtime's ``BufferStatus`` (None = nothing buffered / not
    attached) -> :class:`CodeDevStatus`."""

    def count(name: str) -> int:
        try:
            return max(0, int(getattr(buffer, name, 0) or 0))
        except (TypeError, ValueError):
            return 0

    last = getattr(buffer, "last_flush_ts", None)
    root = getattr(buffer, "root", None)
    return CodeDevStatus(
        session_id=session_id,
        active_dir=active_dir,
        root=str(root) if root else None,
        pending_regions=count("pending_regions"),
        pending_bytes=count("pending_bytes"),
        failed_regions=count("failed_regions"),
        last_flush_ts=float(last) if isinstance(last, (int, float)) and not isinstance(last, bool) else None,
        dir_missing=bool(dir_missing),
    )


# --------------------------------------------------------------------------------------------------
# Delegation tree
# --------------------------------------------------------------------------------------------------


def epoch_of(value: Any) -> float:
    """``started_at``-style DB timestamp (str / datetime / epoch) -> epoch seconds (0.0 when unknown)."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    timestamp = getattr(value, "timestamp", None)
    if callable(timestamp):
        try:
            tz = getattr(value, "tzinfo", None)
            if tz is None:
                from datetime import timezone

                value = value.replace(tzinfo=timezone.utc)
            return float(value.timestamp())
        except (TypeError, ValueError, OverflowError):
            return 0.0
    if isinstance(value, str):
        from datetime import datetime, timezone

        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return 0.0


def decode_runtime(raw: Any) -> dict[str, Any]:
    """A ``delegate_runtime`` cell (dict / JSON string / None) -> dict (``{}`` when unreadable)."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def child_status(
    *,
    durable_status: str | None,
    current_task_status: str | None,
    busy: bool,
) -> str:
    """The Qt ``ChildStatus`` for one delegate row.

    ``durable_status`` is ``delegation.query.presented_status`` (active/completed/error/timeout/
    interrupted/stopped); ``current_task_status``/``busy`` come from the shared mapper
    (``delegation.child_sessions.to_child_session_summary``), which owns the live/launching derivation.
    """
    if durable_status == "completed":
        return "completed"
    if durable_status in ("error", "timeout"):
        return "failed"
    if durable_status == "interrupted":
        return "interrupted"
    if durable_status == "stopped":
        return "stopped"
    if current_task_status == "launching":
        return "launching"
    if current_task_status in ("completed", "failed", "stopped"):
        return current_task_status
    return "running" if busy else "idle"


@dataclass(frozen=True, slots=True)
class ChildRowView:
    """The inputs of :func:`child_summary_from_row`, already computed by the shared helpers."""

    row: Mapping[str, Any]
    summary: Mapping[str, Any]  # ChildSessionSummary.model_dump()
    durable_status: str | None
    cost_usd: float | None = None
    #: ``StateDB.ledger_unit_progress`` of the child session: (met, total), total 0 = no criteria
    contract_progress: tuple[int, int] = (0, 0)


def child_summary_from_row(view: ChildRowView, *, root_id: str, host_id: str, depth: int) -> ChildSummary:
    """One delegate / local-script activity row -> ``ChildSummary``."""
    row, summary = view.row, view.summary
    kind = row.get("kind")
    error_obj = summary.get("last_task_error") or None
    error = error_obj.get("message") if isinstance(error_obj, Mapping) else None
    if kind == "local_script":
        busy = bool(summary.get("busy"))
        status = "running" if busy else (summary.get("current_task_status") or "completed")
        return ChildSummary(
            id=str(row.get("run_id") or summary.get("id")),
            parent_id=str(row.get("session_id") or host_id),
            root_id=root_id,
            title=str(summary.get("title") or row.get("run_id") or "local script"),
            persona="local script",
            kind="local_script",
            status=status,  # type: ignore[arg-type]
            depth=depth,
            error=error,
            started_at=epoch_of(row.get("submitted_at")),
            finished_at=epoch_of(row.get("terminated_at")) or None,
            can_stop=False,
            can_resume=False,
        )
    runtime = decode_runtime(row.get("delegate_runtime"))
    status = child_status(
        durable_status=view.durable_status,
        current_task_status=summary.get("current_task_status"),
        busy=bool(summary.get("busy")),
    )
    persona = summary.get("tool") or summary.get("title")
    title = row.get("title") or persona or str(row.get("id"))
    finished = epoch_of(row.get("ended_at")) or None
    return ChildSummary(
        id=str(row["id"]),
        parent_id=str(row.get("parent_session_id") or host_id),
        root_id=root_id,
        title=str(title),
        persona=str(persona) if persona else None,
        kind="delegate",
        status=status,  # type: ignore[arg-type]
        fanout_id=(str(runtime["fanout_id"]) if runtime.get("fanout_id") else None),
        depth=depth,
        current_tool=row.get("current_span"),
        cost_usd=float(view.cost_usd or 0.0),
        last_message_preview=summary.get("last_message_preview"),
        error=error,
        started_at=epoch_of(row.get("started_at")),
        finished_at=finished if status in ("completed", "failed", "stopped", "interrupted") else None,
        # Stop: `gateway.interrupt(child_id)` is the core's stop-that-child door (RealCore.stop_child).
        # Resume has no human-facing core seam yet (ARCHITECTURE.md §6).
        can_stop=status not in ("completed", "failed", "stopped", "interrupted"),
        can_resume=False,
        active_dir=dir_or_none(row.get("active_dir")),
        active_dir_label=dir_label(dir_or_none(row.get("active_dir")), dir_or_none(row.get("parent_active_dir"))),
        contract_met=int(view.contract_progress[0]),
        contract_total=int(view.contract_progress[1]),
    )


# --------------------------------------------------------------------------------------------------
# Workspace helpers
# --------------------------------------------------------------------------------------------------

_KIND_BY_EXT: dict[str, FileKind] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".bmp": "image",
    ".webp": "image",
    ".tif": "image",
    ".tiff": "image",
    ".svg": "svg",
    ".pdf": "pdf",
    ".html": "html",
    ".htm": "html",
    ".txt": "text",
    ".log": "text",
    ".csv": "text",
    ".tsv": "text",
    ".json": "code",
    ".yaml": "code",
    ".yml": "code",
    ".toml": "code",
    ".py": "code",
    ".r": "code",
    ".ipynb": "code",
    ".sh": "code",
    ".js": "code",
    ".ts": "code",
    ".tsx": "code",
    ".sql": "code",
    ".c": "code",
    ".cpp": "code",
    ".h": "code",
    ".java": "code",
    ".rs": "code",
    ".go": "code",
    ".jl": "code",
    ".tex": "code",
    ".xml": "code",
    ".fasta": "text",
    ".fa": "text",
    ".pdb": "text",
}

_LANGUAGE_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".r": "r",
    ".json": "json",
    ".ipynb": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".sh": "bash",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".sql": "sql",
    ".c": "c",
    ".cpp": "cpp",
    ".h": "c",
    ".java": "java",
    ".rs": "rust",
    ".go": "go",
    ".jl": "julia",
    ".tex": "latex",
    ".xml": "xml",
    ".html": "html",
    ".htm": "html",
    ".md": "markdown",
    ".csv": "text",
}


def classify_path(path: str, *, is_dir: bool = False) -> FileKind:
    if is_dir:
        return "dir"
    return _KIND_BY_EXT.get(PurePosixPath(path).suffix.lower(), "binary")


def language_for(path: str) -> str | None:
    return _LANGUAGE_BY_EXT.get(PurePosixPath(path).suffix.lower())


def mime_for(path: str) -> str | None:
    return mimetypes.guess_type(PurePosixPath(path).name)[0]


# --------------------------------------------------------------------------------------------------
# Live frames -> EventHub posts
# --------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Segment:
    item: AssistantText | Thinking
    parts: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(self.parts)


@dataclass(slots=True)
class _SessionStream:
    """Per-session live state between ``response.created`` and the turn's terminal frame."""

    resp_id: str | None = None
    seq: int = 0
    text: _Segment | None = None
    thinking: _Segment | None = None
    open_calls: dict[str, ToolCall] = field(default_factory=dict)
    last_error: str | None = None
    phase: str | None = None
    running: bool = False


def permission_prompt(sid: str, data: Mapping[str, Any]) -> PermissionPrompt | None:
    """A broker request display dict (a ``session.permission.requested`` frame, or one row of
    ``broker().pending_for``) -> :class:`PermissionPrompt`; None without a request id. One mapping
    home for the live frame and the reload read."""
    request_id = data.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return None
    raw_input = data.get("tool_input")
    chain = data.get("chain")
    scopes = data.get("scopes")
    status = data.get("status")
    return PermissionPrompt(
        request_id=request_id,
        session_id=str(data.get("session_id") or sid),
        conversation_id=str(data.get("conversation_id") or sid),
        tool_name=str(data.get("tool_name") or ""),
        tool_input=dict(raw_input) if isinstance(raw_input, Mapping) else {},
        category=str(data.get("category") or "other"),
        chain=tuple(str(c) for c in chain) if isinstance(chain, list | tuple) else (),
        raised_at=epoch_of(data.get("raised_at")),
        deadline_at=epoch_of(data.get("deadline_at")),
        routed_to=str(data.get("routed_to") or "user"),
        scopes=tuple(str(x) for x in scopes) if isinstance(scopes, list | tuple) and scopes else ("once",),
        user_only=bool(data.get("user_only")),
        status="parked" if status == "parked" else "pending",
    )


class WireTranslator:
    """Translate the session host's per-session frames into EventHub posts.

    Called from whatever thread publishes (in RealCore: the private asyncio loop thread, the same
    single-thread affinity ``FramePublisher`` documents), but guarded by a lock so tests and stray callers
    cannot corrupt the per-session state.

    Live item ids: the host streams text with no item id until the terminal frame, so live segments get
    core-minted ids (``live_<resp>_t<n>`` / ``_th<n>``, ``live_call_<call_id>``). Persisted items use the
    host ids (``msg_<row>``…). To make a reload dedupe exactly, the translator posts
    ``transcriptReset(session_id)`` once a response terminates; the view re-reads the newest persisted
    page and reconciles it in place (``TranscriptModel.reconcile``), swapping the live-id rows for their
    persisted twins. :meth:`live_items` lets a mid-turn (re)load include the open live rows.

    Hooks (all optional, called OUTSIDE the lock):

    * ``on_turn_end(session_id)`` — a response completed/failed (workspace refresh, child refresh).
    * ``on_child_activity(parent_id, child_id)`` — a ``session.child_session.updated`` delta arrived.
    * ``on_notification(notification)`` — a ``session.notification`` arrived.
    * ``on_status(session_id, state)`` — ``session.status`` changed (rail refresh).
    * ``on_usage(session_id, total_cost_usd)``.
    * ``parent_of(session_id) -> str | None`` — the host of a known delegate child, so a child's tool
      card can also tick its parent's tree row.
    """

    def __init__(
        self,
        hub: HubLike,
        *,
        on_turn_end: Callable[[str], None] | None = None,
        on_child_activity: Callable[[str, str], None] | None = None,
        on_notification: Callable[[Notification], None] | None = None,
        on_status: Callable[[str, str], None] | None = None,
        on_usage: Callable[[str, float], None] | None = None,
        parent_of: Callable[[str], str | None] | None = None,
        reset_on_turn_end: bool = True,
    ) -> None:
        self._hub = hub
        self._lock = threading.RLock()
        self._streams: dict[str, _SessionStream] = {}
        self._on_turn_end = on_turn_end
        self._on_child_activity = on_child_activity
        self._on_notification = on_notification
        self._on_status = on_status
        self._on_usage = on_usage
        self._parent_of = parent_of
        self._reset_on_turn_end = reset_on_turn_end

    # ------------------------------------------------------------------------------ public
    def turn_status(self, session_id: str) -> TurnStatus | None:
        """The last live turn state this translator saw for ``session_id`` (``None`` = never seen)."""
        with self._lock:
            st = self._streams.get(session_id)
            if st is None:
                return None
            if st.running:
                return TurnStatus(session_id, "running", phase=st.phase)
            if st.last_error:
                return TurnStatus(session_id, "failed", error=st.last_error)
            return TurnStatus(session_id, "idle")

    def live_items(self, session_id: str) -> tuple[TranscriptItem, ...]:
        """Snapshot of the items still OPEN in ``session_id``'s live response (oldest first).

        A view that (re)loads a transcript mid-turn gets persisted rows only; these live rows (the open
        thinking/text segment with its text so far, ``streaming=True``, and the in-progress tool calls)
        let it show the turn and keep applying deltas to the same ids.
        """
        with self._lock:
            st = self._streams.get(session_id)
            if st is None:
                return ()
            out: list[TranscriptItem] = list(st.open_calls.values())
            for seg in (st.thinking, st.text):
                if seg is not None:
                    out.append(replace(seg.item, text=seg.text, streaming=True))
        return tuple(out)

    def republish_live(self, session_id: str) -> int:
        """Post the open live items as full ``transcriptItemUpdated`` frames, ordered on the hub.

        A view (re)loading mid-turn cannot tell which in-flight deltas its page already contains. The
        full item, posted under the lock that also orders every delta post, supersedes all deltas
        before it and is followed only by deltas after it, so the view ends exact. Returns how many
        items were posted.
        """
        with self._lock:
            items = self.live_items(session_id)
            for item in items:
                self._hub.post("transcriptItemUpdated", session_id, item)
        return len(items)

    def mark_interrupting(self, session_id: str) -> None:
        with self._lock:
            st = self._streams.get(session_id)
            running = st is not None and st.running
        if running:
            self._hub.post("turnStateChanged", TurnStatus(session_id, "interrupting"))

    def publish(self, session_id: str, event_type: str, data: Mapping[str, Any]) -> None:
        """Translate one frame. Never raises (it runs on the hot fan-out path)."""
        try:
            self._dispatch(session_id, event_type, data if isinstance(data, Mapping) else {})
        except Exception:  # noqa: BLE001 - a malformed frame must not break live delivery
            logger.exception("qt wire translation failed for %s on session %s", event_type, session_id)

    # ------------------------------------------------------------------------------ dispatch
    def _dispatch(self, sid: str, evt: str, data: Mapping[str, Any]) -> None:
        if evt in (EVT_SESSION_HEARTBEAT, EVT_RESPONSE_HEARTBEAT):
            return
        handler = _HANDLERS.get(evt)
        if handler is None:
            logger.debug("qt wire: ignoring %s for %s", evt, sid)
            return
        handler(self, sid, data)

    def _stream(self, sid: str) -> _SessionStream:
        st = self._streams.get(sid)
        if st is None:
            st = self._streams[sid] = _SessionStream()
            if len(self._streams) > MAX_TRACKED_STREAMS:
                # Bounded memory over a long desktop day (every fan-out child gets a stream): evict
                # the oldest quiet stream that has nothing left to report.
                for key, old in list(self._streams.items()):
                    if key != sid and not old.running and old.resp_id is None:
                        del self._streams[key]
                        break
        return st

    def _resp_prefix(self, st: _SessionStream) -> str:
        return st.resp_id or "noresp"

    # --- lifecycle
    def _on_session_status(self, sid: str, data: Mapping[str, Any]) -> None:
        status = data.get("status")
        with self._lock:
            st = self._stream(sid)
            if status == "running":
                st.running = True
                st.last_error = None
                st.phase = None
                out = TurnStatus(sid, "running")
            elif status == "failed":
                st.running = False
                st.phase = None
                out = TurnStatus(sid, "failed", error=st.last_error)
            elif status == "idle":
                st.running = False
                st.phase = None
                out = TurnStatus(sid, "idle")
            else:
                return
        self._hub.post("turnStateChanged", out)
        if self._on_status is not None:
            self._on_status(sid, out.state)

    def _on_phase(self, sid: str, data: Mapping[str, Any]) -> None:
        label = data.get("label")
        with self._lock:
            st = self._stream(sid)
            st.phase = label if isinstance(label, str) and label else None
            if not st.running:
                return
            out = TurnStatus(sid, "running", phase=st.phase)
        self._hub.post("turnStateChanged", out)

    def _on_created(self, sid: str, data: Mapping[str, Any]) -> None:
        resp = data.get("response")
        resp_id = resp.get("id") if isinstance(resp, Mapping) else None
        if not isinstance(resp_id, str) or not resp_id:
            return
        posts: list[tuple[str, tuple[Any, ...]]] = []
        with self._lock:
            st = self._stream(sid)
            if st.resp_id == resp_id:
                return  # idempotent re-created under the same id keeps the open segments
            posts.extend(self._close_segments(sid, st))
            st.resp_id = resp_id
            st.seq = 0
            st.open_calls.clear()
        self._flush(posts)

    def _on_input_consumed(self, sid: str, data: Mapping[str, Any]) -> None:
        inner = data.get("data")
        if not isinstance(inner, Mapping):
            return
        item_id = inner.get("item_id")
        payload = inner.get("data") if isinstance(inner.get("data"), Mapping) else {}
        if not isinstance(item_id, str) or not item_id:
            return
        content = payload.get("content")
        item = UserText(
            id=item_id,
            session_id=sid,
            text=blocks_text(content),
            attachments=blocks_attachments(content),
            pending=False,
        )
        self._hub.post("transcriptItemAppended", sid, item)

    # --- streaming text
    def _on_reasoning_started(self, sid: str, _data: Mapping[str, Any]) -> None:
        posts: list[tuple[str, tuple[Any, ...]]] = []
        with self._lock:
            st = self._stream(sid)
            if st.thinking is not None:
                posts.extend(self._close_thinking(sid, st))
            posts.extend(self._open_thinking(sid, st))
        self._flush(posts)

    def _on_reasoning_delta(self, sid: str, data: Mapping[str, Any]) -> None:
        delta = data.get("delta")
        if not isinstance(delta, str) or not delta:
            return
        posts: list[tuple[str, tuple[Any, ...]]] = []
        with self._lock:
            st = self._stream(sid)
            if st.text is not None:
                posts.extend(self._close_text(sid, st))
            if st.thinking is None:
                posts.extend(self._open_thinking(sid, st))
            assert st.thinking is not None
            st.thinking.parts.append(delta)
            # Posted UNDER the lock: :meth:`republish_live` snapshots under the same lock, so every
            # delta is either inside the snapshot or ordered after it on the hub (never both).
            self._flush(posts)
            self._hub.post_delta(sid, st.thinking.item.id, "thinking", delta)

    def _on_text_delta(self, sid: str, data: Mapping[str, Any]) -> None:
        delta = data.get("delta")
        if not isinstance(delta, str) or not delta:
            return
        posts: list[tuple[str, tuple[Any, ...]]] = []
        with self._lock:
            st = self._stream(sid)
            if st.thinking is not None:
                posts.extend(self._close_thinking(sid, st))
            if st.text is None:
                st.seq += 1
                item = AssistantText(
                    id=f"live_{self._resp_prefix(st)}_t{st.seq}",
                    session_id=sid,
                    response_id=st.resp_id,
                    streaming=True,
                )
                st.text = _Segment(item)
                posts.append(("transcriptItemAppended", (sid, item)))
            st.text.parts.append(delta)
            self._flush(posts)  # under the lock, see _on_reasoning_delta
            self._hub.post_delta(sid, st.text.item.id, "text", delta)

    # --- items
    def _on_item_done(self, sid: str, data: Mapping[str, Any]) -> None:
        item = data.get("item")
        if not isinstance(item, Mapping):
            return
        kind = item.get("type")
        posts: list[tuple[str, tuple[Any, ...]]] = []
        progress_tool: str | None = None
        with self._lock:
            st = self._stream(sid)
            if kind == "function_call":
                posts.extend(self._close_segments(sid, st))
                call_id = str(item.get("call_id") or "")
                call = ToolCall(
                    id=f"live_call_{call_id}",
                    session_id=sid,
                    response_id=item.get("response_id") or st.resp_id,
                    call_id=call_id,
                    name=str(item.get("name") or ""),
                    arguments=str(item.get("arguments") or "{}"),
                    status="in_progress",
                    persona=item.get("model"),
                )
                known = call_id in st.open_calls
                st.open_calls[call_id] = call
                posts.append(("transcriptItemUpdated" if known else "transcriptItemAppended", (sid, call)))
                progress_tool = call.name
            elif kind == "function_call_output":
                posts.extend(self._close_segments(sid, st))
                call_id = str(item.get("call_id") or "")
                is_error = bool(item.get("is_error"))
                call = st.open_calls.pop(call_id, None)
                if call is not None:
                    posts.append(
                        ("transcriptItemUpdated", (sid, replace(call, status="failed" if is_error else "completed")))
                    )
                result = ToolResult(
                    id=f"live_out_{call_id}",
                    session_id=sid,
                    response_id=item.get("response_id") or st.resp_id,
                    call_id=call_id,
                    output=str(item.get("output") or ""),
                    is_error=is_error,
                )
                posts.append(("transcriptItemAppended", (sid, result)))
                # A completed tool call may have written the session ledger (the ``ledger`` tool, the
                # recorder's result node): refresh it mid-turn rather
                # than only at turn end. The panel debounces and skips an unchanged revision.
                posts.append(("workspaceChanged", (sid, "ledger")))
            elif kind == "message" and item.get("role") == "user" and str(item.get("id") or "").endswith("_notice"):
                posts.extend(self._close_segments(sid, st))
                notice = SystemNotice(
                    id=str(item["id"]),
                    session_id=sid,
                    response_id=item.get("response_id") or st.resp_id,
                    text=blocks_text(item.get("content")),
                    kind="notice",
                )
                posts.append(("transcriptItemAppended", (sid, notice)))
            elif kind == "message":
                text = blocks_text(item.get("content"))
                if st.text is not None:
                    posts.extend(self._close_text(sid, st, final_text=None))
                elif text and st.seq == 0:
                    # Nothing streamed for this response (a non-streaming emitter): show the terminal.
                    msg = AssistantText(
                        id=str(item.get("id") or f"live_{self._resp_prefix(st)}_final"),
                        session_id=sid,
                        response_id=item.get("response_id") or st.resp_id,
                        text=text,
                    )
                    posts.append(("transcriptItemAppended", (sid, msg)))
                if st.thinking is not None:
                    posts.extend(self._close_thinking(sid, st))
            else:
                return
        self._flush(posts)
        if progress_tool and self._parent_of is not None:
            parent = self._parent_of(sid)
            if parent:
                self._hub.post(
                    "childProgress", parent, ChildProgress(child_id=sid, parent_id=parent, current_tool=progress_tool)
                )

    def _on_completed(self, sid: str, data: Mapping[str, Any]) -> None:
        self._end_response(sid, data, failed=None)

    def _on_failed(self, sid: str, data: Mapping[str, Any]) -> None:
        err = data.get("error")
        message = err.get("message") if isinstance(err, Mapping) else None
        self._end_response(sid, data, failed=str(message or "The turn failed."))

    def _end_response(self, sid: str, data: Mapping[str, Any], *, failed: str | None) -> None:
        resp = data.get("response")
        resp_id = resp.get("id") if isinstance(resp, Mapping) else None
        posts: list[tuple[str, tuple[Any, ...]]] = []
        with self._lock:
            st = self._stream(sid)
            if st.resp_id is not None and resp_id is not None and resp_id != st.resp_id:
                return  # stale terminal for a superseded response
            posts.extend(self._close_segments(sid, st))
            for call in list(st.open_calls.values()):
                posts.append(("transcriptItemUpdated", (sid, replace(call, status="failed"))))
            st.open_calls.clear()
            if failed is not None:
                st.last_error = failed
                notice = SystemNotice(
                    id=f"live_{resp_id or self._resp_prefix(st)}_failed",
                    session_id=sid,
                    response_id=resp_id or st.resp_id,
                    text=failed,
                    level="error",
                    kind="turn_failed",
                )
                posts.append(("transcriptItemAppended", (sid, notice)))
            st.resp_id = None
            st.seq = 0
        self._flush(posts)
        if self._reset_on_turn_end:
            # Re-read the canonical persisted page (host ids: msg_<row>, msg_<row>_call_<n>, the
            # persisted failure row) so the live-id copies never linger beside their reloaded twins.
            self._hub.post("transcriptReset", sid)
        if self._on_turn_end is not None:
            self._on_turn_end(sid)

    # --- session-lifetime rails
    def _on_usage(self, sid: str, data: Mapping[str, Any]) -> None:
        cost = data.get("total_cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and self._on_usage is not None:
            self._on_usage(sid, float(cost))

    def _on_child_updated(self, sid: str, data: Mapping[str, Any]) -> None:
        host = data.get("conversation_id") or sid
        child_id = data.get("child_session_id")
        child = data.get("child") if isinstance(data.get("child"), Mapping) else {}
        if not isinstance(child_id, str) or not child_id or child_id == host:
            return  # the host's own row: its state already rides turnStateChanged
        preview = child.get("last_message_preview")
        self._hub.post(
            "childProgress",
            str(host),
            ChildProgress(
                child_id=child_id,
                parent_id=str(host),
                message=preview if isinstance(preview, str) else None,
            ),
        )
        if self._on_child_activity is not None:
            self._on_child_activity(str(host), child_id)

    def _on_notification_frame(self, sid: str, data: Mapping[str, Any]) -> None:
        summary = data.get("summary")
        note = Notification(
            session_id=str(data.get("conversation_id") or sid),
            kind=str(data.get("kind") or "notification"),
            summary=str(summary or ""),
            severity=data.get("severity") if isinstance(data.get("severity"), str) else None,
            run_id=str(data["run_id"]) if data.get("run_id") is not None else None,
        )
        self._hub.post("notification", note)
        if self._on_notification is not None:
            self._on_notification(note)

    def _on_permission_requested(self, sid: str, data: Mapping[str, Any]) -> None:
        prompt = permission_prompt(sid, data)
        if prompt is not None:
            self._hub.post("permissionRequested", prompt)

    def _on_permission_resolved(self, sid: str, data: Mapping[str, Any]) -> None:
        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            return
        scope = data.get("scope")
        answered_by = data.get("answered_by")
        self._hub.post(
            "permissionResolved",
            PermissionResolution(
                request_id=request_id,
                session_id=str(data.get("session_id") or sid),
                conversation_id=str(data.get("conversation_id") or sid),
                status=str(data.get("status") or ""),
                scope=scope if isinstance(scope, str) else None,
                answered_by=answered_by if isinstance(answered_by, str) else None,
            ),
        )

    # ------------------------------------------------------------------------------ segments
    def _open_thinking(self, sid: str, st: _SessionStream) -> list[tuple[str, tuple[Any, ...]]]:
        st.seq += 1
        item = Thinking(
            id=f"live_{self._resp_prefix(st)}_th{st.seq}",
            session_id=sid,
            response_id=st.resp_id,
            streaming=True,
        )
        st.thinking = _Segment(item)
        return [("transcriptItemAppended", (sid, item))]

    def _close_thinking(self, sid: str, st: _SessionStream) -> list[tuple[str, tuple[Any, ...]]]:
        seg, st.thinking = st.thinking, None
        if seg is None:
            return []
        return [("transcriptItemUpdated", (sid, replace(seg.item, text=seg.text, streaming=False)))]

    def _close_text(
        self, sid: str, st: _SessionStream, *, final_text: str | None = None
    ) -> list[tuple[str, tuple[Any, ...]]]:
        seg, st.text = st.text, None
        if seg is None:
            return []
        text = final_text if final_text is not None else seg.text
        return [("transcriptItemUpdated", (sid, replace(seg.item, text=text, streaming=False)))]

    def _close_segments(self, sid: str, st: _SessionStream) -> list[tuple[str, tuple[Any, ...]]]:
        return [*self._close_thinking(sid, st), *self._close_text(sid, st)]

    def _flush(self, posts: list[tuple[str, tuple[Any, ...]]]) -> None:
        for name, args in posts:
            self._hub.post(name, *args)


_HANDLERS: dict[str, Callable[[WireTranslator, str, Mapping[str, Any]], None]] = {
    EVT_SESSION_STATUS: WireTranslator._on_session_status,
    EVT_SESSION_PHASE: WireTranslator._on_phase,
    EVT_RESPONSE_CREATED: WireTranslator._on_created,
    EVT_INPUT_CONSUMED: WireTranslator._on_input_consumed,
    EVT_REASONING_STARTED: WireTranslator._on_reasoning_started,
    EVT_REASONING_DELTA: WireTranslator._on_reasoning_delta,
    EVT_TEXT_DELTA: WireTranslator._on_text_delta,
    EVT_ITEM_DONE: WireTranslator._on_item_done,
    EVT_RESPONSE_COMPLETED: WireTranslator._on_completed,
    EVT_RESPONSE_FAILED: WireTranslator._on_failed,
    EVT_USAGE: WireTranslator._on_usage,
    EVT_CHILD_SESSION_UPDATED: WireTranslator._on_child_updated,
    EVT_NOTIFICATION: WireTranslator._on_notification_frame,
    EVT_PERMISSION_REQUESTED: WireTranslator._on_permission_requested,
    EVT_PERMISSION_RESOLVED: WireTranslator._on_permission_resolved,
}
