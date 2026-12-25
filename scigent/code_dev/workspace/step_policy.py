"""Step-by-step mode (autonomy mode 0) hard limits: the per-turn write budget (plan 01 3.7, WS2).

Mode 0 is the most throttled, most user-involved mode (owner decision Q5, 2026-12-24): no children
at all, at most ``files`` distinct files and ``writes`` buffered write calls per user turn, a tree
bash pool of ``bash_pool``. Modes 1-3 have no step budget, and an unknown mode (``None``: the
persisted mode is not readable core-side yet) applies no mode limits either.

This module is pure policy: no I/O, no ``scigent`` imports beyond the code-dev pins. Refusals carry
an error code and structured numbers only; the model-facing wording lives with the tool that renders
them (one authored home).

Consumers: the buffer's write handler calls :meth:`StepBudget.charge` (or :meth:`charge_batch` for a
multi-file write such as ``code_refactor``) before accepting a write; ``code_refactor``'s dry run
calls :meth:`StepBudget.check_batch` to decide whether applying would need the user; the daemon
mode clamp reads :func:`step_limits` for ``bash_pool``; :mod:`.depth` reads ``children``.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from scigent.code_dev import x4_adapters
from scigent.code_dev.interfaces import STEP_MODE_LIMIT

# --------------------------------------------------------------------------------------------
# Policy data
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepLimits:
    """Hard limits of one autonomy mode, per session and per user turn."""

    files: int  # distinct files a turn may change
    writes: int  # buffered write calls a turn may make
    children: bool  # may the session delegate at all (Q5: never at mode 0)
    bash_pool: int  # bash workers for the whole tree while any session in it is at this mode

    def __post_init__(self) -> None:
        for name in ("files", "writes", "bash_pool"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"StepLimits.{name} must be an int >= 1, got {value!r}")


STEP_LIMITS: Mapping[int, StepLimits | None] = {
    0: StepLimits(files=3, writes=20, children=False, bash_pool=1),
    1: None,  # None = no step budget
    2: None,
    3: None,
}
"""Default policy table. Tunable through config (``code_dev_step_files``, ``code_dev_step_writes``,
``code_dev_step_bash_pool``) via :func:`step_limits`; the table itself is the default."""

_CONFIG_FIELDS: tuple[tuple[str, str], ...] = (
    ("files", "code_dev_step_files"),
    ("writes", "code_dev_step_writes"),
    ("bash_pool", "code_dev_step_bash_pool"),
)


def normalize_mode(mode: object) -> int | None:
    """``mode`` as 0-3, or ``None`` when unknown. Same reading as :func:`x4_adapters.get_mode`."""
    if isinstance(mode, bool) or not isinstance(mode, int) or mode not in x4_adapters.AUTONOMY_MODES:
        return None
    return mode


def _config_value(config: object, name: str) -> object:
    if config is None:
        return None
    if isinstance(config, Mapping):
        return config.get(name)
    return getattr(config, name, None)


def step_limits(mode: int | None, config: object = None) -> StepLimits | None:
    """The effective limits of ``mode`` (``None`` = no step budget), with config overrides applied.

    ``config`` is any object or mapping; a missing or ``None`` field keeps the table default. An
    invalid override raises ``ValueError`` (a config error, not a runtime condition)."""
    normalized = normalize_mode(mode)
    base = STEP_LIMITS.get(normalized) if normalized is not None else None
    if base is None:
        return None
    overrides: dict[str, Any] = {}
    for attr, cfg_name in _CONFIG_FIELDS:
        value = _config_value(config, cfg_name)
        if value is not None:
            overrides[attr] = value
    if not overrides:
        return base
    return StepLimits(
        files=overrides.get("files", base.files),
        writes=overrides.get("writes", base.writes),
        children=base.children,
        bash_pool=overrides.get("bash_pool", base.bash_pool),
    )


# --------------------------------------------------------------------------------------------
# Refusals
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Refusal:
    """A policy refusal: an :mod:`interfaces` error code plus structured numbers (no prose).

    ``detail["limit"]`` names the limit hit (``"files"``, ``"writes"``, ``"turn_ended"``,
    ``"children"``, ``"depth"``, ...); the rest are counts the rendering tool may show."""

    code: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def limit(self) -> str | None:
        value = self.detail.get("limit")
        return value if isinstance(value, str) else None


# --------------------------------------------------------------------------------------------
# Per-turn budget
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepUsage:
    """What the current turn of a session has used (read-only snapshot)."""

    turn_id: Hashable
    writes: int
    files: frozenset[str]


@dataclass(slots=True)
class _TurnState:
    turn_id: Hashable
    writes: int = 0
    files: set[str] = field(default_factory=set)
    retired: deque[Hashable] = field(default_factory=lambda: deque(maxlen=_RETIRED_TURNS))


_RETIRED_TURNS = 16  # finished turn ids remembered per session, so a late write cannot reset the budget

_UNSET: Any = object()

ModeSource = Callable[[str], "int | None"]


class StepBudget:
    """Per session and per user turn: counts buffered write calls and distinct files touched.

    The budget resets when a charge arrives with a new ``turn_id`` (the session's ``last_turn_id``
    at turn start). A charge for a turn that already ended is refused (``limit="turn_ended"``) rather
    than resetting the new turn's budget. A refused charge consumes nothing. Only mode-0 charges
    count; a session whose mode changes to 0 mid-turn starts counting from that point.

    ``path_key`` is the caller's canonical file identity (a :func:`interfaces.dir_key` of the file);
    this class compares keys as given and never touches the filesystem. Thread-safe.
    """

    def __init__(self, *, mode_source: ModeSource | None = None, config: object = None) -> None:
        self._mode_source: ModeSource = mode_source if mode_source is not None else x4_adapters.get_mode
        self._config = config
        self._lock = threading.Lock()
        self._sessions: dict[str, _TurnState] = {}

    # -- public API ---------------------------------------------------------------------------

    def charge(self, session_id: str, turn_id: Hashable, path_key: str, *, mode: Any = _UNSET) -> Refusal | None:
        """Charge one buffered write call touching ``path_key``. ``None`` = accepted (and counted)."""
        return self._apply(session_id, turn_id, (path_key,), mode, commit=True)

    def charge_batch(
        self, session_id: str, turn_id: Hashable, path_keys: Iterable[str], *, mode: Any = _UNSET
    ) -> Refusal | None:
        """Charge ONE write call touching several files (e.g. an applied ``code_refactor``): every
        new distinct file counts against ``files``; all-or-nothing."""
        return self._apply(session_id, turn_id, tuple(path_keys), mode, commit=True)

    def check_batch(
        self, session_id: str, turn_id: Hashable, path_keys: Iterable[str], *, mode: Any = _UNSET
    ) -> Refusal | None:
        """Would :meth:`charge_batch` be accepted? Counts nothing (dry-run previews)."""
        return self._apply(session_id, turn_id, tuple(path_keys), mode, commit=False)

    def usage(self, session_id: str) -> StepUsage | None:
        with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                return None
            return StepUsage(turn_id=state.turn_id, writes=state.writes, files=frozenset(state.files))

    def forget(self, session_id: str) -> None:
        """Drop a session's state (session closed or deleted)."""
        with self._lock:
            self._sessions.pop(session_id, None)

    # -- internals ----------------------------------------------------------------------------

    def _resolve_mode(self, session_id: str, mode: Any) -> int | None:
        if mode is _UNSET:
            try:
                mode = self._mode_source(session_id)
            except Exception:  # noqa: BLE001 - an unreadable mode applies no mode limits (as get_mode)
                return None
        return normalize_mode(mode)

    def _apply(
        self, session_id: str, turn_id: Hashable, path_keys: tuple[str, ...], mode: Any, *, commit: bool
    ) -> Refusal | None:
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("StepBudget: session_id must be a non-empty string")
        if turn_id is None:
            raise ValueError("StepBudget: turn_id is required")
        if not path_keys or any(not isinstance(p, str) or not p for p in path_keys):
            raise ValueError("StepBudget: every path_key must be a non-empty string")
        effective = self._resolve_mode(session_id, mode)
        limits = step_limits(effective, self._config)
        if limits is None:
            return None
        with self._lock:
            state = self._sessions.get(session_id)
            if state is not None and turn_id != state.turn_id and turn_id in state.retired:
                return Refusal(STEP_MODE_LIMIT, {"limit": "turn_ended", "mode": effective})
            if state is None or turn_id != state.turn_id:
                fresh = _TurnState(turn_id=turn_id)
                if state is not None:
                    fresh.retired.extend(state.retired)
                    fresh.retired.append(state.turn_id)
                if not commit:
                    state = fresh  # preview against a fresh turn without installing it
                else:
                    self._sessions[session_id] = fresh
                    state = fresh
            new_files = {p for p in path_keys if p not in state.files}
            writes_after = state.writes + 1
            files_after = len(state.files) + len(new_files)
            if writes_after > limits.writes:
                return Refusal(
                    STEP_MODE_LIMIT,
                    {"limit": "writes", "mode": effective, "max": limits.writes, "used": state.writes},
                )
            if files_after > limits.files:
                return Refusal(
                    STEP_MODE_LIMIT,
                    {
                        "limit": "files",
                        "mode": effective,
                        "max": limits.files,
                        "used": len(state.files),
                        "requested_new": len(new_files),
                    },
                )
            if commit:
                state.writes = writes_after
                state.files.update(new_files)
            return None
