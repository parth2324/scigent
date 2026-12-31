"""The spawn-time contract a parent fixes for a delegated child (``delegate_task`` / ``delegate_parallel``)."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from scigent.workspace.active_dir import ActiveDir

__all__ = ["ACCESS_MODES", "AccessMode", "ChildContract", "ChildContractError", "child_contract_schema"]

logger = logging.getLogger(__name__)

AccessMode = Literal["read", "read_write"]
ACCESS_MODES: tuple[AccessMode, ...] = ("read", "read_write")

#: Model-facing wording for the delegation tools' ``active_dir`` / ``contract`` refusals: its one home.
_HINTS: dict[str, str] = {
    "invalid_contract": (
        'contract must be {access: [{path, access: "read" | "read_write"}]}; relative paths need an '
        "active directory."
    ),
    "OUTSIDE_PARENT_SCOPE": (
        "a child starts in your current directory or below it, or inside a folder you already hold "
        "access to; pick a directory there."
    ),
    "INVALID_PATH": "active_dir must name an existing directory, relative to your current directory or absolute.",
}


class ChildContractError(ValueError):
    """A brief's ``active_dir`` or ``contract`` the parent may not give; :meth:`refusal` is the tool payload."""

    def __init__(self, code: str, **detail: Any) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail

    def refusal(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, **self.detail, "hint": _HINTS[self.code]}


def _parent_dir(parent_session_id: str) -> ActiveDir | None:
    """The parent's active directory: its row's (the access resolver's port), else the one bound for this call."""
    from scigent.workspace import access
    from scigent.workspace.active_dir import make_active_dir
    from scigent.workspace.context import active_dir_or_none

    logical = None
    if parent_session_id:
        try:
            logical = access.resolver().active_dir(parent_session_id)
        except Exception:  # noqa: BLE001 - an unreadable row has no directory
            logger.warning("delegation: active directory lookup failed for %s", parent_session_id, exc_info=True)
    if logical is None:
        return active_dir_or_none()
    try:
        return make_active_dir(logical)
    except ValueError:
        return active_dir_or_none()


def _parent_reaches(parent_session_id: str, logical: str) -> bool:
    """Whether the parent's own reach (scratchpad, active directory, access contracts) covers ``logical``."""
    from scigent.workspace import access

    try:
        return access.resolver().may_read(parent_session_id, logical)
    except Exception:  # noqa: BLE001 - an unreadable reach grants nothing
        logger.warning("delegation: reach lookup failed for %s", parent_session_id, exc_info=True)
        return False


def _child_dir(parent_session_id: str, requested: Any) -> ActiveDir | None:
    """The parent's directory by default, or ``requested`` (relative to it, or absolute) when it is a descendant
    or inside the parent's reach (Q2); raises :class:`ChildContractError`."""
    from scigent.workspace.active_dir import ActiveDir, make_active_dir, resolve_path, validate_child_dir
    from scigent.workspace.errors import INVALID_PATH, OUTSIDE_PARENT_SCOPE

    parent_dir = _parent_dir(parent_session_id)
    raw = requested.strip() if isinstance(requested, str) else requested
    if raw is not None and not isinstance(raw, (str, os.PathLike)):
        raise ChildContractError(INVALID_PATH, reason="not_a_string")
    if not raw:
        return parent_dir
    out = None
    if parent_dir is not None:
        out = validate_child_dir(parent_dir, raw)
        if isinstance(out, ActiveDir):
            return out
        res = resolve_path(parent_dir, raw)
        cand = res.as_active_dir() if out.code == OUTSIDE_PARENT_SCOPE and res.ok else None
    else:
        try:
            cand = make_active_dir(raw)
        except ValueError:
            raise ChildContractError(INVALID_PATH, reason="not_absolute", path=str(raw)) from None
    if cand is not None and _parent_reaches(parent_session_id, cand.logical):
        if os.path.isdir(cand.real):
            return cand
        raise ChildContractError(INVALID_PATH, reason="not_a_directory", path=cand.logical)
    if out is None:
        raise ChildContractError(OUTSIDE_PARENT_SCOPE, path=cand.logical if cand is not None else str(raw))
    detail = {k: v for k, v in dict(out.detail).items() if k in {"reason", "path", "parent"}}
    raise ChildContractError(out.code if out.code in _HINTS else INVALID_PATH, **detail)


@dataclass(frozen=True, slots=True)
class ChildContract:
    """A child's fixed active directory and its reach; ``access`` only narrows the parent's, never widens it."""

    active_dir: ActiveDir | None = None
    access: tuple[tuple[str, AccessMode], ...] = ()

    @classmethod
    def parse(cls, raw: Any, *, base: str | None = None) -> ChildContract:
        """The access narrowing of a ``contract`` argument (``None`` or ``{}`` inherits everything); raises ``ValueError``."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping) or set(raw) - {"access"}:
            raise ValueError("contract must be an object with an `access` list")
        items = raw.get("access") or []
        if not isinstance(items, list):
            raise ValueError("contract.access must be a list")
        access: list[tuple[str, AccessMode]] = []
        for item in items:
            path = item.get("path") if isinstance(item, Mapping) else None
            mode = item.get("access") if isinstance(item, Mapping) else None
            if not isinstance(path, str) or not path.strip() or "\x00" in path or mode not in ACCESS_MODES:
                raise ValueError("each contract.access entry needs a path and access 'read' or 'read_write'")
            if not os.path.isabs(path):
                if base is None:
                    raise ValueError(f"relative contract path without an active directory: {path}")
                path = os.path.join(base, path)
            access.append((os.path.normpath(path), mode))
        return cls(access=tuple(access))

    @classmethod
    def for_child(cls, parent_session_id: str, *, active_dir: Any = None, contract: Any = None) -> ChildContract | None:
        """The contract for one brief's ``active_dir`` and ``contract`` arguments, ``None`` when it fixes nothing;
        raises :class:`ChildContractError`."""
        child_dir = _child_dir(parent_session_id, active_dir)
        try:
            parsed = cls.parse(contract, base=child_dir.logical if child_dir is not None else None)
        except ValueError as exc:
            raise ChildContractError("invalid_contract", reason=str(exc)) from None
        if child_dir is None and not parsed.access:
            return None
        return cls(active_dir=child_dir, access=parsed.access)

    def bind(self, db: Any, child_session_id: str) -> None:
        """Fix the minted child's directory and narrowing before it runs; raises when either cannot be stored."""
        if self.active_dir is not None:
            set_dir = getattr(db, "set_session_active_dir", None)
            if callable(set_dir):
                set_dir(child_session_id, self.active_dir.logical)
            else:
                logger.debug("state DB has no active-dir column; child %s keeps its in-process binding", child_session_id)
        if self.access:
            from scigent.workspace import access

            access.resolver().narrow_child(child_session_id, [(p, mode == "read_write") for p, mode in self.access])


def child_contract_schema() -> dict[str, Any]:
    """The advertised ``contract`` argument schema."""
    entry = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "access": {"type": "string", "enum": list(ACCESS_MODES)}},
        "required": ["path", "access"],
    }
    return {
        "type": "object",
        "properties": {"access": {"type": "array", "items": entry}},
        "additionalProperties": False,
    }
