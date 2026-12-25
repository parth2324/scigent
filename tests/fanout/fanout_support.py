"""Test support for the fan-out process core (workstream B).

* :class:`CoordinatorTestGate` — a minimal coordinator-policy gate standing in for workstream C's
  ``FanoutGate`` while it is a stub: main thread may only call ``Agent`` with a released, unclaimed
  ``BRIEF``; PreToolUse(Agent) rewrites the input from the BriefBook's ``DispatchSpec`` (S2/S3b);
  subagent calls must join through the bridge. It drives the real bridge and the real BriefBook.
* :class:`SdkAgentDefinitionSpec` — ``AgentDefinitionSpec`` with ``to_sdk`` filled in (E's stub).
* :func:`make_child` — one fully resolved ``FanoutChildSpec`` the way workstream D will mint it.
* :func:`script_mock` — mock Messages API roles: coordinator (any request offering ``Agent``), the
  delegated workers (``WORKERMARK``) and the host A (everything else).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from support.mock_messages_api import MockMessagesAPI, MockRequest, Reply, text, tool_use

from scigent.delegation.agent_defs import AgentDefinitionSpec
from scigent.delegation.fanout import FanoutChildSpec
from scigent.delegation.fanout_bridge import BRIEF_TAG_RE
from scigent.delegation.fanout_gate import (
    DENY_COORDINATOR,
    DENY_UNBOUND,
    MAIN_THREAD_DENIED_TOOLS,
    ChildGateEntry,
    DispatchSpec,
)

#: Parses the coordinator row format back out of the rendered prompt (the format's home is the
#: coordinator asset; this only reads it).
ROW_RE = re.compile(r'subagent_type="([^"]+)", description="([^"]*)", prompt="BRIEF:([^"]+)"')
CHILD_RE = re.compile(r"CHILD=(b\d+)")
HOST_DELEGATE_TOOL = "mcp__hostsrv__delegate_parallel"


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


class CoordinatorTestGate:
    """Coordinator-policy stand-in for ``fanout_gate.FanoutGate`` (see module doc)."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self.bridge = session.bridge
        self.denials: list[tuple[str | None, str, str]] = []
        self.forgotten: list[str] = []

    def _record_deny(self, agent_id: str | None, tool: str, reason: str) -> dict[str, Any]:
        self.denials.append((agent_id, tool, reason))
        return _deny(reason)

    async def pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        agent_id = hook_input.get("agent_id")
        name = str(hook_input.get("tool_name") or "")
        tool_input = hook_input.get("tool_input") or {}
        if agent_id is None:
            if name != "Agent" or name in MAIN_THREAD_DENIED_TOOLS or not tool_use_id:
                return self._record_deny(None, name, DENY_COORDINATOR)
            briefs = BRIEF_TAG_RE.findall(str(tool_input.get("prompt") or ""))
            if len(briefs) != 1:
                return self._record_deny(None, name, DENY_COORDINATOR)
            ok, why = self.session.claim_dispatch(briefs[0], tool_use_id)
            if not ok:
                return self._record_deny(None, name, why)
            out = self.bridge.handle_hook(hook_input, tool_use_id)
            if out:
                return out
            spec = self.session.dispatch_spec(briefs[0])
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "updatedInput": {
                        "subagent_type": spec.subagent_type,
                        "prompt": spec.prompt,
                        "description": spec.description,
                        "run_in_background": spec.run_in_background,
                    },
                }
            }
        if name == "Agent" or name.startswith("mcp__scigent_tools__delegate_") or name in MAIN_THREAD_DENIED_TOOLS:
            return self._record_deny(agent_id, name, DENY_COORDINATOR)
        out = self.bridge.handle_hook(hook_input, tool_use_id)
        if out:
            self.denials.append((agent_id, name, DENY_UNBOUND))
        return out

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        verdict = self.bridge.check_tool_call(getattr(context, "agent_id", None), getattr(context, "tool_use_id", None))
        return PermissionResultAllow() if verdict.allow else PermissionResultDeny(message=verdict.reason)

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any:
        return None

    def on_subagent_assistant(self, message: Any) -> None:
        return None

    def forget(self, child_session_id: str) -> None:
        self.forgotten.append(child_session_id)


