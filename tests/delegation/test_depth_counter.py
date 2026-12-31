"""X3: the one delegation depth counter, its grant, its storage at creation and nested delegation.

No model calls: the state DB, tool registry and fan-out submission are fakes."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.delegation import depth as d
from scigent.delegation import spawn
from scigent.tools import delegation as delegation_tools


class _DB:
    """``get_session`` + ``session_ancestors`` over an in-memory parent map."""

    def __init__(self, parents: dict[str, str | None], runtime: dict[str, dict] | None = None) -> None:
        self.parents = parents
        self.runtime = runtime or {}
        self.status: dict[str, str] = {}

    def get_session(self, sid: str) -> dict[str, Any] | None:
        if sid not in self.parents:
            return None
        rt = self.runtime.get(sid)
        return {
            "id": sid,
            "parent_session_id": self.parents[sid],
            "spawn_kind": "delegate" if self.parents[sid] else None,
            "delegate_runtime": json.dumps(rt) if rt is not None else None,
            "status": self.status.get(sid, "active"),
        }

    def session_ancestors(self, sid: str, *, max_depth: int = 10, spawn_kind: str | None = None):
        yield sid
        cur = sid
        for _ in range(max_depth):
            parent = self.parents.get(cur)
            if parent is None:
                return
            yield parent
            cur = parent


CFG3 = SimpleNamespace(max_delegation_depth=3)


# -- the counter -----------------------------------------------------------------------------------


def test_max_depth_and_walk_bound() -> None:
    assert d.max_depth(None) == d.DEFAULT_MAX_DEPTH
    assert d.max_depth(SimpleNamespace(max_delegation_depth=5)) == 5
    assert d.max_depth(SimpleNamespace(max_delegation_depth=0)) == d.DEFAULT_MAX_DEPTH
    assert d.walk_bound(SimpleNamespace(max_delegation_depth=20)) == 22
    assert d.walk_bound(CFG3) == 8


def test_session_depth_is_the_max_of_stored_lineage_and_observed() -> None:
    db = _DB({"host": None, "c": "host", "g": "c"})
    assert d.session_depth("host", db=db) == 0
    assert d.session_depth("g", db=db) == 2  # lineage
    db.runtime["c"] = {d.DEPTH_RUNTIME_KEY: 4}
    assert d.session_depth("c", db=db) == 4  # stored at creation wins when larger
    db.runtime["g"] = {d.DEPTH_RUNTIME_KEY: 0}
    assert d.session_depth("g", db=db) == 2  # a stale stored value never makes a deep session shallow
    assert d.session_depth("host", db=db, observed=3) == 3  # the runtime copy cross-checks
    db.runtime["c"] = {d.DEPTH_RUNTIME_KEY: "x"}
    assert d.stored_depth(db.get_session("c")) is None


def test_grant_and_refusal_follow_one_rule() -> None:
    assert [d.may_grant_delegation(k, CFG3) for k in (0, 1, 2, 3, 4)] == [False, True, True, False, False]
    assert d.depth_refusal(2, CFG3) is None
    refused = d.depth_refusal(3, CFG3)
    assert refused["error"] == "recursion_cap_exceeded" and refused["depth_cap"] == 3 and "3" in refused["hint"]


def test_cli_spawn_depth_env() -> None:
    assert d.cli_spawn_depth_env(CFG3, 0) == {d.CLI_SPAWN_DEPTH_ENV: "3"}
    assert d.cli_spawn_depth_env(CFG3, 2) == {d.CLI_SPAWN_DEPTH_ENV: "1"}
    assert d.cli_spawn_depth_env(CFG3, 9) == {d.CLI_SPAWN_DEPTH_ENV: "1"}


def test_capacity_refusal_reads_usage_then_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.runtime import usage_governor

    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: False)
    assert d.capacity_refusal()["limit"] == "usage"
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: True)
    assert d.capacity_refusal(SimpleNamespace(child_dispatch_allowed=lambda: False))["limit"] == "memory"
    assert d.capacity_refusal(SimpleNamespace(child_dispatch_allowed=lambda: True)) is None

    def boom() -> bool:
        raise RuntimeError

    assert d.capacity_refusal(SimpleNamespace(child_dispatch_allowed=boom)) is None  # a broken probe admits


# -- storage at creation ------------------------------------------------------------------------------


def test_persist_delegate_runtime_stores_the_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _DB({"host": None, "c": "host", "g": "c"})
    written: dict[str, dict] = {}
    db.set_delegate_runtime = lambda sid, rt: written.__setitem__(sid, rt)  # type: ignore[attr-defined]
    import scigent.state.db as state_db

    monkeypatch.setattr(state_db, "get_state_db", lambda: db)
    spawn._persist_delegate_runtime(
        "g", tool_grant=[], brief="b", bg_review_enabled=False, worker_model_override=None, child_iteration_cap=8
    )
    assert written["g"][d.DEPTH_RUNTIME_KEY] == 2


# -- the grant -------------------------------------------------------------------------------------------


def _tool(name: str) -> Any:
    return SimpleNamespace(name=name)


def test_delegation_grant_only_with_a_depth_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.tools.registry as reg

    class _Reg:
        def resolve_scope(self, names, config=None):
            return [_tool(n) for n in names]

    monkeypatch.setattr(reg, "get_tools_registry", lambda config=None: _Reg())
    scope = {"child_tools": [_tool("probe")]}
    granted = spawn._with_delegation_grant(scope, config=CFG3, child_depth=1)
    assert granted["delegation_granted"] == ["delegate_parallel", "delegate_task"]
    assert sorted(spawn._child_mcp_tool_names(granted)) == ["delegate_parallel", "delegate_task", "probe"]
    assert scope == {"child_tools": [scope["child_tools"][0]]}  # the input scope is never mutated
    at_cap = spawn._with_delegation_grant(scope, config=CFG3, child_depth=3)
    assert "delegation_granted" not in at_cap and at_cap["child_depth"] == 3
    assert spawn._child_mcp_tool_names(at_cap) == ["probe"]
    # Without a grant, a delegation tool that leaked into a scope is still never named (h4 floor).
    assert spawn._child_mcp_tool_names({"child_tools": [_tool("probe"), _tool("delegate_task")]}) == ["probe"]


def test_agent_definitions_accept_granted_delegation_tools_only() -> None:
    from scigent.delegation import agent_defs

    both = ["Read", "mcp__scigent_tools__delegate_task", "mcp__scigent_tools__delegate_parallel"]
    agent_defs._check_tools(both, delegation_granted=("delegate_task", "delegate_parallel"))
    with pytest.raises(ValueError):
        agent_defs._check_tools(both, delegation_granted=("delegate_task",))  # only what was granted
    with pytest.raises(ValueError):
        agent_defs._check_tools(both)  # default: no grant, the h4 floor holds
    for bad in ("Agent", "Task", "SendMessage", "TaskStop"):
        with pytest.raises(ValueError):
            agent_defs._check_tools(["Read", bad], delegation_granted=("delegate_task",))


# -- entry-point refusals ----------------------------------------------------------------------------------


def test_delegate_task_refuses_at_the_cap_before_anything_else() -> None:
    from scigent.config import ScigentConfig

    cap = ScigentConfig.from_env().max_delegation_depth
    token = spawn._depth_var.set(cap)
    try:
        out = delegation_tools.delegate_task(task_brief="x")
    finally:
        spawn._depth_var.reset(token)
    assert out["error"] == "recursion_cap_exceeded" and out["depth_cap"] == cap


def test_nested_parallel_needs_the_fanout_substrate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "legacy")
    token = spawn._depth_var.set(1)
    try:
        out = delegation_tools.delegate_parallel(briefs=[{"task": "x"}])
    finally:
        spawn._depth_var.reset(token)
    assert out["error"] == "no_nested_fanout"


# -- nested delegation (synchronous, fan-out placed, cascade on cancel) ---------------------------------------


def _nested_rig(monkeypatch: pytest.MonkeyPatch, *, finish: bool) -> tuple[_DB, dict[str, Any]]:
    db = _DB({"host": None, "c": "host", "g0": "c", "g1": "c"})
    seen: dict[str, Any] = {"stopped": [], "submits": []}
    monkeypatch.setattr(spawn, "_state_db", lambda: db)
    monkeypatch.setattr(spawn, "_NESTED_POLL_S", 0.01)
    monkeypatch.setattr(
        spawn, "_resolve_child_scope", lambda **kw: {"child_tools": [], "child_manifest": None, "child_agent_id": "w"}
    )
    monkeypatch.setattr(
        spawn, "route_brief", lambda brief, **kw: spawn.BriefRoute(kw.get("brief_index", 0), "fanout", "R4", "fresh")
    )
    monkeypatch.setattr(d, "capacity_refusal", lambda capacity=None: None)

    def submit(**kw: Any):
        seen["submits"].append(kw)
        if finish:
            db.status.update({"g0": "completed", "g1": "error"})
        return (
            [
                {"brief_index": 0, "child_session_id": "g0", "status": "launching"},
                {"brief_index": 1, "child_session_id": "g1", "status": "launching"},
            ],
            [],
            [],
        )

    monkeypatch.setattr(spawn, "_submit_fanout", submit)
    monkeypatch.setattr(delegation_tools, "get_delegation_result", lambda csid: {"ok": True, "child_session_id": csid})
    monkeypatch.setattr(spawn, "_stop_nested_children", lambda ids, reason: seen["stopped"].append((tuple(ids), reason)))
    return db, seen


def test_nested_delegation_waits_and_returns_results_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, seen = _nested_rig(monkeypatch, finish=True)
    cfg = SimpleNamespace(max_delegation_depth=3, delegate_child_timeout_s=5, fanout_mode="auto")
    out = spawn._run_nested_delegation(
        briefs=[{"task": "a"}, {"task": "b"}, "junk"],
        parent_ctx={"parent_session_id": "c", "parent_tools": []},
        config=cfg,
        max_iterations=16,
    )
    assert [r.get("child_session_id") for r in out[:2]] == ["g0", "g1"]
    assert out[2]["error"] == "malformed_brief"
    assert seen["submits"][0]["nested"] is True and seen["stopped"] == []


def test_nested_delegation_cascades_a_stop_when_the_delegator_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, seen = _nested_rig(monkeypatch, finish=False)
    cancel = threading.Event()
    cancel.set()
    cfg = SimpleNamespace(max_delegation_depth=3, delegate_child_timeout_s=5, fanout_mode="auto")
    spawn._run_nested_delegation(
        briefs=[{"task": "a"}, {"task": "b"}],
        parent_ctx={"parent_session_id": "c", "parent_tools": [], "cancel_event": cancel},
        config=cfg,
        max_iterations=16,
    )
    assert seen["stopped"] == [(("g0", "g1"), "fanout_stopped")]


def test_nested_wait_ends_when_the_delegator_itself_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _DB({"c": "host", "g0": "c"})
    monkeypatch.setattr(spawn, "_state_db", lambda: db)
    monkeypatch.setattr(spawn, "_NESTED_POLL_S", 0.01)
    db.status["c"] = "stopped"
    import time

    assert spawn._await_nested_children(["g0"], deadline=time.monotonic() + 5, delegator_session_id="c") == "stopped"
    db.status["c"] = "active"
    assert spawn._await_nested_children(["g0"], deadline=time.monotonic() + 0.05, delegator_session_id="c") == (
        "child_timeout"
    )
    db.status["g0"] = "paused_quota"  # a parked child is not waited on (bottom-up park owns it)
    assert spawn._await_nested_children(["g0"], deadline=time.monotonic() + 5, delegator_session_id="c") is None


def test_fanout_child_parts_carry_the_grant_and_one_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    """The REAL ``_fanout_child_parts`` (definition / gate builders doubled): a granted depth-2 child's
    definition receives the grant, its gate entry admits delegate_* and stores depth 2, and its MCP
    dispatch Context runs at that same depth."""
    from scigent.delegation import agent_defs
    from scigent.kernel import gates

    captured: dict[str, Any] = {}

    def build(manifest, *, brief, config, tools, delegation_granted=()):
        captured["granted"] = tuple(delegation_granted)
        return SimpleNamespace(name="scigent-data", prompt="P", tools=tools)

    monkeypatch.setattr(agent_defs, "persona_builtin_tools", lambda manifest, config: ("Read",))
    monkeypatch.setattr(agent_defs, "prompt_inputs_from_agent", lambda child: None)
    monkeypatch.setattr(agent_defs, "build_agent_definition", build)
    monkeypatch.setattr(gates, "build_child_tool_gate", lambda child, **kw: SimpleNamespace(decide=None))

    class _Child:
        session_id = "g"
        _skill_scope = None

        def worker_dispatch_kwargs(self) -> dict[str, Any]:
            return {}

        def publish_worker_dispatch_context(self) -> None:
            spawn.set_parent_context(parent_session_id=self.session_id, parent_tools=[])

    scope = {
        "child_tools": [_tool("probe"), _tool("delegate_task")],
        "child_manifest": None,
        "child_agent_id": "data",
        "delegation_granted": ["delegate_task"],
    }
    definition, _dispatch, entry, _ = spawn._fanout_child_parts(
        child=_Child(), scope=scope, config=SimpleNamespace(delegate_child_timeout_s=60), brief_id="b",
        child_session_id="g", dispatch_prompt="BRIEF", description="d", context="fresh",
        run_in_background=True, bounded=8, brief_row_id=None, tree_deadline=None, depth=2,
    )  # fmt: skip
    assert captured["granted"] == ("delegate_task",)
    assert "mcp__scigent_tools__delegate_task" in definition.tools
    assert entry.depth == 2 and "delegate_task" in entry.allowed_mcp_tools
    assert entry.dispatch.ctx.run(spawn._current_depth) == 2
