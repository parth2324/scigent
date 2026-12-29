"""Seams to core services the code-dev runtime needs but does not own (X4 broker, H5 mode, Q1 contracts).

Consumers (``authority``, step policy, the devd mode clamp, workspace) call ONLY the module-level
functions here:

- :func:`broker_ask` - ask the permission broker (X4/T2). Stub: deny with :data:`BROKER_DENIED`.
- :func:`get_mode` - the session's persisted autonomy mode 0-3 (X4/H5). Stub: ``None`` (unknown,
  so no mode limits apply).
- :func:`get_access_contracts` - the session's reach entries (scratchpad and user-granted access
  contracts, a child's already narrowed by inheritance). Stub: none.

The integration wave wires the real services by calling :func:`install` once at startup; nothing
else changes. Tests install fakes and call :func:`reset`. The adapters never assume which model
router or provider is behind a session: they speak only of sessions, categories and paths.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias, get_args

from scigent.code_dev.interfaces import BROKER_DENIED, AccessContract

BrokerCategory: TypeAlias = Literal[
    "spawn",  # delegate a child
    "write_outside",  # write outside the active dir without a covering contract
    "access_outside",  # request a new exclusive access contract (user-only grant)
    "shell",  # bash where the mode requires asking
    "code_read",  # auto-allowed in every mode; listed so the table is complete
    "code_write",  # the write row of the mode table
]
BROKER_CATEGORIES: tuple[str, ...] = get_args(BrokerCategory)

AUTONOMY_MODES: tuple[int, ...] = (0, 1, 2, 3)  # 0 step-by-step, 1 plan first, 2 checkpoints, 3 autonomous


@dataclass(frozen=True, slots=True)
class BrokerRequest:
    session_id: str
    category: BrokerCategory
    tool_name: str
    path: str | None = None  # logical path the request concerns, if any
    agent_id: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)  # ids and counts only, no payloads


@dataclass(frozen=True, slots=True)
class BrokerAnswer:
    allowed: bool
    code: str | None = None  # an interfaces error code when denied
    reason: str = ""


BrokerFn: TypeAlias = Callable[[BrokerRequest], Awaitable[BrokerAnswer]]
ModeFn: TypeAlias = Callable[[str], "int | None"]
ContractsFn: TypeAlias = Callable[[str], "tuple[AccessContract, ...]"]


async def _stub_broker(request: BrokerRequest) -> BrokerAnswer:
    return BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="permission broker not available")


def _stub_mode(session_id: str) -> int | None:
    return None


def _stub_contracts(session_id: str) -> tuple[AccessContract, ...]:
    return ()


_LOCK = threading.Lock()
_broker: BrokerFn = _stub_broker
_mode: ModeFn = _stub_mode
_contracts: ContractsFn = _stub_contracts


def install(
    *,
    broker: BrokerFn | None = None,
    mode: ModeFn | None = None,
    contracts: ContractsFn | None = None,
) -> None:
    """Wire real services (or test fakes). Arguments left ``None`` keep their current binding."""
    global _broker, _mode, _contracts
    with _LOCK:
        if broker is not None:
            _broker = broker
        if mode is not None:
            _mode = mode
        if contracts is not None:
            _contracts = contracts


def reset() -> None:
    """Restore the stubs (test hook)."""
    global _broker, _mode, _contracts
    with _LOCK:
        _broker, _mode, _contracts = _stub_broker, _stub_mode, _stub_contracts


def is_stubbed() -> dict[str, bool]:
    """Which seams are still stubs (the UI shows "mode limits inactive" while ``mode`` is)."""
    return {"broker": _broker is _stub_broker, "mode": _mode is _stub_mode, "contracts": _contracts is _stub_contracts}


async def broker_ask(request: BrokerRequest) -> BrokerAnswer:
    """Ask the broker. A failing broker denies (fail closed); never raises."""
    try:
        answer = await _broker(request)
    except Exception as exc:  # noqa: BLE001 - a broker fault must deny, not crash the tool call
        return BrokerAnswer(allowed=False, code=BROKER_DENIED, reason=f"permission broker error: {type(exc).__name__}")
    if not isinstance(answer, BrokerAnswer):
        return BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="permission broker returned no answer")
    return answer


def get_mode(session_id: str) -> int | None:
    """Persisted autonomy mode 0-3, or ``None`` when unknown. Out-of-range values read as ``None``;
    a failing source reads as ``None`` too (no mode limits rather than a crash)."""
    try:
        value = _mode(session_id)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value not in AUTONOMY_MODES:
        return None
    return value


def get_access_contracts(session_id: str) -> tuple[AccessContract, ...]:
    """Reach entries of ``session_id`` (scratchpad and effective contracts, already narrowed to the
    parent's). A failing source yields none (fail closed: no extra access)."""
    try:
        value = _contracts(session_id)
    except Exception:  # noqa: BLE001
        return ()
    return tuple(c for c in value if isinstance(c, AccessContract))
