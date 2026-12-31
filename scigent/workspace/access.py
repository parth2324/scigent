"""Session reach: where a session may read and write.

* SESSION HOME: every session has a home folder holding exactly ``scratchpad``, ``artifacts`` and ``child_sessions``.
* SCRATCHPAD: ``<home>/scratchpad`` (``$SCRATCHPAD_DIR``), the session's own work area, always read-write.
* ARTIFACTS: ``<home>/artifacts`` (``$ARTIFACT_DIR``), read-write; a child's is clipped to its parent's reach.
* CHILD SESSIONS: ``<home>/child_sessions``, each delegate's home, read-write; a child's is clipped likewise.
* A parent reaches every descendant's three folders through its ``child_sessions`` folder with no grant.
* A session never reaches its parent's or its siblings' folders.
* ACTIVE DIRECTORY: the session's nullable ``active_dir``; read-write while it is set.
* ACCESS CONTRACTS: read-only or read-write over a folder (and every subfolder) or a single file. Only the
  user grants them, in two scopes: PROJECT (every session of the project) and SESSION (e.g. an attached
  file). A root session's effective contracts are its project's plus its own.
* A child inherits its parent's effective contracts clipped to the parent's reach, adds its own session
  contracts inside that reach, then keeps only what its spawn-time narrowing allows: it never widens.
* Protected paths (``kernel/fs_policy.py``: system trees, agent settings, Scigent's own state) are never
  writable; secret paths (``kernel/secret_paths.py``) are never reachable.
* A child's active directory is clipped like its contracts: to the parent's reach, then its narrowing.

Writable = scratchpad + artifacts + child_sessions + active directory + read-write contracts; readable = writable
+ read contracts.

The resolver is pure over its ports (lineage, active directory, the three home folders, project) and the store. A check
costs one ``realpath`` of its target: each session's reach is computed once and cached until the store's
revision changes (grant, revoke, narrowing) or :func:`invalidate` names the session or an ancestor (an
active-directory, project or lineage change); protected prefixes and the secret-path snapshot are resolved
once per environment. The process ports are wired once at gateway start (:func:`install_ports`); unwired
ports grant nothing.
"""

from __future__ import annotations

import os
import threading
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from scigent.permissions.state import ContractRow, ContractScope, NarrowRow, PermissionState
from scigent.workspace.active_dir import DirKey, dir_key, is_within, realpath, row_active_dir
from scigent.workspace.errors import ACCESS_CONTRACT_REQUIRED, INVALID_PATH, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH

if TYPE_CHECKING:
    from scigent.permissions.broker import PermissionBroker

AncestorsFn = Callable[[str], Iterable[str]]
SessionPathFn = Callable[[str], "str | None"]

MAX_CHAIN: Final = 64
_MAX_CACHED: Final = 4096  # sessions whose reach one resolver keeps


@dataclass(frozen=True, slots=True)
class AccessContract:
    """A user-granted reach over ``logical``: a folder and every subfolder, or one file (``write`` False: read-only)."""

    logical: str
    key: DirKey
    write: bool
    granted_at: float
    granted_by: Literal["user"] = "user"


Entries = tuple[AccessContract, ...]


class AccessError(ValueError):
    """A contract grant was refused (not the user, invalid path, system path, outside the parent's reach)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class AccessVerdict:
    """``allow`` / ``ask`` (a root session outside its reach) / ``deny``, with a :mod:`~scigent.workspace.errors` code."""

    verdict: Literal["allow", "ask", "deny"]
    code: str | None = None
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


# ------------------------------------------------------------------------------------ protected paths

def protected_prefixes() -> tuple[str, ...]:
    """The hard-deny write prefixes as keys, as ``kernel/fs_policy.py`` defines them (resolved once)."""
    from scigent.kernel.fs_policy import deny_keys

    return deny_keys()


def is_system_path(path: str) -> bool:
    key = dir_key(path)
    return any(is_within(key, p) for p in protected_prefixes())


def is_protected_write(path: str) -> bool:
    """Never writable whatever the reach: a system tree, an agent settings file or Scigent's own state."""
    from scigent.kernel.fs_policy import is_protected_write_path

    return is_protected_write_path(os.path.abspath(path))


