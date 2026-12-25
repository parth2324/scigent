"""B + C join on the real CLI: process B gated by workstream C's real ``FanoutGate`` (the default
``FanoutSession._default_gate``), not the stand-in.

Every child has its own ``kernel.gates.ToolGate`` and ``DispatchContext``; B serves one scigent MCP
tool (``probe``) from its ``scigent_tools`` server through ``dispatch_resolver`` (S1: ``_meta``
toolUseId → PreToolUse T → agent_id → child). The coordinator first tries a non-``Agent`` tool, which
the coordinator policy must deny (S1c), then dispatches every brief by tag; the gate rewrites each
``Agent`` call to the full brief with an explicit ``run_in_background`` (S3b).
"""

from __future__ import annotations

import contextvars
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fanout.fanout_support import (
    CHILD_RE,
    HOST_DELEGATE_TOOL,
    ROW_RE,
    SdkAgentDefinitionSpec,
    turn_has_tool_result,
    turn_messages,
    turn_text,
    turn_tool_results,
)
from fanout.test_fanout_e2e_cli import Harness, _claude_children
from support.mock_messages_api import MockRequest, Reply, text, tool_result_text, tool_use

from scigent.bio_tools.dispatch_binding import DispatchContext
from scigent.delegation.fanout import FanoutChildSpec
from scigent.delegation.fanout_gate import DENY_COORDINATOR, ChildGateEntry, DispatchSpec
from scigent.kernel.gates import ToolGate
from scigent.kernel.session_context import get_active_session_id

PROBE = "mcp__scigent_tools__probe"
CHILD_MARK: contextvars.ContextVar[str] = contextvars.ContextVar("fanout_real_gate_child_mark", default="")


def _probe_spec(runs: list[dict[str, str]]) -> Any:
    def probe(**kw: Any) -> dict[str, Any]:
        run = {"arg": str(kw.get("child")), "sid": get_active_session_id() or "", "mark": CHILD_MARK.get()}
        runs.append(run)
        return {"ok": True, **run}

    return SimpleNamespace(
        name="probe",
        description="probe",
        input_schema={"type": "object", "properties": {"child": {"type": "string"}}},
        func=probe,
        max_result_size_chars=None,
        volatile=True,
    )


def _child(brief: str, *, mode: str, probe: Any, audits: list[dict[str, Any]]) -> FanoutChildSpec:
    sid = f"child-{brief}"
    definition = SdkAgentDefinitionSpec(
        name=f"scigent-worker-{brief}",
        description="scigent fan-out child",
        prompt="WORKERMARK you are a delegated scigent child.",
        tools=("Read", PROBE),
    )
    ctx = contextvars.copy_context()
    ctx.run(CHILD_MARK.set, sid)
    entry = ChildGateEntry(
        child_session_id=sid,
        brief_id=brief,
        tool_gate=ToolGate(consequential=set(), audit=lambda _s=sid, **kw: audits.append({"child": _s, **kw})),
        allowed_builtin_tools=frozenset({"Read"}),
        allowed_mcp_tools=frozenset({"probe"}),
        dispatch=DispatchContext(
            session_id=sid,
            active_agent_id="data_specialist",
            tool_use_id=None,
            allowed_tools=frozenset({"probe"}),
            tool_cache_resolver=None,
            tool_events=[],
            ctx=ctx,
        ),
    )
    return FanoutChildSpec(
        child_session_id=sid,
        brief_id=brief,
        background_task_id=f"bg-{brief}",
        persona="data_specialist",
        context="inherit" if mode == "fork" else "fresh",
        definition=definition,
        dispatch=DispatchSpec(
            brief_id=brief,
            subagent_type=definition.name,
            prompt=f"CHILD={brief} full brief: read data.txt and probe.",
            description=f"task {brief}",
            run_in_background=True,
        ),
        gate_entry=entry,
        builtin_tools=frozenset({"Read"}),
        tool_specs=(probe,),
    )


def _is_coordinator(req: MockRequest) -> bool:
    return "Agent" in req.tool_names and "WORKERMARK" not in req.system_text


def _is_worker(req: MockRequest) -> bool:
    return "WORKERMARK" in req.system_text


