"""S10 (recorded): PreToolUse hook timeout / failure / concurrency semantics of CLI 2.1.337.

These pin the CLI behaviour ``FanoutGate`` relies on (see the fanout_gate module docstring):

* a callback that outlives ``HookMatcher.timeout`` fails CLOSED (the tool does not run);
* a callback that raises fails OPEN by default and CLOSED with ``on_failure="block"``;
* PreToolUse callbacks of concurrent children overlap.

If a CLI upgrade changes any of these, the gate's fail-closed argument must be re-made.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from support.mock_messages_api import MockMessagesAPI, MockRequest, agent_calls, text, tool_result_text, tool_use
from support.sdk_env import sdk_options


async def _run(
    cli: str,
    env: dict,
    work: Path,
    *,
    n: int,
    child_tool: str,
    hook: Any,
    timeout: float | None,
    on_failure: str | None,
) -> dict:
    from claude_agent_sdk import AgentDefinition, ClaudeSDKClient, HookMatcher, PermissionResultAllow, ResultMessage

    (work / "data.txt").write_text("DATA\n", encoding="utf-8")
    results: dict[int, str] = {}

    async def allow(*_a: Any) -> Any:
        return PermissionResultAllow()

    with MockMessagesAPI() as api:
        api.on(
            agent_calls([f"CHILD={k} go" for k in range(n)], subagent_type="w", run_in_background=False),
            system="HOSTMARK",
            tool_result=False,
            times=1,
        )
        api.on(text("HOST_DONE"), system="HOSTMARK")

        def worker(req: MockRequest) -> Any:
            first = req.messages[0].get("content")
            body = (
                first if isinstance(first, str) else " ".join(b.get("text", "") for b in first if isinstance(b, dict))
            )
            k = int(re.search(r"CHILD=(\d+)", body).group(1))
            if not req.has_tool_result:
                if child_tool == "Read":
                    return tool_use(("Read", {"file_path": str(work / "data.txt")}))
                return tool_use(("Write", {"file_path": str(work / f"out{k}.txt"), "content": "WROTE"}))
            results[k] = " ".join(tool_result_text(b) for b in req.tool_results)
            return text(f"CHILD_DONE {k}")

        api.on(worker, system="WORKERMARK")
        options = sdk_options(
            cli,
            work,
            {**env, "ANTHROPIC_BASE_URL": api.base_url},
            tools=["Agent", "Read", "Write"],
            permission_mode="default",
            can_use_tool=allow,
            hooks={"PreToolUse": [HookMatcher(hooks=[hook], timeout=timeout, on_failure=on_failure)]},
            max_turns=4,
            agents={
                "w": AgentDefinition(description="w", prompt="WORKERMARK child", tools=["Read", "Write"], model="haiku")
            },
        )
        async with asyncio.timeout(120):
            async with ClaudeSDKClient(options) as client:
                await client.query("go")
                async for msg in client.receive_response():
                    if isinstance(msg, ResultMessage):
                        break
    return {"results": results, "written": sorted(p.name for p in work.glob("out*.txt"))}


async def test_hook_timeout_fails_closed(claude_cli: str, cli_env: dict, work_dir: Path) -> None:
    async def slow(inp: dict, _tid: Any, _ctx: Any) -> dict:
        if inp.get("agent_id") is not None:
            await asyncio.sleep(6)
        return {}

    out = await _run(claude_cli, cli_env, work_dir, n=1, child_tool="Write", hook=slow, timeout=2, on_failure=None)
    assert out["written"] == []
    assert "did not respond before its timeout" in out["results"][0] and "not executed" in out["results"][0]


@pytest.mark.parametrize(("on_failure", "executed"), [(None, True), ("block", False)])
async def test_raising_hook_fails_open_unless_on_failure_block(
    claude_cli: str, cli_env: dict, work_dir: Path, on_failure: str | None, executed: bool
) -> None:
    async def boom(inp: dict, _tid: Any, _ctx: Any) -> dict:
        if inp.get("agent_id") is not None:
            raise RuntimeError("hook boom")
        return {}

    out = await _run(
        claude_cli, cli_env, work_dir, n=1, child_tool="Write", hook=boom, timeout=None, on_failure=on_failure
    )
    assert (out["written"] == ["out0.txt"]) is executed, out


async def test_pre_tool_use_hooks_of_concurrent_children_overlap(
    claude_cli: str, cli_env: dict, work_dir: Path
) -> None:
    state = {"now": 0, "max": 0}

    async def overlap(inp: dict, _tid: Any, _ctx: Any) -> dict:
        if inp.get("agent_id") is None:
            return {}
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        try:
            await asyncio.sleep(1.5)
        finally:
            state["now"] -= 1
        return {}

    out = await _run(claude_cli, cli_env, work_dir, n=4, child_tool="Read", hook=overlap, timeout=None, on_failure=None)
    assert len(out["results"]) == 4 and state["max"] >= 2, (state, out)