def _contract(logical: str, write: bool, granted_at: float) -> AccessContract:
    norm = os.path.normpath(logical)
    return AccessContract(logical=norm, key=dir_key(norm), write=bool(write), granted_at=float(granted_at))


def _covers(entries: Iterable[AccessContract], key: str, write: bool) -> bool:
    return any(is_within(key, c.key) and (c.write or not write) for c in entries)


def clip(contracts: Iterable[AccessContract], reach: Iterable[AccessContract]) -> Entries:
    """``contracts`` narrowed to ``reach``: a contract inside a reach entry is kept (write only if both
    allow it); a contract that CONTAINS a reach entry shrinks to that entry; anything else is dropped."""
    reach = tuple(reach)
    out: dict[str, AccessContract] = {}
    for c in contracts:
        for r in reach:
            if is_within(c.key, r.key):
                cand = AccessContract(c.logical, c.key, c.write and r.write, c.granted_at)
            elif is_within(r.key, c.key):
                cand = AccessContract(r.logical, r.key, c.write and r.write, c.granted_at)
            else:
                continue
            prev = out.get(cand.key)
            if prev is None or (cand.write and not prev.write):
                out[cand.key] = cand
    return tuple(sorted(out.values(), key=lambda c: c.key))


@dataclass(frozen=True, slots=True)
class _SessionReach:
    """One session's resolved reach, cached by :class:`AccessResolver`."""

    chain: tuple[str, ...]
    contracts: Entries  # effective contracts
    parent: Entries | None  # the parent's reach (``None`` for a root)
    reach: Entries
    base: str | None


_resolvers: weakref.WeakSet[AccessResolver] = weakref.WeakSet()
_resolvers_lock = threading.Lock()


