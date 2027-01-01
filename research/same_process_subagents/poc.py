"""One Claude Code process whose parent model runs subagents that the host watches, gates and relays to."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    get_subagent_messages,
    list_subagents,
    tool,
)

HERE = Path(__file__).resolve().parent
WORK = HERE / "work"
LOG = WORK / "events.jsonl"

FACTS = {
    "mitochondria": "Mitochondria make most of the cell's ATP.",
    "ribosome": "Ribosomes translate mRNA into protein.",
    "lysosome": "Lysosomes break down waste with acidic enzymes.",
    "golgi apparatus": "The Golgi apparatus packages and ships proteins.",
}

LOOKUP = "mcp__poc__lookup_fact"
WRITE = "mcp__poc__write_note"
MAIN = "parent"
GRANTS: dict[str, set[str]] = {
    MAIN: {"Agent", "SendMessage"},
    "researcher": {LOOKUP},
    "writer": {WRITE},
}

TASK = (
    "Dispatch the researcher subagent in the background to look up mitochondria, ribosome and lysosome. "
    "While it runs, dispatch the writer subagent in the foreground to save a note titled 'Cell organelles' "
    "saying a summary will follow. Then end your turn without waiting for the researcher."
)
RELAY = (
    "The user asks: tell the researcher that is still running to also look up 'golgi apparatus'. "
    "Use SendMessage to pass that on, then end your turn."
)


@tool("lookup_fact", "Look up a short fact about one topic.", {"topic": str})
async def lookup_fact(args: dict[str, Any]) -> dict[str, Any]:
    """Return the stored fact for a topic after a delay that keeps the researcher running."""
    await asyncio.sleep(10)
    topic = str(args["topic"]).strip().lower()
    return {"content": [{"type": "text", "text": FACTS.get(topic, f"No fact stored for {topic}.")}]}


@tool("write_note", "Save a note and return its path.", {"title": str, "text": str})
async def write_note(args: dict[str, Any]) -> dict[str, Any]:
    """Write the note under work/notes and return its path."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(args["title"]).lower()).strip("-") or "note"
    path = WORK / "notes" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"# {args['title']}\n\n{args['text']}\n".encode())
    return {"content": [{"type": "text", "text": str(path)}]}


AGENTS = {
    "researcher": AgentDefinition(
        description="Looks up facts with lookup_fact and reports them.",
        prompt="You research. Call lookup_fact once per topic you are given, one at a time, then reply with the facts.",
        tools=[LOOKUP],
        model="haiku",
    ),
    "writer": AgentDefinition(
        description="Saves notes with write_note.",
        prompt=(
            "You write notes. First try lookup_fact once on the note's topic. "
            "Then save exactly one note with write_note and reply with its path."
        ),
        tools=[LOOKUP, WRITE],
        model="haiku",
    ),
}


