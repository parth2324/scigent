"""Structured presentation metadata shared by agent and tool discovery."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

_REASON_CODE_RE = re.compile(r"^[a-z0-9]+(?:[_-][a-z0-9]+)*$")


class DiscoveryStatus(BaseModel):
    """One registry-owned capability-state marker with stable display grammar."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["parked", "blocked", "held"]
    label: str | None = None
    reason_code: str | None = None

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or value != value.strip():
            raise ValueError("discovery-status labels must be nonblank and trimmed")
        if len(value.splitlines()) != 1:
            raise ValueError("discovery-status labels must be single-line")
        if "·" in value:
            raise ValueError("discovery-status labels must not contain the category delimiter")
        return value

    @field_validator("reason_code")
    @classmethod
    def _validate_reason_code(cls, value: str | None) -> str | None:
        if value is not None and not _REASON_CODE_RE.fullmatch(value):
            raise ValueError("discovery-status reason codes must be lowercase slug tokens")
        return value


def _render_item(owner: Any, status: DiscoveryStatus) -> str:
    item = status.label or owner.name
    return f"{item} ({status.reason_code})" if status.reason_code else item


def render_capability_status(agent_manifests: Iterable[Any], tool_manifests: Iterable[Any]) -> str:
    """Render the deterministic, always-complete L10 capability-status clause."""

    categories: dict[str, set[str]] = {
        "parked": set(),
        "blocked": set(),
        "held": set(),
    }
    for owner in (*tuple(agent_manifests), *tuple(tool_manifests)):
        status = getattr(owner, "discovery_status", None)
        if status is not None:
            categories[status.state].add(_render_item(owner, status))

    def items(state: str) -> str:
        return ", ".join(sorted(categories[state])) or "none"

    return f"capabilities: parked personas: {items('parked')} · blocked: {items('blocked')} · held: {items('held')}"