class AccessResolver:
    """Effective contracts, reach and access checks for any session of a delegation tree."""

    def __init__(
        self,
        state: PermissionState,
        *,
        ancestors: AncestorsFn,
        active_dir_of: SessionPathFn,
        scratchpad_of: SessionPathFn | None = None,
        project_of: SessionPathFn | None = None,
        artifacts_of: SessionPathFn | None = None,
        child_sessions_of: SessionPathFn | None = None,
    ) -> None:
        self._state = state
        self._ancestors = ancestors
        self._active_dir_of = active_dir_of
        self._scratchpad_of = scratchpad_of
        self._project_of = project_of
        self._artifacts_of = artifacts_of
        self._child_sessions_of = child_sessions_of
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[int, _SessionReach]] = {}
        self._gen = 0
        with _resolvers_lock:
            _resolvers.add(self)

    # -- cache -------------------------------------------------------------------------------------
    def invalidate(self, session_id: str | None = None) -> None:
        """Drop ``session_id`` and every cached descendant (``None``: everything)."""
        with self._lock:
            self._gen += 1
            if session_id is None:
                self._cache.clear()
                return
            for sid in [s for s, (_, e) in self._cache.items() if session_id in e.chain]:
                del self._cache[sid]

    def _session(self, session_id: str) -> _SessionReach:
        revision = self._state.revision
        with self._lock:
            hit = self._cache.get(session_id)
            gen = self._gen
        if hit is not None and hit[0] == revision:
            return hit[1]
        chain, known = self.chain(session_id)
        eff, parent = self._walk(chain)
        entry = _SessionReach(
            chain=tuple(chain),
            contracts=eff,
            parent=parent,
            reach=(*self._own_roots(session_id, parent), *eff),
            base=self.active_dir(session_id) or self.scratchpad(session_id),
        )
        with self._lock:
            if known and self._gen == gen:  # a failed lineage lookup or a racing invalidation: do not store it
                if len(self._cache) >= _MAX_CACHED:
                    self._cache.clear()
                self._cache[session_id] = (revision, entry)
        return entry

    # -- lineage -----------------------------------------------------------------------------------
    def chain(self, session_id: str) -> tuple[list[str], bool]:
        """``([session_id, parent, ..., root], known)`` (cycle-guarded, bounded); ``known`` is False when the lookup failed."""
        out = [session_id]
        try:
            for sid in self._ancestors(session_id):
                if sid == session_id and len(out) == 1:
                    continue
                if not isinstance(sid, str) or not sid or sid in out:
                    break
                out.append(sid)
                if len(out) > MAX_CHAIN:
                    break
        except Exception:  # noqa: BLE001 - an unreadable lineage reads as a root (no inherited access)
            return [session_id], False
        return out, True

    @staticmethod
    def _port(port: SessionPathFn | None, session_id: str) -> str | None:
        if port is None:
            return None
        try:
            value = port(session_id)
        except Exception:  # noqa: BLE001 - an unreadable port grants nothing
            return None
        return value if isinstance(value, str) and value else None

    @classmethod
    def _abs_port(cls, port: SessionPathFn | None, session_id: str) -> str | None:
        logical = cls._port(port, session_id)
        return logical if logical is not None and os.path.isabs(logical) else None

    def active_dir(self, session_id: str) -> str | None:
        """The session's active directory (absolute), or ``None`` when unset."""
        return self._abs_port(self._active_dir_of, session_id)

    def scratchpad(self, session_id: str) -> str | None:
        """The session's own scratchpad folder, or ``None`` when unwired."""
        return self._abs_port(self._scratchpad_of, session_id)

    def artifacts(self, session_id: str) -> str | None:
        """The session's artifacts folder, or ``None`` when unwired."""
        return self._abs_port(self._artifacts_of, session_id)

    def child_sessions(self, session_id: str) -> str | None:
        """The session's child_sessions folder, or ``None`` when unwired."""
        return self._abs_port(self._child_sessions_of, session_id)

    def base_dir(self, session_id: str) -> str | None:
        """Where the session's relative paths and path-less searches resolve: its active dir, else its scratchpad."""
        return self._session(session_id).base

    def project_of(self, session_id: str) -> str | None:
        return self._port(self._project_of, session_id)

    def _own_roots(self, session_id: str, parent_reach: Entries | None) -> Entries:
        pad = self.scratchpad(session_id)
        active = self.active_dir(session_id)
        own: Entries = () if pad is None else (_contract(pad, True, 0.0),)
        mine: Entries = tuple(
            _contract(folder, True, 0.0)
            for folder in (self.artifacts(session_id), self.child_sessions(session_id))
            if folder is not None
        )
        own += mine if parent_reach is None else clip(mine, parent_reach)
        if active is not None:
            cur: Entries = (_contract(active, True, 0.0),)
            if parent_reach is not None:
                cur = self._narrowed(session_id, clip(cur, parent_reach))
            own += cur
        return own

    def _narrowed(self, session_id: str, entries: Iterable[AccessContract]) -> Entries:
        """``entries`` clipped to the child's spawn-time narrowing (unchanged when it declared none)."""
        narrowing = self._state.narrowing(session_id)
        if narrowing is None:
            return tuple(entries)
        return clip(entries, (_contract(n.logical, n.write, 0.0) for n in narrowing if n.logical))

    # -- contracts ---------------------------------------------------------------------------------
    def contracts(self, scope: ContractScope, owner: str) -> Entries:
        """The user's stored contracts of one scope for one session or project."""
        return tuple(_contract(r.logical, r.write, r.granted_at) for r in self._state.contracts(scope, owner))

    def _walk(self, chain: list[str]) -> tuple[Entries, Entries | None]:
        """``(effective contracts, parent reach)`` for ``chain[0]``, folded from the root down."""
        eff: Entries = ()
        parent_reach: Entries | None = None
        for depth, sid in enumerate(reversed(chain)):
            own = self.contracts("session", sid)
            if parent_reach is None:
                project = self.project_of(sid)
                both = (*(self.contracts("project", project) if project else ()), *own)
                eff = clip(both, both)  # dedupe
            else:
                eff = self._narrowed(sid, clip((*eff, *own), parent_reach))
            if depth < len(chain) - 1:
                parent_reach = (*self._own_roots(sid, parent_reach), *eff)
        return eff, parent_reach

    def effective_contracts(self, session_id: str) -> Entries:
        """Project + session contracts for a root; for a child, its parent's clipped to the parent's reach
        (any depth), plus its own inside that reach, then its spawn-time narrowing."""
        return self._session(session_id).contracts

    def reach(self, session_id: str) -> Entries:
        """Own folders and active directory (read-write, a child's clipped) + effective contracts."""
        return self._session(session_id).reach

    def is_child(self, session_id: str) -> bool:
        return len(self._session(session_id).chain) > 1

    # -- checks ------------------------------------------------------------------------------------
    def check(self, session_id: str, path: str, *, write: bool) -> AccessVerdict:
        """May ``session_id`` read (or write) ``path``? Inside its reach: ``allow``. Outside: ``deny`` for a
        delegated child, ``ask`` for a root (the caller decides what a root's ask means). A relative path
        is taken against the active directory, else the scratchpad."""
        from scigent.kernel.fs_policy import is_protected_write_path
        from scigent.kernel.secret_paths import snapshot

        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return AccessVerdict("deny", INVALID_PATH, "invalid path")
        entry = self._session(session_id)
        if not os.path.isabs(path):
            if entry.base is None:
                return AccessVerdict("deny", INVALID_PATH, f"relative path with no active directory: {path}")
            path = os.path.join(entry.base, path)
        real = realpath(os.path.abspath(path))
        key = os.path.normcase(real)
        if snapshot().matches(path, real=real):
            return AccessVerdict("deny", PROTECTED_PATH, f"secret path is never reachable: {path}")
        if write and is_protected_write_path(path, real=real):
            return AccessVerdict("deny", PROTECTED_PATH, f"protected path is never writable: {path}")
        op = "write" if write else "read"
        if _covers(entry.reach, key, write):
            return AccessVerdict("allow")
        if len(entry.chain) > 1:
            return AccessVerdict("deny", OUTSIDE_PARENT_SCOPE, f"{op} outside this delegated session's reach: {path}")
        return AccessVerdict("ask", ACCESS_CONTRACT_REQUIRED, f"{op} outside the session's reach: {path}")

    def may_read(self, session_id: str, path: str) -> bool:
        return self.check(session_id, path, write=False).allowed

    def may_write(self, session_id: str, path: str) -> bool:
        return self.check(session_id, path, write=True).allowed

    # -- grants (user only) ------------------------------------------------------------------------
    def grant(self, scope: ContractScope, owner: str, path: str, *, write: bool, granted_by: str) -> AccessContract:
        """Record a user-granted contract over ``path`` (a folder and its subfolders, or one file) for a
        session or a project.

        Raises :class:`AccessError` unless ``granted_by == "user"``; for an invalid or relative path; for a
        write contract over a system path; and, for a child session, when ``path`` lies outside its
        parent's reach (the user grants the parent first; children only narrow)."""
        if granted_by != "user":
            raise AccessError("NOT_USER", "only the user can grant an access contract")
        if scope not in ("session", "project") or not isinstance(owner, str) or not owner:
            raise AccessError(INVALID_PATH, f"a contract needs a session or project owner, got {scope}:{owner!r}")
        if not isinstance(path, str) or not path.strip() or not os.path.isabs(path) or "\x00" in path:
            raise AccessError(INVALID_PATH, f"a contract needs an absolute path, got {path!r}")
        logical = os.path.normpath(path)
        if write and is_protected_write(logical):
            raise AccessError(PROTECTED_PATH, f"a protected path cannot be granted for writing: {logical}")
        if scope == "session":
            parent_reach = self._session(owner).parent
            if parent_reach is not None and not _covers(parent_reach, dir_key(logical), write):
                raise AccessError(OUTSIDE_PARENT_SCOPE, f"outside the parent's access scope: {logical}")
        row = ContractRow(owner, logical, bool(write), self._state._clock(), scope)  # noqa: SLF001
        self._state.put_contract(row)
        return _contract(row.logical, row.write, row.granted_at)

    def revoke(self, scope: ContractScope, owner: str, path: str) -> bool:
        return self._state.remove_contract(scope, owner, os.path.normpath(path))

    def narrow_child(self, child_session_id: str, access: Iterable[tuple[str, bool]]) -> Entries:
        """Spawn-time narrowing declared by the parent: the child keeps only contracts inside ``access``
        (``(path, write)`` pairs). It can never widen (the result is still clipped to the parent's reach)."""
        kept = [(p, w) for p, w in access if isinstance(p, str) and p]
        rows = [NarrowRow(child_session_id, os.path.normpath(p), bool(w)) for p, w in kept]
        self._state.set_narrowing(child_session_id, rows)
        return self.effective_contracts(child_session_id)


