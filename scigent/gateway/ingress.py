"""Atomic, process-local admission for exact unanswered human input."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from scigent.state.transcript import human_text_from_stored_row

AdmissionDisposition = Literal["fresh", "queued", "duplicate"]
IngressState = Literal["reserved", "fresh", "queued", "folded"]


@dataclass(frozen=True, slots=True)
class SessionLifecycleToken:
    """Opaque process-local authority for one admitted session lifecycle epoch."""

    session_id: str
    epoch: int


@dataclass(frozen=True, slots=True)
class MessageAdmission:
    disposition: AdmissionDisposition
    duplicate_of_item_id: int | None = None
    lifecycle_token: SessionLifecycleToken | None = None


@dataclass(slots=True)
class _IngressRecord:
    state: IngressState
    durable_item_id: int | None = None


def _row_text(row: Mapping[str, Any]) -> str:
    """The canonical typed text of one durable unanswered row."""
    ingress_text = row.get("ingress_text")
    return ingress_text if isinstance(ingress_text, str) else (human_text_from_stored_row(row) or "")


class SessionIngressCoordinator:
    """Own one session's admission records, queue mutations, and quiescence edge."""

    def __init__(self, durable_lookup: Callable[[], list[dict[str, Any]]]) -> None:
        self._lock = threading.RLock()
        self._durable_lookup = durable_lookup
        self._records: dict[str, _IngressRecord] = {}
        self._queue: deque[str] | None = None
        # Durable unanswered rows known to have no live consumer: a failed or cancelled turn, a close
        # sweep, or any row observed while nothing consumed the session. A retry of their exact text
        # is a fresh turn, never a silent duplicate (GW-2).
        self._dead_item_ids: set[int] = set()
        # Texts of records a failed/cancelled turn dropped before ``capture_durable`` ran (the
        # best-effort start-of-turn ack failed, so the row id was never learned). The row may be
        # written later by the end-of-turn persist, so it is matched by text at the next lookup.
        self._dead_texts: set[str] = set()
        # Rows that predate this coordinator cannot belong to an admission it owns (a restart, or a
        # coordinator rebuilt after close), so they are dead from the start. Seeded here, before any
        # turn of this process can write a row; a failed lookup retries at the first admission.
        self._seeded = False
        try:
            self._dead_item_ids = {int(row["id"]) for row in durable_lookup()}
            self._seeded = True
        except Exception:  # noqa: BLE001 — a transient DB error must not break session construction
            pass

    def bind_queue(self, queue: deque[str]) -> None:
        with self._lock:
            self._queue = queue

    def unbind_queue(self, queue: deque[str], *, discard_pending: bool = False) -> bool:
        """Unbind only ``queue``; a stale resident cannot clear a newer publication."""
        with self._lock:
            if self._queue is not queue:
                return False
            self._queue = None
            if discard_pending:
                queue.clear()
                self._discard_active_records()
            return True

    def discard_pending(self) -> None:
        """Discard every pre-force in-memory admission, with or without a resident queue."""
        with self._lock:
            if self._queue is not None:
                self._queue.clear()
            self._queue = None
            self._discard_active_records()

    def _discard_active_records(self) -> None:
        for text, record in list(self._records.items()):
            if record.state in {"reserved", "fresh", "queued", "folded"}:
                self._records.pop(text, None)

    def _durable_duplicate(self, typed_text: str, *, consumer_live: bool) -> int | None:
        """Match a durable unanswered row only while a consumer may still answer it.

        With no consumer, every unanswered row is dead (its turn failed, was cancelled, or was swept
        at close) and is remembered as such, so a later busy-window retry is not swallowed either.
        """
        rows = self._durable_lookup()
        unresolved_ids = {int(row["id"]) for row in rows}
        self._dead_item_ids &= unresolved_ids
        if not self._seeded:
            self._seeded = True
            self._dead_item_ids |= unresolved_ids
        if self._dead_texts:
            for row in rows:
                if _row_text(row) in self._dead_texts:
                    self._dead_item_ids.add(int(row["id"]))
        if not consumer_live:
            self._dead_item_ids |= unresolved_ids
            return None
        for row in rows:
            item_id = int(row["id"])
            if item_id in self._dead_item_ids:
                continue
            candidate = _row_text(row)
            if candidate and candidate == typed_text:
                return item_id
        return None

    def admit(
        self,
        typed_text: str,
        *,
        consumer_exists: bool,
        queue: deque[str] | None,
    ) -> MessageAdmission:
        """Compare, reserve, and optionally enqueue as one mutex-protected operation."""
        with self._lock:
            # The caller selected this queue from the exact resident while holding the gateway's
            # registry lock. ``None`` is equally explicit: it clears any retained older binding.
            self._queue = queue
            live = self._records.get(typed_text)
            if live is not None:
                return MessageAdmission("duplicate", live.durable_item_id)
            durable_item_id = self._durable_duplicate(typed_text, consumer_live=consumer_exists)
            if durable_item_id is not None:
                return MessageAdmission("duplicate", durable_item_id)

            record = _IngressRecord("reserved")
            self._records[typed_text] = record
            # Every older row with this text was folded into the dead set by the lookup above; a row
            # written for THIS admission must not inherit the mark.
            self._dead_texts.discard(typed_text)
            if consumer_exists:
                if self._queue is None:
                    # A consumer snapshot without a resident queue is stale. Release the reservation
                    # so the caller can retry rather than pinning an input nobody can consume.
                    self._records.pop(typed_text, None)
                    return MessageAdmission("fresh")
                self._queue.append(typed_text)
                record.state = "queued"
                return MessageAdmission("queued")
            record.state = "fresh"
            return MessageAdmission("fresh")

    def legacy_append(self, text: str, queue: deque[str]) -> None:
        """Append a non-admission client under the mutex while tracking its live state."""
        with self._lock:
            record = self._records.get(text)
            if record is None:
                self._records[text] = _IngressRecord("queued")
            elif record.state == "folded":
                # Cancellation returned an in-hand input to the runnable queue.
                record.state = "queued"
            queue.append(text)

    def release_fresh(self, text: str) -> bool:
        """Drop a ``fresh`` reservation no turn will ever run (its ``post_event`` was cancelled before
        handing it to a turn). Returns whether a record was released."""
        with self._lock:
            record = self._records.get(text)
            if record is None or record.state != "fresh":
                return False
            self._records.pop(text, None)
            return True

    def claim_fresh(self, text: str) -> None:
        with self._lock:
            record = self._records.get(text)
            if record is not None and record.state == "fresh":
                record.state = "folded"

    def pop_pending(self, queue: deque[str]) -> str | None:
        """Mark a queued input folded before the destructive pop; discard blank claims."""
        with self._lock:
            while queue:
                try:
                    candidate = queue[0]
                except IndexError:
                    return None
                record = self._records.get(candidate)
                if record is not None:
                    record.state = "folded"
                try:
                    queue.popleft()
                except IndexError:
                    continue
                if candidate.strip():
                    return candidate
                if self._records.get(candidate) is record:
                    self._records.pop(candidate, None)
            return None

    def claim_close(self, queue: deque[str]) -> list[str]:
        with self._lock:
            claimed: list[str] = []
            while queue:
                candidate = queue.popleft()
                record = self._records.get(candidate)
                if candidate.strip():
                    if record is not None:
                        record.state = "folded"
                    claimed.append(candidate)
                elif self._records.get(candidate) is record:
                    self._records.pop(candidate, None)
            return claimed

    def capture_durable(self, typed_text: str, item_id: int) -> None:
        with self._lock:
            record = self._records.get(typed_text)
            if record is not None:
                record.durable_item_id = item_id

    def settle_close(self, item_ids_by_text: Mapping[str, int] | None) -> None:
        with self._lock:
            if item_ids_by_text is None:
                for text, record in list(self._records.items()):
                    if record.state == "folded" and record.durable_item_id is None:
                        self._records.pop(text, None)
                return
            for text, item_id in item_ids_by_text.items():
                # Swept at close, persisted, never answered: no consumer remains, so a retry is fresh.
                self._dead_item_ids.add(item_id)
                self._records.pop(text, None)

    def _settle(self, *, success: bool) -> None:
        for text, record in list(self._records.items()):
            if success:
                if record.state in {"fresh", "folded"}:
                    # Success is settled only after its terminal assistant row is durable, so
                    # every older durable-unanswered input now falls before that answer boundary.
                    self._records.pop(text, None)
                continue
            if record.state not in {"fresh", "folded"}:
                continue
            # A failed or cancelled turn will never answer this input. Drop the live record and
            # remember its durable row as dead so a retry of the same text runs a fresh turn (GW-2).
            if record.durable_item_id is not None:
                self._dead_item_ids.add(record.durable_item_id)
            else:
                self._dead_texts.add(text)
            self._records.pop(text, None)

    def _has_active(self) -> bool:
        if self._queue:
            return True
        return any(record.state in {"reserved", "fresh", "queued", "folded"} for record in self._records.values())

    def has_active(self) -> bool:
        with self._lock:
            return self._has_active()

    def settle_and_publish(self, *, success: bool, publish_terminal: Callable[[], None]) -> bool:
        """Settle and publish terminal status only if still quiescent under the same lock."""
        with self._lock:
            self._settle(success=success)
            if self._has_active():
                return False
            publish_terminal()
            return True
