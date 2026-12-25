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
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Final

_run_counts: Counter[str] = Counter()
_run_counts_lock = threading.Lock()


class SessionRunBusyError(RuntimeError):
    """A delegated session already has a live model-driven run in this process."""

    code: Final[str] = "child_busy"

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"child_busy: delegated session {session_id!r} already has a live run")


@dataclass(slots=True)
class _SessionRunClaim:
    session_id: str
    owner_thread_id: int
    token: object = field(default_factory=object)
    active: bool = True
    run_entered: bool = False
    consumed: bool = False


_exclusive_claims: dict[str, _SessionRunClaim] = {}
_ambient_claim: ContextVar[_SessionRunClaim | None] = ContextVar("scigent_session_run_claim", default=None)


def _increment_locked(session_id: str) -> None:
    _run_counts[session_id] += 1


def _decrement_locked(session_id: str) -> None:
    if _run_counts[session_id] <= 1:
        _run_counts.pop(session_id, None)
    else:
        _run_counts[session_id] -= 1


def _new_claim(session_id: str) -> _SessionRunClaim:
    return _SessionRunClaim(session_id=session_id, owner_thread_id=threading.get_ident())


@contextmanager
def claim_session_run(session_id: str) -> Iterator[None]:
    """Own one delegated run before caller-side mutation, refusing without waiting."""
    if not session_id:
        yield
        return

    with _run_counts_lock:
        if session_id in _exclusive_claims or _run_counts[session_id] > 0:
            raise SessionRunBusyError(session_id)
        claim = _new_claim(session_id)
        _exclusive_claims[session_id] = claim
        _increment_locked(session_id)
    ambient_token = _ambient_claim.set(claim)
    try:
        yield
    finally:
        _ambient_claim.reset(ambient_token)
        with _run_counts_lock:
            current = _exclusive_claims.get(session_id)
            if current is not claim or current.token is not claim.token:
                raise RuntimeError(f"session run claim identity changed for {session_id!r}")
            if current.owner_thread_id != threading.get_ident():
                raise RuntimeError(f"session run claim owner changed for {session_id!r}")
            current.active = False
            _exclusive_claims.pop(session_id, None)
            _decrement_locked(session_id)


@contextmanager
def session_run_registered(session_id: str, *, exclusive: bool = False) -> Iterator[None]:
    """Register one run, optionally as a non-reentrant delegated-session owner."""
    if not session_id:
        yield
        return

    if exclusive:
        ambient = _ambient_claim.get()
        claim: _SessionRunClaim
        adopted = False
        with _run_counts_lock:
            current = _exclusive_claims.get(session_id)
            if (
                ambient is not None
                and ambient.session_id == session_id
                and current is ambient
                and current.token is ambient.token
                and current.active
                and current.owner_thread_id == threading.get_ident()
                and not current.run_entered
                and not current.consumed
            ):
                claim = current
                claim.run_entered = True
                adopted = True
            else:
                if current is not None or _run_counts[session_id] > 0:
                    raise SessionRunBusyError(session_id)
                claim = _new_claim(session_id)
                claim.run_entered = True
                _exclusive_claims[session_id] = claim
                _increment_locked(session_id)
        try:
            yield
        finally:
            with _run_counts_lock:
                current = _exclusive_claims.get(session_id)
                if current is not claim or current.token is not claim.token:
                    raise RuntimeError(f"session run registration identity changed for {session_id!r}")
                if current.owner_thread_id != threading.get_ident():
                    raise RuntimeError(f"session run registration owner changed for {session_id!r}")
                current.run_entered = False
                current.consumed = True
                if not adopted:
                    current.active = False
                    _exclusive_claims.pop(session_id, None)
                    _decrement_locked(session_id)
        return

    with _run_counts_lock:
        if session_id in _exclusive_claims:
            raise SessionRunBusyError(session_id)
        _increment_locked(session_id)
    try:
        yield
    finally:
        with _run_counts_lock:
            _decrement_locked(session_id)


def owns_session_run_claim(session_id: str) -> bool:
    """Return whether this thread owns the active ambient claim for ``session_id``."""
    ambient = _ambient_claim.get()
    with _run_counts_lock:
        current = _exclusive_claims.get(session_id)
        return bool(
            ambient is not None
            and current is ambient
            and current.active
            and current.owner_thread_id == threading.get_ident()
        )


def has_in_flight_run(session_ids: Iterable[str]) -> bool:
    """Return whether any named session is inside ``run_conversation``."""
    with _run_counts_lock:
        return any(_run_counts[session_id] > 0 for session_id in session_ids if session_id)


def _reset_for_tests() -> None:
    """Clear process-local state between isolated tests."""
    with _run_counts_lock:
        for claim in _exclusive_claims.values():
            claim.active = False
        _exclusive_claims.clear()
        _run_counts.clear()
    _ambient_claim.set(None)
