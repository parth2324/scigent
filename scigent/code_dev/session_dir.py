"""Per-call resolution of a session's directory and privileges (plan 06 3.3, item RT2).

:func:`SessionDirectory.resolve` turns a session id into an :class:`ActiveDirView`: the session's
current :class:`~scigent.code_dev.interfaces.ActiveDir`, the owning daemon root, and the
:class:`~scigent.code_dev.authority.AccessView` that ``authority.check`` consumes. The view's scope is
the session's reach entries from :func:`scigent.code_dev.x4_adapters.get_access_contracts` (the
access resolver's reach: scratchpad, active directory and effective contracts, a child's clipped).

Rows come from a :data:`RowSource` (``session_id -> row | None``; a mapping, ORM row or dataclass with
``active_dir``, ``parent_session_id``, ``active_agent_id``). Until the integration
wave (I3) wires ``StateDB.get_session`` the default source knows no session, so every call reads as a
non-code session. A small TTL cache sits in front of the source; :meth:`SessionDirectory.invalidate`
(called on every move) drops the session and every cached descendant.

:class:`SessionDirectory` also implements ``tools.code_dev.cd_tool.CdBackend``: ``commit`` persists a move
through a :data:`PersistFn` (I3's ``StateDB.set_session_active_dir``; unwired it raises, so the tool
answers ``CD_NOT_SAVED``) and then re-attaches the runtime with ``CodeDevRuntime.move``.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, TypeAlias

from scigent.code_dev import x4_adapters
from scigent.code_dev.authority import AccessView, Scope
from scigent.code_dev.interfaces import ActiveDir, DirKey
from scigent.code_dev.workspace.active_dir import make_active_dir

__all__ = [
    "DEFAULT_TTL_S",
    "MAX_LINEAGE",
    "ActiveDirView",
    "PersistFn",
    "RootOf",
    "RowSource",
    "SessionDirectory",
    "default_session_directory",
    "install",
    "reset",
    "resolve",
]

DEFAULT_TTL_S = 2.0
MAX_LINEAGE = 64  # parent-chain walk bound (a cycle or a corrupt chain stops here)

RowSource: TypeAlias = Callable[[str], Any]
"""``session_id -> row | None`` (``StateDB.get_session`` once I3 lands)."""
PersistFn: TypeAlias = Callable[[str, str], object]
"""``(session_id, new logical dir)``: persist a move. Raise to refuse it."""


class RootOf(Protocol):
    def __call__(self, session_id: str, active_dir: ActiveDir) -> DirKey: ...


class _Mover(Protocol):
    def move(self, session_id: str, new_dir: ActiveDir) -> DirKey: ...


def _unwired_rows(session_id: str) -> Any:
    return None


def _unwired_persist(session_id: str, logical: str) -> object:
    raise RuntimeError("session directory persistence is not wired")


def _default_root(session_id: str, active_dir: ActiveDir) -> DirKey:
    return active_dir.key


def _field(row: object, *names: str) -> Any:
    for name in names:
        value = row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)
        if value is not None:
            return value
    return None


def _as_dir(value: object) -> ActiveDir | None:
    if isinstance(value, ActiveDir):
        return value
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return make_active_dir(value)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class ActiveDirView:
    """Pinned (plan section 5): ``(active_dir, root)``; plus the session id and the authority view
    built from the same row."""

    active_dir: ActiveDir
    root: DirKey  # the owning daemon root (maybe an ancestor of active_dir)
    session_id: str
    access: AccessView
    parent_session_id: str | None = None


@dataclass(frozen=True, slots=True)
class _Entry:
    view: ActiveDirView | None
    lineage: tuple[str, ...]  # this session then its ancestors (for descendant invalidation)
    at: float


class SessionDirectory:
    """Resolves session ids to :class:`ActiveDirView` s. Thread-safe."""

    def __init__(
        self,
        rows: RowSource | None = None,
        *,
        persist: PersistFn | None = None,
        runtime: _Mover | None = None,
        root_of: RootOf | None = None,
        ttl_s: float = DEFAULT_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rows = rows or _unwired_rows
        self._persist = persist or _unwired_persist
        self._runtime = runtime
        self._root_of = root_of or _default_root
        self._ttl = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, _Entry] = {}

    # -- resolution ---------------------------------------------------------------------------

    def resolve(self, session_id: str) -> ActiveDirView | None:
        """The session's view, or ``None`` for a non-code session (no usable ``active_dir``), an
        unknown id or a failing row source."""
        if not isinstance(session_id, str) or not session_id:
            return None
        now = self._clock()
        with self._lock:
            hit = self._cache.get(session_id)
        if hit is not None and now - hit.at < self._ttl:
            return hit.view
        view, lineage = self._build(session_id)
        with self._lock:
            self._cache[session_id] = _Entry(view, lineage, now)
        return view

    def active_dir(self, session_id: str) -> ActiveDir | None:
        """The session row's active directory, read without building a view (the resolver's port)."""
        row = self._row(session_id) if isinstance(session_id, str) and session_id else None
        return None if row is None else _as_dir(_field(row, "active_dir"))

    def _row(self, session_id: str) -> Any:
        try:
            return self._rows(session_id)
        except Exception:  # noqa: BLE001 - a failing source reads as "no such session"
            return None

    def _ancestors(self, first_parent: object) -> tuple[str, ...]:
        """The parent chain's ids (for descendant invalidation), walking up at most MAX_LINEAGE."""
        out: list[str] = []
        pid = first_parent
        while isinstance(pid, str) and pid and pid not in out and len(out) < MAX_LINEAGE:
            row = self._row(pid)
            if row is None:
                break
            out.append(pid)
            pid = _field(row, "parent_session_id")
        return tuple(out)

    def _build(self, session_id: str) -> tuple[ActiveDirView | None, tuple[str, ...]]:
        row = self._row(session_id)
        if row is None:
            return None, (session_id,)
        cur = _as_dir(_field(row, "active_dir"))
        parent_id = _field(row, "parent_session_id")
        lineage = (session_id, *self._ancestors(parent_id))
        if cur is None:
            return None, lineage
        scope = Scope(
            contracts=x4_adapters.get_access_contracts(session_id),
            is_child=isinstance(parent_id, str) and bool(parent_id),
        )
        agent_id = _field(row, "agent_id")
        access = AccessView(
            session_id=session_id,
            active_dir=cur.logical,
            scope=scope,
            agent_id=agent_id if isinstance(agent_id, str) else None,
        )
        try:
            root = self._root_of(session_id, cur)
        except Exception:  # noqa: BLE001 - routing info is advisory; never fail a resolve
            root = cur.key
        view = ActiveDirView(
            active_dir=cur,
            root=root,
            session_id=session_id,
            access=access,
            parent_session_id=parent_id if isinstance(parent_id, str) else None,
        )
        return view, lineage

    def invalidate(self, session_id: str | None = None) -> None:
        """Drop ``session_id`` and every cached descendant (``None``: everything)."""
        with self._lock:
            if session_id is None:
                self._cache.clear()
                return
            for sid in [s for s, e in self._cache.items() if session_id in e.lineage]:
                del self._cache[sid]

    # -- tools.code_dev.cd_tool.CdBackend ----------------------------------------------------------

    def access_view(self, session_id: str) -> AccessView | None:
        view = self.resolve(session_id)
        return None if view is None else view.access

    def commit(self, session_id: str, previous: ActiveDir, new: ActiveDir) -> None:
        """Persist the move, then re-attach the daemon group. A persist failure raises (the session
        stays where it was); the runtime move runs only after the row is saved."""
        self._persist(session_id, new.logical)
        self.invalidate(session_id)
        if self._runtime is not None:
            self._runtime.move(session_id, new)


