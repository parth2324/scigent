"""Provider-agnostic telemetry **delivery health** (SOFT-1970).

SCIGENT ships observability spans (OTLP, …) **fire-and-forget**: the
export writers run off-thread and, on failure, *silently drop* whole batches. A dropped
batch means a turn's spans vanish from the backend even though the turn ran fine and its
durable state is intact — with no signal anywhere SCIGENT reads.

This module is the single, **backend-neutral** place that makes those drops loud:

* :class:`DeliveryHealth` (module singleton :data:`delivery_health`) is an in-process
  counter of spans handed to a sink vs. spans dropped, sliced by reason. It logs a
  WARNING on each of the first drops and then paces the log so a drop storm can't spam.
  Sinks (today the OTLP sink) feed it via ``note_finish`` / ``note_drop``.

Deliberately **not** backed by the ephemeral JSONL sink — that file is temp/ephemeral and
must never become a reconciliation dependency or source of truth (SOFT-1970 explicit).
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

# Each of the first N distinct drop events logs at WARNING (drops are rare + important, so be
# loud), then we pace to every _DROP_LOG_EVERY-th so a genuine storm (e.g. a 429 error-span
# flood filling the buffer) can't spam the log. Mirrors the ActivityBus drop-pacing pattern.
_WARN_FIRST_N = 10
_DROP_LOG_EVERY = 50


class DeliveryHealth:
    """Best-effort, thread-safe in-process tally of telemetry span delivery.

    A "drop event" is one dropped export batch (one batch of a turn's spans lost). ``dropped_total`` sums the spans across events.
    ``finished`` counts spans handed off to a sink — the denominator that makes the gap
    ("finished vs. delivered") visible at a glance in ``scigent doctor``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._drops_by_reason: dict[str, int] = {}  # reason -> spans dropped
        self._dropped_total = 0  # spans dropped (all reasons, all sources)
        self._drop_events = 0  # number of dropped batches (paces the WARNING)
        self._finished = 0  # spans handed to a sink (delivery denominator)

    def note_finish(self, n: int = 1) -> None:
        """Record ``n`` spans handed off to a sink for export (the delivery denominator)."""
        # Best-effort scalar bump (not lock-guarded) — a racing miscount only skews the
        # denominator by a hair and never affects correctness, matching ActivityBus._dropped.
        self._finished += n

    def note_drop(self, reason: str, count: int, *, source: str) -> None:
        """Record a dropped export batch: ``count`` spans lost for ``reason`` from ``source``.

        Logs a loud WARNING (the whole point — silent drops become visible), paced so a
        storm can't flood the log. Safe to call from the off-thread export writer.
        """
        with self._lock:
            self._drops_by_reason[reason] = self._drops_by_reason.get(reason, 0) + count
            self._dropped_total += count
            self._drop_events += 1
            events = self._drop_events
            total = self._dropped_total
        if events <= _WARN_FIRST_N or events % _DROP_LOG_EVERY == 0:
            logger.warning(
                "telemetry span batch DROPPED — %s dropped %d span(s) (reason=%s); these spans "
                "silently vanished from the observability backend. Process totals: %d span(s) "
                "across %d dropped batch(es). This is delivery loss, not a kernel/durable-state "
                "issue (SOFT-1970).",
                source,
                count,
                reason,
                total,
                events,
            )

    def snapshot(self) -> dict[str, Any]:
        """A copy of the current tallies for ``scigent doctor`` / tests to read."""
        with self._lock:
            return {
                "dropped_total": self._dropped_total,
                "drop_events": self._drop_events,
                "finished": self._finished,
                "drops_by_reason": dict(self._drops_by_reason),
            }

    def reset(self) -> None:
        """Clear all tallies. For tests only (the singleton is process-global)."""
        with self._lock:
            self._drops_by_reason.clear()
            self._dropped_total = 0
            self._drop_events = 0
            self._finished = 0


# Process-global singleton — sinks feed it, `scigent doctor` reads it (mirrors the ACTIVITY topic).
delivery_health = DeliveryHealth()
