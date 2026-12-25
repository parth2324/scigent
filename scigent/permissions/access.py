"""The exclusive access contract (owner decisions Q1/Q2, 2026-12-24).

* A session has a WRITE ROOT (picked at creation, set by the user or inherited; ``cd`` never moves it).
  Writes inside it are pre-approved. Its ACTIVE DIRECTORY (which ``cd`` moves) is READ reach only: the
  model must never widen its own write authority by moving (``code_dev/session_dir.py``).
* Access OUTSIDE them needs an exclusive access contract: granted ONLY by the user, scoped to a folder and
  all of its subfolders (never single files). ``write=False`` is read-only access.
* Children inherit their parent's contracts and can only NARROW them: a child's effective contracts are
  clipped to its parent's REACH (the parent's write root, its active directory read-only, plus the
  parent's effective contracts),
  then to the spawn-time narrowing the parent declared, if any.
* ``..``: a child may reach above its spawn directory only as far as its parent's reach allows.
* System paths (the hard-deny prefixes of ``kernel/fs_policy.py``) are never writable.

The resolver is pure over its ports - ``ancestors(session_id)`` (the delegation chain, nearest first),
``active_dir_of(session_id)`` (the session's current directory, or ``None`` when unknown) and
``write_root_of(session_id)`` (its write root, or ``None``: then every write needs a contract) - plus the
store. It never touches the filesystem beyond ``realpath`` (through
:func:`scigent.code_dev.interfaces.dir_key`, the one definition of a directory's identity).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final, Literal

from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
    PROTECTED_PATH,
    AccessContract,
    dir_key,
)
from scigent.permissions.state import ContractRow, NarrowRow, PermissionState

AncestorsFn = Callable[[str], Iterable[str]]
ActiveDirFn = Callable[[str], "str | None"]

MAX_CHAIN: Final = 64


class AccessError(ValueError):
    """A contract grant was refused (not the user, invalid path, system path, outside the parent's reach)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class AccessVerdict:
    """``allow`` / ``ask`` (the user must grant a contract) / ``deny``, with an ``interfaces`` code."""

    verdict: Literal["allow", "ask", "deny"]
    code: str | None = None
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


def _is_within(child_key: str, parent_key: str) -> bool:
    if not child_key or not parent_key:
        return False
    if child_key == parent_key:
        return True
    seps = ("\\", "/") if os.name == "nt" else ("/",)
    prefix = parent_key if parent_key.endswith(seps) else parent_key + os.sep
    return child_key.startswith(prefix)


def protected_prefixes() -> tuple[str, ...]:
    """The hard-deny write prefixes, as ``kernel/fs_policy.py`` defines them (one home)."""
    from scigent.kernel.fs_policy import DENY_PREFIXES

    return tuple(dir_key(p) for p in DENY_PREFIXES)


def is_system_path(path: str) -> bool:
    key = dir_key(path)
    return any(_is_within(key, p) for p in protected_prefixes())


def _contract(logical: str, write: bool, granted_at: float) -> AccessContract:
    norm = os.path.normpath(logical)
    return AccessContract(logical=norm, key=dir_key(norm), write=bool(write), granted_at=float(granted_at))


def clip(contracts: Iterable[AccessContract], reach: Iterable[AccessContract]) -> tuple[AccessContract, ...]:
    """``contracts`` narrowed to ``reach``: a contract inside a reach entry is kept (write only if both
    allow it); a contract that CONTAINS a reach entry shrinks to that entry; anything else is dropped."""
    reach = tuple(reach)
    out: dict[str, AccessContract] = {}
    for c in contracts:
        for r in reach:
            if _is_within(c.key, r.key):
                cand = AccessContract(c.logical, c.key, c.write and r.write, c.granted_at)
            elif _is_within(r.key, c.key):
                cand = AccessContract(r.logical, r.key, c.write and r.write, c.granted_at)
            else:
                continue
            prev = out.get(cand.key)
            if prev is None or (cand.write and not prev.write):
                out[cand.key] = cand
    return tuple(sorted(out.values(), key=lambda c: c.key))


class AccessResolver:
    """Effective contracts, reach and access checks for any session of a delegation tree."""

    def __init__(
        self,
        state: PermissionState,
        *,
        ancestors: AncestorsFn,
        active_dir_of: ActiveDirFn,
        write_root_of: ActiveDirFn | None = None,
    ) -> None:
        self._state = state
        self._ancestors = ancestors
        self._active_dir_of = active_dir_of
        self._write_root_of = write_root_of

    # -- lineage -----------------------------------------------------------------------------------
    def chain(self, session_id: str) -> list[str]:
        """``[session_id, parent, ..., root]`` (cycle-guarded, bounded)."""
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
            return [session_id]
        return out

    @staticmethod
    def _port_dir(port: ActiveDirFn | None, session_id: str) -> str | None:
        if port is None:
            return None
        try:
            logical = port(session_id)
        except Exception:  # noqa: BLE001 - an unreadable port grants nothing
            return None
        return logical if isinstance(logical, str) and logical else None

    def _active(self, session_id: str) -> AccessContract | None:
        """The current directory: READ reach only (``cd`` moves it; it never carries write authority)."""
        logical = self._port_dir(self._active_dir_of, session_id)
        return None if logical is None else _contract(logical, False, 0.0)

    def _write_root(self, session_id: str) -> AccessContract | None:
        """The write root: the only own pre-approved write reach besides user write contracts."""
        logical = self._port_dir(self._write_root_of, session_id)
        if logical is None or not os.path.isabs(logical):
            return None
        return _contract(logical, True, 0.0)

    # -- contracts ---------------------------------------------------------------------------------
    def own_contracts(self, session_id: str) -> tuple[AccessContract, ...]:
        return tuple(_contract(r.logical, r.write, r.granted_at) for r in self._state.contracts(session_id))

    def _effective_from_chain(self, chain: list[str]) -> tuple[AccessContract, ...]:
        # chain is nearest-first; fold from the root down.
        eff: tuple[AccessContract, ...] = ()
        parent: str | None = None
        for sid in reversed(chain):
            own = self.own_contracts(sid)
            if parent is None:
                eff = clip(own, own)  # dedupe
            else:
                reach = self._reach_of(parent, eff)
                eff = clip((*eff, *own), reach)
                narrowing = self._state.narrowing(sid)
                if narrowing is not None:
                    eff = clip(eff, (_contract(n.logical, n.write, 0.0) for n in narrowing))
            parent = sid
        return eff

    def _reach_of(self, session_id: str, effective: tuple[AccessContract, ...]) -> tuple[AccessContract, ...]:
        own = (self._write_root(session_id), self._active(session_id))
        return (*(c for c in own if c is not None), *effective)

    def effective_contracts(self, session_id: str) -> tuple[AccessContract, ...]:
        """The contracts ``session_id`` may use: its own plus its parent's, clipped to the parent's reach
        (any depth), then to its spawn-time narrowing."""
        return self._effective_from_chain(self.chain(session_id))

    def reach(self, session_id: str) -> tuple[AccessContract, ...]:
        """Write root (writable) + active directory (read-only) + effective contracts."""
        return self._reach_of(session_id, self.effective_contracts(session_id))

    def parent_reach(self, session_id: str) -> tuple[AccessContract, ...] | None:
        """The parent's reach, or ``None`` for a root session."""
        chain = self.chain(session_id)
        if len(chain) < 2:
            return None
        parent_chain = chain[1:]
        return self._reach_of(parent_chain[0], self._effective_from_chain(parent_chain))

    # -- checks ------------------------------------------------------------------------------------
    def check(self, session_id: str, path: str, *, write: bool) -> AccessVerdict:
        """May ``session_id`` read (or write) ``path``? ``ask`` means only a user contract would allow it."""
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return AccessVerdict("deny", INVALID_PATH, "invalid path")
        if not os.path.isabs(path):
            active = self._active(session_id)
            if active is None:
                return AccessVerdict("deny", INVALID_PATH, f"relative path with no active directory: {path}")
            path = os.path.join(active.logical, path)
        key = dir_key(path)
        if write and is_system_path(path):
            return AccessVerdict("deny", PROTECTED_PATH, f"system path is never writable: {path}")
        for c in self.reach(session_id):
            if _is_within(key, c.key) and (c.write or not write):
                return AccessVerdict("allow")
        parent = self.parent_reach(session_id)
        if parent is not None and not any(_is_within(key, c.key) and (c.write or not write) for c in parent):
            return AccessVerdict(
                "deny",
                OUTSIDE_PARENT_SCOPE,
                f"{'write' if write else 'read'} outside the parent's access scope: {path}",
            )
        return AccessVerdict(
            "ask",
            ACCESS_CONTRACT_REQUIRED,
            f"{'write outside the write root' if write else 'read outside the active directory'} needs a user"
            f" contract: {path}",
        )

    def may_reach(self, session_id: str, target: str) -> bool:
        """The ``..`` rule: a child may move to ``target`` only inside its parent's reach. A root is bounded
        only by the system-path rule here (its own ``cd`` policy lives with code-dev)."""
        if not isinstance(target, str) or not target.strip():
            return False
        parent = self.parent_reach(session_id)
        if parent is None:
            return True
        key = dir_key(target)
        return any(_is_within(key, c.key) for c in parent)

    # -- grants (user only) ------------------------------------------------------------------------
    def grant(self, session_id: str, path: str, *, write: bool, granted_by: str) -> AccessContract:
        """Record a user-granted contract for ``session_id`` over ``path`` and its subfolders.

        Raises :class:`AccessError` unless ``granted_by == "user"``; for an invalid or relative path; for
        a write contract over a system path; and, for a child, when ``path`` lies outside its parent's
        reach (Q2 - the user grants the parent first; children only narrow)."""
        if granted_by != "user":
            raise AccessError("NOT_USER", "only the user can grant an exclusive access contract")
        if not isinstance(path, str) or not path.strip() or not os.path.isabs(path) or "\x00" in path:
            raise AccessError(INVALID_PATH, f"a contract needs an absolute folder path, got {path!r}")
        logical = os.path.normpath(path)
        if write and is_system_path(logical):
            raise AccessError(PROTECTED_PATH, f"a system path cannot be granted for writing: {logical}")
        parent = self.parent_reach(session_id)
        if parent is not None:
            key = dir_key(logical)
            if not any(_is_within(key, c.key) and (c.write or not write) for c in parent):
                raise AccessError(OUTSIDE_PARENT_SCOPE, f"outside the parent's access scope: {logical}")
        row = ContractRow(session_id, logical, bool(write), self._state._clock())  # noqa: SLF001
        self._state.put_contract(row)
        return _contract(row.logical, row.write, row.granted_at)

    def revoke(self, session_id: str, path: str) -> bool:
        return self._state.remove_contract(session_id, os.path.normpath(path))

    def narrow_child(self, child_session_id: str, folders: Iterable[tuple[str, bool]]) -> tuple[AccessContract, ...]:
        """Spawn-time narrowing declared by the parent: the child keeps only contracts inside ``folders``.
        Narrowing can never widen (the result is still clipped to the parent's reach)."""
        rows = [
            NarrowRow(child_session_id, os.path.normpath(p), bool(w)) for p, w in folders if isinstance(p, str) and p
        ]
        self._state.set_narrowing(child_session_id, rows)
        return self.effective_contracts(child_session_id)
