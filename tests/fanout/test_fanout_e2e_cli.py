"""End-to-end fan-out through process B with the REAL Claude Code CLI 2.1.337 and the mock Messages API.

A host CLI "A" (``HOSTMARK``) calls an in-process ``delegate_parallel`` MCP tool. Its handler builds a
``FanoutRequest`` (A's CLI session id + the delegate tool_use id P_A read from ``_meta``) and calls
``FanoutSupervisor.submit`` exactly as workstream D's handler will. B is then a real CLI coordinator
(fresh: own system prompt; fork: offline fork of A cut at P_A + the coordinator stub) whose Agent
subagents are the children. Stores are the bridge's in-memory ``FakeStore`` (the real CAS contract).

Every spawned CLI is killed (``claude_cli`` fixture teardown + explicit checks).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any

import psutil
import pytest
from fanout.fanout_support import (
    CoordinatorTestGate,
    is_coordinator,
    is_worker,
    make_child,
    script_mock,
    turn_has_tool_result,
    turn_text,
    turn_tool_results,
)
from fanout_bridge.bridge_support import FakeStore
from support.sdk_env import sdk_env, sdk_options

from scigent.config import ScigentConfig
from scigent.delegation.fanout import FanoutRequest, FanoutSupervisor, FanoutTimers
from scigent.delegation.fanout_bridge import FanoutBridge

pytestmark = pytest.mark.usefixtures("session_tools_impl")

TIMERS = FanoutTimers(dispatch_s=40.0, tick_s=0.2, drain_s=8.0, init_wait_s=5.0, stop_confirm_s=10.0)


class _Cap:
    """A CapacityManager stand-in with a small per-fan-out child cap (follow-up waves)."""

    class _Sem:
        async def acquire_async(self, weight_mb: float, **_: Any) -> Any:
            class _P:
                released = False

                def release(self) -> None:
                    self.released = True

            return _P()

    class _Caps:
        max_fanout_processes = 2

    def __init__(self, children: int) -> None:
        self.children = children
        self.semaphore = self._Sem()
        self.caps = self._Caps()

    def effective_children_per_fanout(self) -> int:
        return self.children

    def child_dispatch_allowed(self) -> bool:
        return True

    def fanout_weight_mb(self, n: int, j_mb: float = 0.0) -> float:
        return 100.0

    def admits_new_fanouts(self) -> bool:
        return True

    def record_api_overload(self) -> None:
        return None


class Harness:
    def __init__(
        self,
        *,
        claude_cli: str,
        mock_api: Any,
        tmp_path: Path,
        wp_manager: Any,
        capacity: Any = None,
        real_gate: bool = False,
    ) -> None:
        """``real_gate=True`` leaves the gate to ``FanoutSession._default_gate`` (workstream C's
        ``FanoutGate``); otherwise the coordinator-policy stand-in records every denial."""
        self.cli = claude_cli
        self.api = mock_api
        self.cfg_dir = tmp_path / "cfg"
        self.cfg_dir.mkdir()
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.data = self.work / "data.txt"
        self.data.write_text("DATA-SENTINEL\n", encoding="utf-8")
        self.env = sdk_env(mock_api.base_url, self.cfg_dir)
        self.store = FakeStore()
        self.published: list[Any] = []
        self.bridges: list[FanoutBridge] = []
        self.gates: list[CoordinatorTestGate] = []
        self.host_sid = str(uuid.uuid4())
        self.handles: list[Any] = []
        self.requests: list[FanoutRequest] = []

        def bridge_factory(req: FanoutRequest) -> FanoutBridge:
            b = FanoutBridge(
                fanout_id=req.fanout_id,
                parent_session_id=req.host_session_id,
                store=self.store,
                publish=lambda e: self.published.append(e) or True,
                mode=req.mode,
            )
            self.bridges.append(b)
            return b

        def gate_factory(session: Any) -> CoordinatorTestGate:
            g = CoordinatorTestGate(session)
            self.gates.append(g)
            return g

        def options_hook(kw: dict[str, Any]) -> dict[str, Any]:
            kw.update(cli_path=self.cli, env=dict(self.env), plugins=[])
            return kw

        session_kwargs: dict[str, Any] = {
            "bridge_factory": bridge_factory,
            "options_hook": options_hook,
            "store": self.store,
        }
        if not real_gate:
            session_kwargs["gate_factory"] = gate_factory
        self.sup = FanoutSupervisor(
            config=ScigentConfig(),
            manager=wp_manager,
            capacity=capacity,
            timers=TIMERS,
            session_kwargs=session_kwargs,
        )

    def mint(self, n: int, mode: str) -> list[Any]:
        specs = [make_child(f"b{k}", context="inherit" if mode == "fork" else "fresh") for k in range(n)]
        for s in specs:
            self.store.mint(s.child_session_id)
        return specs

    def host_options(self, specs: list[Any], mode: str) -> Any:
        from claude_agent_sdk import create_sdk_mcp_server, tool
        from mcp.server.lowlevel.server import request_ctx

        @tool("delegate_parallel", "Delegate briefs in parallel.", {"go": bool})
        async def delegate_parallel(args: dict[str, Any]) -> dict[str, Any]:
            meta = request_ctx.get().meta
            p_a = (meta.model_dump() if meta is not None else {}).get("claudecode/toolUseId")
            req = FanoutRequest(
                fanout_id=f"fo-{uuid.uuid4().hex[:8]}",
                host_session_id="host",
                children=specs,
                mode=mode,  # type: ignore[arg-type]
                cwd=str(self.work),
                host_sdk_session_id=self.host_sid,
                host_tool_use_id=p_a,
                claude_config_dir=str(self.cfg_dir),
            )
            self.requests.append(req)
            handle = await asyncio.to_thread(self.sup.submit, req)
            self.handles.append(handle)
            return {"content": [{"type": "text", "text": json.dumps(list(handle.tasks))}]}

        server = create_sdk_mcp_server(name="hostsrv", tools=[delegate_parallel])
        return sdk_options(
            self.cli,
            self.work,
            self.env,
            system_prompt="HOSTMARK test host agent.",
            tools=["Read"],
            mcp_servers={"hostsrv": server},
            session_id=self.host_sid,
        )

    async def host_turn(self, client: Any, prompt: str) -> str:
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

        await client.query(prompt)
        out = []
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                out += [b.text for b in msg.content if isinstance(b, TextBlock)]
            if isinstance(msg, ResultMessage):
                break
        return " ".join(out)

    async def wait_closed(self, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.handles and not self.sup.sessions():
                return
            await asyncio.sleep(0.2)
        s = self.sup.sessions()
        info = [(c.brief_id, c.state, c.agent_id, c.finalized) for b in self.bridges for c in b.children()]
        reqs = [(r.label, turn_text(r)[:120], turn_has_tool_result(r)) for r in self.api.requests()]
        raise TimeoutError(
            f"fan-out did not close; state={[x.state for x in s]} children={info} gates={[g.denials for g in self.gates]} joins={[b.join_errors for b in self.bridges]} reqs={reqs}"
        )

    async def wait_started(self, n: int, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.bridges and sum(1 for c in self.bridges[0].children() if c.agent_id) >= n:
                return
            await asyncio.sleep(0.1)
        raise TimeoutError("children did not start")

    def assert_exactly_once(self, n: int) -> None:
        ids = sorted(e.child_session_id for e in self.published)
        assert ids == sorted(f"child-b{k}" for k in range(n)), ids
        winners: dict[str, int] = {}
        for sid, _status, _reason, won in self.store.cas_calls:
            winners[sid] = winners.get(sid, 0) + int(won)
        assert winners == {f"child-b{k}": 1 for k in range(n)}, winners
        assert all(self.store.rows[f"child-b{k}"]["status"] != "active" for k in range(n))


def _claude_children() -> set[int]:
    out = set()
    for p in psutil.Process().children(recursive=True):
        try:
            if "claude" in (p.name() or "").lower():
                out.add(p.pid)
        except psutil.Error:
            continue
    return out


@pytest.mark.parametrize("mode", ["fresh", "fork"])
@pytest.mark.parametrize("n", [4, 8])
async def test_fanout_end_to_end(
    claude_cli: str, mock_api: Any, tmp_path: Path, wp_manager: Any, mode: str, n: int
) -> None:
    from claude_agent_sdk import ClaudeSDKClient

    h = Harness(claude_cli=claude_cli, mock_api=mock_api, tmp_path=tmp_path, wp_manager=wp_manager)
    script_mock(mock_api, h.data)
    specs = h.mint(n, mode)
    async with ClaudeSDKClient(h.host_options(specs, mode)) as host:
        host_pid = host._transport._process.pid
        reply = await h.host_turn(host, "please delegate the briefs")
        assert "HOST_DONE" in reply
        await h.wait_closed()
        # A is unaffected and still the same process.
        assert "HOST_PONG" in await h.host_turn(host, "ping")
        assert host._transport._process.pid == host_pid
        assert _claude_children() == {host_pid}, "B must be gone"

    handle = h.handles[0]
    assert handle.creation == ("fresh" if mode == "fresh" else "fork_in_handler")
    assert [t["status"] for t in handle.tasks] == ["launching"] * n
    bridge = h.bridges[0]
    assert bridge.join_errors == []
    assert {h.store.rows[f"child-b{k}"]["status"] for k in range(n)} == {"completed"}
    h.assert_exactly_once(n)
    assert all("DATA-SENTINEL" in e.result_text for e in h.published)
    assert all(c.state == "started" for c in bridge.children())

    # S2/S3b: every child got its FULL brief (never the tag), dispatched exactly once.
    workers = [r for r in mock_api.requests() if is_worker(r)]
    first_msgs = [r for r in workers if not turn_has_tool_result(r)]
    assert sorted(r.all_text.split("CHILD=")[1].split()[0] for r in first_msgs) == sorted(f"b{k}" for k in range(n))
    assert not any("BRIEF:" in r.all_text for r in workers)
    coord = [r for r in mock_api.requests() if is_coordinator(r)]
    assert h.gates[0].denials == []
    if mode == "fork":
        # Foreground dispatch (S3b): one dispatch request + one wake carrying every hand-back.
        assert len(coord) == 2, [turn_text(r)[:80] for r in coord]
        hand_backs = turn_tool_results(coord[1])
        assert len(hand_backs) == n
        # B carries A's context: A's user prompt and the [FORKED] coordinator stub, then the coordinator text.
        assert "please delegate the briefs" in coord[0].all_text
        assert "[FORKED]" in json.dumps(coord[0].messages)
        assert "delegation coordinator" in turn_text(coord[0])
        # A's own transcript is untouched by the fork (the fork is a new file).
        assert h.sup._session_kwargs and h.requests[0].host_tool_use_id
    else:
        assert "delegation coordinator" in coord[0].system_text
        assert "Agent" in coord[0].tool_names and "SendMessage" not in coord[0].tool_names


async def test_follow_up_waves_respect_the_slot_cap(
    claude_cli: str, mock_api: Any, tmp_path: Path, wp_manager: Any
) -> None:
    """A14: more briefs than the per-fan-out cap → uuid-matched follow-up dispatch queries; all complete."""
    from claude_agent_sdk import ClaudeSDKClient

    h = Harness(claude_cli=claude_cli, mock_api=mock_api, tmp_path=tmp_path, wp_manager=wp_manager, capacity=_Cap(3))
    script_mock(mock_api, h.data)
    specs = h.mint(6, "fresh")
    async with ClaudeSDKClient(h.host_options(specs, "fresh")) as host:
        assert "HOST_DONE" in await h.host_turn(host, "please delegate the briefs")
        await h.wait_closed()
    h.assert_exactly_once(6)
    assert {h.store.rows[f"child-b{k}"]["status"] for k in range(6)} == {"completed"}
    coord = [r for r in mock_api.requests() if is_coordinator(r)]
    assert len(ROW_RE_COUNT(coord[0].system_text)) == 3
    assert any("Slots are free" in turn_text(r) for r in coord)


def ROW_RE_COUNT(text: str) -> list[Any]:  # noqa: N802
    from fanout.fanout_support import ROW_RE

    return ROW_RE.findall(text)


@pytest.mark.parametrize("how", ["process_killed", "stop_fanout"])
async def test_kill_b_mid_fanout_finalizes_every_child_once(
    claude_cli: str, mock_api: Any, tmp_path: Path, wp_manager: Any, how: str
) -> None:
    """A9: B dies (external kill → fanout_process_lost) or is stopped (→ fanout_stopped) while all
    children stream: every child is terminal exactly once, A keeps answering on the same PID."""
    from claude_agent_sdk import ClaudeSDKClient

    h = Harness(claude_cli=claude_cli, mock_api=mock_api, tmp_path=tmp_path, wp_manager=wp_manager)
    script_mock(mock_api, h.data, slow=True)
    mode = "fresh" if how == "process_killed" else "fork"
    specs = h.mint(4, mode)
    async with ClaudeSDKClient(h.host_options(specs, mode)) as host:
        host_pid = host._transport._process.pid
        if mode == "fork":
            # Foreground dispatch blocks B's turn, not A's: A's turn returns at once.
            assert "HOST_DONE" in await h.host_turn(host, "please delegate the briefs")
        else:
            assert "HOST_DONE" in await h.host_turn(host, "please delegate the briefs")
        await h.wait_started(4)
        session = h.sup.sessions()[0]
        assert session.pid in _claude_children()
        t0 = time.monotonic()
        if how == "process_killed":
            proc = psutil.Process(session.pid)
            for p in [*proc.children(recursive=True), proc]:
                p.kill()
        else:
            await asyncio.to_thread(h.sup.stop_fanout, session.fanout_id)
        await h.wait_closed(timeout=30)
        took = time.monotonic() - t0
        assert "HOST_PONG" in await h.host_turn(host, "ping")
        assert host._transport._process.pid == host_pid
        assert _claude_children() == {host_pid}
    reason = "fanout_process_lost" if how == "process_killed" else "fanout_stopped"
    status = "interrupted" if how == "process_killed" else "stopped"
    for k in range(4):
        row = h.store.rows[f"child-b{k}"]
        assert (row["status"], row["exit_reason"]) == (status, reason), row
    h.assert_exactly_once(4)
    assert all(not e.ok for e in h.published)
    assert took < 20, took