def invalidate(session_id: str | None = None) -> None:
    """Drop the cached reach of ``session_id`` and its descendants in every resolver (``None``: everything).

    Call after a change the store's revision does not see: a session's active directory, scratchpad,
    project or lineage."""
    with _resolvers_lock:
        live = list(_resolvers)
    for r in live:
        r.invalidate(session_id)


# ---------------------------------------------------------------------------------- process wiring


@dataclass(slots=True)
class _Ports:
    active_dir_of: SessionPathFn | None = None
    scratchpad_of: SessionPathFn | None = None
    project_of: SessionPathFn | None = None
    artifacts_of: SessionPathFn | None = None
    child_sessions_of: SessionPathFn | None = None


_ports = _Ports()
_process: tuple[tuple[object, ...], AccessResolver] | None = None


def install_ports(
    *,
    active_dir_of: SessionPathFn | None = None,
    scratchpad_of: SessionPathFn | None = None,
    project_of: SessionPathFn | None = None,
    artifacts_of: SessionPathFn | None = None,
    child_sessions_of: SessionPathFn | None = None,
) -> None:
    """Wire the process resolver's session ports (gateway start); ``None`` leaves a port as it is."""
    if active_dir_of is not None:
        _ports.active_dir_of = active_dir_of
    if scratchpad_of is not None:
        _ports.scratchpad_of = scratchpad_of
    if project_of is not None:
        _ports.project_of = project_of
    if artifacts_of is not None:
        _ports.artifacts_of = artifacts_of
    if child_sessions_of is not None:
        _ports.child_sessions_of = child_sessions_of