# --------------------------------------------------------------------------------------------
# Process default (Wave 5 wires the row source and persistence with ``install``)
# --------------------------------------------------------------------------------------------

_default_lock = threading.Lock()
_default: SessionDirectory | None = None


def default_session_directory() -> SessionDirectory:
    global _default
    with _default_lock:
        if _default is None:
            _default = SessionDirectory(root_of=_runtime_root_of, runtime=_LazyRuntime())
        return _default


def install(directory: SessionDirectory | None) -> SessionDirectory | None:
    """Install (or clear) the process directory; returns the previous one."""
    global _default
    with _default_lock:
        prev, _default = _default, directory
    return prev


def reset() -> None:
    install(None)


def resolve(session_id: str) -> ActiveDirView | None:
    """Pinned entry point: ``session_dir.resolve(session_id) -> ActiveDirView``."""
    return default_session_directory().resolve(session_id)


def _runtime_root_of(session_id: str, active_dir: ActiveDir) -> DirKey:
    from scigent.code_dev.runtime import get_runtime

    return get_runtime().owning_root(active_dir)


class _LazyRuntime:
    def move(self, session_id: str, new_dir: ActiveDir) -> DirKey:
        from scigent.code_dev.runtime import get_runtime

        return get_runtime().move(session_id, new_dir)
