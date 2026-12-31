"""The process-local, per-session feed of whiteboard snapshots read by the model seams."""
from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from scigent.whiteboard.model import Event
from scigent.whiteboard.model_view import RECENT_EVENTS, View, view_blocks

if TYPE_CHECKING:
    from scigent.whiteboard.render import Snapshot


@dataclass(slots=True)
class _Entry:
    """One session's latest snapshot, its unseen and recent events, and how many of each were cut below a floor."""

    latest: Snapshot
    pending: tuple[Event, ...] | None = None
    omitted: int = 0
    pending_floor: int = 0
    recent: tuple[Event, ...] = ()
    dropped: int = 0
    recent_floor: int = 0


_lock = threading.Lock()
_entries: dict[str, _Entry] = {}


def _shown(snapshot: Snapshot) -> list[Event]:
    """The snapshot's events that the model is shown."""
    return [e for e in snapshot.events if e.kind != "pen"]


def _merge(old: Iterable[Event], new: Iterable[Event], floor: int) -> tuple[tuple[Event, ...], int, int]:
    """The events of both above ``floor`` in seq order without repeats, cut to the newest ``RECENT_EVENTS``,
    with the number cut and the new floor."""
    merged = sorted({e.seq: e for e in (*old, *new) if e.seq > floor}.values(), key=lambda e: e.seq)
    cut = max(0, len(merged) - RECENT_EVENTS)
    return tuple(merged[cut:]), cut, merged[cut - 1].seq if cut else floor


def offer(session_id: str, snapshot: Snapshot) -> None:
    """Mark the session's picture and the snapshot's events unseen, keeping a newer picture already held."""
    events = _shown(snapshot)
    with _lock:
        entry = _entries.get(session_id)
        if entry is None:
            entry = _entries[session_id] = _Entry(snapshot)
        if snapshot.seq >= entry.latest.seq:
            entry.latest = snapshot
        elif not events:
            return
        entry.pending, cut, entry.pending_floor = _merge(entry.pending or (), events, entry.pending_floor)
        entry.omitted += cut
        entry.recent, cut, entry.recent_floor = _merge(entry.recent, events, entry.recent_floor)
        entry.dropped += cut


def prime(session_id: str, snapshot: Snapshot) -> None:
    """Set the session's picture and recent events when it has none, without marking anything unseen."""
    with _lock:
        if session_id in _entries:
            return
        entry = _entries[session_id] = _Entry(snapshot)
        entry.recent, entry.dropped, entry.recent_floor = _merge((), _shown(snapshot), 0)


def take(session_id: str) -> View | None:
    """The unseen view of the session, consumed, or None when nothing is unseen."""
    with _lock:
        entry = _entries.get(session_id)
        if entry is None or entry.pending is None:
            return None
        view = View(entry.latest, entry.pending, entry.omitted)
        entry.pending, entry.omitted = None, 0
        return view


def current(session_id: str) -> View | None:
    """The session's latest picture with its recent events, or None."""
    with _lock:
        entry = _entries.get(session_id)
        return None if entry is None else View(entry.latest, entry.recent, entry.dropped)


def blocks_for_send(session_id: str, *, resend: bool) -> list[dict[str, Any]] | None:
    """The whiteboard content blocks for a model call: the current board on ``resend``, otherwise only an unseen one."""
    if resend:
        with _lock:
            entry = _entries.get(session_id)
            if entry is None:
                return None
            entry.pending, entry.omitted = None, 0
            view = View(entry.latest, entry.recent, entry.dropped)
    else:
        view = take(session_id)
    return None if view is None else view_blocks(view)


def forget(session_id: str) -> None:
    """Drop everything the feed holds for the session."""
    with _lock:
        _entries.pop(session_id, None)
