"""Workstream D: the spawn-path integration of process B, driven through the ``delegate_parallel`` /
``delegate_task`` tool entries (no Postgres: ``spawn_support.FakeDB``; no CLI: a recording supervisor).

Covers the routing predicate R0-R4 and the mixed-call split, pre-minted rows (``fanout_state='minted'``
→ derived ``launching``), the combined handle envelope, submit-failure refusals through the terminal
CAS, stop / resume / get-result semantics for B children, the legacy child runtime envelope
(capacity permit + ``LIVE_SESSION_ELIGIBLE``), and the Q-11 in-host route.
"""

from __future__ import annotations

import types
from typing import Any

import pytest
from spawn_fanout.spawn_support import FakeDB, Harness, tool

from scigent.config import ScigentConfig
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
        name=f"scigent-w-{kw['brief_id']}", description="d", prompt="WORKERMARK", tools=("Read",)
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
        allowed_builtin_tools=frozenset({"Read"}),
        allowed_mcp_tools=frozenset(),
        dispatch=None,  # type: ignore[arg-type]
        allow_fork_subagent=kw["context"] == "inherit",
    )
    return definition, dispatch, entry, frozenset({"Read"})


@pytest.fixture
def fresh_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "fresh")
    for name in ("SCIGENT_FANOUT_MEMO", "SCIGENT_FANOUT_REVIEW", "SCIGENT_FANOUT_PARK", "SCIGENT_FANOUT_SINGLE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, fresh_env: None) -> tuple[Harness, RecordingSupervisor]:
    h = Harness(monkeypatch)
    sup = RecordingSupervisor()
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _fake_parts)
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: sup)
    monkeypatch.setattr(fanout, "current_fanout_supervisor", lambda: sup)
    monkeypatch.setattr(h.spawn, "_host_fork_inputs", lambda sid: ("sdk-host", None, "/work"))
    return h, sup


# -- routing predicate ---------------------------------------------------------------------------------


def _cfg(**kw: Any) -> ScigentConfig:
    return ScigentConfig(**kw)


@pytest.mark.parametrize(
    ("cfg", "manifest", "tools", "want"),
    [
        ({"fanout_mode": "legacy"}, None, ["read_file"], ("legacy", "R0")),
        ({"fanout_mode": "fresh"}, None, ["read_file"], ("fanout", "R4")),
        ({"fanout_mode": "fresh", "reviewer_enabled": True}, "review", ["read_file"], ("legacy", "R2")),
        ({"fanout_mode": "fresh", "reviewer_enabled": True, "fanout_review": True}, "review", [], ("fanout", "R4")),
        ({"fanout_mode": "fresh", "reviewer_enabled": False}, "review", [], ("fanout", "R4")),
        ({"fanout_mode": "fresh"}, None, ["run_script"], ("legacy", "R3")),
        ({"fanout_mode": "fresh", "fanout_park": True}, None, ["run_script"], ("fanout", "R4")),
        ({"fanout_mode": "auto"}, None, ["read_file"], ("fanout", "R4")),
    ],
)
def test_route_brief_rules(cfg: dict, manifest: str | None, tools: list[str], want: tuple) -> None:
    from scigent.delegation.spawn import route_brief

    man = types.SimpleNamespace(review_gates=["post_exec"] if manifest == "review" else [])
    route = route_brief(
        {"task": "t", "context": "inherit"},
        scope={"child_tools": [tool(n) for n in tools]},
        config=_cfg(**cfg),
        persona_manifest=man,
        brief_index=3,
    )
    assert (route.route, route.rule) == want and route.brief_index == 3 and route.context == "inherit"


def test_route_single_delegate_requires_flags_and_live_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn

    scope = {"child_tools": [tool("read_file")], "child_manifest": None}
    kw = dict(persona="", scope=scope, host_session_id="host")
    on = _cfg(fanout_single=True, persistent_sessions=True)
    assert spawn.route_single_delegate(background=True, config=_cfg(), **kw) == "legacy"
    assert spawn.route_single_delegate(background=False, config=on, **kw) == "legacy"
    monkeypatch.setattr(spawn, "_live_host_session", lambda sid: None)
    assert spawn.route_single_delegate(background=True, config=on, **kw) == "legacy"
    # A live host without this persona's definition (no Q-11 agents registered at its spawn) → legacy.
    monkeypatch.setattr(spawn, "_live_host_session", lambda sid: object())
    assert spawn.route_single_delegate(background=True, config=on, **kw) == "legacy"
    host = types.SimpleNamespace(options=types.SimpleNamespace(agents={"scigent-delegated_worker": object()}))
    monkeypatch.setattr(spawn, "_live_host_session", lambda sid: host)
    assert spawn.route_single_delegate(background=True, config=on, **kw) == "in_host"
    assert spawn.route_single_delegate(background=True, config=on, **{**kw, "persona": "librarian"}) == "legacy"
    park = {**kw, "scope": {"child_tools": [tool("run_script")], "child_manifest": None}}
    assert spawn.route_single_delegate(background=True, config=on, **park) == "legacy"


