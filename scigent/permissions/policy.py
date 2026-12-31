"""Tool category x autonomy mode -> ``allow`` / ``ask`` / ``deny`` (throttling plan D.2 step 2).

The table only applies to a call the governance gate already allowed (a gate deny is final), so
``allow`` here means "no objection". ``ask`` is the only way a call reaches the broker: the gate's
verdict carries it as ``GateDecision.ask`` (review G5: ``ask`` only on ``GateDecision``).

An UNCONFIGURED mode (``None``: nothing chosen on the session's chain, nor a default) keeps today's
behaviour - every category allows - except a model question (``AskUserQuestion``), which is by nature
an ask. Step-by-step (0) allows no children at all (decision Q5).

Workspace tools (``scigent.workspace.interfaces``) and the code-graph tools (``scigent.code_dev.interfaces``;
owner decisions Q1/Q5) map onto their own rows: ``workspace_read`` (buffered and graph reads) allows in every
mode; ``code_write`` (buffered edits) allows in every mode because a write inside the session's reach is
pre-approved (Q1) - the boundary is ``workspace.authority`` and the mode-0 per-turn caps are the step budget,
both of which raise ``access_outside`` / ``code_write`` asks themselves; ``access_outside`` is a user-only
ask (exclusive access contracts); the workspace shell is ``shell`` (read-only commands classify as ``read``,
:func:`scigent.kernel.command_policy.is_read_only_command`).
"""

from __future__ import annotations

from typing import Any, Final, Literal, TypeAlias

from scigent.code_dev import interfaces as _code_dev
from scigent.kernel.command_policy import is_read_only_command
from scigent.workspace import interfaces as _workspace

Category: TypeAlias = Literal[
    "read",
    "shell",
    "network",
    "spawn",
    "question",
    "other",
    "workspace_read",
    "code_write",
    "access_outside",
]
Verdict: TypeAlias = Literal["allow", "ask", "deny"]

MCP_PREFIX: Final = "mcp__scigent_tools__"

_READ: Final = frozenset({"TodoWrite", "ToolSearch"})
_NETWORK: Final = frozenset({"WebFetch", "WebSearch", "web_search"})
_SPAWN: Final = frozenset({"Agent", "Task", "delegate_task", "delegate_parallel", "resume_delegation"})
_QUESTION: Final = frozenset({"AskUserQuestion"})
_CODE_READ: Final = _workspace.READ_TOOLS | _code_dev.GRAPH_READ_TOOLS
_CODE_WRITE: Final = _workspace.WRITE_TOOLS | {_code_dev.CODE_REFACTOR}

#: ``TABLE[category]`` = the verdict for modes 0, 1, 2, 3.
TABLE: Final[dict[str, tuple[Verdict, Verdict, Verdict, Verdict]]] = {
    "read": ("allow", "allow", "allow", "allow"),
    "shell": ("ask", "ask", "allow", "allow"),
    "network": ("ask", "ask", "allow", "allow"),
    "spawn": ("deny", "ask", "allow", "allow"),
    "question": ("ask", "ask", "ask", "ask"),
    "other": ("allow", "allow", "allow", "allow"),
    "workspace_read": ("allow", "allow", "allow", "allow"),
    "code_write": ("allow", "allow", "allow", "allow"),
    "access_outside": ("ask", "ask", "ask", "ask"),
}


def _base(tool_name: str) -> str:
    name = str(tool_name or "")
    return name[len(MCP_PREFIX) :] if name.startswith(MCP_PREFIX) else name


def classify(tool_name: str, args: dict[str, Any] | None = None) -> Category:
    """The policy category of one tool call."""
    name = _base(tool_name)
    if name in _READ:
        return "read"
    if name in _QUESTION:
        return "question"
    if name in _SPAWN:
        return "spawn"
    if name in _NETWORK:
        return "network"
    if name in _CODE_READ:
        return "workspace_read"
    if name in _CODE_WRITE:
        return "code_write"
    if name in _workspace.SHELL_TOOLS:
        command = (args or {}).get("command")
        return "read" if isinstance(command, str) and is_read_only_command(command) else "shell"
    return "other"


def verdict_for(category: str, mode: int | None) -> Verdict:
    """The table cell; an unconfigured mode allows everything except a question."""
    if mode is None:
        return "ask" if category == "question" else "allow"
    row = TABLE.get(category, TABLE["other"])
    if isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 3:
        return row[0]  # an invalid mode is treated as the most restrictive
    return row[mode]


def mode_verdict(tool_name: str, args: dict[str, Any] | None, mode: int | None) -> Verdict:
    return verdict_for(classify(tool_name, args), mode)
