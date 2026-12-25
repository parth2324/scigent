"""The gate wired into a real coordinator CLI (2.1.337) against the mock Messages API.

One coordinator ("B") with the gate as its PreToolUse authority, ``can_use_tool`` second layer and
the in-process scigent server's ``dispatch_resolver``. Two children each make one call of every
class — an auto-allowed builtin (Read), a mutating builtin (Write), a scigent MCP call — plus a
read-only Bash the cheap layers must refuse (it never reaches ``can_use_tool``, S1c) and an
out-of-scope builtin. The coordinator first tries non-``Agent`` tools, which must be denied.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fanout_bridge.bridge_support import FakeStore
from fanout_gate.gate_support import CHILD_MARK, FakeBriefBook
from support.mock_messages_api import MockMessagesAPI, MockRequest, Reply, agent_calls, text, tool_result_text, tool_use
from support.sdk_env import sdk_options

from scigent.bio_tools.dispatch_binding import DispatchContext
from scigent.bio_tools.mcp_server import build_bio_mcp_server
from scigent.delegation.fanout_bridge import FanoutBridge
from scigent.delegation.fanout_gate import (
    DENY_COORDINATOR,
    DENY_OUT_OF_SCOPE,
    ChildGateEntry,
    DispatchSpec,
    FanoutGate,
    session_tools_for_children,
)
from scigent.kernel.gates import ToolGate
from scigent.kernel.session_context import get_active_session_id

BRIEFS = ("b0", "b1")
SCOPE = {"b0": frozenset({"Read", "Write", "Bash"}), "b1": frozenset({"Read", "Write", "Bash", "Glob"})}
BRIEF_RE = re.compile(r"FULL BRIEF for (b\d)")


def _brief_of(req: MockRequest) -> str | None:
    for m in req.messages[:1]:
        c = m.get("content")
        body = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict))
        hit = BRIEF_RE.search(body)
        if hit:
            return hit.group(1)
    return None


async def test_child_calls_of_every_class_are_gated_and_attributed(
    claude_cli: str, cli_env: dict, work_dir: Path
) -> None:
    data = work_dir / "data.txt"
    data.write_text("DATA-SENTINEL\n", encoding="utf-8")
    store = FakeStore()
    bridge = FanoutBridge(fanout_id="fo-live", parent_session_id="host", store=store, publish=lambda e: True)
    book = FakeBriefBook()
    audits: list[dict[str, Any]] = []
    entries: dict[str, ChildGateEntry] = {}
    probe_runs: list[dict[str, str]] = []
    child_results: dict[str, dict[str, str]] = {}
    coord_results: list[str] = []

    for b in BRIEFS:
        sid = f"child-{b}"
        store.mint(sid)
        bridge.register_child(child_session_id=sid, brief_id=b, persona="data_specialist")
        book.specs[b] = DispatchSpec(b, "fanout_child", f"FULL BRIEF for {b}: use your tools.", f"task {b}", False)
        ctx = contextvars.copy_context()
        ctx.run(CHILD_MARK.set, sid)
        entries[sid] = ChildGateEntry(
            child_session_id=sid,
            brief_id=b,
            tool_gate=ToolGate(consequential={"probe"}, audit=lambda _s=sid, **kw: audits.append({"child": _s, **kw})),
            allowed_builtin_tools=SCOPE["b0"],  # Glob is in the CLI's offer but outside every child's scope
            allowed_mcp_tools=frozenset({"probe"}),
            dispatch=DispatchContext(sid, "data_specialist", None, frozenset({"probe"}), None, [], ctx=ctx),
        )
    gate = FanoutGate(
        bridge=bridge,
        briefs=book,
        child_entry=entries.get,
        main_thread_policy="coordinator",
        host_only_tools=frozenset(),
    )

    def probe(**kw: Any) -> dict[str, Any]:
        run = {"arg": str(kw.get("child")), "sid": get_active_session_id(), "mark": CHILD_MARK.get()}
        probe_runs.append(run)
        return {"ok": True, **run}

    server = build_bio_mcp_server(
        [
            SimpleNamespace(
                name="probe",
                description="probe",
                input_schema={"type": "object", "properties": {"child": {"type": "string"}}},
                func=probe,
                max_result_size_chars=None,
                volatile=True,
            )
        ],
        dispatch_resolver=gate.dispatch_resolver,
    )

    async def bridge_hook(inp: dict[str, Any], tid: str | None, _ctx: Any) -> dict[str, Any]:
        return bridge.handle_hook(inp, tid)

    from claude_agent_sdk import AgentDefinition, AssistantMessage, ClaudeSDKClient, HookMatcher, ResultMessage

    hooks = {
        **gate.hook_matchers(),
        **{e: [HookMatcher(hooks=[bridge_hook])] for e in ("PostToolUse", "SubagentStart", "SubagentStop")},
    }
    with MockMessagesAPI() as api:
        api.on(
            tool_use(("Read", {"file_path": str(data)}), ("Bash", {"command": "echo hi > x.txt"})),
            system="COORDMARK",
            tool_result=False,
            times=1,
        )

        def coordinator(req: MockRequest) -> Reply:
            if any(
                "BRIEF:" in str(b.get("input"))
                for m in req.messages
                for b in (m.get("content") or [])
                if isinstance(b, dict)
            ):
                return text("COORD_DONE")
            coord_results.extend(tool_result_text(b) for b in req.tool_results)
            return agent_calls([f"BRIEF:{b}" for b in BRIEFS], subagent_type="general-purpose")

        api.on(coordinator, system="COORDMARK")

        def worker(req: MockRequest) -> Reply:
            b = _brief_of(req) or "?"
            if not req.has_tool_result:
                return tool_use(
                    ("Read", {"file_path": str(data)}),
                    ("Write", {"file_path": str(work_dir / f"out_{b}.txt"), "content": b}),
                    ("mcp__scigent_tools__probe", {"child": b}),
                    ("Bash", {"command": "ls /dbfs"}),
                    ("Glob", {"pattern": "*.txt"}),
                )
            names = {
                blk.get("id"): blk.get("name")
                for m in req.messages
                if m.get("role") == "assistant" and isinstance(m.get("content"), list)
                for blk in m["content"]
                if isinstance(blk, dict) and blk.get("type") == "tool_use"
            }
            child_results[b] = {names.get(x.get("tool_use_id")): tool_result_text(x) for x in req.tool_results}
            return text(f"RESULT {b}")

        api.on(worker, system="WORKERMARK")
        options = sdk_options(
            claude_cli,
            work_dir,
            {**cli_env, "ANTHROPIC_BASE_URL": api.base_url},
            system_prompt="COORDMARK fan-out coordinator.",
            tools=session_tools_for_children({b: SCOPE[b] for b in BRIEFS}),
            permission_mode="default",
            can_use_tool=gate.can_use_tool,
            hooks=hooks,
            mcp_servers={"scigent_tools": server},
            forward_subagent_text=True,
            max_turns=4,
            agents={
                "fanout_child": AgentDefinition(
                    description="fan-out child",
                    prompt="WORKERMARK you are a fan-out child.",
                    tools=["Read", "Write", "Bash", "Glob", "mcp__scigent_tools__probe"],
                    model="haiku",
                )
            },
        )
        async with asyncio.timeout(150):
            async with ClaudeSDKClient(options) as client:
                await client.query("Dispatch the briefs.")
                async for msg in client.receive_response():
                    bridge.handle_message(msg)
                    if isinstance(msg, AssistantMessage) and msg.parent_tool_use_id:
                        gate.on_subagent_assistant(msg)
                    if isinstance(msg, ResultMessage):
                        break

    # Coordinator: both non-Agent calls were denied by the allowlist (and nothing ran).
    assert len(coord_results) == 2 and all(DENY_COORDINATOR in r for r in coord_results), coord_results
    assert not (work_dir / "x.txt").exists()
    # Dispatch: the rewrite named the registered agent (the model asked for general-purpose).
    assert {c.brief_id: c.agent_type for c in bridge.children()} == {"b0": "fanout_child", "b1": "fanout_child"}
    assert bridge.join_errors == []
    for b in BRIEFS:
        sid = f"child-{b}"
        r = child_results[b]
        assert "DATA-SENTINEL" in r["Read"], r  # auto-allowed builtin: allowed by PreToolUse alone
        assert (work_dir / f"out_{b}.txt").read_text() == b  # mutating builtin: PreToolUse + can_use_tool
        assert sid in r["mcp__scigent_tools__probe"] and f'"mark": "{sid}"' in r["mcp__scigent_tools__probe"], (
            r
        )  # MCP: bound to THIS child via _meta toolUseId
        assert "FILESYSTEM SCOPE REFUSED" in r["Bash"], r  # read-only Bash: refused by PreToolUse cheap layers
        assert DENY_OUT_OF_SCOPE in r["Glob"], r  # outside the child's scope
        # Second layer: exactly the non-auto-allowed calls reached the child's full ToolGate.decide.
        assert sorted(a["tool_name"] for a in audits if a["child"] == sid) == ["Write", "probe"]
        assert len(entries[sid].dispatch.tool_events) == 1  # the MCP event landed in the child's buffer
    assert sorted((p["arg"], p["sid"], p["mark"]) for p in probe_runs) == [
        ("b0", "child-b0", "child-b0"),
        ("b1", "child-b1", "child-b1"),
    ]
