"""``EventHub``: the one channel from core threads to Qt widgets.

Rules (see ARCHITECTURE.md):

* Cores (and any non-GUI thread) call :meth:`EventHub.post` — never ``signal.emit`` directly. ``post``
  is thread-safe and always QUEUED: the typed signal is emitted later on the hub's (GUI) thread, in
  post order. Widgets therefore connect to the typed signals with the default connection type and
  run on the GUI thread.
* Streaming text goes through :meth:`EventHub.post_delta`, which coalesces bursts of deltas into one
  ``transcriptDelta`` emission per event-loop turn while preserving order relative to every other
  post (a non-delta post closes the current batch first).
* UI-intent signals (``activeSessionChanged``, ``openFileRequested``, ``openChildRequested``,
  ``ledgerAskRequested``, ``jumpToTurnRequested``) are
  emitted by widgets on the GUI thread through the helper methods at the bottom; they let panels
  coordinate without importing each other.
* Opening an item as a chat-pane tab (``shell/center_tabs``) is a direct GUI-thread call, not a signal:
  the main window installs its opener with :meth:`EventHub.set_item_opener` and a panel calls
  :meth:`EventHub.request_open_item`, which returns the viewer (None without an opener installed, so a
  panel used on its own can fall back to its own presentation).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal

#: Payload types per signal, documented for consumers (``object`` = a contracts dataclass).
SIGNAL_SPECS: dict[str, str] = {
    # core state
    "coreStatusChanged": "(CoreStatus)",
    # sessions
    "sessionsChanged": "() — the list changed wholesale; re-query list_sessions()",
    "sessionUpserted": "(SessionSummary)",
    "projectsChanged": "() — projects were created, renamed or deleted; re-query list_projects()",
    # chat
    "transcriptItemAppended": "(session_id: str, item: TranscriptItem)",
    "transcriptItemUpdated": "(session_id: str, item: TranscriptItem) — full replacement by item.id",
    "transcriptDelta": "(session_id: str, item_id: str, kind: 'text'|'thinking', delta: str)",
    "transcriptReset": "(session_id: str) — re-read the newest page and merge it in place (TranscriptModel.reconcile)",
    "turnStateChanged": "(TurnStatus)",
    "notification": "(Notification)",
    "permissionRequested": "(PermissionPrompt) — a permission request to show (card / tree badge)",
    "permissionResolved": "(PermissionResolution) — the request left the pending set; drop its card",
    # delegation
    "childUpserted": "(parent_id: str, child: ChildSummary)",
    "childProgress": "(parent_id: str, progress: ChildProgress)",
    "childFinished": "(parent_id: str, child: ChildSummary) — terminal; also implies an upsert",
    # workspace
    "workspaceChanged": "(session_id: str, aspect: WorkspaceAspect)",
    # code sessions
    "codeDevStatusChanged": "(CodeDevStatus) — a root session's active directory or edit buffer changed (the active-dir chip)",
    # UI intents (GUI thread only)
    "activeSessionChanged": "(session_id: str) — '' means none",
    "openFileRequested": "(session_id: str, path: str)",
    "openChildRequested": "(child_id: str)",
    "ledgerAskRequested": "(session_id: str, node_id: str) — 'Ask about this': the composer inserts @ledger:<node_id>",
    "jumpToTurnRequested": "(session_id: str, turn_id: int, message_id: int) — -1 = unknown; the chat scrolls there",
}

#: Signals a core may ``post``; UI intents are excluded (they are GUI-thread only).
POSTABLE_SIGNALS: frozenset[str] = frozenset(SIGNAL_SPECS) - {
    "activeSessionChanged",
    "openFileRequested",
    "openChildRequested",
    "ledgerAskRequested",
    "jumpToTurnRequested",
}


class _DeltaBatch:
    __slots__ = ("chunks", "closed")

    def __init__(self) -> None:
        # ordered (session_id, item_id, kind) -> list[str]
        self.chunks: dict[tuple[str, str, str], list[str]] = {}
        self.closed = False


class EventHub(QObject):
    """Typed signals for everything the core reports. Construct on the GUI thread."""

    coreStatusChanged = Signal(object)

    sessionsChanged = Signal()
    sessionUpserted = Signal(object)
    projectsChanged = Signal()

    transcriptItemAppended = Signal(str, object)
    transcriptItemUpdated = Signal(str, object)
    transcriptDelta = Signal(str, str, str, str)
    transcriptReset = Signal(str)
    turnStateChanged = Signal(object)
    notification = Signal(object)
    permissionRequested = Signal(object)
    permissionResolved = Signal(object)

    childUpserted = Signal(str, object)
    childProgress = Signal(str, object)
    childFinished = Signal(str, object)

    workspaceChanged = Signal(str, str)

    codeDevStatusChanged = Signal(object)

    activeSessionChanged = Signal(str)
    openFileRequested = Signal(str, str)
    openChildRequested = Signal(str)
    ledgerAskRequested = Signal(str, str)
    jumpToTurnRequested = Signal(str, int, int)

    # private relays: always queued onto the hub's thread
    _relay = Signal(str, object)
    _relayDeltas = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._batch: _DeltaBatch | None = None
        self._active_session_id = ""
        self._item_opener: Callable[..., Any] | None = None
        self._relay.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)
        self._relayDeltas.connect(self._dispatch_deltas, Qt.ConnectionType.QueuedConnection)

    # ---------------------------------------------------------------------------------------- post
    def post(self, name: str, *args: Any) -> None:
        """Thread-safe, queued emission of signal ``name`` with ``args`` (in post order)."""
        if name not in POSTABLE_SIGNALS:
            raise ValueError(f"EventHub.post: unknown or non-postable signal {name!r}")
        if name == "transcriptDelta":
            self.post_delta(*args)
            return
        with self._lock:
            # Close the open delta batch so deltas posted after this event cannot overtake it.
            if self._batch is not None:
                self._batch.closed = True
                self._batch = None
            self._relay.emit(name, args)

    def post_delta(self, session_id: str, item_id: str, kind: str, delta: str) -> None:
        """Thread-safe streaming delta; bursts coalesce into one ``transcriptDelta`` per key."""
        if not delta:
            return
        with self._lock:
            batch = self._batch
            if batch is None:
                batch = self._batch = _DeltaBatch()
                self._relayDeltas.emit(batch)
            batch.chunks.setdefault((session_id, item_id, kind), []).append(delta)

    def _dispatch(self, name: str, args: tuple) -> None:
        getattr(self, name).emit(*args)

    def _dispatch_deltas(self, batch: _DeltaBatch) -> None:
        with self._lock:
            if self._batch is batch:
                self._batch = None
            chunks = list(batch.chunks.items())
            batch.chunks.clear()
            batch.closed = True
        for (session_id, item_id, kind), parts in chunks:
            self.transcriptDelta.emit(session_id, item_id, kind, "".join(parts))

    # ------------------------------------------------------------------------------ UI intents (GUI)
    @property
    def active_session_id(self) -> str:
        return self._active_session_id

    def set_active_session(self, session_id: str | None) -> None:
        session_id = session_id or ""
        if session_id != self._active_session_id:
            self._active_session_id = session_id
            self.activeSessionChanged.emit(session_id)

    def request_open_file(self, session_id: str, path: str) -> None:
        self.openFileRequested.emit(session_id, path)

    def request_open_child(self, child_id: str) -> None:
        self.openChildRequested.emit(child_id)

    def set_item_opener(self, opener: Callable[..., Any] | None) -> None:
        """Install ``opener(session_id, kind, key, title, factory) -> QWidget | None`` (the main window's
        chat-pane tabs); None uninstalls it."""
        self._item_opener = opener

    def clear_item_opener(self, opener: Callable[..., Any]) -> None:
        """Uninstall ``opener`` if it is still the installed one (its window is going away)."""
        if self._item_opener == opener:
            self._item_opener = None

    def has_item_opener(self) -> bool:
        return self._item_opener is not None

    def request_open_item(
        self, session_id: str, kind: str, key: str, title: str = "", factory: Callable[[], Any] | None = None
    ) -> Any:
        """Open item ``kind``/``key`` of ``session_id`` as a chat-pane tab; the viewer, or None (no opener
        installed, or the viewer could not be built). ``factory`` builds the viewer when given."""
        if self._item_opener is None:
            return None
        return self._item_opener(session_id, kind, key, title, factory)

    def request_ledger_ask(self, session_id: str, node_id: str) -> None:
        """'Ask about this' on a ledger node: the chat composer for ``session_id`` gets ``@ledger:<id>``."""
        self.ledgerAskRequested.emit(session_id, node_id)

    def request_jump_to_turn(self, session_id: str, turn_id: int | None, message_id: int | None) -> None:
        """'Jump to turn': the chat shows ``session_id`` scrolled to ``message_id`` (None -> -1 = unknown)."""
        self.jumpToTurnRequested.emit(
            session_id, -1 if turn_id is None else int(turn_id), -1 if message_id is None else int(message_id)
        )