@dataclass(frozen=True)
class SdkAgentDefinitionSpec(AgentDefinitionSpec):
    """``to_sdk`` for tests (workstream E fills the real one)."""

    def to_sdk(self) -> Any:
        from claude_agent_sdk import AgentDefinition

        return AgentDefinition(
            description=self.description, prompt=self.prompt, tools=list(self.tools), model=self.model or "haiku"
        )


def make_child(brief: str, *, context: str = "fresh", persona: str = "data_specialist") -> FanoutChildSpec:
    definition = SdkAgentDefinitionSpec(
        name=f"scigent-worker-{brief}",
        description="scigent fan-out child",
        prompt="WORKERMARK you are a delegated scigent child.",
        tools=("Read",),
    )
    dispatch = DispatchSpec(
        brief_id=brief,
        subagent_type=definition.name,
        prompt=f"CHILD={brief} full brief: read data.txt and report what it says.",
        description=f"task {brief}",
        run_in_background=True,
    )
    entry = ChildGateEntry(
        child_session_id=f"child-{brief}",
        brief_id=brief,
        tool_gate=None,
        allowed_builtin_tools=frozenset({"Read"}),
        allowed_mcp_tools=frozenset(),
        dispatch=None,  # type: ignore[arg-type]
    )
    return FanoutChildSpec(
        child_session_id=f"child-{brief}",
        brief_id=brief,
        background_task_id=f"bg-{brief}",
        persona=persona,
        context=context,  # type: ignore[arg-type]
        definition=definition,
        dispatch=dispatch,
        gate_entry=entry,
        builtin_tools=frozenset({"Read"}),
    )


def turn_messages(req: MockRequest) -> list[dict[str, Any]]:
    """The conversation without the CLI's interleaved ``role: "system"`` entries (see
    ``MockRequest.turn_messages``)."""
    return req.turn_messages


def turn_blocks(req: MockRequest) -> list[dict[str, Any]]:
    return req.last_blocks


def turn_text(req: MockRequest) -> str:
    return "\n".join(b.get("text", "") for b in turn_blocks(req) if b.get("type") == "text")


def turn_tool_results(req: MockRequest) -> list[dict[str, Any]]:
    return [b for b in turn_blocks(req) if b.get("type") == "tool_result"]


def turn_has_tool_result(req: MockRequest) -> bool:
    return bool(turn_tool_results(req))


def _brief_of(req: MockRequest) -> str:
    m = CHILD_RE.search(req.all_text)
    return m.group(1) if m else "?"


def is_coordinator(req: MockRequest) -> bool:
    return "Agent" in req.tool_names and "WORKERMARK" not in req.system_text


def is_worker(req: MockRequest) -> bool:
    return "WORKERMARK" in req.system_text


def is_host(req: MockRequest) -> bool:
    return not is_coordinator(req) and not is_worker(req)


def script_mock(api: MockMessagesAPI, data_file: Path, *, slow: bool = False) -> None:
    def coordinator(req: MockRequest) -> Reply:
        rows: list[tuple[str, str, str]] = []
        if "BRIEF:" in turn_text(req):
            rows = ROW_RE.findall(turn_text(req))
        elif len(turn_messages(req)) == 1:
            rows = ROW_RE.findall(req.system_text)
        if rows:
            calls = [("Agent", {"subagent_type": t, "description": d, "prompt": f"BRIEF:{b}"}) for t, d, b in rows]
            return tool_use(*calls)
        return text("ACK")

    def worker(req: MockRequest) -> Reply:
        brief = _brief_of(req)
        if not turn_has_tool_result(req):
            return tool_use(("Read", {"file_path": str(data_file)}))
        if slow:
            return text(f"SLOW {brief} partial output ", chunks=80, delay=0.25)
        return text(f"RESULT {brief}: the data file says DATA-SENTINEL")

    def host(req: MockRequest) -> Reply:
        if "ping" in turn_text(req):
            return text("HOST_PONG")
        if turn_has_tool_result(req):
            return text("HOST_DONE")
        return tool_use((HOST_DELEGATE_TOOL, {"go": True}))

    api.on(coordinator, match=is_coordinator, label="coordinator")
    api.on(worker, match=is_worker, label="worker")
    api.on(host, match=is_host, label="host")
