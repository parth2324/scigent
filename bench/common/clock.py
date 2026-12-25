"""Clocks for benchmark records: UTC wall time for records, monotonic time for durations."""

from __future__ import annotations

import time
from datetime import UTC, datetime


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_iso() -> str:
    """ISO-8601 UTC with millisecond precision and a ``Z`` suffix, e.g. ``2026-12-24T10:00:00.123Z``."""
    return utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp (``Z`` accepted); naive values are taken as UTC."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def from_epoch(seconds: float) -> datetime:
    """A UTC datetime from epoch seconds (usage-window ``resets_at`` values are epoch seconds)."""
    return datetime.fromtimestamp(seconds, UTC)


def monotonic_ns() -> int:
    return time.perf_counter_ns()


class Stopwatch:
    """Monotonic elapsed time; ``elapsed_ms`` can be read while running or after ``stop``."""

    def __init__(self) -> None:
        self._start = time.perf_counter_ns()
        self._end: int | None = None

    def stop(self) -> float:
        if self._end is None:
            self._end = time.perf_counter_ns()
        return self.elapsed_ms

    @property
    def elapsed_ms(self) -> float:
        end = self._end if self._end is not None else time.perf_counter_ns()
        return (end - self._start) / 1e6
