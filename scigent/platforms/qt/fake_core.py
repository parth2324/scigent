"""``FakeCore``: a deterministic, scripted :class:`CoreFacade` for building and testing the Qt UI.

No database, no model calls, no network. Long-running work (turns, fan-outs) runs on
daemon threads exactly like the real core, and reports through ``EventHub.post`` — so widgets see the
same threading as in production.

Scripts are chosen from the user's message text:

* contains ``fan out`` / ``fanout`` / ``delegate`` → a 6-child fan-out (one child spawns two
  grandchildren, one child fails); the host turn waits for the fan-out, then summarises.
* contains ``ask`` / ``question`` → the assistant asks a question in plain chat (options as a list) and
  the turn ends; the user answers by typing.
* contains ``fail`` → the turn fails with an error notice.
* anything else → thinking, a tool call + result, a streamed markdown reply (table, code, image),
  then a figure item; a new figure file appears in the workspace and becomes a ledger ``artifact``
  node (``source_kind='file'``, as RealCore's turn-end workspace scan records it).

``delay_scale`` multiplies every scripted pause (1.0 ≈ human-watchable, 0 = as fast as possible). All
ids, texts and timestamps are deterministic for a given call sequence.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from scigent.platforms.qt.contracts import (
    AUTHORED_LEDGER_NODE_KINDS,
    CODE_PERSONA,
    COLLAPSED_LEDGER_KINDS,
    DATA_PAGE_SIZE,
    DEFAULT_THROTTLE_MODE,
    EFFORTS,
    LEDGER_FORK_BLOCK_DELEGATE,
    LEDGER_USER_STATUSES,
    MODELS,
    PARKED_STATUSES,
    PLAN_USAGE_HARD,
    PLAN_USAGE_SOFT,
    RUNTIME_CONTROL_KEYS,
    RUNTIME_PROFILES,
    Artifact,
    AssistantText,
    CapacitySnapshot,
    ChildProgress,
    ChildSummary,
    CodeDevStatus,
    ContextFill,
    CoreError,
    CoreStatus,
    DataColumn,
    DataPage,
    DataTable,
    FileContent,
    FileEntry,
    FileKind,
    FolderContract,
    ImageItem,
    Ledger,
    LedgerNode,
    MemoryEntry,
    MemoryScope,
    Notification,
    PermissionPrompt,
    PermissionResolution,
    PlanUsage,
    PlanUsageWindow,
    ProjectSummary,
    ProviderUsage,
    RuntimeControls,
    RuntimeProfile,
    SendResult,
    SessionNotFound,
    SessionSummary,
    SessionUsage,
    ShareExport,
    SlashCommand,
    SystemNotice,
    Thinking,
    ThrottleMode,
    ToolCall,
    ToolResult,
    TranscriptItem,
    TranscriptPage,
    TurnStatus,
    UsageLimitState,
    UsageSnapshot,
    UserText,
    coerce_throttle_mode,
    manual_order_keys,
    normalize_project_name,
    profiles_for,
    sorted_by_sort_key,
)

ASSETS_DIR = Path(__file__).resolve().parent / "_fake_assets"

#: Base epoch for deterministic timestamps (2026-12-21T00:00:00Z).
BASE_EPOCH = 1_797_811_200.0

_EXT_KIND: dict[str, tuple[FileKind, str | None, str | None]] = {
    # ext: (kind, pygments language, mime)
    ".py": ("code", "python", "text/x-python"),
    ".md": ("markdown", "markdown", "text/markdown"),
    ".csv": ("text", None, "text/csv"),
    ".txt": ("text", None, "text/plain"),
    ".json": ("code", "json", "application/json"),
    ".png": ("image", None, "image/png"),
    ".jpg": ("image", None, "image/jpeg"),
    ".svg": ("svg", None, "image/svg+xml"),
    ".pdf": ("pdf", None, "application/pdf"),
    ".html": ("html", "html", "text/html"),
}

#: The seeded research workspace: virtual path -> asset file name.
WORKSPACE_TREE: dict[str, str] = {
    "README.md": "README.md",
    "analysis/fit_model.py": "fit_model.py",
    "analysis/results.csv": "results.csv",
    "figures/growth_curve.png": "growth_curve.png",
    "figures/pathway.svg": "pathway.svg",
    "reports/report_brief.pdf": "report_brief.pdf",
}

SLASH_COMMANDS: tuple[SlashCommand, ...] = (
    SlashCommand("brainstorm", "Explore directions before committing to a plan."),
    SlashCommand("literature", "Search and summarise the literature for a question."),
    SlashCommand("plot", "Make a publication-quality figure from a table."),
)

REPLY_MARKDOWN = """Here is what the growth-curve fit shows.

## Summary

Lactate rises **2.1×** under hypoxia, consistent with a shift away from oxidative metabolism.

| Condition | O₂ (%) | Lactate (mM) | SD |
|---|---:|---:|---:|
| normoxia | 21 | 1.9 | 0.2 |
| hypoxia | 1 | 4.0 | 0.4 |
| severe | 0.5 | 4.6 | 0.5 |

The fit uses a logistic model:

```python
def logistic(t, k, midpoint, capacity):
    return capacity / (1 + math.exp(-k * (t - midpoint)))
```

- [x] fitted all three conditions
- [ ] replicate at 0.5% O₂

> Caveat: n = 6 per condition; the severe arm has a wide CI.

![Growth curves](figures/growth_curve.png)
"""

ASK_MARKDOWN = """Which normalisation should I use for the plate-reader data?

1. Blank-subtracted OD600 (recommended: the blank wells drift least)
2. Normalise to t=0
3. Log-transform then fit

Reply with a number or your own choice."""

THINKING_TEXT = (
    "The user wants the lactate comparison. I should load results.csv, fit the logistic model per "
    "condition, then compare the plateau values and report the fold change with its uncertainty."
)

FANOUT_TASKS: tuple[tuple[str, str], ...] = (
    ("Knockout LDHA: lactate flux", "bio_analyst"),
    ("Knockout PDK1: PDH activity", "bio_analyst"),
    ("Knockout HIF1A: transcript panel", "literature_scout"),
    ("Knockout SLC16A3: export rate", "bio_analyst"),
    ("Knockout MPC1: pyruvate import", "stats_reviewer"),
    ("Knockout PKM2: glycolytic rate", "bio_analyst"),
)
FANOUT_FAILING_INDEX = 4  # "MPC1" fails part-way
FANOUT_NESTING_INDEX = 2  # "HIF1A" spawns two grandchildren


#: ``state.session_ledger.MAX_LEDGER_DEPTH`` (kept as data: this module never imports the core).
LEDGER_MAX_DEPTH = 16
_MSG_NUM_RE = re.compile(r"^msg_0*(\d+)$")


def _msg_num(item_id: str) -> int | None:
    """The fake's ``messages.id`` analogue: ``msg_00012`` -> 12 (None for any other id)."""
    m = _MSG_NUM_RE.match(item_id or "")
    return int(m.group(1)) if m else None


class _Stopped(Exception):
    """Raised inside a script when its stop event fires."""


#: The demo context window (the standard 200K window).
_FAKE_CONTEXT_WINDOW = 200_000
#: The demo extended window and the default context budget the seeded sessions fill against.
_FAKE_EXTENDED_WINDOW = 1_000_000
_FAKE_CONTEXT_BUDGET = 400_000


