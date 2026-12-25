"""Shared constants and stand-ins for the host_persistent suite (imported by its conftest/tests)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MODEL = "claude-haiku-4-5"
HOST_KEY = "host-A"
SYSTEM = "HOSTMARK persistent host system prompt."


@dataclass
class Spec:
    """A minimal ToolSpec stand-in (the MCP adapter reads only these attributes)."""

    name: str
    description: str
    input_schema: dict[str, Any]
    func: Any
    max_result_size_chars: int | None = None
    volatile: bool = False
    image_result: bool = False
    data_class: str | None = None
    inject_project_context: bool = False


async def allow_all(tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
    from claude_agent_sdk import PermissionResultAllow

    return PermissionResultAllow()
