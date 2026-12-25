"""``PermissionTracker``: the open permission requests the window knows about.

The broker publishes each request to its ROOT session and to the requesting node, so one request can
arrive twice (two ``conversation_id`` values): the tracker keys by ``request_id``. A request leaves on
``permissionResolved`` or when its deadline passes (the broker then denies it; its resolved frame may
arrive later). ``core.pending_permissions(root)`` is read whenever the active session changes, so cards
survive a reload, a session switch or a park.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from scigent.platforms.qt.contracts import PermissionPrompt, PermissionResolution
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub


#: how many recent add / drop events the tracker remembers (guards in-flight core reads)
MAX_TOUCHED = 512


class PermissionTracker(QObject):
    """Open requests by id. ``changed`` fires after every add / drop."""

    changed = Signal()

    def __init__(
        self,
        core: CoreFacade | None,
        hub: EventHub | None,
        parent: QObject | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(parent)
        self.core = core
        self.clock = clock
        self._prompts: dict[str, PermissionPrompt] = {}
        #: request id -> the event sequence number of its last add / drop: a core read started before
        #: a live event never undoes it (no resurrected answered card, no lost new one)
        self._seq = 0
        self._touched: dict[str, int] = {}
        if hub is not None:
            hub.permissionRequested.connect(self.add)
            hub.permissionResolved.connect(self.resolve)
            hub.activeSessionChanged.connect(self.load)
            if getattr(hub, "active_session_id", None):
                self.load(hub.active_session_id)

    # ------------------------------------------------------------------ feed
    def add(self, prompt: object) -> None:
        if not isinstance(prompt, PermissionPrompt) or not prompt.request_id:
            return
        if prompt.deadline_at and prompt.deadline_at <= self.clock():
            return
        prev = self._prompts.get(prompt.request_id)
        if prev is not None:
            # the same request published to its root and to its node: one entry; a re-publish (an
            # ancestor could not decide, the request went on to the user) updates it in place
            prompt = dataclasses.replace(prompt, conversation_id=prev.conversation_id)
            if prompt == prev:
                return
        self._prompts[prompt.request_id] = prompt
        self._touch(prompt.request_id)
        self.changed.emit()

    def _touch(self, request_id: str) -> None:
        self._seq += 1
        self._touched.pop(request_id, None)
        self._touched[request_id] = self._seq
        while len(self._touched) > MAX_TOUCHED:
            self._touched.pop(next(iter(self._touched)))

    def resolve(self, resolution: object) -> None:
        if isinstance(resolution, PermissionResolution):
            self.drop(resolution.request_id)

    def drop(self, request_id: str) -> None:
        self._touch(request_id)
        if self._prompts.pop(request_id, None) is not None:
            self.changed.emit()

    def expire(self) -> int:
        """Drop every request past its deadline (the broker denies it at the deadline)."""
        now = self.clock()
        gone = [rid for rid, p in self._prompts.items() if p.deadline_at and p.deadline_at <= now]
        for rid in gone:
            del self._prompts[rid]
        if gone:
            self.changed.emit()
        return len(gone)

    def replace_subtree(self, session_id: str, prompts: Iterable[PermissionPrompt], *, since: int = -1) -> None:
        """The core's read of ``session_id``'s subtree replaces what the tracker held for it, except for
        requests added or dropped live after the read started (``since``: the sequence number then)."""
        fresh = {p.request_id: p for p in prompts if isinstance(p, PermissionPrompt) and p.request_id}
        later = {rid for rid, n in self._touched.items() if n > since} if since >= 0 else set()
        kept = {rid: p for rid, p in self._prompts.items() if session_id not in p.chain or rid in later or rid in fresh}
        now = self.clock()
        for rid, p in fresh.items():
            if rid in later or (p.deadline_at and p.deadline_at <= now):
                continue  # live news is newer than this read
            kept[rid] = p
        if kept != self._prompts:
            self._prompts = kept
            self.changed.emit()

    def load(self, session_id: str | None) -> None:
        """Read ``session_id``'s open requests off the GUI thread (no-op without a core method)."""
        method = getattr(self.core, "pending_permissions", None)
        if not session_id or method is None:
            return
        since = self._seq
        run_async(
            method,
            session_id,
            on_result=lambda rows, sid=session_id: self.replace_subtree(sid, rows or (), since=since),
            on_error=lambda _exc: None,
            context=self,
        )

    # ------------------------------------------------------------------ read
    def prompts(self) -> list[PermissionPrompt]:
        return sorted(self._prompts.values(), key=lambda p: (p.raised_at, p.request_id))

    def for_session(self, session_id: str) -> list[PermissionPrompt]:
        """Requests in ``session_id``'s subtree (its own and every descendant's), oldest first."""
        if not session_id:
            return []
        return [p for p in self.prompts() if session_id in p.chain or p.session_id == session_id]

    def get(self, request_id: str) -> PermissionPrompt | None:
        return self._prompts.get(request_id)

    def count(self) -> int:
        return len(self._prompts)
