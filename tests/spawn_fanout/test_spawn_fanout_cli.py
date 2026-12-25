"""E2E: ``delegate_parallel`` through the TOOL ENTRY with ``SCIGENT_FANOUT_MODE=fresh`` → the real
``FanoutSupervisor`` (workstream B) → a real Claude Code 2.1.337 coordinator + subagents on the mock
Messages API, with the real ``FanoutGate`` (C) and D's sink. No real model calls; every CLI is killed.

Asserts the D contract end to end: rows are pre-minted (``launching``) before the tool returns,
``fanout_state`` progresses minted → … → started, every child is finalized exactly once through the
terminal CAS, and the host's wake rail (``CHILD_FINISHED``) receives one event per child carrying its
result. Only the kernel-construction seams are doubled (no Postgres): ``_construct_child_agent`` and
the definition/gate compilation (``_fanout_child_parts``), which needs a constructed ``ScigentAgent``.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from spawn_fanout.spawn_support import Harness
from spawn_fanout.test_spawn_fanout import _fake_parts
from support.mock_messages_api import MockRequest, Reply, text, tool_use
from support.sdk_env import sdk_env

from scigent.config import ScigentConfig
from scigent.delegation import fanout
from scigent.delegation.agent_defs import AgentDefinitionSpec

N = 3
CHILD_RE = re.compile(r"CHILD=(b\d+)")
ROW_RE = re.compile(r'subagent_type="([^"]+)", description="([^"]*)", prompt="BRIEF:([^"]+)"')


class _Cap:
    class _Sem:
        async def acquire_async(self, weight_mb: float, **_: Any) -> Any:
            class _P:
                def release(self) -> None:
                    pass

            return _P()

    class _Caps:
        max_fanout_processes = 2

    semaphore = _Sem()
    caps = _Caps()

    def effective_children_per_fanout(self) -> int:
        return N

    def child_dispatch_allowed(self) -> bool:
        return True

    def fanout_weight_mb(self, n: int, j_mb: float = 0.0) -> float:
        return 100.0

    def admits_new_fanouts(self) -> bool:
        return True

    def record_api_overload(self) -> None:
        return None


def _parts(**kw: Any) -> Any:
    definition, dispatch, entry, builtin = _fake_parts(**kw)
    definition = AgentDefinitionSpec(
        name=definition.name, description="scigent fan-out child", prompt="WORKERMARK delegated child.", tools=()
    )
    from dataclasses import replace

    return definition, replace(dispatch, subagent_type=definition.name), entry, frozenset()


def _script(api: Any) -> None:
    def is_worker(req: MockRequest) -> bool:
        return "WORKERMARK" in req.system_text

    def is_coordinator(req: MockRequest) -> bool:
        return "Agent" in req.tool_names and not is_worker(req)

    def coordinator(req: MockRequest) -> Reply:
        rows = ROW_RE.findall(req.last_text) if "BRIEF:" in req.last_text else []
        if not rows and len(req.messages) == 1:
            rows = ROW_RE.findall(req.system_text)
        if rows:
            return tool_use(*[("Agent", {"subagent_type": t, "description": d, "prompt": f"BRIEF:{b}"}) for t, d, b in rows])
        return text("ACK")

    def worker(req: MockRequest) -> Reply:
        m = CHILD_RE.search(req.all_text)
        return text(f"RESULT {m.group(1) if m else '?'}: DATA-SENTINEL")

    api.on(coordinator, match=is_coordinator, label="coordinator")
    api.on(worker, match=is_worker, label="worker")


@pytest.fixture
def wp_manager() -> Any:
    from scigent.model.providers.worker_process import WorkerProcessConfig, WorkerProcessManager

    mgr = WorkerProcessManager(WorkerProcessConfig(sweep_interval_s=None))
    try:
        yield mgr
    finally:
        mgr.close()


async def test_delegate_parallel_fresh_mode_end_to_end(
    monkeypatch: pytest.MonkeyPatch, claude_cli: str, mock_api: Any, tmp_path: Path, wp_manager: Any
) -> None:
    from scigent.delegation.child_events import CHILD_FINISHED

    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "fresh")
    h = Harness(monkeypatch)
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _parts)
    h.scopes[""] = {"tools": []}  # text-only children: no scigent MCP tools to serve
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(h.spawn, "_host_fork_inputs", lambda sid: (None, None, str(work)))
    env = sdk_env(mock_api.base_url, cfg_dir)
    _script(mock_api)

    def options_hook(kw: dict[str, Any]) -> dict[str, Any]:
        kw.update(cli_path=claude_cli, env=dict(env), plugins=[])
        return kw

    timers = fanout.FanoutTimers(dispatch_s=40.0, tick_s=0.2, drain_s=8.0, init_wait_s=5.0, stop_confirm_s=10.0)
    sup = fanout.FanoutSupervisor(
        config=ScigentConfig(),
        manager=wp_manager,
        capacity=_Cap(),  # type: ignore[arg-type]
        timers=timers,
        session_kwargs={"options_hook": options_hook, "store": h.db},
    )
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: sup)
    finished: list[Any] = []
    CHILD_FINISHED.subscribe(finished.append)
    try:
        out = await asyncio.to_thread(h.delegate_parallel, [{"task": f"CHILD=b{k} report the sentinel"} for k in range(N)])
        assert out["ok"] and out["n_launched"] == N, out
        assert [t["status"] for t in out["tasks"]] == ["launching"] * N
        child_ids = [t["child_session_id"] for t in out["tasks"]]
        for sid in child_ids:
            # The legacy runtime write lands first (no fanout_state), then the mint stamp.
            assert [st for st in h.db.runtime_history[sid] if st][0] == "minted"
            assert h.db.messages[sid][0]["role"] == "user"  # the brief row the child page acks

        deadline = time.monotonic() + 150
        while time.monotonic() < deadline and (sup.sessions() or len(finished) < N):
            await asyncio.sleep(0.2)
        assert not sup.sessions(), "fan-out did not close"
        CHILD_FINISHED.join(timeout=5)
    finally:
        CHILD_FINISHED.unsubscribe(finished.append)
        sup.shutdown()

    for sid in child_ids:
        history = [s for s in h.db.runtime_history[sid] if s]
        assert history[0] == "minted" and "started" in history, history
        assert h.db.rows[sid]["status"] == "completed", h.db.rows[sid]
    winners: dict[str, int] = {}
    for sid, _status, _reason, won in h.db.cas_calls:
        winners[sid] = winners.get(sid, 0) + int(won)
    assert winners == {sid: 1 for sid in child_ids}
    by_child = {e.child_session_id: e for e in finished}
    assert sorted(by_child) == sorted(child_ids) and len(finished) == N
    for t in out["tasks"]:
        event = by_child[t["child_session_id"]]
        assert event.ok and event.parent_session_id == "host"
        assert event.background_task_id == t["background_task_id"]
        assert "DATA-SENTINEL" in event.result_text
    me = psutil.Process()
    assert not [p for p in me.children(recursive=True) if "claude" in (p.name() or "").lower() and p.is_running()]