class FakeCore:
    """Scripted in-memory core. See the module docstring."""

    def __init__(
        self,
        *,
        delay_scale: float = 1.0,
        seed: bool = True,
        start_delay_s: float = 0.4,
        reset_on_turn_end: bool = False,
    ) -> None:
        self.delay_scale = max(0.0, float(delay_scale))
        #: Post ``transcriptReset`` when a turn settles, as RealCore's translator does, so the UI's
        #: reconcile path is exercised without a database.
        self.reset_on_turn_end = reset_on_turn_end
        self._seed_enabled = seed
        self._start_delay_s = start_delay_s
        self._hub: Any = None
        self._seeding = False
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._clock = BASE_EPOCH
        self._shutdown = threading.Event()
        self._threads: list[threading.Thread] = []

        self._sessions: dict[str, SessionSummary] = {}
        self._items: dict[str, list[TranscriptItem]] = {}
        self._turns: dict[str, TurnStatus] = {}
        self._turn_stop: dict[str, threading.Event] = {}
        self._queued: dict[str, deque[str]] = {}
        self._controls: dict[str, RuntimeControls] = {}
        #: session -> throttle mode; a missing entry is ``DEFAULT_THROTTLE_MODE`` (UI_PHASE_B §2.6).
        self._throttle: dict[str, ThrottleMode] = {}
        self._children: dict[str, ChildSummary] = {}
        self._child_stop: dict[str, threading.Event] = {}
        self._child_done: dict[str, threading.Event] = {}
        self._files: dict[str, dict[str, str]] = {}
        #: session -> its ledger nodes (seq order) / revision. Every session has a ledger: a missing
        #: entry is simply the empty ledger (revision 0), exactly like ``sessions.ledger_revision``.
        self._ledger_nodes: dict[str, list[LedgerNode]] = {}
        self._ledger_rev: dict[str, int] = {}
        #: project id -> summary, in creation order (dict order). "No project" is ``project_id=None``.
        self._projects: dict[str, ProjectSummary] = {}
        self._plan_usage: PlanUsage | None = _default_plan_usage()
        #: session -> context-fill override (``set_context_fill``); else a seeded demo value
        self._context_fill: dict[str, ContextFill | None] = {}
        #: session -> its parked status (``set_session_parked``): ``paused_quota`` / ``paused_memory``
        self._parked: dict[str, str] = {}
        #: request id -> open permission request (``raise_permission``); answered ones are dropped
        self._permissions: dict[str, PermissionPrompt] = {}
        #: session -> folder -> user-granted exclusive access contract
        self._contracts: dict[str, dict[str, FolderContract]] = {}
        #: code session -> its buffer counters (``set_code_buffer``); a missing entry is all flushed
        self._code_buffers: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, tuple]] = []  # facade call log, for tests
        #: the data browser's sample store: a small in-memory SQLite engine built on first use. Its own
        #: lock (never ``_lock``), so a browse never waits on scripted turns; the browse calls carry no
        #: scripted delay (``delay_scale`` does not apply to them).
        self._data_engine: Any = None
        self._data_lock = threading.Lock()
        #: (scope, id) -> memory entry, in listing order (``_seed_memory``)
        self._memory: dict[tuple[str, int], MemoryEntry] = _seed_memory()
        self._memory_ids = itertools.count(100)

    # ============================================================================== lifecycle
    def start(self, hub: Any) -> None:
        self._hub = hub
        self._post("coreStatusChanged", CoreStatus("starting", "Loading fake workspace…"))
        if self._start_delay_s:
            self._shutdown.wait(self._start_delay_s * self.delay_scale)
        if self._seed_enabled:
            with self._lock:
                self._seeding = True
                try:
                    self._seed()
                finally:
                    self._seeding = False
        self._post("sessionsChanged")
        self._post("coreStatusChanged", CoreStatus("ready", "Fake core (no database, no model calls)"))

    def shutdown(self) -> None:
        self._shutdown.set()
        with self._lock:
            for ev in itertools.chain(self._turn_stop.values(), self._child_stop.values()):
                ev.set()
            threads = list(self._threads)
        for t in threads:
            t.join(timeout=2.0)
        self._post("coreStatusChanged", CoreStatus("stopped", ""))

    def wait_quiet(self, timeout: float = 10.0) -> bool:
        """Test helper: block until every scripted thread has finished."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                alive = [t for t in self._threads if t.is_alive()]
                self._threads = alive
            if not alive:
                return True
            alive[0].join(timeout=0.05)
        return False

    # ============================================================================== sessions
    def list_sessions(self, *, include_archived: bool = False, limit: int = 100) -> list[SessionSummary]:
        self._log("list_sessions", include_archived, limit)
        with self._lock:
            rows = [s for s in self._sessions.values() if include_archived or not s.archived]
        rows.sort(key=lambda s: (-s.updated_at, s.id))
        # Newest ``limit`` first, THEN the manual order (as RealCore: the host pages by recency).
        return sorted_by_sort_key(rows[: max(1, limit)])

    def create_session(
        self,
        *,
        runtime: Mapping[str, object] | None = None,
        persona: str | None = None,
        active_dir: str | None = None,
    ) -> SessionSummary:
        # the call log keeps its one-argument shape for a plain session (existing tests read it)
        self._log("create_session", runtime, *((persona, active_dir) if persona or active_dir else ()))
        code = persona == CODE_PERSONA
        if persona not in (None, "scigent_host", CODE_PERSONA):
            raise CoreError(f"{persona!r} cannot start a session.")
        if code:
            active_dir = self._existing_dir(active_dir, what="A code session")
        elif active_dir is not None:
            raise CoreError("Only a code session has a directory.")
        with self._lock:
            sid = f"sess_{next(self._ids):04d}"
            now = self._tick()
            summary = SessionSummary(id=sid, title=None, created_at=now, updated_at=now)
            if code:
                summary = dataclasses.replace(
                    summary, agent_id=CODE_PERSONA, display_name="Code", active_dir=active_dir, write_root=active_dir
                )
            self._register_session(summary)
            if runtime:
                self._controls[sid] = self._apply_controls(self._controls[sid], runtime)
        self._post("sessionUpserted", summary)
        return summary

    def archive_session(self, session_id: str, archived: bool = True) -> SessionSummary:
        self._log("archive_session", session_id, archived)
        return self._update_session(session_id, archived=archived)

    def rename_session(self, session_id: str, title: str) -> SessionSummary:
        self._log("rename_session", session_id, title)
        title = title.strip()
        if not title:
            raise CoreError("A session title cannot be empty.")
        return self._update_session(session_id, title=title)

    # ============================================================================== projects
    def list_projects(self) -> list[ProjectSummary]:
        self._log("list_projects")
        with self._lock:
            return sorted_by_sort_key(list(self._projects.values()))

    def create_project(self, name: str) -> ProjectSummary:
        self._log("create_project", name)
        label = normalize_project_name(name)
        with self._lock:
            self._require_unique_label(label)
            project = ProjectSummary(id=self._new_id("proj"), name=label, created_at=self._tick())
            self._projects[project.id] = project
        self._post("projectsChanged")
        return project

    def rename_project(self, project_id: str, name: str) -> ProjectSummary:
        self._log("rename_project", project_id, name)
        label = normalize_project_name(name)
        with self._lock:
            current = self._require_project(project_id)
            self._require_unique_label(label, exclude=project_id)
            project = self._projects[project_id] = dataclasses.replace(current, name=label)
            for sid, s in list(self._sessions.items()):
                if s.project_id == project_id:
                    self._sessions[sid] = dataclasses.replace(s, project_name=label)
        self._post("projectsChanged")
        self._post("sessionsChanged")
        return project

    def delete_project(self, project_id: str) -> list[str]:
        self._log("delete_project", project_id)
        with self._lock:
            self._require_project(project_id)
            members = [sid for sid, s in self._sessions.items() if s.project_id == project_id]
            if any(self._is_busy(sid) for sid in members):
                raise CoreError("A session in this project is busy; stop it before deleting the project.")
            for sid in members:
                # a position in the deleted project means nothing in "no project": unplace it
                self._sessions[sid] = dataclasses.replace(
                    self._sessions[sid], project_id=None, project_name=None, sort_key=None
                )
            del self._projects[project_id]
        self._post("projectsChanged")
        self._post("sessionsChanged")
        return members

    def move_session_to_project(
        self, session_id: str, project_id: str | None, index: int | None = None
    ) -> SessionSummary:
        if index is None:
            self._log("move_session_to_project", session_id, project_id)
        else:
            self._log("move_session_to_project", session_id, project_id, index)
        with self._lock:
            if session_id not in self._sessions:
                raise SessionNotFound(session_id)
            name = self._require_project(project_id).name if project_id else None
            target = project_id or None
            current = self._sessions[session_id]
            # A position in the old bucket means nothing in the new one: unplace it (as
            # StateDB.move_session_to_project does in the same write). A same-bucket move keeps it.
            key = current.sort_key if current.project_id == target else None
            if index is None:
                return self._update_session(session_id, project_id=target, project_name=name, sort_key=key)
            moved = dataclasses.replace(current, project_id=target, project_name=name, sort_key=key)
            self._sessions[session_id] = moved
            visible = [s.id for s in self._bucket(target, include_archived=False) if s.id != session_id]
            at = max(0, min(int(index), len(visible)))
            visible.insert(at, session_id)
            # The WHOLE listed bucket, not just the prefix: unplaced rows list first, so leaving the
            # ones after ``at`` unplaced would lift them above the moved row.
            self._apply_session_order(target, visible)
            summary = self._sessions[session_id]
        self._post("sessionUpserted", summary)
        self._post("sessionsChanged")
        return summary

    def reorder_sessions(self, project_id: str | None, ordered_ids: list[str]) -> None:
        self._log("reorder_sessions", project_id, list(ordered_ids))
        with self._lock:
            if project_id:
                self._require_project(project_id)
            self._apply_session_order(project_id or None, list(ordered_ids))
        self._post("sessionsChanged")

    def reorder_projects(self, ordered_ids: list[str]) -> None:
        self._log("reorder_projects", list(ordered_ids))
        with self._lock:
            current = [(p.id, p.sort_key) for p in sorted_by_sort_key(list(self._projects.values()))]
            for pid, key in manual_order_keys(current, list(ordered_ids)).items():
                self._projects[pid] = dataclasses.replace(self._projects[pid], sort_key=key)
        self._post("projectsChanged")

    def _bucket(self, project_id: str | None, *, include_archived: bool) -> list[SessionSummary]:
        """The rail rows of one project bucket (no delegate children), in listing order. Lock held."""
        rows = [
            s
            for s in self._sessions.values()
            if s.project_id == project_id and s.parent_session_id is None and (include_archived or not s.archived)
        ]
        rows.sort(key=lambda s: (-s.updated_at, s.id))
        return sorted_by_sort_key(rows)

    def _apply_session_order(self, project_id: str | None, ordered_ids: list[str]) -> None:
        """Write the ``manual_order_keys`` of one bucket (archived members included, so a placed
        archived row is renumbered after the new order instead of colliding with it). Lock held."""
        current = [(s.id, s.sort_key) for s in self._bucket(project_id, include_archived=True)]
        for sid, key in manual_order_keys(current, ordered_ids).items():
            self._sessions[sid] = dataclasses.replace(self._sessions[sid], sort_key=key)

    def _require_project(self, project_id: str | None) -> ProjectSummary:
        project = self._projects.get(project_id or "")
        if project is None:
            raise CoreError("That project no longer exists.")
        return project

    def _require_unique_label(self, label: str, *, exclude: str | None = None) -> None:
        folded = label.casefold()
        if any(p.name.casefold() == folded and p.id != exclude for p in self._projects.values()):
            raise CoreError(f"A project named “{label}” already exists.")

    # ============================================================================== chat
    def load_transcript(self, session_id: str, *, before: str | None = None, limit: int = 50) -> TranscriptPage:
        self._log("load_transcript", session_id, before, limit)
        with self._lock:
            items = list(self._require_items(session_id))
            if before is None:
                # Mid-turn (re)load: re-post streaming items on the hub, ordered with the deltas,
                # exactly like RealCore (WireTranslator.republish_live).
                for it in items:
                    if getattr(it, "streaming", False):
                        self._post("transcriptItemUpdated", session_id, it)
        end = len(items)
        if before is not None:
            idx = next((i for i, it in enumerate(items) if it.id == before), None)
            end = idx if idx is not None else len(items)
        start = max(0, end - max(1, limit))
        page = tuple(items[start:end])
        has_more = start > 0
        return TranscriptPage(session_id, page, has_more, page[0].id if has_more and page else None)

    def turn_status(self, session_id: str) -> TurnStatus:
        with self._lock:
            self._require_items(session_id)
            return self._turns.get(session_id, TurnStatus(session_id, "idle"))

    def send_message(self, session_id: str, text: str, *, attachments: Sequence[str] = ()) -> SendResult:
        self._log("send_message", session_id, text, tuple(attachments))
        text = text.strip()
        if not text:
            return SendResult(False, reason="empty message")
        with self._lock:
            self._require_session(session_id)
            if session_id in self._children:
                return SendResult(False, reason="This is a delegated child session; it is driven by its parent.")
            self._parked.pop(session_id, None)  # the user's own message is the resume of a parked session
            if self._is_busy(session_id):
                if attachments:
                    return SendResult(False, reason="Attachments can't be sent while Scigent is working.")
                self._queued.setdefault(session_id, deque()).append(text)
                return SendResult(True, queued=True)
            item = self._start_turn(session_id, text, attachments)
        return SendResult(True, item_id=item.id)

    def run_slash_command(self, session_id: str, name: str, arguments: str = "") -> SendResult:
        self._log("run_slash_command", session_id, name, arguments)
        if name not in {c.name for c in SLASH_COMMANDS}:
            return SendResult(False, reason=f"Unknown command /{name}")
        return self.send_message(session_id, f"/{name} {arguments}".strip())

    def interrupt(self, session_id: str) -> bool:
        self._log("interrupt", session_id)
        with self._lock:
            self._require_session(session_id)
            ev = self._turn_stop.get(session_id)
            if ev is None or ev.is_set() or not self._is_busy(session_id):
                return False
            ev.set()
            self._set_turn(session_id, "interrupting", phase="stopping")
            for child in self._descendants(session_id):
                stop = self._child_stop.get(child.id)
                if stop is not None:
                    stop.set()
        return True

    def list_slash_commands(self, session_id: str | None = None) -> list[SlashCommand]:
        return list(SLASH_COMMANDS)

    def get_runtime_controls(self, session_id: str) -> RuntimeControls:
        with self._lock:
            self._require_session(session_id)
            return self._controls[session_id]

    def set_runtime_controls(self, session_id: str, changes: Mapping[str, object]) -> RuntimeControls:
        self._log("set_runtime_controls", session_id, dict(changes))
        with self._lock:
            current = self.get_runtime_controls(session_id)
            if not current.editable:
                raise CoreError("Runtime controls are not editable for this session.")
            updated = self._controls[session_id] = self._apply_controls(current, changes)
        return updated

    def list_runtime_profiles(self, session_id: str) -> list[RuntimeProfile]:
        with self._lock:
            controls = self.get_runtime_controls(session_id)
        return profiles_for(controls, RUNTIME_PROFILES)

    def get_throttle_mode(self, session_id: str) -> ThrottleMode:
        with self._lock:
            self._require_session(session_id)
            return self._throttle.get(session_id, DEFAULT_THROTTLE_MODE)

    def set_throttle_mode(self, session_id: str, mode: ThrottleMode | int) -> ThrottleMode:
        value = coerce_throttle_mode(mode)
        self._log("set_throttle_mode", session_id, int(value))
        with self._lock:
            self._require_session(session_id)
            self._throttle[session_id] = value
        return value

    # ============================================================================== delegation
    def list_children(self, session_id: str) -> list[ChildSummary]:
        self._log("list_children", session_id)
        with self._lock:
            self._require_session(session_id)
            return self._descendants(session_id)

    def stop_child(self, child_id: str) -> bool:
        self._log("stop_child", child_id)
        with self._lock:
            child = self._children.get(child_id)
            if child is None:
                raise SessionNotFound(child_id)
            ev = self._child_stop.get(child_id)
            if child.terminal or ev is None:
                return False
            ev.set()
            for sub in self._descendants(child_id):
                sub_ev = self._child_stop.get(sub.id)
                if sub_ev is not None:
                    sub_ev.set()
        return True

    def resume_child(self, child_id: str) -> bool:
        self._log("resume_child", child_id)
        with self._lock:
            child = self._children.get(child_id)
            if child is None:
                raise SessionNotFound(child_id)
            if not child.can_resume:
                return False
            child = self._upsert_child(
                child, status="running", can_resume=False, can_stop=True, error=None, finished_at=None
            )
            self._spawn_child_thread(child, steps=3, fail_at=None, resumed=True)
        return True

    def load_child_transcript(self, child_id: str, *, before: str | None = None, limit: int = 50) -> TranscriptPage:
        with self._lock:
            if child_id not in self._children:
                raise SessionNotFound(child_id)
        return self.load_transcript(child_id, before=before, limit=limit)

    # ============================================================================== workspace
    def list_files(self, session_id: str, path: str = "") -> list[FileEntry]:
        self._log("list_files", session_id, path)
        with self._lock:
            self._require_session(session_id)
            tree = dict(self._files.get(session_id, {}))
        prefix = path.strip("/")
        prefix = f"{prefix}/" if prefix else ""
        dirs: set[str] = set()
        files: list[FileEntry] = []
        for vpath, asset in tree.items():
            if not vpath.startswith(prefix):
                continue
            rest = vpath[len(prefix) :]
            if "/" in rest:
                dirs.add(rest.split("/", 1)[0])
            else:
                files.append(self._entry(vpath, asset))
        if prefix and not dirs and not files:
            raise CoreError(f"No such folder: {path}")
        out = [FileEntry(path=f"{prefix}{d}", name=d, kind="dir") for d in sorted(dirs)]
        return out + sorted(files, key=lambda e: e.name.lower())

    def search_files(self, session_id: str, query: str, *, limit: int = 50) -> list[FileEntry]:
        with self._lock:
            self._require_session(session_id)
            tree = dict(self._files.get(session_id, {}))
        q = query.lower().strip()
        hits = [self._entry(p, a) for p, a in sorted(tree.items()) if q in p.lower()]
        return hits[:limit]

    def read_file(self, session_id: str, path: str, *, max_bytes: int = 8_000_000) -> FileContent:
        self._log("read_file", session_id, path)
        with self._lock:
            self._require_session(session_id)
            asset = self._files.get(session_id, {}).get(path.strip("/"))
        if asset is None:
            raise CoreError(f"No such file: {path}")
        data = (ASSETS_DIR / asset).read_bytes()
        kind, language, mime = self._classify(path)
        truncated = len(data) > max_bytes
        data = data[:max_bytes]
        if kind in ("text", "code", "markdown", "html"):
            return FileContent(
                path,
                kind,
                len(data),
                text=data.decode("utf-8", "replace"),
                truncated=truncated,
                language=language,
                mime=mime,
            )
        return FileContent(path, kind, len(data), data=data, truncated=truncated, mime=mime)

    def file_path(self, session_id: str, path: str) -> Path | None:
        with self._lock:
            asset = self._files.get(session_id, {}).get(path.strip("/"))
        return (ASSETS_DIR / asset) if asset else None

    def list_artifacts(self, session_id: str) -> list[Artifact]:
        """RealCore parity: non-superseded ledger ``artifact`` nodes whose detail line 1 is a file of
        this (virtual) workspace, in seq order."""
        with self._lock:
            self._require_session(session_id)
            tree = self._files.get(session_id, {})
            out: list[Artifact] = []
            for node in self._ledger_nodes.get(session_id, ()):
                if node.kind != "artifact" or node.status == "superseded":
                    continue
                lines = node.detail.strip().splitlines()
                rel = lines[0].strip().strip("/") if lines else ""
                if not rel or rel not in tree:
                    continue
                out.append(
                    Artifact(
                        ref=node.node_id,
                        label=node.title,
                        path=rel,
                        kind=self._classify(rel)[0],
                        updated_at=node.updated_at,
                    )
                )
            return out

    def get_ledger(self, session_id: str) -> Ledger:
        with self._lock:
            self._require_session(session_id)
            nodes = tuple(self._ledger_nodes.get(session_id, ()))
            forkable = session_id not in self._children
            return Ledger(
                session_id=session_id,
                revision=self._ledger_rev.get(session_id, 0),
                nodes=nodes,
                total=len(nodes),
                active_total=sum(1 for n in nodes if n.status == "active"),
                forkable=forkable,
                fork_block_reason=None if forkable else LEDGER_FORK_BLOCK_DELEGATE,
            )

    def get_ledger_node(self, session_id: str, node_id: str) -> LedgerNode | None:
        with self._lock:
            self._require_session(session_id)
            return self._find_node(session_id, node_id)

    def add_ledger_node(
        self, session_id: str, *, title: str, detail: str = "", kind: str = "note", parent_id: str | None = None
    ) -> LedgerNode:
        self._log("add_ledger_node", session_id, title, kind, parent_id)
        title = " ".join((title or "").split())
        if not title:
            raise CoreError("A ledger note needs a title.")
        if kind not in AUTHORED_LEDGER_NODE_KINDS:
            raise CoreError(f"Unknown ledger node kind {kind!r}.")
        with self._lock:
            self._require_session(session_id)
            if parent_id is not None:
                parent = self._find_node(session_id, parent_id)
                if parent is None:
                    raise CoreError("That ledger node no longer exists.")
                if self._node_depth(session_id, parent_id) + 1 >= LEDGER_MAX_DEPTH:
                    raise CoreError("The ledger is too deep there; add the note higher up.")
                turn_id, message_id = parent.turn_id, parent.message_id
            else:
                turn_id, message_id = self._latest_user_anchor(session_id)
            node = self._add_node(
                session_id,
                kind=kind,
                title=title[:200],
                detail=(detail or "")[:8000],
                parent_id=parent_id,
                source_kind="user",
                turn_id=turn_id,
                message_id=message_id,
            )
        self._post("workspaceChanged", session_id, "ledger")
        return node

    def set_ledger_node_status(self, session_id: str, node_id: str, status: str) -> LedgerNode:
        self._log("set_ledger_node_status", session_id, node_id, status)
        if status not in LEDGER_USER_STATUSES:
            raise CoreError(f"A ledger node can be set to {' or '.join(LEDGER_USER_STATUSES)} here, not {status!r}.")
        with self._lock:
            self._require_session(session_id)
            nodes = self._ledger_nodes.get(session_id, [])
            i = next((k for k, n in enumerate(nodes) if n.node_id == node_id), -1)
            if i < 0:
                raise CoreError("That ledger node no longer exists.")
            if nodes[i].status == "superseded":
                raise CoreError("A superseded node cannot change status.")
            node = nodes[i] = dataclasses.replace(nodes[i], status=status, updated_at=self._tick())
            self._ledger_rev[session_id] = self._ledger_rev.get(session_id, 0) + 1
        self._post("workspaceChanged", session_id, "ledger")
        return node

    def fork_from_ledger_node(self, session_id: str, node_id: str) -> str:
        """A ``branch`` fork cut at the END of the node's anchor turn (RealCore: ``branch_at_ledger_node``).

        The fork gets the transcript prefix and the ledger nodes anchored inside it plus their ancestors
        (current status), like ``StateDB.create_fork_session``.
        """
        self._log("fork_from_ledger_node", session_id, node_id)
        with self._lock:
            self._require_session(session_id)
            if session_id in self._children:
                raise CoreError(LEDGER_FORK_BLOCK_DELEGATE)
            node = self._find_node(session_id, node_id)
            if node is None:
                raise CoreError("That ledger node no longer exists.")
            items = self._items.get(session_id, [])
            cut = self._fork_cut(items, node)
            if cut is None:
                raise CoreError("This ledger node has no source turn to fork at.")
            watermark = max((m for m in (_msg_num(it.id) for it in items[: cut + 1]) if m is not None), default=0)
            source = self._sessions[session_id]
            new_sid = f"sess_{next(self._ids):04d}"
            now = self._tick()
            summary = SessionSummary(
                id=new_sid,
                title=f"{source.title or 'Untitled'} (fork)",
                created_at=now,
                updated_at=now,
                project_name=source.project_name,
                project_id=source.project_id,
            )
            self._register_session(summary)
            self._controls[new_sid] = self._controls.get(session_id, self._controls[new_sid])
            self._items[new_sid] = [dataclasses.replace(it, session_id=new_sid) for it in items[: cut + 1]]
            self._files[new_sid] = dict(self._files.get(session_id, {}))
            src_nodes = self._ledger_nodes.get(session_id, [])
            by_id = {n.node_id: n for n in src_nodes}
            keep: set[str] = set()
            for n in src_nodes:
                if n.kind not in COLLAPSED_LEDGER_KINDS and n.message_id is not None and n.message_id <= watermark:
                    cur: LedgerNode | None = n
                    while cur is not None and cur.node_id not in keep:
                        keep.add(cur.node_id)
                        cur = by_id.get(cur.parent_id) if cur.parent_id else None
            # A fold group / closed unit is copied iff at least one of its members is
            # (StateDB.create_fork_session; a unit's one member is its contract).
            keep |= {n.folded_into for n in src_nodes if n.node_id in keep and n.folded_into}
            copied = [dataclasses.replace(n, session_id=new_sid) for n in src_nodes if n.node_id in keep]
            # A superseding node past the cut is not copied: its predecessor's pointer must not dangle.
            copied = [
                dataclasses.replace(n, superseded_by=None) if n.superseded_by and n.superseded_by not in keep else n
                for n in copied
            ]
            self._ledger_nodes[new_sid] = copied
            self._ledger_rev[new_sid] = len(copied)
        self._post("sessionUpserted", summary)
        return new_sid

    # ---------------------------------------------------------------- ledger helpers (call under the lock)
    def _find_node(self, session_id: str, node_id: str) -> LedgerNode | None:
        return next((n for n in self._ledger_nodes.get(session_id, ()) if n.node_id == node_id), None)

    def _node_depth(self, session_id: str, node_id: str) -> int:
        depth, cur = 0, self._find_node(session_id, node_id)
        while cur is not None and cur.parent_id is not None and depth <= LEDGER_MAX_DEPTH:
            depth += 1
            cur = self._find_node(session_id, cur.parent_id)
        return depth

    def _user_turns(self, session_id: str) -> list[UserText]:
        return [it for it in self._items.get(session_id, ()) if isinstance(it, UserText)]

    def _anchor_of(self, session_id: str, item: TranscriptItem) -> tuple[int | None, int | None]:
        """(turn_id, message_id) of ``item``: the turn is the 1-based index of its user message."""
        turn = 0
        for it in self._items.get(session_id, ()):
            if isinstance(it, UserText):
                turn += 1
            if it.id == item.id:
                return (turn or None), _msg_num(it.id)
        return None, _msg_num(item.id)

    def _latest_user_anchor(self, session_id: str) -> tuple[int | None, int | None]:
        users = self._user_turns(session_id)
        return self._anchor_of(session_id, users[-1]) if users else (None, None)

    def _fork_cut(self, items: list[TranscriptItem], node: LedgerNode) -> int | None:
        """Index of the last item of the node's anchor turn (else of its anchor message)."""
        start: int | None = None
        if node.turn_id is not None:
            turn = 0
            for i, it in enumerate(items):
                if isinstance(it, UserText):
                    turn += 1
                    if turn == node.turn_id:
                        start = i
                        break
        if start is None and node.message_id is not None:
            start = next((i for i, it in enumerate(items) if _msg_num(it.id) == node.message_id), None)
        if start is None:
            return None
        end = start
        for i in range(start + 1, len(items)):
            if isinstance(items[i], UserText):
                break
            end = i
        return end

    def _mint_node_id(self, session_id: str) -> str:
        taken = {n.node_id for n in self._ledger_nodes.get(session_id, ())}
        while True:
            nid = hashlib.sha1(f"{session_id}:{next(self._ids)}".encode()).hexdigest()[:10]
            if nid not in taken:
                return nid

    def _add_node(
        self,
        session_id: str,
        *,
        kind: str,
        title: str,
        source_kind: str,
        detail: str = "",
        parent_id: str | None = None,
        status: str = "active",
        source_ref: str | None = None,
        turn_id: int | None = None,
        message_id: int | None = None,
        at: float | None = None,
        verdict: str | None = None,
        verdict_reason: str = "",
    ) -> LedgerNode:
        now = self._tick() if at is None else at
        node = LedgerNode(
            node_id=self._mint_node_id(session_id),
            parent_id=parent_id,
            kind=kind,
            status=status,
            title=title,
            detail=detail,
            source_kind=source_kind,
            source_ref=source_ref,
            session_id=session_id,
            turn_id=turn_id,
            message_id=message_id,
            message_uuid=None,
            created_at=now,
            updated_at=now,
            verdict=verdict,
            verdict_reason=verdict_reason,
        )
        self._ledger_nodes.setdefault(session_id, []).append(node)
        self._ledger_rev[session_id] = self._ledger_rev.get(session_id, 0) + 1
        return node

    def _supersede_node(self, session_id: str, old_id: str, new_id: str) -> None:
        nodes = self._ledger_nodes[session_id]
        i = next(k for k, n in enumerate(nodes) if n.node_id == old_id)
        nodes[i] = dataclasses.replace(nodes[i], status="superseded", superseded_by=new_id)
        self._ledger_rev[session_id] += 1

    def _add_fold_group(
        self, session_id: str, *, parent_id: str | None, members: Sequence[str], title: str, detail: str = ""
    ) -> LedgerNode:
        """A fold ``group`` over ``members`` (``StateDB.apply_ledger_folds`` shape): the group is anchored
        at its first member, members keep their ``parent_id`` and gain ``folded_into``."""
        nodes = self._ledger_nodes[session_id]
        first = next(n for n in nodes if n.node_id == members[0])
        group = LedgerNode(
            node_id=self._mint_node_id(session_id),
            parent_id=parent_id,
            kind="group",
            status="active",
            title=title,
            detail=detail,
            source_kind="fold",
            source_ref=f"fold:leaf:{parent_id}" if parent_id else f"fold:era:{members[0]}",
            session_id=session_id,
            turn_id=first.turn_id,
            message_id=first.message_id,
            message_uuid=None,
            created_at=first.created_at,
            updated_at=first.created_at,
        )
        # Appended (a NEW seq, as the store mints it); ``Ledger.top_level`` places a group at its first
        # member's position (render_ledger's rule).
        nodes.append(group)
        wanted = set(members)
        for k, n in enumerate(nodes):
            if n.node_id in wanted:
                nodes[k] = dataclasses.replace(n, folded_into=group.node_id)
        self._ledger_rev[session_id] = self._ledger_rev.get(session_id, 0) + 1
        return group

    def export_share(self, session_id: str, *, include_tool_results: bool = False) -> ShareExport:
        """A small deterministic static document: the session's text turns and its graph-visible ledger
        top level (fold groups and closed units as ``<details>``, a unit with its criteria tally). No
        script; the real export is ``scigent.share.export``."""
        self._log("export_share", session_id, include_tool_results)
        with self._lock:
            if session_id not in self._sessions:
                raise SessionNotFound(session_id)
            summary = self._sessions[session_id]
            items = list(self._items.get(session_id, ()))
            ledger = self.get_ledger(session_id)
        return _fake_share_export(summary, items, ledger)

    def usage_snapshot(self, session_ids: Sequence[str] = ()) -> UsageSnapshot | None:
        """Canned, deterministic numbers: tokens derived from each session's cost; capacity from live work."""
        with self._lock:
            ids = list(session_ids) or list(self._sessions)
            rows = []
            for sid in ids:
                summary = self._sessions.get(sid)
                if summary is None:
                    continue
                cost = summary.total_cost_usd or 0.0
                rows.append(
                    SessionUsage(
                        sid,
                        input_tokens=int(cost * 180_000),
                        output_tokens=int(cost * 22_000),
                        cache_read_tokens=int(cost * 640_000),
                        cache_create_tokens=int(cost * 40_000),
                        cost_usd=summary.total_cost_usd,
                    )
                )
            live_children = sum(1 for c in self._children.values() if not c.terminal)
            live_turns = sum(1 for sid in self._sessions if self._is_busy(sid))
        held = min(live_turns + live_children, 6)
        capacity = CapacitySnapshot(
            enabled=True,
            pressure="green",
            in_use_mb=held * 450.0,
            capacity_mb=6 * 450.0,
            held=held,
            queued=max(0, live_turns + live_children - held),
            max_live_sessions=4,
            max_children_per_fanout=6,
            effective_children_per_fanout=6,
            backoff_alpha=1.0,
        )
        return UsageSnapshot(tuple(rows), capacity, taken_at=time.time())

    def plan_usage(self) -> PlanUsage | None:
        with self._lock:
            return self._plan_usage

    def context_fill(self, session_id: str) -> ContextFill | None:
        """Seeded, deterministic demo fill per session (``sess_lactate`` = 41k / 200k window, no budget
        reported; the others fill a 400k budget of a 1M window); None if missing."""
        with self._lock:
            if session_id in self._context_fill:
                return self._context_fill[session_id]
            if session_id not in self._sessions:
                return None
        if session_id == "sess_lactate":
            return ContextFill(41_000, _FAKE_CONTEXT_WINDOW)
        seed = int(hashlib.sha1(session_id.encode()).hexdigest()[:8], 16)  # noqa: S324 - demo seed only
        return ContextFill(8_000 + seed % 150_000, _FAKE_EXTENDED_WINDOW, _FAKE_CONTEXT_BUDGET)

    def usage_state(self, session_id: str) -> UsageLimitState:
        """The governor level derived from :meth:`plan_usage` (the fullest window vs the 80 / 95 %
        thresholds) plus the session's parked status (:meth:`set_session_parked`). Never raises."""
        with self._lock:
            plan = self._plan_usage
            parked = self._parked.get(session_id)
        windows = plan.windows if plan is not None else ()
        top = max(windows, key=lambda w: w.utilization, default=None)
        level = "ok"
        if top is not None and top.utilization >= PLAN_USAGE_HARD:
            level = "hard"
        elif top is not None and top.utilization >= PLAN_USAGE_SOFT:
            level = "soft"
        return UsageLimitState(
            level=level,
            utilization=None if top is None else top.utilization,
            window=None if top is None else top.key,
            resets_at=None if top is None else top.resets_at,
            parked=parked,
        )

    def set_session_parked(self, session_id: str, status: str | None) -> None:
        """Test / demo hook (not on the facade): mark the session parked (``paused_quota`` /
        ``paused_memory``) or not (None). Like the real runner, the session's next message unparks it."""
        if status is not None and status not in PARKED_STATUSES:
            raise ValueError(f"not a parked status: {status!r}")
        with self._lock:
            if status is None:
                self._parked.pop(session_id, None)
            else:
                self._parked[session_id] = status

    def set_context_fill(self, session_id: str, fill: ContextFill | None) -> None:
        """Test / demo hook: override the session's context fill (None = unknown)."""
        with self._lock:
            self._context_fill[session_id] = fill

    def set_plan_usage(self, usage: PlanUsage | None) -> None:
        """Test / screenshot hook (not on the facade): replace what :meth:`plan_usage` returns."""
        with self._lock:
            self._plan_usage = usage

    def provider_usage(self) -> tuple[ProviderUsage, ...]:
        """Claude (its plan windows, as :meth:`plan_usage`), a token-only provider with ledger history, and
        a never-used one (``tokens_total == 0``: the meter leaves it out)."""
        with self._lock:
            override = getattr(self, "_provider_usage_override", None)
            plan = self._plan_usage
        if override is not None:
            return override
        windows = plan.windows if plan is not None else ()
        return (
            ProviderUsage("claude", "Claude", "C", windows, 1_240_000, 48_900_000),
            ProviderUsage("openai", "OpenAI", "O", (), 312_000, 4_100_000),
            ProviderUsage("codex", "Codex", "X", (), 0, 0),
        )

    def set_provider_usage(self, providers: tuple[ProviderUsage, ...] | None) -> None:
        """Test / screenshot hook (not on the facade): replace :meth:`provider_usage` (None = default)."""
        with self._lock:
            self._provider_usage_override = providers

    # ============================================================================== permissions
    def pending_permissions(self, session_id: str) -> list[PermissionPrompt]:
        with self._lock:
            rows = [p for p in self._permissions.values() if session_id in p.chain]
        return sorted(rows, key=lambda p: p.raised_at)

    def answer_permission(
        self,
        request_id: str,
        *,
        allow: bool,
        scope: str = "once",
        edited_input: Mapping[str, object] | None = None,
        reason: str = "",
    ) -> bool:
        self._log("answer_permission", request_id, allow, scope)
        with self._lock:
            prompt = self._permissions.get(request_id)
            if prompt is None or not prompt.answerable:
                return False
            del self._permissions[request_id]
        scope = scope if scope in prompt.scopes else "once"
        self._post_resolution(prompt, "allowed" if allow else "denied", scope=scope, answered_by="user")
        return True

    # ============================================================================== code sessions
    @staticmethod
    def _existing_dir(path: str | None, *, what: str) -> str:
        if not isinstance(path, str) or not path.strip() or not Path(path).is_absolute():
            raise CoreError(f"{what} needs an absolute folder, got {path!r}")
        logical = os.path.normpath(path)
        if not Path(logical).is_dir():
            raise CoreError(f"That folder does not exist: {logical}")
        return logical

    def get_code_dev_status(self, session_id: str) -> CodeDevStatus | None:
        with self._lock:
            self._require_session(session_id)
            summary = self._sessions.get(session_id)
            child = self._children.get(session_id)
            active_dir = summary.active_dir if summary is not None else (child.active_dir if child else None)
            if not active_dir:
                return None
            buf = dict(self._code_buffers.get(session_id, {}))
            write_root = summary.write_root if summary is not None else None
        return CodeDevStatus(
            session_id=session_id,
            active_dir=active_dir,
            write_root=write_root,
            root=buf.get("root", active_dir),
            pending_regions=int(buf.get("pending_regions", 0)),
            pending_bytes=int(buf.get("pending_bytes", 0)),
            failed_regions=int(buf.get("failed_regions", 0)),
            last_flush_ts=buf.get("last_flush_ts"),
            dir_missing=not Path(active_dir).is_dir(),
        )

    def _post_code_status(self, session_id: str) -> None:
        status = self.get_code_dev_status(session_id)
        if status is not None:
            self._post("codeDevStatusChanged", status)

    def set_active_dir(self, session_id: str, path: str) -> SessionSummary:
        self._log("set_active_dir", session_id, path)
        with self._lock:
            summary = self._sessions.get(session_id)
            if summary is None:
                raise SessionNotFound(session_id)
            if not summary.active_dir:
                raise CoreError("Only a code session has a directory.")
            if self._is_busy(session_id):
                raise CoreError("The directory can be changed once the current turn ends.")
        logical = self._existing_dir(path, what="A code session")
        summary = self._update_session(session_id, active_dir=logical)
        self._post_code_status(session_id)
        return summary

    def set_write_root(self, session_id: str, path: str) -> SessionSummary:
        self._log("set_write_root", session_id, path)
        with self._lock:
            summary = self._sessions.get(session_id)
            if summary is None:
                raise SessionNotFound(session_id)
            if not summary.active_dir:
                raise CoreError("Only a code session has a write root.")
        logical = self._existing_dir(path, what="A write root")
        summary = self._update_session(session_id, write_root=logical)
        self._post_code_status(session_id)
        return summary

    def set_code_buffer(
        self,
        session_id: str,
        *,
        pending_regions: int = 0,
        pending_bytes: int = 0,
        failed_regions: int = 0,
        last_flush_ts: float | None = None,
    ) -> CodeDevStatus | None:
        """Test / demo hook (not on the facade): set a code session's buffer counters and post
        ``codeDevStatusChanged``, as the runtime's coalesced status callback does."""
        with self._lock:
            self._require_session(session_id)
            self._code_buffers[session_id] = {
                "pending_regions": pending_regions,
                "pending_bytes": pending_bytes,
                "failed_regions": failed_regions,
                "last_flush_ts": last_flush_ts,
            }
        self._post_code_status(session_id)
        return self.get_code_dev_status(session_id)

    def list_access_contracts(self, session_id: str) -> list[FolderContract]:
        with self._lock:
            rows = list(self._contracts.get(session_id, {}).values())
        return sorted(rows, key=lambda c: c.folder.lower())

    def grant_access_contract(self, session_id: str, folder: str, *, write: bool = False) -> FolderContract:
        self._log("grant_access_contract", session_id, folder, write)
        if not isinstance(folder, str) or not folder.strip() or not Path(folder).is_absolute():
            raise CoreError(f"a contract needs an absolute folder path, got {folder!r}")
        logical = os.path.normpath(folder)
        if write and Path(logical).parent == Path(logical):
            raise CoreError(f"a system path cannot be granted for writing: {logical}")
        contract = FolderContract(session_id, logical, bool(write), time.time())
        with self._lock:
            self._contracts.setdefault(session_id, {})[logical] = contract
        return contract

    def revoke_access_contract(self, session_id: str, folder: str) -> bool:
        self._log("revoke_access_contract", session_id, folder)
        with self._lock:
            return self._contracts.get(session_id, {}).pop(os.path.normpath(folder), None) is not None

    # ============================================================================== stored data
    # Sample tables in an in-memory SQLite DB, browsed through the SAME read-only module RealCore uses
    # (scigent.state.browse: names-only listing, read-only connection, escaped search, redaction).
    # Memory is in memory. The sample DB is ONE shared SQLite connection (StaticPool), so reads are
    # serialized on ``_data_lock`` (held by the callers of ``_data``). No simulated delay anywhere here.
    def _data(self) -> Any:
        if self._data_engine is None:
            self._data_engine = _sample_data_engine()
        return self._data_engine

    def list_data_tables(self) -> list[DataTable]:
        from scigent.state import browse

        self._log("list_data_tables")
        with self._data_lock:
            tables = browse.list_tables(self._data())
        return [DataTable(t.name) for t in tables]

    def read_data_page(self, table: str, *, offset: int = 0, limit: int = DATA_PAGE_SIZE, query: str = "") -> DataPage:
        from scigent.state import browse

        self._log("read_data_page", table, offset, limit, query)
        try:
            with self._data_lock:
                page = browse.read_page(self._data(), table, offset=offset, limit=limit, query=query)
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc
        columns = tuple(_fake_data_column(c) for c in page.columns)
        return DataPage(page.table, columns, page.rows, page.offset, page.limit, page.has_more, page.query)

    def read_data_row_count(self, table: str, *, query: str = "") -> int:
        from scigent.state import browse

        self._log("read_data_row_count", table, query)
        try:
            with self._data_lock:
                return browse.count_rows(self._data(), table, query=query)
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc

    def list_memory_entries(self) -> list[MemoryEntry]:
        from scigent.state.browse import redact

        self._log("list_memory_entries")
        with self._lock:
            entries = list(self._memory.values())
        # L5 order: pinned, then reinforced; newest first within a group (``updated_at``, then id).
        facts = sorted((e for e in entries if e.scope == "project"), key=lambda e: (e.updated_at, e.id), reverse=True)
        facts.sort(key=lambda e: (not e.pinned, -(0 if e.pinned else e.reinforcement_count)))
        ordered = [e for e in entries if e.scope == "user"] + [
            dataclasses.replace(e, in_prompt=i < FAKE_L5_FACTS) for i, e in enumerate(facts)
        ]
        return [dataclasses.replace(e, content=redact(e.content)) for e in ordered]

    def edit_memory_entry(self, scope: MemoryScope, entry_id: int, content: str) -> None:
        """Supersede: a project fact changes in place; a pref is retracted and a new one added."""
        self._log("edit_memory_entry", scope, entry_id, content)
        text = (content or "").strip()
        if not text:
            raise CoreError("Memory text cannot be empty")
        with self._lock:
            old = self._memory.get((scope, int(entry_id)))
            if old is None:
                raise CoreError("That memory entry no longer exists")
            if scope == "project":
                self._memory[(scope, old.id)] = dataclasses.replace(old, content=text)
                return
            del self._memory[(scope, old.id)]
            new_id = next(self._memory_ids)
            self._memory[(scope, new_id)] = dataclasses.replace(old, id=new_id, content=text)

    def delete_memory_entry(self, scope: MemoryScope, entry_id: int) -> None:
        self._log("delete_memory_entry", scope, entry_id)
        with self._lock:
            if self._memory.pop((scope, int(entry_id)), None) is None:
                raise CoreError("That memory entry no longer exists")

    def set_memory_entry_pinned(self, scope: MemoryScope, entry_id: int, pinned: bool) -> None:
        """An in-memory pin flag (no token budget here: the first :data:`FAKE_L5_FACTS` are "in prompt")."""
        self._log("set_memory_entry_pinned", scope, entry_id, pinned)
        if scope != "project":
            raise CoreError("Only project facts can be pinned")
        with self._lock:
            old = self._memory.get((scope, int(entry_id)))
            if old is None:
                raise CoreError("That memory entry no longer exists")
            self._memory[(scope, old.id)] = dataclasses.replace(old, pinned=bool(pinned))

    def raise_permission(
        self,
        session_id: str,
        tool_name: str,
        tool_input: Mapping[str, object] | None = None,
        *,
        routed_to: str = "user",
        user_only: bool = False,
        timeout_s: float = 3600.0,
        category: str = "other",
    ) -> PermissionPrompt:
        """Test / demo hook (not on the facade): open a permission request for ``session_id`` (a host
        session or a child at any depth) and publish it, like the broker, to the root and the node."""
        with self._lock:
            chain = [session_id]
            seen = {session_id}
            child = self._children.get(session_id)
            while child is not None and child.parent_id and child.parent_id not in seen:
                chain.append(child.parent_id)
                seen.add(child.parent_id)
                child = self._children.get(child.parent_id)
            chain.reverse()
            now = time.time()
            prompt = PermissionPrompt(
                request_id=self._new_id("perm"),
                session_id=session_id,
                conversation_id=chain[0],
                tool_name=tool_name,
                tool_input=dict(tool_input or {}),
                category=category,
                chain=tuple(chain),
                raised_at=now,
                deadline_at=now + timeout_s,
                routed_to=routed_to,
                scopes=("once",) if user_only else ("once", "node", "subtree"),
                user_only=user_only,
            )
            self._permissions[prompt.request_id] = prompt
        for sid in dict.fromkeys((chain[0], session_id)):
            self._post("permissionRequested", dataclasses.replace(prompt, conversation_id=sid))
        return prompt

    def resolve_permission(self, request_id: str, status: str = "timed_out", *, answered_by: str = "system") -> bool:
        """Test / demo hook: settle a request without the user (an ancestor answered, the deadline)."""
        with self._lock:
            prompt = self._permissions.pop(request_id, None)
        if prompt is None:
            return False
        self._post_resolution(prompt, status, answered_by=answered_by)
        return True

    def _post_resolution(self, prompt: PermissionPrompt, status: str, **kw: Any) -> None:
        for sid in dict.fromkeys((prompt.chain[0] if prompt.chain else prompt.session_id, prompt.session_id)):
            self._post(
                "permissionResolved", PermissionResolution(prompt.request_id, prompt.session_id, sid, status, **kw)
            )

    def _log(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))

    def _post(self, name: str, *args: Any) -> None:
        if self._hub is not None and not self._seeding:
            self._hub.post(name, *args)

    def _tick(self, seconds: float = 1.0) -> float:
        with self._lock:
            self._clock += seconds
            return self._clock

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}_{next(self._ids):05d}"

    def _sleep(self, seconds: float, stop: threading.Event | None = None) -> None:
        delay = seconds * self.delay_scale
        ev = stop or self._shutdown
        if ev.wait(delay) if delay > 0 else ev.is_set():
            raise _Stopped
        if self._shutdown.is_set():
            raise _Stopped

    def _spawn(self, target: Callable[[], None], name: str) -> threading.Thread:
        t = threading.Thread(target=target, name=name, daemon=True)
        with self._lock:
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
        t.start()
        return t

    def _require_session(self, session_id: str) -> None:
        if session_id not in self._sessions and session_id not in self._children:
            raise SessionNotFound(session_id)

    def _require_items(self, session_id: str) -> list[TranscriptItem]:
        self._require_session(session_id)
        return self._items.setdefault(session_id, [])

    def _register_session(self, summary: SessionSummary) -> None:
        self._sessions[summary.id] = summary
        self._items.setdefault(summary.id, [])
        self._controls[summary.id] = RuntimeControls(
            host_model=MODELS[0], specialist_model=MODELS[1], host_effort="high", specialist_effort="medium"
        )

    def _update_session(self, session_id: str, **changes: Any) -> SessionSummary:
        with self._lock:
            if session_id not in self._sessions:
                raise SessionNotFound(session_id)
            summary = self._sessions[session_id] = dataclasses.replace(self._sessions[session_id], **changes)
        self._post("sessionUpserted", summary)
        return summary

    @staticmethod
    def _apply_controls(current: RuntimeControls, changes: Mapping[str, object]) -> RuntimeControls:
        unknown = set(changes) - RUNTIME_CONTROL_KEYS
        if unknown:
            raise CoreError(f"Unknown runtime control(s): {', '.join(sorted(unknown))}")
        for key, value in changes.items():
            if key.endswith("_model") and value not in MODELS:
                raise CoreError(f"Unknown model {value!r}")
            if key.endswith("_effort") and value not in EFFORTS:
                raise CoreError(f"Unknown effort {value!r}")
        return dataclasses.replace(current, **dict(changes))

    @staticmethod
    def _classify(path: str) -> tuple[FileKind, str | None, str | None]:
        return _EXT_KIND.get(Path(path).suffix.lower(), ("binary", None, "application/octet-stream"))

    def _entry(self, vpath: str, asset: str) -> FileEntry:
        size = (ASSETS_DIR / asset).stat().st_size
        return FileEntry(
            path=vpath, name=vpath.rsplit("/", 1)[-1], kind=self._classify(vpath)[0], size=size, mtime=BASE_EPOCH
        )

    def _is_busy(self, session_id: str) -> bool:
        return self._turns.get(session_id, TurnStatus(session_id, "idle")).state in ("running", "interrupting")

    def _set_turn(self, session_id: str, state: str, *, phase: str | None = None, error: str | None = None) -> None:
        status = TurnStatus(session_id, state, phase=phase, error=error)  # type: ignore[arg-type]
        with self._lock:
            self._turns[session_id] = status
            summary = self._sessions.get(session_id)
            if summary is not None:
                new_status = (
                    "running" if state in ("running", "interrupting") else ("failed" if state == "failed" else "idle")
                )
                if summary.status != new_status:
                    summary = self._sessions[session_id] = dataclasses.replace(
                        summary, status=new_status, updated_at=self._clock
                    )
                    self._post("sessionUpserted", summary)
        self._post("turnStateChanged", status)

    # ---------------------------------------------------------------- transcript mutation helpers
    def _append(self, session_id: str, item: TranscriptItem) -> TranscriptItem:
        with self._lock:
            self._items.setdefault(session_id, []).append(item)
        self._post("transcriptItemAppended", session_id, item)
        return item

    def _replace_item(self, session_id: str, item: TranscriptItem) -> None:
        with self._lock:
            items = self._items.setdefault(session_id, [])
            for i, existing in enumerate(items):
                if existing.id == item.id:
                    items[i] = item
                    return
            items.append(item)

    def _update(self, session_id: str, item: TranscriptItem) -> TranscriptItem:
        self._replace_item(session_id, item)
        self._post("transcriptItemUpdated", session_id, item)
        return item

    def _stream(
        self,
        session_id: str,
        item: AssistantText | Thinking,
        text: str,
        stop: threading.Event,
        *,
        words_per_delta: int = 3,
        pause: float = 0.04,
    ) -> AssistantText | Thinking:
        kind = "thinking" if isinstance(item, Thinking) else "text"
        words = text.split(" ")
        acc = item.text
        try:
            for i in range(0, len(words), words_per_delta):
                chunk = " ".join(words[i : i + words_per_delta]) + (" " if i + words_per_delta < len(words) else "")
                acc += chunk
                with self._lock:  # stored + posted atomically w.r.t. load_transcript's re-post (RealCore parity)
                    self._replace_item(session_id, dataclasses.replace(item, text=acc))
                    if self._hub is not None:
                        self._hub.post_delta(session_id, item.id, kind, chunk)
                self._sleep(pause, stop)
        finally:
            final = dataclasses.replace(item, text=acc, streaming=False)
            self._update(session_id, final)
        return final

    # ---------------------------------------------------------------- turns
    def _start_turn(self, session_id: str, text: str, attachments: Sequence[str]) -> UserText:
        now = self._tick()
        resp = self._new_id("resp")
        user = UserText(
            id=self._new_id("msg"),
            session_id=session_id,
            response_id=resp,
            created_at=now,
            text=text,
            attachments=tuple(attachments),
        )
        stop = threading.Event()
        self._turn_stop[session_id] = stop
        summary = self._sessions[session_id]
        if summary.title is None:
            self._sessions[session_id] = dataclasses.replace(summary, title=text[:60])
        # Ledger v2 (RealCore parity): the ask itself writes no ledger node; contracts come from the
        # reply envelope and files from the turn-end scan.
        self._append(session_id, user)
        self._set_turn(session_id, "running", phase="thinking")
        lowered = text.lower()
        if any(k in lowered for k in ("fan out", "fanout", "fan-out", "delegate")):
            script = self._script_fanout
        elif "ask" in lowered or "question" in lowered:
            script = self._script_ask
        elif "fail" in lowered:
            script = self._script_fail
        else:
            script = self._script_reply

        def run() -> None:
            final_state, error = "idle", None
            try:
                final_state = script(session_id, resp, stop) or "idle"
            except _Stopped:
                self._close_open_items(session_id)
                if not self._shutdown.is_set():
                    self._append(
                        session_id,
                        SystemNotice(
                            id=self._new_id("msg"),
                            session_id=session_id,
                            response_id=resp,
                            created_at=self._tick(),
                            text="Interrupted by user.",
                            level="warning",
                            kind="interrupted",
                        ),
                    )
            except Exception as exc:  # noqa: BLE001 - a script bug must still settle the turn
                final_state, error = "failed", str(exc)
            if self._shutdown.is_set():
                return
            self._set_turn(session_id, final_state, error=error)
            if self.reset_on_turn_end:
                self._post("transcriptReset", session_id)
            with self._lock:
                queue = self._queued.get(session_id)
                nxt = queue.popleft() if queue else None
                if nxt is not None:
                    self._start_turn(session_id, nxt, ())

        self._spawn(run, f"fake-turn-{session_id}")
        return user

    def _close_open_items(self, session_id: str) -> None:
        with self._lock:
            open_items = [
                it
                for it in self._items.get(session_id, [])
                if getattr(it, "streaming", False) or (isinstance(it, ToolCall) and it.status == "in_progress")
            ]
        for it in open_items:
            if isinstance(it, ToolCall):
                self._update(session_id, dataclasses.replace(it, status="failed"))
            else:
                self._update(session_id, dataclasses.replace(it, streaming=False))

    def _tool(
        self,
        session_id: str,
        resp: str,
        name: str,
        args: str,
        title: str,
        output: str,
        stop: threading.Event,
        *,
        seconds: float = 0.6,
    ) -> None:
        call = self._append(
            session_id,
            ToolCall(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                call_id=self._new_id("call"),
                name=name,
                arguments=args,
                title=title,
            ),
        )
        self._set_turn(session_id, "running", phase=title)
        self._sleep(seconds, stop)
        self._update(session_id, dataclasses.replace(call, status="completed"))
        self._append(
            session_id,
            ToolResult(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                call_id=call.call_id,
                output=output,
            ),
        )

    def _say(self, session_id: str, resp: str, text: str, stop: threading.Event) -> AssistantText:
        item = self._append(
            session_id,
            AssistantText(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                streaming=True,
                persona="scigent_host",
            ),
        )
        return self._stream(session_id, item, text, stop)  # type: ignore[return-value]

    def _think(self, session_id: str, resp: str, text: str, stop: threading.Event) -> None:
        item = self._append(
            session_id,
            Thinking(
                id=self._new_id("msg"), session_id=session_id, response_id=resp, created_at=self._tick(), streaming=True
            ),
        )
        final = self._stream(session_id, item, text, stop, words_per_delta=4, pause=0.03)
        self._update(session_id, dataclasses.replace(final, duration_s=round(2.0 + len(text) / 100, 1)))

    def _script_reply(self, session_id: str, resp: str, stop: threading.Event) -> str:
        self._think(session_id, resp, THINKING_TEXT, stop)
        self._tool(
            session_id,
            resp,
            "run_python",
            '{"path": "analysis/fit_model.py"}',
            "Running fit_model.py",
            "k=1.10 midpoint=4.50 capacity=1.00 sse=0.0042",
            stop,
        )
        self._set_turn(session_id, "running", phase="writing")
        self._say(session_id, resp, REPLY_MARKDOWN, stop)
        self._append(
            session_id,
            ImageItem(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                path="figures/growth_curve_v2.png",
                caption="Figure 2. Logistic fits per condition.",
            ),
        )
        rel = "figures/growth_curve_v2.png"
        with self._lock:
            self._files.setdefault(session_id, {})[rel] = "growth_curve.png"
            known = {n.source_ref for n in self._ledger_nodes.get(session_id, ())}
            if f"file:{rel}" not in known:  # the turn-end scan records a file once
                user = self._user_turns(session_id)[-1:]
                anchor = self._anchor_of(session_id, user[0]) if user else (None, None)
                # the open contract (newest active, unfolded) owns a new file; none -> a root artifact,
                # which only the Artifacts tab shows (RealCore's recorder rule)
                contract = next(
                    (
                        n.node_id
                        for n in reversed(self._ledger_nodes.get(session_id, []))
                        if n.kind == "contract" and n.status == "active" and n.folded_into is None
                    ),
                    None,
                )
                self._add_node(
                    session_id,
                    kind="artifact",
                    title=rel,
                    detail=rel,
                    parent_id=contract,
                    source_kind="file",
                    source_ref=f"file:{rel}",
                    turn_id=anchor[0],
                    message_id=anchor[1],
                )
        self._post("workspaceChanged", session_id, "files")
        self._post("workspaceChanged", session_id, "ledger")
        self._post("workspaceChanged", session_id, "artifacts")
        return "idle"

    def _script_fail(self, session_id: str, resp: str, stop: threading.Event) -> str:
        self._think(session_id, resp, "Trying the requested operation.", stop)
        self._append(
            session_id,
            SystemNotice(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                level="error",
                kind="turn_failed",
                text="The model provider returned an error (fake). Try again.",
            ),
        )
        return "failed"

    def _script_ask(self, session_id: str, resp: str, stop: threading.Event) -> str:
        """The model asks in plain chat (there is no structured question picker); the user types."""
        self._say(session_id, resp, ASK_MARKDOWN, stop)
        return "idle"

    # ---------------------------------------------------------------- fan-out
    def _script_fanout(self, session_id: str, resp: str, stop: threading.Event) -> str:
        self._say(session_id, resp, "I'll screen the six knockout candidates in parallel.", stop)
        fanout_id = self._new_id("fanout")
        call = self._append(
            session_id,
            ToolCall(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                call_id=self._new_id("call"),
                name="delegate_parallel",
                arguments='{"tasks": 6}',
                title="Delegating 6 tasks",
            ),
        )
        self._set_turn(session_id, "running", phase="waiting for 6 delegates")
        children = self._launch_fanout(session_id, fanout_id)
        self._await_children(children, stop)
        with self._lock:
            final = [self._children[c.id] for c in children]
        counts: dict[str, int] = {}
        for c in final:
            counts[c.status] = counts.get(c.status, 0) + 1
        summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
        self._update(session_id, dataclasses.replace(call, status="completed"))
        self._append(
            session_id,
            ToolResult(
                id=self._new_id("msg"),
                session_id=session_id,
                response_id=resp,
                created_at=self._tick(),
                call_id=call.call_id,
                output=f"Fan-out {fanout_id}: {summary}",
            ),
        )
        self._say(
            session_id,
            resp,
            f"The fan-out finished: {summary}. LDHA and PKM2 knockouts reduce lactate the most; MPC1 needs a rerun.",
            stop,
        )
        self._post("notification", Notification(session_id, "child_finished", f"Fan-out finished — {summary}"))
        return "idle"

    def _launch_fanout(self, parent_id: str, fanout_id: str, *, live: bool = True) -> list[ChildSummary]:
        children = []
        for index, (title, persona) in enumerate(FANOUT_TASKS):
            child = self._new_child(parent_id, parent_id, title, persona, fanout_id=fanout_id, depth=1)
            children.append(child)
            if live:
                self._spawn_child_thread(
                    child,
                    steps=4 + index % 3,
                    fail_at=2 if index == FANOUT_FAILING_INDEX else None,
                    nest=index == FANOUT_NESTING_INDEX,
                )
        return children

    def _new_child(
        self,
        parent_id: str,
        root_id: str,
        title: str,
        persona: str,
        *,
        fanout_id: str | None,
        depth: int,
        status: str = "launching",
    ) -> ChildSummary:
        cid = self._new_id("child")
        with self._lock:
            # a code session's children work in its directory (they may narrow; the demo never does)
            parent_dir = self._sessions[root_id].active_dir if root_id in self._sessions else None
        child = ChildSummary(
            active_dir=parent_dir,
            active_dir_label="." if parent_dir else None,
            id=cid,
            parent_id=parent_id,
            root_id=root_id,
            title=title,
            persona=persona,
            status=status,
            fanout_id=fanout_id,
            depth=depth,
            progress=0.0,  # type: ignore[arg-type]
            iterations_max=12,
            started_at=self._tick(),
        )
        with self._lock:
            self._children[cid] = child
            self._items[cid] = [
                UserText(
                    id=self._new_id("msg"),
                    session_id=cid,
                    created_at=child.started_at,
                    text=f"Task brief: {title}. Report effect size and confidence.",
                )
            ]
            self._child_stop[cid] = threading.Event()
            self._child_done[cid] = threading.Event()
        self._post("childUpserted", parent_id, child)
        return child

    def _upsert_child(self, child: ChildSummary, **changes: Any) -> ChildSummary:
        with self._lock:
            child = self._children[child.id] = dataclasses.replace(self._children[child.id], **changes)
        if child.terminal:
            self._post("childFinished", child.parent_id, child)
        else:
            self._post("childUpserted", child.parent_id, child)
        return child

    def _spawn_child_thread(
        self, child: ChildSummary, *, steps: int, fail_at: int | None, nest: bool = False, resumed: bool = False
    ) -> None:
        stop = self._child_stop[child.id]
        if stop.is_set():
            stop = self._child_stop[child.id] = threading.Event()
        done = self._child_done[child.id]
        done.clear()

        def run() -> None:
            cid = child.id
            try:
                self._sleep(0.2, stop)
                # a sample contract: 3 criteria, met one by one while the child works (n/m on the graph)
                current = self._upsert_child(child, status="running", contract_met=0, contract_total=3)
                grandchildren: list[ChildSummary] = []
                for step in range(steps):
                    tool = ("read_file", "run_python", "search_literature", "plot")[step % 4]
                    self._append(
                        cid,
                        ToolCall(
                            id=self._new_id("msg"),
                            session_id=cid,
                            created_at=self._tick(),
                            call_id=self._new_id("call"),
                            name=tool,
                            status="completed",
                            title=f"{tool} (step {step + 1})",
                            persona=child.persona,
                        ),
                    )
                    with self._lock:
                        current = self._children[cid] = dataclasses.replace(
                            self._children[cid],
                            current_tool=tool,
                            iterations_used=current.iterations_used + 1,
                            progress=round((step + 1) / steps, 3),
                            cost_usd=round(current.cost_usd + 0.012, 4),
                            tokens=(current.tokens or 0) + 1_850 + 137 * step,
                            last_message_preview=f"Step {step + 1}/{steps}: {tool}",
                        )
                    self._post(
                        "childProgress",
                        child.parent_id,
                        ChildProgress(
                            cid,
                            child.parent_id,
                            progress=current.progress,
                            current_tool=tool,
                            iterations_used=current.iterations_used,
                            cost_usd=current.cost_usd,
                            message=current.last_message_preview,
                            tokens=current.tokens,
                        ),
                    )
                    if nest and step == 1 and not resumed:
                        for j in range(2):
                            gc = self._new_child(
                                cid,
                                child.root_id,
                                f"{child.title} · replicate {j + 1}",
                                "bio_analyst",
                                fanout_id=None,
                                depth=child.depth + 1,
                            )
                            grandchildren.append(gc)
                            self._spawn_child_thread(gc, steps=2, fail_at=None)
                    met = min(current.contract_total, (step + 1) * current.contract_total // (steps + 1))
                    if met != current.contract_met:
                        current = self._upsert_child(current, contract_met=met)
                    if fail_at is not None and step == fail_at:
                        raise RuntimeError("Assay table missing column 'flux' (fake failure)")
                    self._sleep(0.35, stop)
                self._await_children(grandchildren, stop)
                self._append(
                    cid,
                    AssistantText(
                        id=self._new_id("msg"),
                        session_id=cid,
                        created_at=self._tick(),
                        text=f"**Result** for {child.title}: effect size 0.{3 + steps} (95% CI ±0.1).",
                        persona=child.persona,
                    ),
                )
                self._upsert_child(
                    current,
                    status="completed",
                    contract_met=current.contract_total,
                    progress=1.0,
                    current_tool=None,
                    can_stop=False,
                    finished_at=self._tick(),
                )
            except _Stopped:
                if not self._shutdown.is_set():
                    self._append(
                        cid,
                        SystemNotice(
                            id=self._new_id("msg"),
                            session_id=cid,
                            created_at=self._tick(),
                            text="Stopped by user.",
                            level="warning",
                            kind="interrupted",
                        ),
                    )
                    self._upsert_child(
                        self._children[cid],
                        status="stopped",
                        current_tool=None,
                        can_stop=False,
                        can_resume=True,
                        finished_at=self._tick(),
                    )
            except RuntimeError as exc:
                self._append(
                    cid,
                    SystemNotice(
                        id=self._new_id("msg"),
                        session_id=cid,
                        created_at=self._tick(),
                        text=str(exc),
                        level="error",
                        kind="turn_failed",
                    ),
                )
                self._upsert_child(
                    self._children[cid],
                    status="failed",
                    current_tool=None,
                    error=str(exc),
                    can_stop=False,
                    can_resume=True,
                    finished_at=self._tick(),
                )
            finally:
                done.set()

        self._spawn(run, f"fake-child-{child.id}")

    def _await_children(self, children: Sequence[ChildSummary], stop: threading.Event) -> None:
        for child in children:
            done = self._child_done[child.id]
            while not done.wait(0.02):
                if stop.is_set() or self._shutdown.is_set():
                    raise _Stopped

    def _descendants(self, root: str) -> list[ChildSummary]:
        out: list[ChildSummary] = []
        frontier = [root]
        while frontier:
            parent = frontier.pop(0)
            kids = sorted((c for c in self._children.values() if c.parent_id == parent), key=lambda c: c.id)
            out.extend(kids)
            frontier.extend(k.id for k in kids)
        return out

    # ---------------------------------------------------------------- seed data
    def _seed(self) -> None:
        t = BASE_EPOCH - 86_400 * 3
        lactate = SessionSummary(
            id="sess_lactate",
            title="Lactate shift under hypoxia",
            created_at=t,
            updated_at=t + 7_200,
            project_name="Hypoxia",
            project_id="proj_hypoxia",
            total_cost_usd=0.42,
            tokens_total=370_440,
        )
        fanout = SessionSummary(
            id="sess_fanout",
            title="Screen 6 knockout candidates",
            created_at=t + 3_600,
            updated_at=t + 10_800,
            project_name="Hypoxia",
            project_id="proj_hypoxia",
            total_cost_usd=1.37,
            tokens_total=1_208_340,
        )
        question = SessionSummary(
            id="sess_question",
            title="Choose a normalisation method",
            created_at=t + 7_200,
            updated_at=t + 14_400,
            total_cost_usd=0.08,
            tokens_total=70_560,
            project_name="Methods",
            project_id="proj_methods",
        )
        blank = SessionSummary(id="sess_blank", title=None, created_at=t + 9_000, updated_at=t + 9_000)
        archived = SessionSummary(
            id="sess_archived", title="Old pilot analysis", archived=True, created_at=t - 86_400, updated_at=t - 80_000
        )
        self._projects["proj_hypoxia"] = ProjectSummary("proj_hypoxia", "Hypoxia", created_at=t - 86_400 * 7)
        self._projects["proj_methods"] = ProjectSummary("proj_methods", "Methods", created_at=t - 86_400 * 2)
        for s in (lactate, fanout, question, blank, archived):
            self._register_session(s)

        # sess_lactate: a full finished turn + workspace
        sid, resp = "sess_lactate", "resp_seed_1"

        def mk(cls, **kw):
            return cls(id=self._new_id("msg"), session_id=sid, response_id=resp, created_at=t + 60, **kw)

        call_id = "call_seed_1"
        self._items[sid] = [
            mk(UserText, text="Compare lactate across the three oxygen conditions."),
            mk(Thinking, text=THINKING_TEXT, duration_s=4.2),
            mk(
                ToolCall,
                call_id=call_id,
                name="read_file",
                arguments='{"path": "analysis/results.csv"}',
                status="completed",
                title="Reading results.csv",
            ),
            mk(ToolResult, call_id=call_id, output="condition,o2_pct,lactate_mM,sd\nnormoxia,21,1.9,0.2\n…"),
            mk(AssistantText, text=REPLY_MARKDOWN, persona="scigent_host"),
            mk(ImageItem, path="figures/pathway.svg", mime="image/svg+xml", caption="Figure 1. Pathway sketch."),
            mk(SystemNotice, text="Context compressed (48k → 12k tokens).", kind="compressed"),
        ]
        self._files[sid] = dict(WORKSPACE_TREE)
        self._seed_lactate_ledger(sid, t)

        # sess_fanout: a finished fan-out tree (mixed terminal states) + a transcript
        sid2, resp2 = "sess_fanout", "resp_seed_2"
        self._items[sid2] = [
            UserText(
                id=self._new_id("msg"),
                session_id=sid2,
                response_id=resp2,
                created_at=t + 3_700,
                text="Screen the six knockout candidates in parallel.",
            ),
            ToolCall(
                id=self._new_id("msg"),
                session_id=sid2,
                response_id=resp2,
                created_at=t + 3_710,
                call_id="call_seed_2",
                name="delegate_parallel",
                arguments='{"tasks": 6}',
                status="completed",
                title="Delegated 6 tasks",
            ),
            AssistantText(
                id=self._new_id("msg"),
                session_id=sid2,
                response_id=resp2,
                created_at=t + 9_000,
                text="Four knockouts finished; **MPC1** failed and **PKM2** was stopped. "
                "Open a child to see its transcript.",
            ),
        ]
        self._files[sid2] = {k: v for k, v in WORKSPACE_TREE.items() if k.startswith(("figures/", "analysis/"))}
        seeded = self._launch_fanout(sid2, "fanout_seed", live=False)
        statuses = ("completed", "completed", "completed", "completed", "failed", "stopped")
        contracts = ((3, 3), (2, 2), (0, 0), (4, 4), (1, 3), (2, 4))  # (met, total); (0, 0) = no criteria
        for child, status, (met, total) in zip(seeded, statuses, contracts, strict=True):
            final = dataclasses.replace(
                child,
                status=status,
                contract_met=met,
                contract_total=total,
                progress=1.0 if status == "completed" else 0.5,
                iterations_used=5,
                cost_usd=0.21,
                tokens=14_200,
                finished_at=t + 8_000,
                can_stop=False,
                can_resume=status in ("failed", "stopped"),
                error="Assay table missing column 'flux'" if status == "failed" else None,
                last_message_preview="Effect size 0.6 (95% CI ±0.1)" if status == "completed" else None,
            )
            self._children[child.id] = final
            self._child_done[child.id].set()
            self._items[child.id].append(
                AssistantText(
                    id=self._new_id("msg"),
                    session_id=child.id,
                    created_at=t + 7_000,
                    text=f"Finished **{child.title}** ({status}).",
                )
            )
        nested = seeded[FANOUT_NESTING_INDEX]
        for j in range(2):
            gc = self._new_child(
                nested.id, sid2, f"{nested.title} · replicate {j + 1}", "bio_analyst", fanout_id=None, depth=2
            )
            self._children[gc.id] = dataclasses.replace(
                gc,
                status="completed",
                progress=1.0,
                can_stop=False,
                iterations_used=2,
                cost_usd=0.05,
                tokens=3_400,
                finished_at=t + 7_500,
            )
            self._child_done[gc.id].set()

        # sess_question: the assistant asked in plain chat and is waiting for a typed answer
        sid3 = "sess_question"
        self._items[sid3] = [
            UserText(
                id=self._new_id("msg"),
                session_id=sid3,
                response_id="resp_seed_3",
                created_at=t + 7_250,
                text="Normalise the plate-reader data before fitting.",
            ),
            AssistantText(
                id=self._new_id("msg"),
                session_id=sid3,
                response_id="resp_seed_3",
                created_at=t + 7_290,
                text=ASK_MARKDOWN,
            ),
        ]
        self._items["sess_archived"] = [
            UserText(id=self._new_id("msg"), session_id="sess_archived", created_at=t - 86_000, text="Pilot run."),
        ]
        self._seed_other_ledgers(t)

    # ------------------------------------------------------------------ seeded ledgers
    def _seed_lactate_ledger(self, sid: str, t: float) -> None:
        """A realistic downward ledger over the seeded lactate turn (the goal on top, 3 levels deep)."""
        (user,) = self._user_turns(sid)
        a = self._anchor_of(sid, user)
        call = next(it for it in self._items[sid] if isinstance(it, ToolCall))
        reply = next(it for it in self._items[sid] if isinstance(it, AssistantText))
        a_call = (a[0], self._anchor_of(sid, call)[1])
        a_reply = (a[0], self._anchor_of(sid, reply)[1])

        def add(kind: str, title: str, src: str, anchor: tuple[int | None, int | None], dt: float, **kw: Any) -> str:
            return self._add_node(
                sid, kind=kind, title=title, source_kind=src, turn_id=anchor[0], message_id=anchor[1], at=t + dt, **kw
            ).node_id

        goal = add(
            "goal",
            user.text,
            "user",
            a,
            60,
            detail=user.text,
            source_ref=f"message:{a[1]}",
        )
        add(
            "decision",
            "Normalise by blank-subtracted OD600",
            "user",
            a,
            62,
            parent_id=goal,
            status="resolved",
            detail="Chosen over t=0 normalisation: the blank wells drift less than the t=0 reads.",
        )
        # The older tool steps of the turn, folded under one deterministic group (LEDGER_ONLY.md 4.3:
        # the members keep their parent; the group hangs under the same parent and is what the
        # top level shows). Three newer steps stay unfolded, like the real fold pass keeps them.
        steps = [
            ("read_file", "read_file analysis/results.csv → 3 conditions × (mean, sd).", 64),
            ("run_python", "run_python analysis/fit_model.py → k=1.10 midpoint=4.50.", 66),
            ("run_python", "run_python analysis/fit_model.py --bootstrap 1000 → CI computed.", 68),
            ("fs_glob", "fs_glob figures/*.png → 1 file.", 70),
        ]
        members = [
            add(
                "result",
                f"{tool} succeeded",
                "tool",
                a_call,
                dt,
                parent_id=goal,
                detail=detail,
                source_ref=f"tool_audit:{a_call[1]}:{i}",
            )
            for i, (tool, detail, dt) in enumerate(steps)
        ]
        for i, (tool, dt) in enumerate((("read_file", 72), ("run_python", 74), ("fs_glob", 76))):
            add(
                "result",
                f"{tool} succeeded",
                "tool",
                a_call,
                dt,
                parent_id=goal,
                detail=f"{tool} (recent step {i + 1}).",
                source_ref=f"tool_audit:{a_call[1]}:r{i}",
            )
        self._add_fold_group(
            sid,
            parent_id=goal,
            members=members,
            title="4 tool steps: run_python ×2, fs_glob ×1, read_file ×1",
            detail=f"Folded under {goal}: {user.text[:80]}\nfs_glob: 1 (0 failed)\nread_file: 1 (0 failed)\n"
            "run_python: 2 (0 failed)",
        )
        old = add(
            "fact",
            "Lactate rises 1.5× at 1% O₂",
            "turn",
            a_reply,
            3_900,
            parent_id=goal,
            detail="First pass, before outlier wells C4/C5 were excluded.",
        )
        fact = add(
            "fact",
            "Lactate rises 2.1× at 1% O₂ (95% CI 1.7–2.5)",
            "turn",
            a_reply,
            4_000,
            parent_id=goal,
            detail="Welch t-test severe vs normoxia, n=6 per arm, p < 0.001. Outlier wells C4/C5 excluded "
            "(pipetting error noted in the run log). Mild hypoxia: 1.3× (CI 1.0–1.6).",
        )
        self._supersede_node(sid, old, fact)
        add(
            "artifact",
            "Growth curves",
            "file",
            a_reply,
            4_010,
            parent_id=fact,
            detail="figures/growth_curve.png",
            source_ref="file:figures/growth_curve.png",
        )
        ldha = add(
            "fact",
            "LDHA expression up 3.4×",
            "turn",
            a_reply,
            4_100,
            parent_id=goal,
            detail="qPCR, normalised to ACTB; consistent with HIF1A-driven glycolytic shift.",
        )
        add(
            "artifact",
            "Pathway sketch",
            "file",
            a_reply,
            4_110,
            parent_id=ldha,
            detail="figures/pathway.svg",
            source_ref="file:figures/pathway.svg",
        )
        add(
            "artifact",
            "Lactate table",
            "file",
            a_reply,
            4_120,
            parent_id=goal,
            detail="analysis/results.csv",
            source_ref="file:analysis/results.csv",
        )
        q = add(
            "question",
            "Is the severe (1% O₂) arm adequately powered?",
            "turn",
            a_reply,
            4_200,
            parent_id=goal,
            detail="The CI on the severe arm is wide (±0.4). A power analysis at the observed effect size "
            "suggests n≈9 for 80% power.",
        )
        add(
            "note",
            "Replicate at 0.5% O₂ before writing up",
            "user",
            a_reply,
            4_300,
            parent_id=q,
            detail="Book the hypoxia chamber for next week; reuse the same plate layout.",
        )

    def _seed_unit_demo(self, sid: str, anchor: tuple[int | None, int | None], t: float) -> None:
        """The ledger-v2 demo (LEDGER_V2_PLAN.md 3.3 shapes; ``envelope`` / ``check`` / ``fold`` nodes
        only): one standalone question, one CLOSED unit (criteria v1 superseded by v2; met, unmet and
        pending criteria; results with an evidence block) and one OPEN unit (an update and an open
        question). It lives in ``sess_question``, apart from the legacy lactate history.

        Verdicts are set directly on the criterion / contract / unit nodes (RealCore projects them with
        ``state.session_ledger``'s helpers); the ``verdict`` children are the append-only history.
        """
        base = f"m{anchor[1]}"

        def add(kind: str, title: str, src: str, dt: float, **kw: Any) -> str:
            return self._add_node(
                sid, kind=kind, title=title, source_kind=src, turn_id=anchor[0], message_id=anchor[1], at=t + dt, **kw
            ).node_id

        def criteria(
            parent: str, ordinal: int, version: int, items: Sequence[str], *, dt: float, **kw: Any
        ) -> list[str]:
            version_id = add(
                "criteria",
                f"Acceptance criteria (v{version})",
                "envelope",
                dt,
                parent_id=parent,
                detail="\n".join(items),
                source_ref=f"env:{base}:{ordinal}:criteria",
            )
            return [version_id] + [
                add(
                    "criterion",
                    item,
                    "envelope",
                    dt + 1 + i,
                    parent_id=version_id,
                    detail=item,
                    source_ref=f"env:{base}:{ordinal}:criterion:{i}",
                    **kw,
                )
                for i, item in enumerate(items)
            ]

        def evidence(msg: str, *pointers: str) -> str:
            return msg + "\n\nEvidence:\n" + "\n".join(f"- {p}" for p in pointers)

        # ---- a standalone question (asked while no unit was open)
        add(
            "question",
            "Which normalisation for the plate-reader data?",
            "envelope",
            4_900,
            detail="Options: blank-subtracted OD600 · normalise to t=0 · log-transform then fit.",
            source_ref=f"env:{base}:0:question",
        )
        # ---- the closed unit: a logistic fit, refined once, then closed by the next unit's criteria
        fit_msg = "Fit a logistic growth model to each oxygen arm and report k and the midpoint."
        fit = add(
            "contract",
            "Fit a logistic growth model per oxygen arm",
            "envelope",
            5_000,
            detail=fit_msg,
            source_ref=f"env:{base}:1:contract",
            verdict="unmet",
        )
        v1 = criteria(fit, 1, 1, dt=5_010, items=("Fit converges for every arm", "Report k and the midpoint per arm"))
        v2_items = (
            "Fit converges for every arm",
            "Bootstrap 95% CI for k in every arm",
            "Residual plot saved under figures/",
        )
        reasons = (
            ("met", "analysis/fit_model.py ran and all three fits converged (analysis/results.csv)."),
            ("unmet", "The evidence covers the normoxia and mild arms only; the severe arm has no CI."),
            (None, ""),
        )
        v2 = criteria(fit, 2, 2, v2_items, dt=5_020)
        for old in v1:  # refinement: the old version AND its criteria are superseded by the new version
            self._supersede_node(sid, old, v2[0])
        nodes = self._ledger_nodes[sid]
        for crit_id, (verdict, reason) in zip(v2[1:], reasons, strict=True):
            k = next(i for i, n in enumerate(nodes) if n.node_id == crit_id)
            nodes[k] = dataclasses.replace(nodes[k], verdict=verdict or "pending", verdict_reason=reason)
            if verdict is not None:
                add(
                    "verdict",
                    verdict,
                    "check",
                    5_100,
                    parent_id=crit_id,
                    detail=reason,
                    source_ref=f"verdict:{crit_id}:llm",
                )
        add(
            "result",
            "Logistic fits converged for all three arms",
            "envelope",
            5_030,
            parent_id=fit,
            detail=evidence(
                "Fitted k and the midpoint per arm; severe hypoxia slows growth (k 0.72 vs 1.10).",
                "analysis/fit_model.py",
                "analysis/results.csv",
            ),
            source_ref=f"env:{base}:3:result",
        )
        add(
            "sub_result",
            "Bootstrap done for the normoxia and mild arms",
            "envelope",
            5_040,
            parent_id=fit,
            detail="1000 resamples each; the severe arm is still running.",
            source_ref=f"env:{base}:4:sub_result",
        )
        add(
            "issue",
            "Severe-arm bootstrap hit the iteration cap",
            "envelope",
            5_050,
            parent_id=fit,
            detail="maxfev=800 was reached in 14% of resamples; raising it doubles the runtime.",
            source_ref=f"env:{base}:5:issue",
        )
        add(
            "result",
            "Growth-rate table written",
            "envelope",
            5_060,
            parent_id=fit,
            detail=evidence("k, midpoint and their CIs per arm.", "analysis/results.csv"),
            source_ref=f"env:{base}:6:result",
        )
        # switch-over: the contract resolves and folds into one ``unit`` node
        unit = add(
            "unit",
            "Fit a logistic growth model per oxygen arm",
            "fold",
            5_200,
            detail="Closed unit: 3 criteria, 2 results.",
            source_ref=f"unit:{fit}",
            verdict="unmet",
        )
        k = next(i for i, n in enumerate(nodes) if n.node_id == fit)
        nodes[k] = dataclasses.replace(nodes[k], status="resolved", folded_into=unit)
        self._ledger_rev[sid] += 1

        # ---- the open unit: a power analysis, with an update and a question back to the user
        power = add(
            "contract",
            "Power analysis for the severe (1% O₂) arm",
            "envelope",
            5_210,
            detail="Work out the replicate count the severe arm needs for 80% power.",
            source_ref=f"env:{base}:7:contract",
            verdict="pending",
        )
        criteria(
            power,
            7,
            1,
            ("Required n for 80% power at the observed effect", "Sensitivity across effects 1.5×–2.5×"),
            dt=5_220,
            verdict="pending",
        )
        add(
            "update",
            "Pulled the per-well variances from the plate-reader export",
            "envelope",
            5_300,
            parent_id=power,
            detail="Pooled SD 0.41 mM across the severe arm's six wells.",
            source_ref=f"env:{base}:8:update",
        )
        add(
            "question",
            "Assume equal variances across the arms?",
            "envelope",
            5_310,
            parent_id=power,
            detail="Welch's correction changes the required n from 9 to 11.",
            source_ref=f"env:{base}:9:question",
        )

    def _seed_other_ledgers(self, t: float) -> None:
        sid = "sess_fanout"
        users = self._user_turns(sid)
        if users:
            a = self._anchor_of(sid, users[0])
            g = self._add_node(
                sid,
                kind="goal",
                title=users[0].text,
                detail=users[0].text,
                source_kind="user",
                source_ref=f"message:{a[1]}",
                turn_id=a[0],
                message_id=a[1],
                at=t + 3_700,
            ).node_id
            kids = [c for c in self._children.values() if c.parent_id == sid]
            self._add_node(
                sid,
                kind="result",
                title=f"delegate_parallel: {len(kids)} children",
                detail="\n".join(f"{c.id} · {c.title} · {c.status}" for c in kids),
                parent_id=g,
                source_kind="delegation",
                source_ref="delegation:fanout_seed",
                turn_id=a[0],
                message_id=a[1],
                at=t + 9_000,
            )
            self._add_node(
                sid,
                kind="question",
                title="Why did the MPC1 knockout fail?",
                detail="Assay table missing column 'flux' — rerun after the export is fixed?",
                parent_id=g,
                source_kind="turn",
                turn_id=a[0],
                message_id=a[1],
                at=t + 9_010,
            )
        sid = "sess_question"
        replies = [it for it in self._items.get(sid, ()) if isinstance(it, AssistantText)]
        if replies:
            # the ledger-v2 demo, anchored at the assistant's reply; its times follow that reply
            self._seed_unit_demo(sid, self._anchor_of(sid, replies[-1]), t + 2_400)


def _default_plan_usage() -> PlanUsage:
    """Canned plan windows for the meter: 5-hour at 42% (resets in 2 h), weekly at 18% (in 3 days)."""
    now = BASE_EPOCH
    return PlanUsage(
        windows=(
            PlanUsageWindow("five_hour", "5-hour", 0.42, resets_at=now + 7_200),
            PlanUsageWindow("seven_day", "Weekly", 0.18, resets_at=now + 3 * 86_400),
        ),
        observed_at=now,
    )


def _fake_share_export(summary: SessionSummary, items: Sequence[TranscriptItem], ledger: Ledger) -> ShareExport:
    """FakeCore's static share document (deterministic for a given session state)."""
    from html import escape

    from scigent.share.render import SHARE_CSP

    title = summary.title or "Untitled session"
    turns: list[str] = []
    for item in items:
        if isinstance(item, UserText):
            turns.append(f'<section class="user"><h3>You</h3><p>{escape(item.text)}</p></section>')
        elif isinstance(item, AssistantText):
            turns.append(f'<section class="assistant"><h3>Scigent</h3><p>{escape(item.text)}</p></section>')

    def node_html(node: LedgerNode) -> str:
        label = f"<b>{escape(node.kind)}</b> {escape(node.title)}"
        if node.kind == "unit":  # collapsed with its tally; the contract subtree inside
            met, unmet, unknown, pending = ledger.unit_tally(node.node_id)
            tally = f"{met} met · {unmet} unmet · {unknown + pending} open"
            members = "".join(
                f"<li>{escape(m.kind)}: {escape(m.title)}</li>"
                for m in ledger.unit_nodes(node.node_id)
                if m.status != "superseded"
            )
            return f"<li><details><summary>{label} ({escape(tally)})</summary><ul>{members}</ul></details></li>"
        if node.is_group:
            members = "".join(
                f"<li>{escape(m.kind)}: {escape(m.title)}</li>"
                for m in ledger.members(node.node_id)
                if Ledger.graph_visible(m)
            )
            return f"<li><details><summary>{label}</summary><ul>{members}</ul></details></li>"
        return f"<li>{label}</li>"

    nodes = "".join(node_html(n) for n in ledger.top_level())
    html = (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{escape(SHARE_CSP)}">'
        f"<title>{escape(title)}</title></head><body>"
        f"<h1>{escape(title)}</h1><main>{''.join(turns)}</main>"
        f"<aside><h2>Ledger</h2><ul>{nodes}</ul></aside></body></html>\n"
    )
    handle = re.sub(r"[^a-z0-9]+", "-", summary.id.lower()).strip("-") or "session"
    return ShareExport(
        filename=f"scigent-session-{handle}.html",
        html=html,
        report_summary="FakeCore export: nothing redacted",
    )


# ================================================================================================ data
#: A planted credential in the sample ``tool_audit`` table (row 5's ``summary``): the data browser must
#: never show it.
FAKE_PLANTED_SECRET = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6" + "-AbCdEfGh"
#: Rows in the sample ``tool_audit`` table (just over one page, so paging has a second page).
FAKE_AUDIT_ROWS = 250
#: How many project facts the fake marks "in prompt" (it has no token budget; the real core asks the
#: snapshot's own L5 renderer).
FAKE_L5_FACTS = 2


def _fake_data_column(column: Any) -> DataColumn:
    return DataColumn(column.name, column.type_name, column.kind, column.primary_key)


def _seed_memory() -> dict[tuple[str, int], MemoryEntry]:
    entries = (
        MemoryEntry("user", 1, "Prefers concise answers with the numbers first.", "preference", "2026-12-20 09:12"),
        MemoryEntry("user", 2, "Use British spelling in written reports.", "preference", "2026-12-21 14:03"),
        MemoryEntry(
            "project",
            7,
            "Raw counts live in data/raw; never edit them in place.",
            "convention",
            "2026-12-22",
            "default",
            pinned=True,
            reinforcement_count=2,
        ),
        MemoryEntry(
            "project",
            6,
            "The HPC queue caps jobs at 48 hours.",
            "constraint",
            "2026-12-19",
            "default",
            reinforcement_count=1,
        ),
        MemoryEntry("project", 5, "Figures use the lab's colour palette.", "convention", "2026-12-10", "default"),
    )
    return {(e.scope, e.id): e for e in entries}


def _sample_data_engine() -> Any:
    """A small in-memory SQLite DB with a few state-DB-like tables (sample data for the data browser).

    No ``messages`` table: the browser never shows it (``browse.EXCLUDED_TABLES``)."""
    import json

    import sqlalchemy as sa
    from sqlalchemy.pool import StaticPool

    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    meta = sa.MetaData()
    sessions = sa.Table(
        "sessions",
        meta,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("title", sa.String),
        sa.Column("created_at", sa.String),
        sa.Column("metadata", sa.JSON),
    )
    tool_audit = sa.Table(
        "tool_audit",
        meta,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("session_id", sa.String),
        sa.Column("tool_name", sa.String),
        sa.Column("summary", sa.Text),
        sa.Column("success", sa.Boolean),
    )
    credentials = sa.Table(
        "provider_credentials",
        meta,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("provider", sa.String),
        sa.Column("api_key", sa.String),
    )
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            sessions.insert(),
            [
                {
                    "id": f"s{i}",
                    "title": title,
                    "created_at": f"2026-12-2{i} 10:00",
                    "metadata": {"persona": "scigent_host", "tags": ["demo", str(i)]},
                }
                for i, title in enumerate(("Survival analysis", "Plot cleanup", "Literature scan"), start=1)
            ],
        )
        rows = [
            {
                "id": n,
                "session_id": f"s{n % 3 + 1}",
                "tool_name": "read_file" if n % 2 else "bash",
                "summary": f"call {n}",
                "success": True,
            }
            for n in range(1, FAKE_AUDIT_ROWS + 1)
        ]
        rows[4]["summary"] = f"here is my key {FAKE_PLANTED_SECRET} please use it"
        rows[9]["summary"] = "progress 100%_done"
        rows[10]["summary"] = "progress 100x done"
        rows[11]["summary"] = json.dumps({"kind": "tool_result", "rows": [1, 2, 3]})
        conn.execute(tool_audit.insert(), rows)
        conn.execute(credentials.insert(), [{"id": 1, "provider": "example", "api_key": "plain-text-value"}])
    return engine
