"""Workstream D: the spawn-path integration of process B, driven through the ``delegate_parallel`` /
``delegate_task`` tool entries (no Postgres: ``spawn_support.FakeDB``; no CLI: a recording supervisor).

Covers the per-brief router (placement and its fallbacks), pre-minted rows (``fanout_state='minted'``
→ derived ``launching``), the combined handle envelope, submit-failure refusals through the terminal
CAS, stop / get-result semantics for B children, the same-process route and its new-process fallback,
and the foreground wait.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from spawn_fanout.spawn_support import FakeDB, Harness, tool

from scigent.delegation import fanout
from scigent.delegation.agent_defs import AgentDefinitionSpec
from scigent.delegation.fanout_gate import ChildGateEntry, DispatchSpec


class RecordingSupervisor:
    def __init__(self, *, fail: bool = False, statuses: dict[int, str] | None = None) -> None:
        self.requests: list[Any] = []
        self.fail = fail
        self.statuses = statuses or {}
        self.owned: set[str] = set()
        self.stopped: list[tuple[str, str]] = []
        self.host_stops: list[str] = []

    def submit(self, request: Any) -> fanout.FanoutHandle:
        if self.fail:
            raise RuntimeError("B could not start")
        self.requests.append(request)
        tasks = []
        for k, spec in enumerate(request.children):
            self.owned.add(spec.child_session_id)
            tasks.append({"child_session_id": spec.child_session_id, "status": self.statuses.get(k, "minted")})
        return fanout.FanoutHandle(fanout_id=request.fanout_id, creation="fresh", tasks=tuple(tasks))

    def owns_child(self, child_session_id: str) -> bool:
        return child_session_id in self.owned

    def stop_child(self, child_session_id: str, reason: str = "fanout_stopped") -> bool:
        self.stopped.append((child_session_id, reason))
        return True

    def stop_host(self, host_session_id: str, reason: str = "fanout_stopped") -> int:
        self.host_stops.append(host_session_id)
        return len(self.owned)


def _fake_parts(**kw: Any) -> tuple[Any, Any, Any, frozenset[str]]:
    definition = AgentDefinitionSpec(
        name=f"scigent-w-{kw['brief_id']}", description="d", prompt="WORKERMARK", tools=()
    )
    dispatch = DispatchSpec(
        brief_id=kw["brief_id"],
        subagent_type=definition.name,
        prompt=kw["dispatch_prompt"],
        description=kw["description"],
        run_in_background=kw["run_in_background"],
    )
    entry = ChildGateEntry(
        child_session_id=kw["child_session_id"],
        brief_id=kw["brief_id"],
        tool_gate=None,
        allowed_mcp_tools=frozenset(),
        dispatch=None,  # type: ignore[arg-type]
        allow_fork_subagent=kw["context"] == "inherit",
    )
    return definition, dispatch, entry


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[Harness, RecordingSupervisor]:
    h = Harness(monkeypatch)
    sup = RecordingSupervisor()
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _fake_parts)
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: sup)
    monkeypatch.setattr(fanout, "current_fanout_supervisor", lambda: sup)
    monkeypatch.setattr(h.spawn, "_host_fork_inputs", lambda sid: ("sdk-host", None, "/work"))
    return h, sup


# -- routing predicate ---------------------------------------------------------------------------------


def _live(agents: dict[str, Any]) -> Any:
    return types.SimpleNamespace(options=types.SimpleNamespace(agents=agents))


def _route(monkeypatch: pytest.MonkeyPatch, live: Any, brief: dict[str, Any], *, foreground: bool = False) -> Any:
    from scigent.delegation import spawn

    monkeypatch.setattr(spawn, "_live_host_session", lambda sid: live)
    scope = {"child_tools": [tool("read_file")], "child_agent_id": "delegated_worker"}
    return spawn.route_brief(brief, scope=scope, host_session_id="host", foreground=foreground, brief_index=3)


def test_route_brief_honours_new_process_without_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    route = _route(monkeypatch, None, {"task": "t", "placement": "new_process", "context": "inherit"})
    assert (route.placement, route.context, route.fallback, route.brief_index) == ("new_process", "inherit", None, 3)


def test_route_brief_runs_same_process_when_a_registered_definition_covers_the_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = types.SimpleNamespace(tools=["mcp__scigent_tools__read_file", "mcp__scigent_tools__find_tools"])
    route = _route(monkeypatch, _live({"scigent-delegated_worker": worker}), {"task": "t"})
    assert (route.placement, route.context, route.fallback) == ("same_process", "fresh", None)


@pytest.mark.parametrize(
    ("live", "brief", "foreground", "why"),
    [
        (None, {"task": "t"}, False, "no live Claude Code process"),
        (_live({}), {"task": "t"}, False, "covers this brief's tools"),
        (_live({"scigent-delegated_worker": types.SimpleNamespace(tools=[])}), {"task": "t"}, False, "covers"),
        (_live({}), {"task": "t", "context": "inherit"}, False, "fork of this conversation"),
        (_live({}), {"task": "t"}, True, "foreground call"),
    ],
)
def test_route_brief_falls_back_to_a_new_process(
    monkeypatch: pytest.MonkeyPatch, live: Any, brief: dict[str, Any], foreground: bool, why: str
) -> None:
    from scigent.delegation import spawn

    route = _route(monkeypatch, live, brief, foreground=foreground)
    assert route.placement == "new_process" and why in route.fallback
    assert spawn._fallback_warning(route).startswith("brief 3: placement same_process fell back to new_process (")


# -- delegate_parallel through the tool entry --------------------------------------------------------------


def test_fresh_mode_mints_rows_and_submits_one_request(harness: tuple[Harness, RecordingSupervisor]) -> None:
    h, sup = harness
    out = h.delegate_parallel([{"task": "alpha", "persona": "lit"}, {"task": "beta"}])

    assert out["ok"] and out["n_launched"] == 2 and out["n_refused"] == 0
    assert [w.split(":")[0] for w in out["warnings"]] == ["brief 0", "brief 1"]  # no live host process
    assert [t["status"] for t in out["tasks"]] == ["launching", "launching"]
    assert [t["brief_index"] for t in out["tasks"]] == [0, 1]
    (req,) = sup.requests
    assert req.mode == "fresh" and req.host_session_id == "host" and req.cwd == "/work"
    assert req.host_sdk_session_id == "sdk-host"
    assert type(req.sink).__name__ == "SessionUpdatesFanoutSink"
    for task, spec in zip(out["tasks"], req.children, strict=True):
        sid = task["child_session_id"]
        assert spec.child_session_id == sid and spec.background_task_id == task["background_task_id"]
        rt = h.db.runtime(sid)
        assert rt["fanout_state"] == "minted" and rt["backend"] == "cc_subagent" and rt["fanout_id"] == req.fanout_id
        assert rt["brief_id"] == spec.brief_id and rt["mode"] == "fresh" and rt["context"] == "fresh"
        assert rt["background_task_id"] == spec.background_task_id and rt["rollup_cost_to_parent"] is True
        # The legacy brief prefix + the dispatched brief as the child's first user row.
        assert rt["brief"].startswith("You are a delegated worker spawned by parent session host.")
        assert h.db.messages[sid] == [{"role": "user", "turn_id": 1, "content": spec.dispatch.prompt}]
        assert spec.brief_row_id is not None and spec.dispatch.run_in_background is True
        assert spec.user_id_int == 7
    assert req.children[0].dispatch.prompt == "alpha" and req.children[0].persona == "lit"


def test_minted_row_presents_as_launching(harness: tuple[Harness, RecordingSupervisor]) -> None:
    from scigent.delegation.child_sessions import delegate_child_patch

    h, _ = harness
    out = h.delegate_parallel([{"task": "alpha"}])
    row = h.db.get_session(out["tasks"][0]["child_session_id"])
    patch = delegate_child_patch(row)
    assert patch["current_task_status"] == "launching" and patch["busy"] is True
    assert "last_message_preview" not in patch and "session_name" not in patch


def test_review_persona_fans_out_and_refusals_keep_brief_order(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    monkeypatch.setenv("SCIGENT_REVIEWER_ENABLED", "1")
    h.scopes["scripter"] = {"manifest": types.SimpleNamespace(review_gates=["pre_exec"], model=None)}
    out = h.delegate_parallel(
        [{"task": "b0"}, {"task": "b1", "persona": "scripter"}, "junk", {"task": "b3"}, {"task": "b4", "persona": "bogus"}]
    )
    assert [(t["brief_index"], t["status"]) for t in out["tasks"]] == [
        (0, "launching"),
        (1, "launching"),
        (3, "launching"),
    ]
    assert [r["brief_index"] for r in out["refusals"]] == [2, 4]
    (req,) = sup.requests
    assert [s.dispatch.prompt for s in req.children] == ["b0", "b1", "b3"]


def test_fork_mode_dispatches_foreground_and_keeps_inherit(harness: tuple[Harness, RecordingSupervisor]) -> None:
    h, sup = harness
    h.delegate_parallel([{"task": "x", "context": "inherit"}, {"task": "y"}])
    (req,) = sup.requests
    assert req.mode == "fork"
    assert [c.context for c in req.children] == ["inherit", "fresh"]
    assert all(c.dispatch.run_in_background is False for c in req.children)  # S3b: fork = foreground
    assert req.children[0].gate_entry.allow_fork_subagent and not req.children[1].gate_entry.allow_fork_subagent


def test_submit_failure_refuses_and_stamps_rows_through_the_cas(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, _ = harness
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: RecordingSupervisor(fail=True))
    out = h.delegate_parallel([{"task": "a"}, {"task": "b"}])
    assert out["n_launched"] == 0 and [r["error"] for r in out["refusals"]] == ["fanout_dispatch_failed"] * 2
    for r in out["refusals"]:
        assert h.db.rows[r["child_session_id"]]["status"] == "error"
    assert [won for *_, won in h.db.cas_calls] == [True, True]


def test_capacity_refused_children_are_reported_as_refusals(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, _ = harness
    sup = RecordingSupervisor(statuses={1: "fanout_capacity_timeout"})
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: sup)
    out = h.delegate_parallel([{"task": "a"}, {"task": "b"}])
    assert [t["brief_index"] for t in out["tasks"]] == [0]
    assert out["refusals"][0]["brief_index"] == 1 and out["refusals"][0]["error"] == "fanout_capacity_timeout"


def test_uncompilable_child_is_refused_and_never_submitted(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness

    def broken(**kw: Any) -> Any:
        raise RuntimeError("no definition")

    monkeypatch.setattr(h.spawn, "_fanout_child_parts", broken)
    out = h.delegate_parallel([{"task": "a"}])
    assert sup.requests == [] and out["refusals"][0]["error"] == "fanout_dispatch_failed"
    assert h.db.outcomes == [(out["refusals"][0]["child_session_id"], "error", "fanout_dispatch_failed")]


# -- stop / get-result for B children -------------------------------------------------------------


def test_stop_delegation_routes_a_b_child_to_stop_task(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    sid = h.delegate_parallel([{"task": "a"}])["tasks"][0]["child_session_id"]
    monkeypatch.setattr(h.spawn, "_is_delegation_descendant", lambda db, c, host: True)
    out = h.tools.stop_delegation(child_session_id=sid)
    assert out["state"] == "stopping" and out["stopped"] is False
    assert sup.stopped == [(sid, "fanout_stopped")] and h.db.stop_marks == [sid]


def test_stop_descendants_includes_b_children(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    sid = h.delegate_parallel([{"task": "a"}])["tasks"][0]["child_session_id"]
    monkeypatch.setattr(h.spawn, "delegated_descendant_states", lambda host, **k: {sid: "active"})
    assert h.spawn.stop_delegated_descendants("host") == [sid] and sup.host_stops == ["host"]


# -- same-process children, their new-process fallback, and the foreground wait ----------------------


class _InHost:
    def __init__(self) -> None:
        self.minted: list[Any] = []

    def mint(self, spec: Any) -> None:
        self.minted.append(spec)


class _InHostSupervisor(RecordingSupervisor):
    def __init__(self) -> None:
        super().__init__()
        self.delegates = _InHost()

    def in_host(self, sid: str, create: bool = False) -> _InHost:
        return self.delegates


def _same_process_harness(monkeypatch: pytest.MonkeyPatch) -> tuple[Harness, _InHostSupervisor]:
    h = Harness(monkeypatch)
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _fake_parts)
    monkeypatch.setattr(h.spawn, "_host_fork_inputs", lambda sid: ("sdk-host", None, "/work"))
    worker = types.SimpleNamespace(tools=["mcp__scigent_tools__read_file"])
    monkeypatch.setattr(h.spawn, "_live_host_session", lambda sid: _live({"scigent-delegated_worker": worker}))
    monkeypatch.setattr(
        "scigent.delegation.agent_defs.render_child_runtime_block",
        lambda *, child_session_id, persona, config=None, role="delegate": f"## L10 {child_session_id} {persona}",
    )
    sup = _InHostSupervisor()
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: sup)
    return h, sup


def test_delegate_task_same_process_mints_and_returns_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import fanout_prompts

    h, sup = _same_process_harness(monkeypatch)
    out = h.tools.delegate_task(task_brief="look it up", background=True)
    (spec,) = sup.delegates.minted
    assert out["ok"] and out["status"] == "running" and out["child_session_id"] == spec.child_session_id
    assert out["background_task_id"] == spec.background_task_id and "warnings" not in out
    assert out["dispatch_directive"] == fanout_prompts.render_host_single_directive(
        brief_id=spec.brief_id, subagent_type=spec.dispatch.subagent_type
    )
    rt = h.db.runtime(spec.child_session_id)
    assert rt["mode"] == "in_host" and rt["fanout_id"] == "host:host" and rt["fanout_state"] == "minted"
    assert h.db.messages[spec.child_session_id] == [{"role": "user", "turn_id": 1, "content": "look it up"}]
    assert spec.dispatch.subagent_type == "scigent-delegated_worker" and spec.dispatch.run_in_background
    assert spec.dispatch.prompt.startswith(f"## L10 {spec.child_session_id} delegated_worker\n\n")
    assert spec.dispatch.prompt.endswith("look it up")
    assert sup.requests == []

    assert spec.fallback() == {"ok": True}
    (req,) = sup.requests
    (moved,) = req.children
    assert moved.child_session_id == spec.child_session_id and req.mode == "fresh"
    assert moved.dispatch.subagent_type == f"scigent-w-{spec.brief_id}" and moved.dispatch.prompt == "look it up"
    assert spec.fallback() is None and len(sup.requests) == 1


def test_delegate_parallel_splits_same_process_and_new_process_briefs(monkeypatch: pytest.MonkeyPatch) -> None:
    h, sup = _same_process_harness(monkeypatch)
    out = h.delegate_parallel(
        [{"task": "a"}, {"task": "b", "placement": "new_process"}, {"task": "c", "context": "inherit"}]
    )
    assert [t["status"] for t in out["tasks"]] == ["running", "launching", "launching"]
    assert "dispatch_directive" in out["tasks"][0] and "dispatch_directive" not in out["tasks"][1]
    assert [w.split(":")[0] for w in out["warnings"]] == ["brief 2"]
    assert [s.dispatch.prompt.endswith("a") for s in sup.delegates.minted] == [True]
    (req,) = sup.requests
    assert req.mode == "fork" and [c.dispatch.prompt for c in req.children] == ["b", "c"]


def test_failed_same_process_registration_runs_the_row_in_a_new_process(monkeypatch: pytest.MonkeyPatch) -> None:
    h, sup = _same_process_harness(monkeypatch)

    def refuse(spec: Any) -> None:
        raise RuntimeError("swept")

    monkeypatch.setattr(sup.delegates, "mint", refuse)
    out = h.tools.delegate_task(task_brief="x", background=True)
    (req,) = sup.requests
    assert out["ok"] and out["child_session_id"] == req.children[0].child_session_id
    assert out["status"] == "launching" and "dispatch_directive" not in out
    assert "could not take the child" in out["warnings"][0]


def test_foreground_delegate_task_waits_for_the_new_process_child(monkeypatch: pytest.MonkeyPatch) -> None:
    h, sup = _same_process_harness(monkeypatch)
    monkeypatch.setattr(h.spawn, "_is_delegation_descendant", lambda db, c, host: True)
    waited: list[list[str]] = []

    def finish(ids: list[str], **kw: Any) -> None:
        waited.append(ids)
        for sid in ids:
            h.db.rows[sid].update(status="error", exit_reason="child_raised")
            h.db.messages[sid].append({"role": "assistant", "content": "partial findings"})

    monkeypatch.setattr(h.spawn, "_await_nested_children", finish)
    out = h.tools.delegate_task(task_brief="need it now", background=False)
    (req,) = sup.requests
    (child,) = req.children
    assert waited == [[child.child_session_id]] and sup.delegates.minted == []
    assert child.publish_finished is False
    assert out["child_session_id"] == child.child_session_id and out["text"] == "partial findings"
    assert out["ok"] is False and out["exit_reason"] == "child_raised"
    assert "foreground call" in out["warnings"][0]


def test_foreground_fork_deferred_to_the_host_turn_is_stopped_not_awaited(monkeypatch: pytest.MonkeyPatch) -> None:
    h, sup = _same_process_harness(monkeypatch)
    monkeypatch.setattr(h.spawn, "_is_delegation_descendant", lambda db, c, host: True)
    monkeypatch.setattr(fanout, "current_fanout_supervisor", lambda: sup)
    submit = sup.submit

    def deferred(request: Any) -> fanout.FanoutHandle:
        handle = submit(request)
        return fanout.FanoutHandle(
            fanout_id=handle.fanout_id,
            creation="fork_deferred",
            tasks=handle.tasks,
            warnings=(fanout.WARN_WAITING_FOR_HOST_TURN,),
        )

    def never(*a: Any, **kw: Any) -> None:
        raise AssertionError("a foreground call must not wait for its own host turn to end")

    monkeypatch.setattr(sup, "submit", deferred)
    monkeypatch.setattr(h.spawn, "_await_nested_children", never)
    out = h.tools.delegate_task(task_brief="fork me", background=False, context="inherit")
    (req,) = sup.requests
    (child,) = req.children
    assert req.mode == "fork" and sup.stopped == [(child.child_session_id, "fanout_dispatch_failed")]
    assert out["child_session_id"] == child.child_session_id
    assert "foreground call" in out["warnings"][0] and out["warnings"][1] == fanout.WARN_WAITING_FOR_HOST_TURN


def test_fake_db_cas_contract() -> None:
    db = FakeDB()
    db.insert_child("c", "host", "p")
    kw = dict(expected_status="active", status="completed", exit_reason="completion", iterations_used=None)
    assert db.finalize_deferred_delegate_outcome("c", **kw) is True
    assert db.finalize_deferred_delegate_outcome("c", **kw) is False


def _real_parts(monkeypatch: pytest.MonkeyPatch, *, context: str, meta: bool) -> tuple[Any, Any, Any]:
    """The REAL ``spawn._fanout_child_parts`` with the definition builder doubled and a stand-in ``ChildSpec``."""
    import types as _t

    from scigent.delegation import agent_defs, spawn

    monkeypatch.setattr(
        agent_defs,
        "build_agent_definition",
        lambda manifest, *, brief, config, tools: _t.SimpleNamespace(name="scigent-data", prompt="PERSONA-PROMPT", tools=tools),
    )
    published: list[str] = []
    ran: list[tuple[str, Any]] = []

    class _Child:
        session_id = "child-x"
        skill_scope = None
        worker_model_override = None

        def dispatch_kwargs(self) -> dict[str, Any]:
            return {"registry_lookup": (lambda q: [])} if meta else {}

        def prompt_layer_inputs(self) -> None:
            return None

        def tool_gate(self, *, brief_text: str, brief_row_id: int | None) -> Any:
            return _t.SimpleNamespace(brief=brief_text)

        def publish_dispatch_context(self) -> None:
            published.append(self.session_id)
            spawn.set_parent_context(parent_session_id=self.session_id, parent_tools=[])

        def run_tool_on_behalf(self, name: str, args: dict[str, Any], gate: Any) -> str:
            ran.append((name, gate.brief))
            return "ran"

    config = _t.SimpleNamespace(delegate_child_timeout_s=60)
    out = spawn._fanout_child_parts(
        child=_Child(), scope={"child_tools": [], "child_manifest": None, "child_agent_id": "data"}, config=config,
        brief_id="b1", child_session_id="child-x", dispatch_prompt="THE BRIEF", description="d",
        context=context, run_in_background=False, bounded=8, brief_row_id=None, tree_deadline=None,
    )  # fmt: skip
    assert published == ["child-x"]
    out[2].ran = ran  # type: ignore[attr-defined]
    return out


def test_inherit_brief_dispatches_the_fork_subagent_with_the_persona_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn

    _definition, dispatch, entry = _real_parts(monkeypatch, context="inherit", meta=False)
    assert dispatch.subagent_type == spawn.FORK_SUBAGENT_TYPE == "fork"
    assert dispatch.prompt.startswith("PERSONA-PROMPT") and dispatch.prompt.endswith("THE BRIEF")
    assert entry.allow_fork_subagent is True
    _definition, fresh, entry = _real_parts(monkeypatch, context="fresh", meta=False)
    assert fresh.subagent_type == "scigent-data" and fresh.prompt == "THE BRIEF" and not entry.allow_fork_subagent


def test_fanout_child_dispatch_context_is_the_childs_and_request_tool_is_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn

    _d, _s, entry = _real_parts(monkeypatch, context="fresh", meta=True)
    ctx = entry.dispatch.ctx
    assert ctx.run(spawn.resolve_parent_context)["parent_session_id"] == "child-x"
    assert asyncio.run(entry.dispatch.run_tool_on_behalf("probe", {"x": 1})) == "ran"
    assert entry.ran == [("probe", "THE BRIEF")]  # request_tool runs through the child's own gate
    _d, _s, entry = _real_parts(monkeypatch, context="fresh", meta=False)
    assert entry.dispatch.run_tool_on_behalf is None  # no meta pair → nothing to run on behalf
