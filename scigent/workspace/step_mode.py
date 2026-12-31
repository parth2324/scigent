"""Step-by-step mode (autonomy mode 0): the per-turn write budget and the tree bash pool cap, for every session.

Mode 0 allows at most ``files`` distinct files and ``writes`` buffered write calls per user turn, and a
tree bash pool of ``bash_pool``. Modes 1-3 have no step budget, and an unconfigured mode (``None``) applies
no step limits either. The workspace write tools charge :class:`StepBudget` before accepting a write; the
daemon registry's autoscale policy applies :func:`pool_cap`. Refusals carry a code and numbers only; the
model-facing wording lives with the tool that renders them.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from scigent.runtime.autonomy import AUTONOMY_MODES, STEP_BY_STEP
from scigent.workspace.active_dir import Refusal
from scigent.workspace.errors import STEP_MODE_LIMIT

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StepLimits:
    """Hard limits of step-by-step mode, per session and per user turn."""

    files: int  # distinct files a turn may change
    writes: int  # buffered write calls a turn may make
    bash_pool: int  # bash workers for the whole tree while any session in it is at this mode

    def __post_init__(self) -> None:
        for name in ("files", "writes", "bash_pool"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"StepLimits.{name} must be an int >= 1, got {value!r}")


STEP_LIMITS = StepLimits(files=3, writes=20, bash_pool=1)
"""The defaults; ``step_files``, ``step_writes`` and ``step_bash_pool`` in config override them."""

_CONFIG_FIELDS: tuple[tuple[str, str], ...] = (
    ("files", "step_files"),
    ("writes", "step_writes"),
    ("bash_pool", "step_bash_pool"),
)


def normalize_mode(mode: object) -> int | None:
    """``mode`` as 0-3, or ``None`` when unknown."""
    if isinstance(mode, bool) or not isinstance(mode, int) or mode not in AUTONOMY_MODES:
        return None
    return mode


def mode_of(session_id: str) -> int | None:
    """The session's configured autonomy mode (``runtime.autonomy``), or ``None`` when nothing is configured."""
    from scigent.runtime import autonomy

    try:
        res = autonomy.resolve(session_id)
    except Exception:  # noqa: BLE001 - an unreadable mode applies no step limits
        log.warning("step mode: autonomy lookup failed for %s", session_id, exc_info=True)
        return None
    return res.mode if res.configured else None


def _config_value(config: object, name: str) -> object:
    if config is None:
        return None
    if isinstance(config, Mapping):
        return config.get(name)
    return getattr(config, name, None)


def step_limits(mode: int | None, config: object = None) -> StepLimits | None:
    """The limits of ``mode`` (``None`` = no step budget) with config overrides; an invalid override raises."""
    if normalize_mode(mode) != STEP_BY_STEP:
        return None
    overrides = {attr: v for attr, name in _CONFIG_FIELDS if (v := _config_value(config, name)) is not None}
    if not overrides:
        return STEP_LIMITS
    return StepLimits(
        files=overrides.get("files", STEP_LIMITS.files),
        writes=overrides.get("writes", STEP_LIMITS.writes),
        bash_pool=overrides.get("bash_pool", STEP_LIMITS.bash_pool),
    )


def pool_cap(config: Any = None) -> Callable[[str, str], int | None]:
    """The autoscale cap that clamps a tree's bash pool to ``bash_pool`` while its root is in step-by-step mode."""

    def cap(kind: str, tree_root: str) -> int | None:
        if kind != "bash":
            return None
        limits = step_limits(mode_of(tree_root), config)
        return None if limits is None else limits.bash_pool

    return cap


@dataclass(frozen=True, slots=True)
class StepUsage:
    """What the current turn of a session has used (read-only snapshot)."""

    turn_id: Hashable
    writes: int
    files: frozenset[str]


_RETIRED_TURNS = 16  # finished turn ids remembered per session, so a late write cannot reset the budget


@dataclass(slots=True)
class _TurnState:
    turn_id: Hashable
    writes: int = 0
    files: set[str] = field(default_factory=set)
    retired: deque[Hashable] = field(default_factory=lambda: deque(maxlen=_RETIRED_TURNS))


_UNSET: Any = object()

ModeSource = Callable[[str], "int | None"]


class StepBudget:
    """Per session and per user turn: counts buffered write calls and distinct files touched.

    The budget resets when a charge arrives with a new ``turn_id``; a charge for a turn that already ended
    is refused (``limit="turn_ended"``). A refused charge consumes nothing. Only mode-0 charges count.
    ``path_key`` is the caller's canonical file identity, compared as given. Thread-safe.
    """

    def __init__(self, *, mode_source: ModeSource | None = None, config: object = None) -> None:
        self._mode_source = mode_source
        self._config = config
        self._lock = threading.Lock()
        self._sessions: dict[str, _TurnState] = {}

    def charge(self, session_id: str, turn_id: Hashable, path_key: str, *, mode: Any = _UNSET) -> Refusal | None:
        """Charge one buffered write call touching ``path_key``. ``None`` = accepted (and counted)."""
        return self._apply(session_id, turn_id, (path_key,), mode, commit=True)

    def charge_batch(
        self, session_id: str, turn_id: Hashable, path_keys: Iterable[str], *, mode: Any = _UNSET
    ) -> Refusal | None:
        """Charge ONE write call touching several files; every new distinct file counts; all-or-nothing."""
        return self._apply(session_id, turn_id, tuple(path_keys), mode, commit=True)

    def check_batch(
        self, session_id: str, turn_id: Hashable, path_keys: Iterable[str], *, mode: Any = _UNSET
    ) -> Refusal | None:
        """Would :meth:`charge_batch` be accepted? Counts nothing."""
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

    def _resolve_mode(self, session_id: str, mode: Any) -> int | None:
        if mode is _UNSET:
            try:
                mode = (self._mode_source or mode_of)(session_id)
            except Exception:  # noqa: BLE001 - an unreadable mode applies no step limits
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
                if commit:
                    self._sessions[session_id] = fresh
                state = fresh
            new_files = {p for p in path_keys if p not in state.files}
            if state.writes + 1 > limits.writes:
                return Refusal(
                    STEP_MODE_LIMIT, {"limit": "writes", "mode": effective, "max": limits.writes, "used": state.writes}
                )
            if len(state.files) + len(new_files) > limits.files:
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
                state.writes += 1
                state.files.update(new_files)
            return None
