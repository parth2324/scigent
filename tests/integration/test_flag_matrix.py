"""Wave-2 flag matrix (WAVE2_INTERFACES.md §5.D acceptance A18): ``SCIGENT_PERSISTENT_SESSIONS`` {0,1}
runs the SAME scenario against the real Claude Code 2.1.337 CLI and the mock Messages API (never a
real model):

1. host turn 1 ("hello") through the production ``ModelRouter.send`` -> ``ClaudeCodeProvider``
   (the router alone decides one-shot vs the persistent live path);
2. host turn 2 resumes it, and the host model calls ``delegate_parallel`` with 3 briefs through the
   host's in-process MCP server -> the REAL spawn tool entry -> routing -> the production
   ``get_fanout_supervisor()`` -> process B -> 3 subagents.

Asserts per cell: both host turns complete, the host is live iff persistent sessions are on, every
child is finalized exactly once through the terminal CAS, fan-out children reach the host's wake rail
(``CHILD_FINISHED``) exactly once each, and no CLI process outlives the cell.

Doubled seams (no Postgres, no kernel): the spawn harness from ``tests/spawn_fanout`` (admission,
child-row construction, definition compilation).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from spawn_fanout.spawn_support import Harness
from spawn_fanout.test_spawn_fanout_cli import _parts
from support.host_persistent import Spec, allow_all
from support.mock_messages_api import MockMessagesAPI, MockRequest, Reply, text, tool_use
from support.sdk_env import MOCK_API_KEY

pytestmark = pytest.mark.cli

N = 3
HOST = "host"
HOSTMARK = "HOSTMARK flag-matrix host system prompt."
CHILD_RE = re.compile(r"CHILD=(b\d+)")
ROW_RE = re.compile(r'subagent_type="([^"]+)", description="([^"]*)", prompt="BRIEF:([^"]+)"')

CELLS = ("0", "1")


def _claude_children() -> list[psutil.Process]:
    out = []
    for p in psutil.Process().children(recursive=True):
        try:
            if "claude" in (p.name() or "").lower() and p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                out.append(p)
        except psutil.Error:
            continue
    return out


def _reset_singletons() -> None:
    from scigent.delegation import fanout
    from scigent.model.providers import worker_process as wp
    from scigent.runtime import capacity

    fanout.reset_fanout_supervisor()
    wp.shutdown_manager()
    capacity.reset_capacity_manager()


def _script(api: MockMessagesAPI) -> None:
    """Host (HOSTMARK, no Agent tool) / coordinator (Agent tool, no WORKERMARK) / worker (WORKERMARK).

    A fork-mode coordinator resumes the host's CLI session, so it carries the host's system prompt
    (HOSTMARK) too; the Agent tool (never advertised to the host) is what tells it apart."""

    def is_host(req: MockRequest) -> bool:
        return "HOSTMARK" in req.system_text and "Agent" not in req.tool_names

    def host(req: MockRequest) -> Reply:
        if req.has_tool_result:
            return text("HOST DONE")
        if "DELEGATE" in req.last_text:
            briefs = [{"task": f"CHILD=b{k} report the sentinel", "placement": "new_process"} for k in range(N)]
            return tool_use(("mcp__scigent_tools__delegate_parallel", {"briefs": briefs}))
        return text("HELLO")

    def is_worker(req: MockRequest) -> bool:
        return "WORKERMARK" in req.system_text

    def is_coordinator(req: MockRequest) -> bool:
        return "Agent" in req.tool_names and not is_worker(req)

    def coordinator(req: MockRequest) -> Reply:
        rows = ROW_RE.findall(req.last_text) if "BRIEF:" in req.last_text else []
        if not rows and len(req.turn_messages) == 1:
            rows = ROW_RE.findall(req.system_text)
        if rows:
            return tool_use(
                *[("Agent", {"subagent_type": t, "description": d, "prompt": f"BRIEF:{b}"}) for t, d, b in rows]
            )
        return text("ACK")

    def worker(req: MockRequest) -> Reply:
        m = CHILD_RE.search(req.all_text)
        return text(f"RESULT {m.group(1) if m else '?'}: DATA-SENTINEL")

    api.on(host, match=is_host, label="host")
    api.on(worker, match=is_worker, label="worker")
    api.on(coordinator, match=is_coordinator, label="coordinator")


@pytest.fixture
def matrix_env(mock_api: MockMessagesAPI, claude_cli: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import scigent.model.providers.claude_code as cc

    cfg = tmp_path / "worker_claude_cfg"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_api.base_url)
    # Token auth: the worker env never forwards an API key (subscription only); the mock ignores auth.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", MOCK_API_KEY)
    monkeypatch.setenv("SCIGENT_CLAUDE_CLI_PATH", claude_cli)
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setattr(cc, "_SESSION_LEDGER", cc._SdkSessionLedger())
    _reset_singletons()
    yield cfg
    _reset_singletons()


@pytest.mark.parametrize("persistent", CELLS, ids=[f"p{p}" for p in CELLS])
def test_flag_matrix_cell(
    persistent: str,
    matrix_env: Path,
    mock_api: MockMessagesAPI,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scigent.agents.capability_policy import resolve_capability
    from scigent.config import ScigentConfig
    from scigent.delegation import fanout
    from scigent.delegation.child_events import CHILD_FINISHED
    from scigent.model.providers import worker_process as wp
    from scigent.model.router import ModelRouter

    monkeypatch.setenv("SCIGENT_PERSISTENT_SESSIONS", persistent)
    # Pin the capacity caps so a cell never depends on the test box's free RAM (the derived budget
    # is avail - reserve: on a loaded box every permit would queue until the admission deadline).
    # Sized for one host + one B + 3 children.
    monkeypatch.setenv("SCIGENT_FANOUT_POLICY", "high")
    monkeypatch.setenv("SCIGENT_CLI_MEMORY_BUDGET_MB", "8000")
    monkeypatch.setenv("SCIGENT_CAPACITY_ADMISSION_WAIT_S", "30")
    for name in ("SCIGENT_SESSION_FORK", "SCIGENT_SESSION_RESUME_AFTER_RESTART"):
        monkeypatch.delenv(name, raising=False)

    # -- the spawn tool entry, no Postgres --------------------------------------------------------
    h = Harness(monkeypatch, host=HOST)
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _parts)
    h.scopes[""] = {"tools": []}  # text-only children: no scigent MCP tools to serve
    host_cwd = tmp_path / "sessions" / "host_home" / "scratchpad"
    host_cwd.mkdir(parents=True)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))

    tool_results: list[dict[str, Any]] = []

    def delegate_parallel(args: dict[str, Any]) -> str:
        out = h.tools.delegate_parallel(briefs=args["briefs"])
        tool_results.append(out)
        return json.dumps(out, default=str)

    spec = Spec(
        name="delegate_parallel",
        description="Run several briefs in parallel.",
        input_schema={"type": "object", "properties": {"briefs": {"type": "array", "items": {"type": "object"}}}},
        func=delegate_parallel,
    )
    _script(mock_api)

    # -- host turns through the production router -------------------------------------------------
    router = ModelRouter(ScigentConfig.from_env())
    capability = resolve_capability(None, policy="analyst")

    def host_turn(prompt: str, resume: str | None) -> Any:
        extra: dict[str, Any] = {"cwd": str(host_cwd)}
        if resume:
            extra["resume_session_id"] = resume
        return router.send(
            role="worker",
            system=HOSTMARK,
            messages=[{"role": "user", "content": prompt}],
            tool_specs=[spec],
            can_use_tool=allow_all,
            capability=capability,
            effort="low",
            session_id=HOST,
            active_agent_id="",
            extra=extra,
        )

    finished: list[Any] = []
    CHILD_FINISHED.subscribe(finished.append)
    try:
        r1 = host_turn("hello", None)
        assert "HELLO" in r1.text, r1.text
        sdk_sid = r1.raw["session_id"]
        # The kernel persists the CLI session id on the host row; fork mode reads it from there.
        h.db.rows[HOST] = {
            "id": HOST,
            "worker_sdk_session_id": sdk_sid,
            "spawn_kind": None,
            "status": "active",
            "home_dir": host_cwd.parent.name,
        }
        live = wp.current_manager().get(HOST) if wp.current_manager() is not None else None
        assert (live is not None) == (persistent == "1")

        r2 = host_turn("DELEGATE three briefs now", sdk_sid)
        assert "HOST DONE" in r2.text, r2.text
        assert r2.raw["session_id"] == sdk_sid
        if persistent == "1":
            assert wp.current_manager().get(HOST) is live and live.spawns == 1  # one host process, two turns

        assert len(tool_results) == 1, tool_results
        out = tool_results[0]
        assert out["ok"] and out["n_launched"] == N and "warnings" not in out, out
        assert [t["status"] for t in out["tasks"]] == ["launching"] * N
        child_ids = [t["child_session_id"] for t in out["tasks"]]
        sup = fanout.current_fanout_supervisor()
        assert sup is not None
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline and (sup.sessions() or len(finished) < N):
            time.sleep(0.2)
        assert not sup.sessions(), "fan-out did not close"
        CHILD_FINISHED.join(timeout=5)
    finally:
        CHILD_FINISHED.unsubscribe(finished.append)

    # -- exactly-once finalize --------------------------------------------------------------------
    winners: dict[str, int] = {}
    for sid, _status, _reason, won in h.db.cas_calls:
        winners[sid] = winners.get(sid, 0) + int(won)
    assert winners == {sid: 1 for sid in child_ids}, h.db.cas_calls
    for sid in child_ids:
        assert h.db.rows[sid]["status"] == "completed", h.db.rows[sid]
    by_child = {e.child_session_id: e for e in finished}
    assert sorted(by_child) == sorted(child_ids) and len(finished) == N
    for t in out["tasks"]:
        event = by_child[t["child_session_id"]]
        assert event.ok and event.parent_session_id == HOST
        assert event.background_task_id == t["background_task_id"]
        assert "DATA-SENTINEL" in event.result_text
        history = [s for s in h.db.runtime_history[t["child_session_id"]] if s]
        assert history[0] == "minted" and "started" in history, history

    # -- no leaked processes ----------------------------------------------------------------------
    _reset_singletons()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _claude_children():
        time.sleep(0.2)
    assert not _claude_children(), [p.pid for p in _claude_children()]
