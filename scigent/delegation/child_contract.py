"""The spawn-time contract a parent fixes for a delegated child (``delegate_task`` / ``delegate_parallel``)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

__all__ = ["ACCESS_MODES", "AccessMode", "ChildContract", "child_contract_schema"]

AccessMode = Literal["read", "read_write"]
ACCESS_MODES: tuple[AccessMode, ...] = ("read", "read_write")


@dataclass(frozen=True, slots=True)
class ChildContract:
    """What a delegated child may reach; ``access`` only narrows the parent's own reach, never widens it."""

    access: tuple[tuple[str, AccessMode], ...] = ()

    @classmethod
    def parse(cls, raw: Any, *, base: str | None = None) -> ChildContract:
        """The contract for a tool argument (``None`` or ``{}`` inherits everything); raises ``ValueError``."""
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

    def apply(self, child_session_id: str) -> None:
        """Record the narrowing on the child's reach (``AccessResolver.narrow_child``); empty inherits all."""
        if not self.access:
            return
        from scigent.permissions import access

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