class Host:
    """The host side of the parent process: it labels, gates and records everything the process does."""

    def __init__(self) -> None:
        self.children: dict[str, str] = {}
        self.running: set[str] = set()
        self.finished: set[str] = set()
        self.session_id = ""

    def emit(self, who: str, kind: str, detail: str = "", **data: Any) -> None:
        """Print one event and append it to the event log."""
        line = detail if len(detail) <= 160 else detail[:157] + "..."
        print(f"{time.strftime('%H:%M:%S')}  [{who}] {kind}  {line}".rstrip())
        with LOG.open("ab") as fh:
            record = {"t": time.time(), "who": who, "kind": kind, "detail": detail, **data}
            fh.write((json.dumps(record) + "\n").encode())

    def who(self, parent_tool_use_id: str | None) -> str:
        """Name the thread a message belongs to."""
        if parent_tool_use_id is None:
            return MAIN
        return self.children.get(parent_tool_use_id, f"child:{parent_tool_use_id[-6:]}")

    async def gate(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        """Allow a call only when the calling thread's grant includes the tool."""
        caller = hook_input.get("agent_type") or MAIN
        name = hook_input["tool_name"]
        allowed = name in GRANTS.get(caller, set())
        self.emit(caller, "gate", f"{'allow' if allowed else 'DENY'} {name}", tool=name, allowed=allowed)
        decision = "allow" if allowed else "deny"
        reason = "granted" if allowed else f"{name} is not granted to {caller}"
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        }

    async def on_start(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        """Record a subagent starting."""
        self.running.add(hook_input["agent_id"])
        self.emit(hook_input["agent_type"], "started", f"agent_id={hook_input['agent_id']}")
        return {}

    async def on_stop(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        """Record a subagent stopping."""
        self.finished.add(hook_input["agent_id"])
        self.emit(hook_input["agent_type"], "stopped", hook_input.get("last_assistant_message") or "")
        return {}

    def handle(self, message: Any) -> None:
        """Route one streamed message to the thread it belongs to."""
        if isinstance(message, AssistantMessage):
            who = self.who(message.parent_tool_use_id)
            for block in message.content:
                if isinstance(block, TextBlock) and block.text.strip():
                    self.emit(who, "says", block.text.strip())
                elif isinstance(block, ThinkingBlock) and block.thinking.strip():
                    self.emit(who, "thinks", block.thinking.strip())
                elif isinstance(block, ToolUseBlock):
                    if block.name == "Agent":
                        self.children[block.id] = str(block.input.get("subagent_type", "child"))
                    self.emit(who, "calls", f"{block.name} {json.dumps(block.input)}")
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            who = self.who(message.parent_tool_use_id)
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    text = block.content if isinstance(block.content, str) else json.dumps(block.content)
                    self.emit(who, "result", text)
        elif isinstance(message, TaskStartedMessage):
            self.emit(MAIN, "task started", f"{message.task_id} {message.description}")
        elif isinstance(message, TaskNotificationMessage):
            self.emit(MAIN, "task done", f"{message.task_id} {message.status}: {message.summary or ''}")
        elif isinstance(message, ResultMessage):
            self.session_id = message.session_id
            self.emit(MAIN, "turn end", f"{message.num_turns} turns, ${message.total_cost_usd or 0:.4f}")


async def read_until(client: ClaudeSDKClient, host: Host, done: Any, timeout_s: float) -> None:
    """Handle streamed messages until ``done(message)`` is true or the timeout passes."""

    async def loop() -> None:
        async for message in client.receive_messages():
            host.handle(message)
            if done(message):
                return

    await asyncio.wait_for(loop(), timeout_s)


def quiet_env() -> dict[str, str]:
    """Blank inherited Claude Code session variables so the child CLI starts as its own session."""
    keep = {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH"}
    env = {k: "" for k in os.environ if k.upper().startswith(("CLAUDE", "MCP_")) and k.upper() not in keep}
    env.update({k: "" for k in ("ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR") if k in os.environ})
    return env


async def main() -> None:
    """Run the dispatch, the relay and the wrap-up, then read the subagent transcripts back from disk."""
    WORK.mkdir(parents=True, exist_ok=True)
    LOG.write_bytes(b"")
    host = Host()
    options = ClaudeAgentOptions(
        system_prompt="You coordinate subagents. Never do their work yourself; dispatch them and report.",
        tools=["Agent", "SendMessage"],
        agents=AGENTS,
        mcp_servers={"poc": create_sdk_mcp_server("poc", tools=[lookup_fact, write_note])},
        hooks={
            "PreToolUse": [HookMatcher(hooks=[host.gate])],
            "SubagentStart": [HookMatcher(hooks=[host.on_start])],
            "SubagentStop": [HookMatcher(hooks=[host.on_stop])],
        },
        setting_sources=[],
        forward_subagent_text=True,
        model="sonnet",
        cwd=str(WORK),
        env=quiet_env(),
        max_turns=20,
    )
    async with ClaudeSDKClient(options) as client:
        print("=== 1. dispatch ===")
        await client.query(TASK)
        await read_until(client, host, lambda m: isinstance(m, ResultMessage), 300)
        print(f"=== 2. relay (running children: {sorted(host.running - host.finished)}) ===")
        await client.query(RELAY)
        await read_until(client, host, lambda m: isinstance(m, ResultMessage), 300)
        print("=== 3. wait for the background children and the parent's wrap-up ===")
        await read_until(
            client,
            host,
            lambda m: isinstance(m, ResultMessage) and host.running <= host.finished,
            600,
        )
    print("=== 4. subagent transcripts on disk ===")
    for agent_id in list_subagents(host.session_id, directory=str(WORK)):
        messages = get_subagent_messages(host.session_id, agent_id, directory=str(WORK))
        print(f"agent-{agent_id}.jsonl: {len(messages)} messages")
    print(f"event log: {LOG}")


if __name__ == "__main__":
    asyncio.run(main())
