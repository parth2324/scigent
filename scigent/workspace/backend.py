"""The process backend of the workspace tools: buffer, owner, turn-end leases, flush acks and the shell."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scigent.workspace import authority, changes, integration
from scigent.workspace.active_dir import ActiveDir
from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.types import FlushOutcome
from scigent.workspace.interfaces import CONTRACT_WRITE_FILE, BarrierOutcome, FlushTicket, Owner

if TYPE_CHECKING:
    from scigent.workspace.runtime import IndexPort, Runtime

__all__ = ["RuntimeBashRunner", "WorkspaceBackend", "install", "installed"]

log = logging.getLogger(__name__)


def _turn_id(session_id: str) -> Hashable | None:
    """The current user turn of ``session_id`` (the ledger anchor bound for the turn), or ``None``."""
    try:
        from scigent.kernel.session_context import get_active_ledger_anchor

        anchor = get_active_ledger_anchor()
    except Exception:  # noqa: BLE001
        return None
    if anchor is None or getattr(anchor, "session_id", None) != session_id:
        return None
    return getattr(anchor, "turn_id", None)


class WorkspaceBackend:
    """One backend for the workspace tools, resolved per call against the process runtime."""

    def __init__(self, config: Any = None, *, spill_root: str | os.PathLike[str] | None = None) -> None:
        self._config = config
        home = getattr(config, "scigent_home", None)
        self._spill_root = Path(spill_root) if spill_root is not None else (Path(home) / "artifacts" if home else None)
        self._owners: dict[str, Owner] = {}
        self._turns: dict[str, Hashable] = {}  # last user turn seen per session (lease turn end)
        self._lock = threading.Lock()

    @staticmethod
    def _runtime() -> Runtime:
        from scigent.workspace.runtime import get_runtime

        return get_runtime()

    def access_view(self, session_id: str) -> authority.AccessView | None:
        """The session's directory and reach (:func:`scigent.workspace.authority.view`)."""
        return authority.view(session_id)

    def _ensure_attached(self, session_id: str) -> ActiveDir | None:
        """The session's attached directory, attaching it (refcount only) on its first workspace use."""
        cur = self._runtime().attached(session_id)
        return cur if cur is not None else integration.ensure_attached(session_id)

    def graph(self, session_id: str) -> IndexPort | None:
        """The index of the session's owning root (the code layer's graph), or ``None`` without one."""
        if self._ensure_attached(session_id) is None:
            return None
        return self._runtime().index_for(session_id)

    def buffer(self) -> Registry:
        reg = self._runtime().buffer_registry
        if not isinstance(reg, Registry):
            raise RuntimeError("the workspace runtime has no buffer registry")
        return reg

    def owner(self, session_id: str) -> Owner:
        self._ensure_attached(session_id)
        got = self._runtime().owner_of(session_id)
        if got is None:
            with self._lock:
                got = self._owners.get(session_id)
                if got is None:
                    got = self._owners[session_id] = Owner(session_id, None, time.time())
        self._note_turn(session_id, got)
        return got

    def _note_turn(self, session_id: str, owner: Owner) -> None:
        """A turn end observed at the next call: when the session's user turn changed since its last tool
        call, its sticky leases go (owner decision Q6). :meth:`end_turn` is the immediate seam."""
        turn = _turn_id(session_id)
        if turn is None:
            return
        with self._lock:
            prev = self._turns.get(session_id)
            self._turns[session_id] = turn
        if prev is not None and prev != turn:
            self._release_owner(owner)

    def end_turn(self, session_id: str) -> None:
        """Drop the session's sticky region leases: its user turn ended (Q6). Never raises."""
        try:
            owner = self._runtime().owner_of(session_id)
        except Exception:  # noqa: BLE001 - no runtime: only a fallback owner can hold leases
            owner = None
        with self._lock:
            self._turns.pop(session_id, None)
            if owner is None:
                owner = self._owners.get(session_id)
        if owner is not None:
            self._release_owner(owner)

    def _release_owner(self, owner: Owner) -> None:
        try:
            self.buffer().release_owner(owner)
        except Exception:  # noqa: BLE001 - leases also lapse after the idle window
            log.warning("workspace backend: releasing turn leases failed", exc_info=True)

    def turn_id(self, session_id: str) -> Hashable | None:
        return _turn_id(session_id)

    async def await_flush(
        self, ticket: FlushTicket | None, *, timeout_s: float, paths: Iterable[str] | None = None
    ) -> BarrierOutcome:
        """The per-write ack (Q7): wait for ``ticket``, reporting only the failures of the write's own
        files (``paths``; default the ticket's file), never an unrelated file's sticky one."""
        if ticket is None:
            return BarrierOutcome(waited_ms=0, flushed=0)
        ledger = self.buffer().ledger
        if paths is None:
            own = ledger.path_of(ticket.seq)
            paths = None if own is None else (own,)  # unknown (very old seq): report every file
        return await ledger.wait_resolved(ticket.seq, timeout_s, paths=paths)

    async def write_through(self, path: str, data: bytes) -> FlushOutcome:
        """Barrier, an atomic write of a file the buffer cannot hold, then a reconcile hint."""
        from scigent.workspace import ledger
        from scigent.workspace.buffer.flush import write_atomic

        await ledger.fence(CONTRACT_WRITE_FILE)
        outcome = await asyncio.to_thread(write_atomic, path, data)
        with contextlib.suppress(Exception):
            self.buffer().notify_external([path])
        if outcome.status == "ok":
            changes.written(path)
        return outcome

    def spill_dir(self, session_id: str) -> str | None:
        if self._spill_root is None or not session_id:
            return None
        return str(self._spill_root / session_id / "bash")


class RuntimeBashRunner:
    """``bash_tool.BashRunner`` over the process runtime's daemon registry (resolved per call)."""

    def run(self, active_dir: ActiveDir, req: Any) -> Any:
        from scigent.workspace.runtime import get_runtime

        daemons = get_runtime().daemon_registry
        if daemons is None:
            raise RuntimeError("the workspace runtime has no daemon registry")
        return daemons.submit("bash", active_dir, req)


_installed: WorkspaceBackend | None = None


def install(backend: WorkspaceBackend | None) -> WorkspaceBackend | None:
    """Install (or clear) the process backend the turn-end seam reaches; returns the previous one."""
    global _installed
    prev, _installed = _installed, backend
    return prev


def installed() -> WorkspaceBackend | None:
    return _installed
