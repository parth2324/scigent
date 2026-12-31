"""Wave-2 flag matrix (WAVE2_INTERFACES.md §5.D acceptance A18): every combination of

    SCIGENT_PERSISTENT_SESSIONS {0,1} x SCIGENT_FANOUT_MODE {legacy,fresh,fork,auto}
    x SCIGENT_CAPACITY_MANAGER {0,1}

runs the SAME scenario against the real Claude Code 2.1.337 CLI and the mock Messages API (never a
real model):

1. host turn 1 ("hello") through the production ``ModelRouter.send`` -> ``ClaudeCodeProvider``
   (the router alone decides one-shot vs the persistent live path);
2. host turn 2 resumes it, and the host model calls ``delegate_parallel`` with 3 briefs through the
   host's in-process MCP server -> the REAL spawn tool entry -> routing -> (fan-out modes) the
   production ``get_fanout_supervisor()`` -> process B -> 3 subagents, or (legacy) the legacy rail.

Asserts per cell: both host turns complete, the host is live iff persistent sessions are on, every
child is finalized exactly once through the terminal CAS, fan-out children reach the host's wake rail
(``CHILD_FINISHED``) exactly once each, the all-flags-off cell creates no manager / supervisor /
capacity manager (wave-1 behaviour), and no CLI process outlives the cell.

Doubled seams (no Postgres, no kernel): the spawn harness from ``tests/spawn_fanout`` (admission,
child-row construction, definition compilation) and, in legacy mode, the body of the legacy background
rail. The legacy child's run still goes through the REAL wave-2 envelope
(``spawn._scoped_legacy_child``, the wrapper ``_run_one_brief`` carries): inside it each cell asserts
``LIVE_SESSION_ELIGIBLE`` is False when persistent sessions are on, that exactly one ``legacy_child``
permit is held when the capacity manager is on (and a one-shot send would take no second one), and
nothing at all otherwise. Per-axis absence: capacity off ⇒ no capacity manager; persistent off and
legacy mode ⇒ no worker-process manager.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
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

CELLS = list(itertools.product(("0", "1"), ("legacy", "fresh", "fork", "auto"), ("0", "1")))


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
            briefs = [{"task": f"CHILD=b{k} report the sentinel"} for k in range(N)]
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


@pytest.mark.parametrize(("persistent", "mode", "capacity_on"), CELLS, ids=[f"p{p}-{m}-c{c}" for p, m, c in CELLS])
def test_flag_matrix_cell(
    persistent: str,
    mode: str,
    capacity_on: str,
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
    from scigent.runtime import capacity

    monkeypatch.setenv("SCIGENT_PERSISTENT_SESSIONS", persistent)
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", mode)
    monkeypatch.setenv("SCIGENT_CAPACITY_MANAGER", capacity_on)
    # Pin the capacity caps so a cell never depends on the test box's free RAM (the derived budget
    # is min(appetite, avail - reserve): on a loaded box it is 0 and every permit would queue until
    # the admission deadline). Sized for one host + one B + 3 children; ignored when the manager is off.
    monkeypatch.setenv("SCIGENT_CLI_MEMORY_BUDGET_MB", "8000")
    monkeypatch.setenv("SCIGENT_MEMORY_RESERVE_MB", "64")
    monkeypatch.setenv("SCIGENT_CAPACITY_ADMISSION_WAIT_S", "30")
    for name in ("SCIGENT_FANOUT_SINGLE", "SCIGENT_SESSION_FORK", "SCIGENT_SESSION_RESUME_AFTER_RESTART"):
        monkeypatch.delenv(name, raising=False)
    fanout_mode = mode != "legacy"

    # -- the spawn tool entry, no Postgres --------------------------------------------------------
    h = Harness(monkeypatch, host=HOST)
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _parts)
    h.scopes[""] = {"tools": []}  # text-only children: no scigent MCP tools to serve
    host_cwd = tmp_path / "sessions" / "host_home" / "scratchpad"
    host_cwd.mkdir(parents=True)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))

    legacy_finals: list[str] = []
    legacy_envelopes: list[dict[str, Any]] = []
    permits: list[tuple[str, Any]] = []
    real_acquire = capacity.WeightedProcessSemaphore.acquire

    def recording_acquire(self: Any, weight_mb: float, *, kind: str = "host", **kw: Any) -> Any:
        permit = real_acquire(self, weight_mb, kind=kind, **kw)
        permits.append((kind, permit))
        return permit

    monkeypatch.setattr(capacity.WeightedProcessSemaphore, "acquire", recording_acquire)
    cell_config = ScigentConfig.from_env()

    def legacy_rail(**kw: Any) -> dict[str, Any]:
        """The legacy rail: one child row, run on its own thread through the REAL wave-2 envelope
        (``_scoped_legacy_child``), finalized once through the same CAS."""
        h.legacy_launches.append(kw)
        child_id = f"legacy-{kw['task_id']}"
        h.db.insert_child(child_id, HOST, kw["persona"] or "delegated_worker")

        def body(**_: Any) -> dict[str, Any]:
            from scigent.model.providers import claude_code as cc

            sem = capacity._MANAGER.semaphore if capacity._MANAGER is not None else None
            legacy_envelopes.append(
                {
                    "live_eligible": wp.LIVE_SESSION_ELIGIBLE.get(),
                    "holds_permit": wp.HOLDS_CHILD_PERMIT.get(),
                    "in_use_mb": sem.in_use_mb if sem is not None else 0.0,
                    # A one-shot send inside the child must ride the child's permit, never a second E.
                    "second_permit": cc._acquire_oneshot_permit(capacity_on == "1"),
                }
            )
            h.db.finalize_deferred_delegate_outcome(
                child_id, expected_status="active", status="completed", exit_reason="completed", iterations_used=1
            )
            legacy_finals.append(child_id)
            return {"ok": True}

        wrapped = h.spawn._scoped_legacy_child(body)
        threading.Thread(target=lambda: wrapped(config=cell_config), daemon=True).start()
        return {"ok": True, "background": True, "background_task_id": kw["task_id"], "status": "running"}

    monkeypatch.setattr(h.spawn, "_launch_background_child", legacy_rail)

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
        assert out["ok"] and out["n_launched"] == N, out

        if fanout_mode:
            assert [t["status"] for t in out["tasks"]] == ["launching"] * N
            child_ids = [t["child_session_id"] for t in out["tasks"]]
            sup = fanout.current_fanout_supervisor()
            assert sup is not None
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline and (sup.sessions() or len(finished) < N):
                time.sleep(0.2)
            assert not sup.sessions(), "fan-out did not close"
            CHILD_FINISHED.join(timeout=5)
            assert not h.legacy_launches
        else:
            assert [t["status"] for t in out["tasks"]] == ["running"] * N
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and len(legacy_finals) < N:
                time.sleep(0.05)
            child_ids = sorted(legacy_finals)
            assert len(h.legacy_launches) == N and len(child_ids) == N
            assert fanout.current_fanout_supervisor() is None  # legacy never builds process B
            # The real legacy-child envelope: the live path is off inside the child iff persistent
            # sessions are on; one legacy_child permit per child iff the capacity manager is on.
            assert len(legacy_envelopes) == N
            for env in legacy_envelopes:
                assert env["live_eligible"] is (persistent != "1"), env
                assert env["holds_permit"] is (capacity_on == "1"), env
                assert env["second_permit"] is None, env
                if capacity_on == "1":
                    assert env["in_use_mb"] > 0, env
            child_permits = [p for k, p in permits if k == "legacy_child"]
            assert len(child_permits) == (N if capacity_on == "1" else 0), permits
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not all(p.released for p in child_permits):
                time.sleep(0.05)
            assert all(p.released for p in child_permits)  # held for the run, released after it
    finally:
        CHILD_FINISHED.unsubscribe(finished.append)

    # -- exactly-once finalize --------------------------------------------------------------------
    winners: dict[str, int] = {}
    for sid, _status, _reason, won in h.db.cas_calls:
        winners[sid] = winners.get(sid, 0) + int(won)
    assert winners == {sid: 1 for sid in child_ids}, h.db.cas_calls
    for sid in child_ids:
        assert h.db.rows[sid]["status"] == "completed", h.db.rows[sid]
    if fanout_mode:
        by_child = {e.child_session_id: e for e in finished}
        assert sorted(by_child) == sorted(child_ids) and len(finished) == N
        for t in out["tasks"]:
            event = by_child[t["child_session_id"]]
            assert event.ok and event.parent_session_id == HOST
            assert event.background_task_id == t["background_task_id"]
            assert "DATA-SENTINEL" in event.result_text
            history = [s for s in h.db.runtime_history[t["child_session_id"]] if s]
            assert history[0] == "minted" and "started" in history, history

    # -- wave-1 behaviour with every flag off: nothing new was created ----------------------------
    if (persistent, mode, capacity_on) == ("0", "legacy", "0"):
        assert wp.current_manager() is None
        assert fanout.current_fanout_supervisor() is None
        assert capacity._MANAGER is None
    # -- per-axis absence: each kill switch off builds nothing of its own --------------------------
    if capacity_on == "0":
        assert capacity._MANAGER is None
    if persistent == "0" and mode == "legacy":
        assert wp.current_manager() is None

    # -- no leaked processes ----------------------------------------------------------------------
    _reset_singletons()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _claude_children():
        time.sleep(0.2)
    assert not _claude_children(), [p.pid for p in _claude_children()]
