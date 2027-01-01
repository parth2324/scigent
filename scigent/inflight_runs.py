"""Process-local accounting for active ``ScigentAgent.run_conversation`` calls.

This module is deliberately below both ``scigent.kernel`` and ``scigent.session_host``:
the kernel publishes run lifetimes, while the session host's project move consumes them.
It is not a general agent-status API; its sole purpose is the move's quiescence
precondition for runs that do not hold a gateway turn lock.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

_run_counts: Counter[str] = Counter()
_run_counts_lock = threading.Lock()


@contextmanager
def session_run_registered(session_id: str) -> Iterator[None]:
    """Count one run of ``session_id`` for as long as the block runs."""
    if not session_id:
        yield
        return
    with _run_counts_lock:
        _run_counts[session_id] += 1
    try:
        yield
    finally:
        with _run_counts_lock:
            if _run_counts[session_id] <= 1:
                _run_counts.pop(session_id, None)
            else:
                _run_counts[session_id] -= 1


def has_in_flight_run(session_ids: Iterable[str]) -> bool:
    """Return whether any named session is inside ``run_conversation``."""
    with _run_counts_lock:
        return any(_run_counts[session_id] > 0 for session_id in session_ids if session_id)


def _reset_for_tests() -> None:
    """Clear process-local state between isolated tests."""
    with _run_counts_lock:
        _run_counts.clear()