# -- delegate_parallel through the tool entry --------------------------------------------------------------


def test_fresh_mode_mints_rows_and_submits_one_request(harness: tuple[Harness, RecordingSupervisor]) -> None:
    h, sup = harness
    out = h.delegate_parallel([{"task": "alpha", "persona": "lit"}, {"task": "beta"}])

    assert out["ok"] and out["n_launched"] == 2 and out["n_refused"] == 0 and "warnings" not in out
    assert [t["status"] for t in out["tasks"]] == ["launching", "launching"]
    assert [t["brief_index"] for t in out["tasks"]] == [0, 1]
    assert h.legacy_launches == []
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


def test_mixed_call_is_split_and_merged_in_brief_order(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    h.scopes["scripter"] = {"tools": [tool("run_script")]}
    out = h.delegate_parallel(
        [{"task": "b0"}, {"task": "b1", "persona": "scripter"}, "junk", {"task": "b3"}, {"task": "b4", "persona": "bogus"}]
    )
    assert [(t["brief_index"], t["status"]) for t in out["tasks"]] == [
        (0, "launching"),
        (1, "running"),
        (3, "launching"),
    ]
    assert [r["brief_index"] for r in out["refusals"]] == [2, 4]
    assert len(h.legacy_launches) == 1 and h.legacy_launches[0]["task_brief"] == "b1"
    (req,) = sup.requests
    assert [s.dispatch.prompt for s in req.children] == ["b0", "b3"]
    # One shared tree deadline across the legacy and B halves.
    assert req.tree_deadline_monotonic == h.legacy_launches[0]["tree_deadline"]


def test_inherit_downgraded_in_fresh_mode_with_warning(harness: tuple[Harness, RecordingSupervisor]) -> None:
    h, sup = harness
    out = h.delegate_parallel([{"task": "x", "context": "inherit"}])
    assert out["warnings"] and sup.requests[0].children[0].context == "fresh"
    assert h.db.runtime(out["tasks"][0]["child_session_id"])["context"] == "fresh"


def test_fork_mode_dispatches_foreground_and_keeps_inherit(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "auto")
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


# -- stop / resume / get-result for B children -------------------------------------------------------------


def test_stop_delegation_routes_a_b_child_to_stop_task(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    sid = h.delegate_parallel([{"task": "a"}])["tasks"][0]["child_session_id"]
    monkeypatch.setattr(h.spawn, "_is_delegation_descendant", lambda db, c, host: True)
    out = h.spawn.stop_delegation(child_session_id=sid)
    assert out["state"] == "stopping" and out["stopped"] is False and out["resumable"] is False
    assert sup.stopped == [(sid, "fanout_stopped")] and h.db.stop_marks == [sid]


def test_stop_descendants_includes_b_children(
    harness: tuple[Harness, RecordingSupervisor], monkeypatch: pytest.MonkeyPatch
) -> None:
    h, sup = harness
    sid = h.delegate_parallel([{"task": "a"}])["tasks"][0]["child_session_id"]
    monkeypatch.setattr(h.spawn, "delegated_descendant_states", lambda host, **k: {sid: "active"})
    assert h.spawn._stop_fanout_descendants("host") == [sid] and sup.host_stops == ["host"]


def test_resume_refused_for_fanout_child(harness: tuple[Harness, RecordingSupervisor]) -> None:
    h, _ = harness
    sid = h.delegate_parallel([{"task": "a"}])["tasks"][0]["child_session_id"]
    h.db.rows[sid]["status"] = "interrupted"
    out = h.spawn.resume_delegation(child_session_id=sid)
    assert out["ok"] is False and out["error"] == "resume_not_supported_for_fanout"


# -- legacy child runtime envelope -------------------------------------------------------------------------


def test_legacy_child_holds_permit_and_is_not_live_eligible(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn
    from scigent.model.providers import worker_process
    from scigent.runtime import capacity

    events: list[str] = []

    class Permit:
        def release(self) -> None:
            events.append("release")

    class Sem:
        def acquire(self, weight: float, *, kind: str) -> Permit:
            events.append(f"acquire:{kind}")
            return Permit()

    cap = types.SimpleNamespace(semaphore=Sem(), ephemeral_weight_mb=lambda: 300.0)
    monkeypatch.setattr(capacity, "get_capacity_manager", lambda *a, **k: cap)

    @spawn._scoped_legacy_child
    def inner(**kw: Any) -> dict[str, Any]:
        events.append(f"eligible={worker_process.LIVE_SESSION_ELIGIBLE.get()}")
        return {"ok": True}

    cfg = ScigentConfig(persistent_sessions=True, capacity_manager=True)
    assert inner(config=cfg) == {"ok": True}
    assert events == ["acquire:legacy_child", "eligible=False", "release"]
    assert worker_process.LIVE_SESSION_ELIGIBLE.get() is True  # token-reset: the caller is untouched


def test_legacy_child_capacity_timeout_is_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn
    from scigent.runtime import capacity

    class Sem:
        def acquire(self, weight: float, *, kind: str) -> Any:
            raise capacity.CapacityTimeout(kind=kind, weight_mb=weight, waited_s=1.5)

    cap = types.SimpleNamespace(semaphore=Sem(), ephemeral_weight_mb=lambda: 300.0)
    monkeypatch.setattr(capacity, "get_capacity_manager", lambda *a, **k: cap)
    ran: list[bool] = []
    wrapped = spawn._scoped_legacy_child(lambda **kw: ran.append(True) or {"ok": True})
    out = wrapped(config=ScigentConfig(capacity_manager=True))
    assert out["ok"] is False and out["error"] == "capacity_busy" and ran == []


# -- Q-11 in-host single delegate ------------------------------------------------------------------------


class _InHost:
    def __init__(self) -> None:
        self.minted: list[Any] = []

    def mint(self, spec: Any) -> None:
        self.minted.append(spec)


def test_delegate_task_in_host_route_mints_and_returns_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import fanout_prompts

    h = Harness(monkeypatch)
    monkeypatch.setenv("SCIGENT_FANOUT_SINGLE", "1")
    monkeypatch.setenv("SCIGENT_PERSISTENT_SESSIONS", "1")
    monkeypatch.setattr(h.spawn, "_fanout_child_parts", _fake_parts)
    host = types.SimpleNamespace(options=types.SimpleNamespace(agents={"scigent-delegated_worker": object()}))
    monkeypatch.setattr(h.spawn, "_live_host_session", lambda sid: host)
    monkeypatch.setattr(
        "scigent.delegation.agent_defs.render_child_runtime_block",
        lambda *, child_session_id, persona, config=None, role="delegate": f"## L10 {child_session_id} {persona}",
    )
    in_host = _InHost()
    sup = types.SimpleNamespace(in_host=lambda sid, create=False: in_host)
    monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: sup)
    monkeypatch.setattr(h.spawn, "_spawn_background_child", lambda **k: pytest.fail("legacy rail used"))

    out = h.spawn.delegate_task(task_brief="look it up", background=True)
    (spec,) = in_host.minted
    assert out["ok"] and out["status"] == "running" and out["child_session_id"] == spec.child_session_id
    assert out["background_task_id"] == spec.background_task_id
    assert out["dispatch_directive"] == fanout_prompts.render_host_single_directive(
        brief_id=spec.brief_id, subagent_type=spec.dispatch.subagent_type
    )
    rt = h.db.runtime(spec.child_session_id)
    assert rt["mode"] == "in_host" and rt["fanout_id"] == "host:host" and rt["fanout_state"] == "minted"
    assert h.db.messages.get(spec.child_session_id) is None  # the fallback kernel writes the brief itself
    # Q-11 steps 1/4: the host's PER-PERSONA definition, and this child's L10 block ahead of the brief.
    assert spec.dispatch.subagent_type == "scigent-delegated_worker" and spec.dispatch.run_in_background
    assert spec.dispatch.prompt.startswith(f"## L10 {spec.child_session_id} delegated_worker\n\n")
    assert spec.dispatch.prompt.endswith("look it up")

    # Q-11 step 7: the legacy fallback re-uses the SAME row and is one-shot.
    handle = spec.legacy_fallback()
    assert handle["background_task_id"] == spec.background_task_id
    (launch,) = h.legacy_launches
    assert launch["prebuilt_child"] is h.constructed[0] and launch["task_id"] == spec.background_task_id
    assert h.db.runtime(spec.child_session_id)["fanout_state"] is None
    assert spec.legacy_fallback() is None and len(h.legacy_launches) == 1


def test_delegate_task_without_flags_never_probes_in_host(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch)
    for name in ("SCIGENT_FANOUT_SINGLE", "SCIGENT_PERSISTENT_SESSIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(h.spawn, "route_single_delegate", lambda **k: pytest.fail("Q-11 routed with flags off"))
    spawned: list[dict] = []
    monkeypatch.setattr(h.spawn, "_spawn_background_child", lambda **k: spawned.append(k) or {"ok": True})
    assert h.spawn.delegate_task(task_brief="x", background=True) == {"ok": True} and len(spawned) == 1


def test_fake_db_cas_contract() -> None:
    db = FakeDB()
    db.insert_child("c", "host", "p")
    kw = dict(expected_status="active", status="completed", exit_reason="completion", iterations_used=None)
    assert db.finalize_deferred_delegate_outcome("c", **kw) is True
    assert db.finalize_deferred_delegate_outcome("c", **kw) is False


def _real_parts(monkeypatch: pytest.MonkeyPatch, *, context: str, meta: bool) -> tuple[Any, Any, Any, Any]:
    """The REAL ``spawn._fanout_child_parts`` with E's / C's builders doubled."""
    import types as _t

    from scigent.delegation import agent_defs, spawn
    from scigent.kernel import gates

    monkeypatch.setattr(agent_defs, "persona_builtin_tools", lambda manifest, config: ("Read",))
    monkeypatch.setattr(agent_defs, "prompt_inputs_from_agent", lambda child: None)
    monkeypatch.setattr(
        agent_defs,
        "build_agent_definition",
        lambda manifest, *, brief, config, tools: _t.SimpleNamespace(name="scigent-data", prompt="PERSONA-PROMPT", tools=tools),
    )
    monkeypatch.setattr(gates, "build_child_tool_gate", lambda child, **kw: _t.SimpleNamespace(decide=None))
    published: list[str] = []

    class _Child:
        session_id = "child-x"
        _skill_scope = None

        def worker_dispatch_kwargs(self) -> dict[str, Any]:
            return {"registry_lookup": (lambda q: [])} if meta else {}

        def publish_worker_dispatch_context(self) -> None:
            published.append(self.session_id)
            spawn.set_parent_context(parent_session_id=self.session_id, parent_tools=[])

    config = _t.SimpleNamespace(delegate_child_timeout_s=60)
    out = spawn._fanout_child_parts(
        child=_Child(), scope={"child_tools": [], "child_manifest": None, "child_agent_id": "data"}, config=config,
        brief_id="b1", child_session_id="child-x", dispatch_prompt="THE BRIEF", description="d",
        context=context, run_in_background=False, bounded=8, brief_row_id=None, tree_deadline=None,
    )  # fmt: skip
    assert published == ["child-x"]
    return out


def test_inherit_brief_dispatches_the_fork_subagent_with_the_persona_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn

    _definition, dispatch, entry, _ = _real_parts(monkeypatch, context="inherit", meta=False)
    assert dispatch.subagent_type == spawn.FORK_SUBAGENT_TYPE == "fork"
    assert dispatch.prompt.startswith("PERSONA-PROMPT") and dispatch.prompt.endswith("THE BRIEF")
    assert entry.allow_fork_subagent is True
    _definition, fresh, entry, _ = _real_parts(monkeypatch, context="fresh", meta=False)
    assert fresh.subagent_type == "scigent-data" and fresh.prompt == "THE BRIEF" and not entry.allow_fork_subagent


def test_fanout_child_dispatch_context_is_the_childs_and_request_tool_is_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn

    _d, _s, entry, _ = _real_parts(monkeypatch, context="fresh", meta=True)
    ctx = entry.dispatch.ctx
    assert ctx.run(spawn._resolve_parent_context)["parent_session_id"] == "child-x"
    assert entry.dispatch.run_tool_on_behalf is not None  # request_tool is wired (and gated)
    _d, _s, entry, _ = _real_parts(monkeypatch, context="fresh", meta=False)
    assert entry.dispatch.run_tool_on_behalf is None  # no meta pair → nothing to run on behalf
