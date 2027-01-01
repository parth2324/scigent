# Same-process subagents: proof of concept

`poc.py` runs one Claude Code process (the parent) that dispatches two subagents inside that
same process. The host program (standing in for SCIGENT) watches every thread, gates every tool
call, and relays a user message to a running child through the parent.

Run it from the repo root with a local `claude login`:

```
.venv/Scripts/python.exe research/same_process_subagents/poc.py
```

It writes `work/events.jsonl` (every event, tagged by thread) and `work/notes/`.

## What it demonstrates

| Question | Mechanism | Seen in the run |
|---|---|---|
| Can the host see inside a child? | `forward_subagent_text=True`: every child message streams with `parent_tool_use_id`, the id of the `Agent` call that spawned it | Each line is labelled `[parent]`, `[researcher]` or `[writer]`; thinking, text, tool calls and results per child |
| Does the host know when children start and stop? | `SubagentStart` / `SubagentStop` hooks plus `TaskStarted` / `TaskNotification` messages | `started` / `stopped` / `task done` lines with the agent id |
| Who controls a child's tools? | 1. `AgentDefinition.tools` decides what the child is offered. 2. The `PreToolUse` hook gets `agent_type` / `agent_id` and has the final say | The writer's definition offers `lookup_fact`, but its grant does not include it: `DENY`, and the child carries on without it |
| Can the parent only delegate? | `tools=["Agent", "SendMessage"]` on the parent | The parent does no work itself |
| Can the user reach a running child? | Through the parent: the user asks the parent, the parent calls `SendMessage(to=<agent_id>)`; the CLI queues it for the child's next tool round | The researcher was given three topics, received "also golgi apparatus" mid-run, and looked up all four |
| Is there a transcript per child? | `list_subagents` / `get_subagent_messages` read `subagents/agent-<id>.jsonl` next to the parent's session | One transcript file per child |

## Findings

- A background child's final text reaches the parent as a task notification, and the parent runs
  a turn of its own to handle it. The host must keep reading the stream between user turns.
- `SendMessage` is delivered at the child's next tool round. A child that is mid-generation with no
  further tool calls only sees it when it finishes (the CLI says it resumes the child then).
- A denied tool call comes back to the child as a hook error, and the child adapts. The gate works
  on the actual call, so it also catches a tool the definition offers by mistake.
- Definitions are fixed when the process starts. A per-call tool set can only narrow a definition
  through the gate, not widen it.