def install_state_ports(state_db: Any, config: Any = None) -> None:
    """Wire the session ports to ``state_db``'s session rows (active directory, the three home folders, project)."""
    from scigent.artifacts import artifacts_dir, child_sessions_dir, home_of_row, scratchpad_dir

    def row(session_id: str) -> dict[str, Any]:
        return state_db.get_session(session_id) or {}

    def home_folder(folder: Callable[[Path], Path]) -> SessionPathFn:
        def of(session_id: str) -> str | None:
            home = home_of_row(row(session_id), config)
            if home is None:
                return None
            path = folder(home)
            path.mkdir(parents=True, exist_ok=True)
            return str(path)

        return of

    def active_dir_of(session_id: str) -> str | None:
        cur = row_active_dir(row(session_id))
        return None if cur is None else cur.logical

    def project_of(session_id: str) -> str | None:
        project = row(session_id).get("project_id")
        return None if project is None else str(project)

    install_ports(
        active_dir_of=active_dir_of,
        scratchpad_of=home_folder(scratchpad_dir),
        project_of=project_of,
        artifacts_of=home_folder(artifacts_dir),
        child_sessions_of=home_folder(child_sessions_dir),
    )


def reset_ports() -> None:
    """Unwire every port (tests)."""
    global _ports
    _ports = _Ports()


def resolver(b: PermissionBroker | None = None) -> AccessResolver:
    """The process resolver over the broker's store and lineage and the installed session ports (reused, with
    its cache, while that wiring is unchanged)."""
    global _process
    from scigent.permissions.broker import broker

    b = b or broker()
    wiring = (
        b.state,
        b.ports.ancestors,
        _ports.active_dir_of,
        _ports.scratchpad_of,
        _ports.project_of,
        _ports.artifacts_of,
        _ports.child_sessions_of,
    )
    hit = _process
    if hit is not None and hit[0] == wiring:
        return hit[1]
    res = AccessResolver(
        b.state,
        ancestors=b.ports.ancestors,
        active_dir_of=_ports.active_dir_of or (lambda _sid: None),
        scratchpad_of=_ports.scratchpad_of,
        project_of=_ports.project_of,
        artifacts_of=_ports.artifacts_of,
        child_sessions_of=_ports.child_sessions_of,
    )
    _process = (wiring, res)
    return res


def session_reach(session_id: str) -> Entries:
    """The session's reach over the process resolver: every tool's one answer to "where may it go"."""
    return resolver().reach(session_id)


def session_base_dir(session_id: str) -> str | None:
    """The session's base directory over the process resolver (:meth:`AccessResolver.base_dir`)."""
    return resolver().base_dir(session_id)
