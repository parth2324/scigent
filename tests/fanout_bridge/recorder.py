"""Record a REAL Claude Code SDK fan-out stream (CLI + mock Messages API) for bridge replay tests.

The recorder drives a coordinator ("B") with N background ``Agent`` calls, one per brief tagged
``BRIEF:<id>``, and captures — in arrival order — every raw CLI message (before
``parse_message``), every hook callback input (SubagentStart/Stop, Pre/PostToolUse) and every
``can_use_tool`` permission request, plus the recorder's own control actions (``stop_task``).
Absolute paths are rewritten to ``${CLAUDE_CONFIG_DIR}`` / ``${WORK_DIR}`` placeholders and the
session's transcripts (main JSONL + ``subagents/``) are copied next to the event log so a replay
can price children from their transcripts exactly as the live bridge does.

Regenerate the checked-in fixture (mock API only; no real model calls)::

    python tests/fanout_bridge/recorder.py tests/fanout_bridge/fixtures/fanout4

Scenario ``fanout4`` (briefs b0..b3):

* b0 — ``Write`` a file (a ``can_use_tool`` request with ``agent_id``), then answer;
* b1 — ``Read`` a data file, then answer (b0/b1 carry distinct usage for cost tests);
* b2 — streams slowly and is stopped with ``stop_task`` once started (killed/stopped path);
* b3 — ``Read``, then its second model call fails with a 400 (failed path).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # `support.*` when run as a script

from support.mock_messages_api import MockMessagesAPI, MockRequest, Reply, agent_calls, error, text, tool_use  # noqa: E402
from support.sdk_env import sdk_env, sdk_options  # noqa: E402

DEFAULT_CLI = (
    "C:/Users/parth/.vscode/extensions/anthropic.claude-code-2.1.337-win32-arm64/resources/native-binary/claude.exe"
)

BRIEFS = ("b0", "b1", "b2", "b3")
#: Per-child usage on the FINAL answer, so transcript pricing is distinguishable per child.
CHILD_USAGE: dict[str, dict[str, int]] = {
    "b0": {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 5000},
    "b1": {"input_tokens": 2000, "output_tokens": 400, "cache_creation_input_tokens": 3000},
    "b3": {"input_tokens": 300, "output_tokens": 30},
}
SLOW_BRIEF = "b2"
WRITE_BRIEF = "b0"
FAIL_BRIEF = "b3"
STOP_AFTER_S = 1.5


def _brief_of(req: MockRequest) -> str | None:
    for m in req.messages[:1]:
        blocks = m.get("content")
        body = blocks if isinstance(blocks, str) else " ".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        for b in BRIEFS:
            if f"BRIEF:{b}" in body:
                return b
    return None


def _script(api: MockMessagesAPI, data_file: Path) -> None:
    prompts = [f"BRIEF:{b} read the data file and summarize it" for b in BRIEFS]
    api.on(
        agent_calls(prompts, subagent_type="fanout_child", run_in_background=True),
        system="COORDMARK",
        tool_result=False,
        times=1,
        label="coord_dispatch",
    )
    api.on(text("COORD_WAITING"), system="COORDMARK", label="coord_text")

    def worker(req: MockRequest) -> Reply:
        brief = _brief_of(req) or "?"
        if brief == SLOW_BRIEF:
            return text(f"SLOW {brief} partial output ", chunks=60, delay=0.25)
        if not req.has_tool_result and brief == WRITE_BRIEF:
            # A non-read-only tool, so the recording also carries a can_use_tool(agent_id) request.
            return tool_use(("Write", {"file_path": str(data_file.with_name(f"{brief}.txt")), "content": brief}))
        if not req.has_tool_result:
            return tool_use(("Read", {"file_path": str(data_file)}))
        if brief == FAIL_BRIEF:
            return error(400, "invalid_request_error", "mock child failure")
        reply = text(f"RESULT {brief}: the data file says DATA-SENTINEL")
        reply.usage = dict(CHILD_USAGE.get(brief, {}))
        return reply

    api.on(worker, system="WORKERMARK", label="worker")


def _normalize(value: Any, subs: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for old, new in subs:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_normalize(v, subs) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v, subs) for k, v in value.items()}
    return value


def _path_subs(config_dir: Path, work_dir: Path) -> list[tuple[str, str]]:
    subs: list[tuple[str, str]] = []
    for path, token in ((config_dir, "${CLAUDE_CONFIG_DIR}"), (work_dir, "${WORK_DIR}")):
        for form in {str(path), str(path).replace("\\", "/"), path.as_posix()}:
            subs.append((form, token))
    # The CLI writes Windows paths with backslashes; replace longest forms first.
    return sorted(subs, key=lambda s: -len(s[0]))


async def record(out_dir: Path, *, cli_path: str = DEFAULT_CLI, timeout_s: float = 120.0) -> dict[str, Any]:
    """Run the scenario and write ``events.jsonl`` + ``meta.json`` + transcripts under ``out_dir``."""
    import tempfile

    from claude_agent_sdk import (
        AgentDefinition,
        AssistantMessage,
        ClaudeSDKClient,
        HookMatcher,
        PermissionResultAllow,
        ResultMessage,
        ToolUseBlock,
    )
    from claude_agent_sdk._internal import message_parser

    tmp = Path(tempfile.mkdtemp(prefix="fanout_rec_"))
    config_dir, work_dir = tmp / "cfg", tmp / "work"
    config_dir.mkdir()
    work_dir.mkdir()
    data_file = work_dir / "data.txt"
    data_file.write_text("DATA-SENTINEL\n", encoding="utf-8")

    events: list[dict[str, Any]] = []
    t0 = time.monotonic()

    def log(src: str, **kw: Any) -> None:
        events.append({"seq": len(events), "t": round(time.monotonic() - t0, 3), "src": src, **kw})

    real_parse = message_parser.parse_message

    def recording_parse(data: dict[str, Any]) -> Any:
        log("message", raw=json.loads(json.dumps(data, default=str)))
        return real_parse(data)

    async def hook(inp: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        log("hook", event=inp.get("hook_event_name"), input=json.loads(json.dumps(inp, default=str)), tool_use_id=tool_use_id)
        return {}

    async def can_use_tool(name: str, inp: dict[str, Any], ctx: Any) -> Any:
        log("can_use_tool", tool_name=name, input=inp, agent_id=ctx.agent_id, tool_use_id=ctx.tool_use_id)
        return PermissionResultAllow()

    hooks = {e: [HookMatcher(hooks=[hook])] for e in ("SubagentStart", "SubagentStop", "PreToolUse", "PostToolUse")}
    with MockMessagesAPI() as api:
        _script(api, data_file)
        options = sdk_options(
            cli_path,
            work_dir,
            sdk_env(api.base_url, config_dir),
            system_prompt="COORDMARK fan-out coordinator.",
            tools=["Agent", "Read", "Write"],
            permission_mode="default",
            can_use_tool=can_use_tool,
            hooks=hooks,
            max_turns=4,
            forward_subagent_text=True,
            agents={
                "fanout_child": AgentDefinition(
                    description="fan-out child", prompt="WORKERMARK you are a fan-out child.", tools=["Read", "Write"], model="haiku"
                )
            },
        )
        message_parser.parse_message = recording_parse
        terminal: set[str] = set()
        started: dict[str, str] = {}
        brief_by_call: dict[str, str] = {}
        stoppers: list[asyncio.Task[None]] = []
        sid = None
        try:
            async with asyncio.timeout(timeout_s):
                async with ClaudeSDKClient(options) as client:
                    await client.query("Dispatch the briefs.")
                    async for raw_msg in client.receive_messages():
                        sub = getattr(raw_msg, "subtype", None)
                        data = getattr(raw_msg, "data", None) or {}
                        if isinstance(raw_msg, AssistantMessage) and raw_msg.parent_tool_use_id is None:
                            for block in raw_msg.content:
                                if isinstance(block, ToolUseBlock) and block.name == "Agent":
                                    prompt = str(block.input.get("prompt") or "")
                                    brief_by_call.update({block.id: b for b in BRIEFS if f"BRIEF:{b}" in prompt})
                        if sub == "task_started":
                            started[data.get("task_id")] = data.get("tool_use_id")
                            if brief_by_call.get(data.get("tool_use_id")) == SLOW_BRIEF:

                                async def stop_later(task_id: str = data.get("task_id")) -> None:
                                    await asyncio.sleep(STOP_AFTER_S)
                                    log("action", action="stop_task", task_id=task_id)
                                    await client.stop_task(task_id)

                                stoppers.append(asyncio.get_running_loop().create_task(stop_later()))
                        if sub in ("task_notification",) or (
                            sub == "task_updated" and (data.get("patch") or {}).get("status") in ("completed", "failed", "killed")
                        ):
                            terminal.add(data.get("task_id"))
                        if isinstance(raw_msg, ResultMessage):
                            sid = raw_msg.session_id
                            if len(terminal) >= len(BRIEFS):
                                break
        finally:
            message_parser.parse_message = real_parse

    subs = _path_subs(config_dir, work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "events.jsonl").open("w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(_normalize(e, subs)) + "\n")
    # Copy this session's transcripts, keeping their path under the config dir.
    copied = []
    if sid:
        for src in config_dir.glob(f"projects/*/{sid}*"):
            rel = src.relative_to(config_dir)
            dst = out_dir / "cfg" / rel
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            copied.append(str(rel))
        for path in (out_dir / "cfg").rglob("*.json*"):
            body = path.read_text(encoding="utf-8")
            for old, new in subs:
                body = body.replace(json.dumps(old)[1:-1], new).replace(old, new)
            path.write_text(body, encoding="utf-8")
    meta = {
        "scenario": "fanout4",
        "cli": "2.1.337",
        "coordinator_session_id": sid,
        "briefs": list(BRIEFS),
        "child_usage": CHILD_USAGE,
        "slow_brief": SLOW_BRIEF,
        "fail_brief": FAIL_BRIEF,
        "started": started,
        "terminal_task_ids": sorted(terminal),
        "transcripts": copied,
        "n_events": len(events),
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    shutil.rmtree(tmp, ignore_errors=True)
    return meta


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "fixtures" / "fanout4"
    print(json.dumps(asyncio.run(record(target)), indent=2))