def _assistant_tool_names(req: MockRequest) -> list[str]:
    return [
        str(b.get("name"))
        for m in turn_messages(req)
        if m.get("role") == "assistant" and isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_use"
    ]


def _script(api: Any, data_file: Path) -> None:
    def coordinator(req: MockRequest) -> Reply:
        # Fork mode inherits A's history (A's own delegate tool_use): only B's tools count here.
        called = [t for t in _assistant_tool_names(req) if t in ("Read", "Agent")]
        if not called:
            return tool_use(("Read", {"file_path": str(data_file)}))  # must be denied (S1c)
        if "Agent" not in called:
            rows = list(dict.fromkeys(ROW_RE.findall(req.system_text + "\n" + req.all_text)))
            return tool_use(
                *[("Agent", {"subagent_type": t, "description": d, "prompt": f"BRIEF:{b}"}) for t, d, b in rows]
            )
        return text("DONE")

    def worker(req: MockRequest) -> Reply:
        m = CHILD_RE.search(req.all_text)
        brief = m.group(1) if m else "?"
        if not turn_has_tool_result(req):
            return tool_use(("Read", {"file_path": str(data_file)}), (PROBE, {"child": brief}))
        return text(f"RESULT {brief}: DATA-SENTINEL")

    def host(req: MockRequest) -> Reply:
        if "ping" in turn_text(req):
            return text("HOST_PONG")
        if turn_has_tool_result(req):
            return text("HOST_DONE")
        return tool_use((HOST_DELEGATE_TOOL, {"go": True}))

    api.on(coordinator, match=_is_coordinator, label="coordinator")
    api.on(worker, match=_is_worker, label="worker")
    api.on(host, match=lambda r: not _is_coordinator(r) and not _is_worker(r), label="host")


@pytest.mark.parametrize("mode", ["fresh", "fork"])
async def test_real_gate_fanout_binds_every_call_to_its_child(
    claude_cli: str, mock_api: Any, tmp_path: Path, wp_manager: Any, mode: str
) -> None:
    from claude_agent_sdk import ClaudeSDKClient

    h = Harness(claude_cli=claude_cli, mock_api=mock_api, tmp_path=tmp_path, wp_manager=wp_manager, real_gate=True)
    runs: list[dict[str, str]] = []
    audits: list[dict[str, Any]] = []
    probe = _probe_spec(runs)
    n = 4
    specs = [_child(f"b{k}", mode=mode, probe=probe, audits=audits) for k in range(n)]
    for s in specs:
        h.store.mint(s.child_session_id)
    _script(mock_api, h.data)
    async with ClaudeSDKClient(h.host_options(specs, mode)) as host:
        host_pid = host._transport._process.pid
        assert "HOST_DONE" in await h.host_turn(host, "please delegate the briefs")
        await h.wait_closed()
        assert "HOST_PONG" in await h.host_turn(host, "ping")
        assert _claude_children() == {host_pid}, "B must be gone"

    assert h.handles[0].creation == ("fresh" if mode == "fresh" else "fork_in_handler")
    assert {h.store.rows[f"child-b{k}"]["status"] for k in range(n)} == {"completed"}
    h.assert_exactly_once(n)
    # S1: every MCP call ran exactly once, in its OWN child's session and Context.
    assert sorted((r["arg"], r["sid"], r["mark"]) for r in runs) == sorted(
        (f"b{k}", f"child-b{k}", f"child-b{k}") for k in range(n)
    )
    # S1c: the coordinator's non-Agent call was denied by the coordinator policy.
    coord = [r for r in mock_api.requests() if _is_coordinator(r)]
    coord_results = [tool_result_text(b) for r in coord for b in turn_tool_results(r)]
    assert any(DENY_COORDINATOR in t for t in coord_results), coord_results
    # S2/S3b: every child saw its full brief, never the tag; its Read returned the file.
    workers = [r for r in mock_api.requests() if _is_worker(r)]
    assert not any("BRIEF:" in r.all_text for r in workers)
    results = [tool_result_text(b) for r in workers for b in turn_tool_results(r)]
    assert sum("DATA-SENTINEL" in t for t in results) == n, results
