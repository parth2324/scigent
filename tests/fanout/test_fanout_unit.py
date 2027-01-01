"""Unit tests for the fan-out process core (workstream B): no CLI process.

Covers the pure mode table, the BriefBook (dispatch dedup, slot cap, explicit run_in_background),
wave selection, flags-off hooks, the exit sweep's exactly-once guarantee, supervisor admission
(queue / refusal / stop), the S5 guard, Q-11 dispatch-vs-fallback exactly-once and retention.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fanout.fanout_support import CoordinatorTestGate, make_child
from fanout_bridge.bridge_support import FakeStore

from scigent.config import ScigentConfig
from scigent.delegation import fanout
from scigent.delegation.fanout import (
    RETENTION_INDEX_NAME,
    CoordinatorState,
    FanoutRequest,
    FanoutSession,
    FanoutSupervisor,
    FanoutTimers,
    InHostDelegates,
    apply_fanout_retention,
    child_specs_by_brief,
    select_fanout_mode,
)
from scigent.delegation.fanout_bridge import FanoutBridge

# -- pure ---------------------------------------------------------------------------------------


def test_select_fanout_mode_forks_iff_a_brief_inherits() -> None:
    assert select_fanout_mode(["fresh", "fresh"]) == "fresh"
    assert select_fanout_mode(["fresh", "inherit"]) == "fork"
    assert select_fanout_mode([]) == "fresh"


def test_child_specs_by_brief_rejects_duplicates() -> None:
    a, b = make_child("b0"), make_child("b1")
    assert list(child_specs_by_brief([a, b])) == ["b0", "b1"]
    with pytest.raises(ValueError):
        child_specs_by_brief([a, make_child("b0")])


def test_timers_from_config() -> None:
    t = FanoutTimers.from_config(ScigentConfig(child_stall_s=42, turn_stall_s=77))
    assert (t.stall_s, t.coordinator_stall_s) == (42.0, 77.0)


# -- no supervisor --------------------------------------------------------------------------------


def test_hooks_are_noops_without_a_supervisor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fanout, "_SUPERVISOR", None)
    assert fanout.on_host_interrupt("h") == 0
    assert fanout.run_turn_epilogue("h") is None
    assert fanout.on_host_released("h") == 0
    assert fanout.current_fanout_supervisor() is None


# -- session fixtures -----------------------------------------------------------------------------


class _Cap:
    def __init__(self, children: int, max_processes: int = 1) -> None:
        self.children = children
        self.caps = type("Caps", (), {"max_fanout_processes": max_processes})()
        self.overloads = 0

    def effective_children_per_fanout(self) -> int:
        return self.children

    def child_dispatch_allowed(self) -> bool:
        return True

    def admits_new_fanouts(self) -> bool:
        return True

    def record_api_overload(self) -> None:
        self.overloads += 1


def _session(wp_manager: Any, n: int = 3, *, mode: str = "fresh", cap: Any = None, store: FakeStore | None = None,
             published: list | None = None, **req: Any) -> FanoutSession:  # fmt: skip
    store = store or FakeStore()
    specs = [make_child(f"b{k}") for k in range(n)]
    for s in specs:
        store.mint(s.child_session_id)
    request = FanoutRequest(fanout_id="fo-1", host_session_id="host", children=specs, mode=mode, cwd=".", **req)  # type: ignore[arg-type]
    pub = published if published is not None else []
    return FanoutSession(
        request,
        manager=wp_manager,
        capacity=cap,
        timers=FanoutTimers(tick_s=0.05),
        bridge_factory=lambda r: FanoutBridge(
            fanout_id=r.fanout_id,
            parent_session_id=r.host_session_id,
            store=store,
            publish=lambda e: pub.append(e) or True,
        ),
        gate_factory=CoordinatorTestGate,
        store=store,
    )


def test_dispatch_spec_sets_run_in_background_explicitly(wp_manager: Any) -> None:
    fresh = _session(wp_manager, mode="fresh")
    fork = _session(wp_manager, mode="fork")
    assert fresh.dispatch_spec("b0").run_in_background is True
    assert fork.dispatch_spec("b0").run_in_background is False
    assert fresh.dispatch_spec("nope") is None
    assert fresh.dispatch_spec("b0").prompt.startswith("CHILD=b0")


def test_claim_dispatch_dedup_release_and_cap(wp_manager: Any) -> None:
    s = _session(wp_manager, n=4, cap=_Cap(2))
    assert s._next_wave() == ["b0", "b1"]
    assert s.claim_dispatch("b0", "P0") == (False, "brief 'b0' is not released yet; wait for a free slot")
    s._offer(s._next_wave())
    assert s.claim_dispatch("b0", "P0") == (True, "")
    assert s.claim_dispatch("b0", "P0") == (True, "")  # idempotent for the same call
    ok, why = s.claim_dispatch("b0", "P9")
    assert not ok and "already dispatched" in why
    assert s.claim_dispatch("zz", "P1")[0] is False
    assert s.claim_dispatch("b1", "P1") == (True, "")
    assert s._next_wave() == []  # both slots taken
    s.bridge.finalize_child("child-b0", "completed", "completion")
    assert s._next_wave() == ["b2"]
    assert s.claim_dispatch("b0", "P0")[0] is True  # same call id still recognized
    assert s.claim_dispatch("b2", "P2")[0] is False  # not offered yet


def test_deadline_refuses_claim(wp_manager: Any) -> None:
    s = _session(wp_manager, n=1, tree_deadline_monotonic=time.monotonic() - 1)
    s._offer(["b0"])
    ok, why = s.claim_dispatch("b0", "P0")
    assert not ok and "deadline" in why


def test_slot_cap_never_exceeds_cli_hard_cap(wp_manager: Any) -> None:
    s = _session(wp_manager, n=25)
    assert s._slot_cap() == 20


def test_session_tools_are_agent_and_the_relay(wp_manager: Any) -> None:
    s = _session(wp_manager)
    assert s.session_tools() == ["Agent", "SendMessage"]


def test_env_is_mandatory_even_through_a_hook(wp_manager: Any) -> None:
    s = _session(wp_manager, n=3, claude_config_dir="X:/cfg")
    env = s._env({"CLAUDE_CODE_FORK_SUBAGENT": "1", "FOO": "bar"})
    assert env["CLAUDE_CODE_FORK_SUBAGENT"] == ""
    assert env["CLAUDE_CODE_PROMPT_CACHE_TTL"] == env["CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"] == "1h"
    assert env["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] == "3"
    assert env["CLAUDE_CONFIG_DIR"] == "X:/cfg" and env["FOO"] == "bar"


def test_sweep_finalizes_each_child_exactly_once(wp_manager: Any) -> None:
    store, published = FakeStore(), []
    s = _session(wp_manager, n=3, store=store, published=published)
    s.bridge.finalize_child("child-b1", "completed", "completion")

    async def both() -> tuple[list[str], list[str]]:
        return await asyncio.gather(s.sweep("fanout_process_lost"), s.sweep("fanout_stopped"))

    first, second = wp_manager.fanout_loop.call(both(), 10)
    assert sorted(first) == ["child-b0", "child-b2"] and first == second
    assert sorted(e.child_session_id for e in published) == ["child-b0", "child-b1", "child-b2"]
    assert store.rows["child-b0"]["exit_reason"] == "fanout_process_lost"
    assert s.state is CoordinatorState.CLOSED and s.closed.is_set()
    assert sorted(s.gate.forgotten) == ["child-b0", "child-b1", "child-b2"]


def test_stop_child_before_start_finalizes_directly(wp_manager: Any) -> None:
    store = FakeStore()
    s = _session(wp_manager, n=2, store=store)
    assert wp_manager.fanout_loop.call(s.stop_child("child-b0", "interrupted_by_user"), 10) is True
    assert store.rows["child-b0"]["status"] != "active"
    assert s.claim_dispatch("b0", "P0")[0] is False
    assert wp_manager.fanout_loop.call(s.stop_child("child-b0"), 10) is False


def test_s5_guard_stops_a_resumed_or_terminal_task(wp_manager: Any) -> None:
    s = _session(wp_manager, n=1)
    stopped: list[str] = []

    class Client:
        async def stop_task(self, task_id: str) -> None:
            stopped.append(task_id)

    s.client = Client()
    msg = type("TaskStartedMessage", (), {"task_id": "a1", "tool_use_id": "P0"})()
    s._offer(["b0"])
    s.claim_dispatch("b0", "P0")
    loop = wp_manager.fanout_loop
    loop.call(s._s5_guard(msg), 5)
    assert stopped == []
    loop.call(s._s5_guard(msg), 5)  # same task started again = a SendMessage resume
    assert stopped == ["a1"]
    s.bridge.finalize_child("child-b0", "completed", "completion")
    msg2 = type("TaskStartedMessage", (), {"task_id": "a2", "tool_use_id": "P0"})()
    loop.call(s._s5_guard(msg2), 5)
    assert stopped == ["a1", "a2"]


def test_dispatch_timer_reasks_once_then_fails(wp_manager: Any) -> None:
    store = FakeStore()
    s = _session(wp_manager, n=2, store=store)
    s.timers = FanoutTimers(dispatch_s=0.0, tick_s=0.05)
    queries: list[str] = []

    async def fake_query(text: str) -> str:
        queries.append(text)
        return "u"

    s._query = fake_query  # type: ignore[method-assign]
    s.client = object()
    s._offer(["b0", "b1"])
    s.claim_dispatch("b0", "P0")
    s.bridge.handle_hook(
        {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": {"prompt": "BRIEF:b0"}}, "P0"
    )
    loop = wp_manager.fanout_loop
    loop.call(s._tick(), 5)
    assert len(queries) == 1 and "BRIEF:b1" in queries[0] and "BRIEF:b0" not in queries[0]
    loop.call(s._tick(), 5)
    # b1: re-asked once, then dispatch failed; b0: claimed but never started → failed too.
    assert store.rows["child-b1"]["exit_reason"] == "fanout_dispatch_failed"
    assert store.rows["child-b0"]["exit_reason"] == "fanout_dispatch_failed"


def test_result_message_matches_by_uuid_and_feeds_aimd(wp_manager: Any) -> None:
    cap = _Cap(3)
    s = _session(wp_manager, cap=cap)
    s._pending_uuids = {"u1", "u2"}
    s._state = CoordinatorState.DISPATCHING
    res = type(
        "ResultMessage", (), {"user_message_uuids": ["u1"], "user_message_uuid": "u1", "api_error_status": 529}
    )()
    s._on_result(res)
    assert s._pending_uuids == {"u2"} and s.state is CoordinatorState.DISPATCHING and cap.overloads == 1
    s._on_result(type("ResultMessage", (), {"user_message_uuids": None, "user_message_uuid": "u2"})())
    assert s.state is CoordinatorState.WAITING


# -- supervisor -----------------------------------------------------------------------------------


def _supervisor(wp_manager: Any, store: FakeStore, published: list, **cfg: Any) -> FanoutSupervisor:
    return FanoutSupervisor(
        config=ScigentConfig(**cfg),
        manager=wp_manager,
        capacity=_Cap(4, max_processes=1),
        timers=FanoutTimers(tick_s=0.05),
        session_kwargs={
            "bridge_factory": lambda r: FanoutBridge(
                fanout_id=r.fanout_id,
                parent_session_id=r.host_session_id,
                store=store,
                publish=lambda e: published.append(e) or True,
            ),  # fmt: skip
            "gate_factory": CoordinatorTestGate,
            "store": store,
        },
    )


def _request(fid: str, store: FakeStore, briefs: list[str], host: str = "host", mode: str = "fresh") -> FanoutRequest:
    specs = []
    for b in briefs:
        spec = make_child(b)
        spec.child_session_id = f"{fid}-{b}"
        spec.gate_entry.child_session_id = spec.child_session_id
        store.mint(spec.child_session_id)
        specs.append(spec)
    return FanoutRequest(fanout_id=fid, host_session_id=host, children=specs, mode=mode, cwd=".")  # type: ignore[arg-type]


def test_supervisor_queues_refuses_and_stops(wp_manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store, published = FakeStore(), []
    sup = _supervisor(wp_manager, store, published, fanout_queue_per_session=1, fanout_queue_global=1)
    started: list[str] = []
    monkeypatch.setattr(sup, "_launch", lambda s: started.append(s.fanout_id))
    h1 = sup.submit(_request("f1", store, ["b0", "b1"]))
    assert [t["status"] for t in h1.tasks] == ["launching", "launching"] and started == ["f1"]
    h2 = sup.submit(_request("f2", store, ["b0"]))
    assert h2.tasks[0]["status"] == "queued" and fanout.WARN_QUEUED in h2.warnings
    assert json.loads(store.rows["f2-b0"]["delegate_runtime"])["fanout_state"] == "queued"
    h3 = sup.submit(_request("f3", store, ["b0"]))
    assert h3.tasks[0]["status"] == "fanout_capacity_timeout"  # synchronous refusal: no event
    assert store.rows["f3-b0"]["exit_reason"] == "fanout_capacity_timeout"
    assert sup.owns_child("f2-b0") and not sup.owns_child("f3-b0")
    # Host stop: the queued fan-out is swept, the live one's children are stopped (never started → direct).
    assert sup.stop_host("host") == 3
    assert {store.rows[c]["exit_reason"] for c in ("f1-b0", "f1-b1", "f2-b0")} == {"fanout_stopped"}
    assert len(published) == 3 and len({e.child_session_id for e in published}) == 3  # f3 refused: no event
    # Pump: the live session closing starts nothing more (queue now empty).
    sup._on_session_closed(sup._live["f1"])
    assert sup.sessions() == []


def test_fork_without_source_downgrades_to_fresh(wp_manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store, published = FakeStore(), []
    sup = _supervisor(wp_manager, store, published)
    monkeypatch.setattr(sup, "_launch", lambda s: None)
    h = sup.submit(_request("f1", store, ["b0"], mode="fork"))
    assert h.creation == "fresh" and fanout.WARN_NO_FORK_SOURCE in h.warnings


def test_fork_refused_in_handler_is_deferred_to_the_turn_end(wp_manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store, published = FakeStore(), []
    sup = _supervisor(wp_manager, store, published)
    launched: list[str] = []
    monkeypatch.setattr(sup, "_launch", lambda s: launched.append(s.fanout_id))
    req = _request("f1", store, ["b0"], mode="fork")
    req.host_sdk_session_id, req.host_tool_use_id = "00000000-0000-4000-8000-000000000000", "toolu_x"
    req.claude_config_dir = str(Path(os.environ.get("TMP", ".")) / "no-such-cfg")
    sup.timers = FanoutTimers(init_wait_s=0.0)
    h = sup.submit(req)
    assert h.creation == "fork_deferred" and fanout.WARN_WAITING_FOR_HOST_TURN in h.warnings
    assert json.loads(store.rows["f1-b0"]["delegate_runtime"])["launch_wait"] == "host_turn"
    assert sup.deferred_pending("host") and not launched
    monkeypatch.setattr(fanout, "_SUPERVISOR", sup)
    fanout.run_turn_epilogue("host")  # the fork still fails → dispatch failed, exactly once
    assert not sup.deferred_pending("host")
    assert store.rows["f1-b0"]["exit_reason"] == "fanout_dispatch_failed"
    assert len(published) == 1


# -- Q-11 in-host ---------------------------------------------------------------------------------


class _Live:
    def __init__(self) -> None:
        self.routers: list[Any] = []
        self.client = None
        self.lt = None

    def attach_agent_router(self, router: Any) -> None:
        self.routers.append(router)

    def detach_agent_router(self, router: Any) -> None:
        self.routers.remove(router)


def _in_host(store: FakeStore, published: list) -> tuple[InHostDelegates, _Live]:
    live = _Live()
    ih = InHostDelegates(
        "host",
        live,  # type: ignore[arg-type]
        timers=FanoutTimers(dispatch_s=10.0),
        bridge_factory=lambda me: FanoutBridge(
            fanout_id=me.fanout_id,
            parent_session_id="host",
            store=store,
            publish=lambda e: published.append(e) or True,
            mode="in_host",
        ),  # fmt: skip
        gate_factory=lambda me: CoordinatorTestGate(me),
    )
    return ih, live


def test_in_host_dispatch_and_fallback_are_exactly_once() -> None:
    store, published = FakeStore(), []
    ih, live = _in_host(store, published)
    assert live.routers == [ih] and ih.fanout_id == "host:host"
    ran: list[str] = []
    a, b = make_child("b0"), make_child("b1")
    b.fallback = lambda: ran.append("b1") or {"ok": True}
    for s in (a, b):
        store.mint(s.child_session_id)
        ih.mint(s)
    assert ih.dispatch_spec("b0").run_in_background is True
    assert ih.claim_dispatch("b0", "P0") == (True, "")
    assert ih.claim_fallback("b0") is False  # dispatch won
    assert ih.fallback_unclaimed() == ["b1"] and ran == ["b1"]
    assert ih.claim_dispatch("b1", "P1")[0] is False  # fallback won
    assert ih.live_count() == 1  # b1 belongs to a new process now
    # Sweep (host lost): only b0 is finalized here; b1 is left to its new process.
    assert ih.sweep("fanout_process_lost") == ["child-b0"]
    assert store.rows["child-b1"]["status"] == "active"
    assert live.routers == []


def test_in_host_fallback_refused_by_full_bg_pool_finalizes_and_wakes() -> None:
    """Blocker fix: the new-process fallback REFUSES (nothing started) at the end of the host turn: the
    row must not stay ``active`` — it is finalized once and the host is woken."""
    store, published = FakeStore(), []
    ih, _ = _in_host(store, published)
    spec = make_child("b0")
    spec.fallback = lambda: {"ok": False, "error": "background_capacity_full"}
    store.mint(spec.child_session_id)
    ih.mint(spec)
    assert ih.fallback_unclaimed() == []
    assert store.rows["child-b0"]["status"] == "error"
    assert store.rows["child-b0"]["exit_reason"] == "fanout_dispatch_failed"
    assert len(published) == 1 and published[0].error == "background_capacity_full"
    assert ih.live_count() == 0 and ih.claim_dispatch("b0", "P9")[0] is False
    ih.tick(now=time.monotonic() + 60)  # nothing more: exactly one terminal, one event
    assert len(published) == 1 and len([c for c in store.cas_calls if c[3]]) == 1


def test_in_host_timer_falls_back_and_a_failing_fallback_finalizes_once() -> None:
    store, published = FakeStore(), []
    ih, _ = _in_host(store, published)
    spec = make_child("b0")
    store.mint(spec.child_session_id)
    ih.mint(spec)  # no fallback wired → the fallback fails → dispatch failed, once
    ih.tick(now=time.monotonic() + 11)
    assert store.rows["child-b0"]["exit_reason"] == "fanout_dispatch_failed"
    assert len(published) == 1
    ih.tick(now=time.monotonic() + 30)
    assert len(published) == 1


def test_on_host_released_sweeps_in_host_children(monkeypatch: pytest.MonkeyPatch, wp_manager: Any) -> None:
    store, published = FakeStore(), []
    sup = _supervisor(wp_manager, store, published)
    ih, _ = _in_host(store, published)
    spec = make_child("b0")
    store.mint(spec.child_session_id)
    ih.mint(spec)
    ih.claim_dispatch("b0", "P0")
    sup._in_host["host"] = ih
    monkeypatch.setattr(fanout, "_SUPERVISOR", sup)
    assert sup.owns_child("child-b0")
    assert fanout.on_host_released("host", reason="fanout_process_lost") == 1
    assert sup.in_host("host") is None
    assert fanout.on_host_released("host") == 0


def _start(bridge: FanoutBridge, brief: str, call_id: str, agent_id: str) -> None:
    bridge.handle_hook(
        {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": {"prompt": f"BRIEF:{brief}"}}, call_id
    )
    bridge.handle_message(type("TaskStartedMessage", (), {"task_id": agent_id, "tool_use_id": call_id})())


def test_relay_asks_the_coordinator_to_message_a_running_child(wp_manager: Any) -> None:
    s = _session(wp_manager, n=2)
    queries: list[str] = []

    async def fake_query(text: str) -> str:
        queries.append(text)
        return "u"

    s._query = fake_query  # type: ignore[method-assign]
    s.client = object()
    s._offer(["b0", "b1"])
    s.claim_dispatch("b0", "P0")
    _start(s.bridge, "b0", "P0", "A0")
    loop = wp_manager.fanout_loop
    assert loop.call(s.relay("child-b1", "not started"), 5) is False
    assert loop.call(s.relay("child-b0", "Also look up golgi."), 5) is True
    assert len(queries) == 1 and 'to="A0"' in queries[0] and queries[0].endswith("Also look up golgi.")
    s.bridge.finalize_child("child-b0", "completed", "completion")
    assert loop.call(s.relay("child-b0", "too late"), 5) is False


def test_relay_to_an_in_host_child_asks_the_host(monkeypatch: pytest.MonkeyPatch, wp_manager: Any) -> None:
    store, published = FakeStore(), []
    sup = _supervisor(wp_manager, store, published)
    ih, _ = _in_host(store, published)
    for spec in (make_child("b0"), make_child("b1")):
        store.mint(spec.child_session_id)
        ih.mint(spec)
    ih.claim_dispatch("b0", "P0")
    _start(ih.bridge, "b0", "P0", "A0")
    sup._in_host["host"] = ih
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(fanout, "_SUPERVISOR", None)
    assert fanout.relay_to_child("child-b0", "hi", lambda *a: sent.append(a) or True) is False
    monkeypatch.setattr(fanout, "_SUPERVISOR", sup)
    assert fanout.relay_to_child("child-b1", "hi", lambda *a: sent.append(a) or True) is False
    assert fanout.relay_to_child("child-b0", "Also look up golgi.", lambda *a: sent.append(a) or True) is True
    assert [host for host, _ in sent] == ["host"]
    assert 'to="A0"' in sent[0][1] and sent[0][1].endswith("Also look up golgi.")
    assert fanout.relay_to_child("child-b0", "refused", lambda *a: False) is False


def test_stop_child_uses_the_subagent_stop(monkeypatch: pytest.MonkeyPatch, wp_manager: Any) -> None:
    store, published = FakeStore(), []
    sup = _supervisor(wp_manager, store, published)
    ih, _ = _in_host(store, published)
    spec = make_child("b0")
    store.mint(spec.child_session_id)
    ih.mint(spec)
    sup._in_host["host"] = ih
    monkeypatch.setattr(fanout, "_SUPERVISOR", sup)
    assert fanout.stop_child("child-nope") is False
    assert fanout.stop_child("child-b0") is True
    assert store.rows["child-b0"]["status"] != "active"
    assert fanout.stop_child("child-b0") is False


# -- retention ------------------------------------------------------------------------------------


def test_retention_deletes_only_expired_non_live_sessions(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    proj = cfg / "projects" / "p"
    (proj / "old" / "subagents").mkdir(parents=True)
    (proj / "old.jsonl").write_text("{}\n")
    (proj / "old" / "subagents" / "agent-1.jsonl").write_text("{}\n")
    (proj / "live.jsonl").write_text("{}\n")
    (proj / "new.jsonl").write_text("{}\n")
    now = time.time()
    lines = [
        {"sid": "old", "fanout_id": "f", "kind": "fork", "t": now - 8 * 86400},
        {"sid": "live", "fanout_id": "g", "kind": "fresh", "t": now - 9 * 86400},
        {"sid": "new", "fanout_id": "h", "kind": "fork", "t": now - 86400},
    ]
    (cfg / RETENTION_INDEX_NAME).write_text("".join(json.dumps(x) + "\n" for x in lines))
    removed = apply_fanout_retention(cfg, now=now, days=7, live_session_ids=frozenset({"live"}))
    assert removed == 2
    assert not (proj / "old.jsonl").exists() and not (proj / "old").exists()
    assert (proj / "live.jsonl").exists() and (proj / "new.jsonl").exists()
    kept = [json.loads(x)["sid"] for x in (cfg / RETENTION_INDEX_NAME).read_text().splitlines()]
    assert kept == ["live", "new"]


# -- C join points --------------------------------------------------------------------------------


def test_release_dispatch_undoes_only_the_refused_claim(wp_manager: Any) -> None:
    """``fanout_gate`` calls ``release_dispatch`` when the bridge join refuses a claim it just won."""
    s = _session(wp_manager, n=2)
    s._offer(["b0", "b1"])
    assert s.claim_dispatch("b0", "P0") == (True, "")
    s.release_dispatch("b0", "P-other")  # never another call's claim
    assert s.claim_dispatch("b0", "P9")[0] is False
    s.release_dispatch("b0", "P0")
    assert "b0" not in s._claimed_at
    assert s.claim_dispatch("b0", "P9") == (True, "")


def test_in_host_release_dispatch_reopens_the_brief_for_fallback() -> None:
    store, published = FakeStore(), []
    ih, _ = _in_host(store, published)
    spec = make_child("b0")
    store.mint(spec.child_session_id)
    ih.mint(spec)
    assert ih.claim_dispatch("b0", "P0") == (True, "")
    ih.release_dispatch("b0", "P0")
    assert ih.unclaimed_briefs() == ["b0"]
    assert ih.claim_fallback("b0") is True


def test_b_pre_tool_use_hook_fails_closed(wp_manager: Any) -> None:
    """S10: B's PreToolUse matcher blocks on a raising / timed-out callback (the default is open)."""
    from scigent.delegation.fanout_gate import PRE_TOOL_USE_HOOK_TIMEOUT_S

    s = _session(wp_manager, n=2)
    options = s._build_options(["b0", "b1"])
    (matcher,) = options.hooks["PreToolUse"]
    assert matcher.on_failure == "block" and matcher.timeout == PRE_TOOL_USE_HOOK_TIMEOUT_S
    assert options.tools == ["Agent", "SendMessage"]
    assert options.env["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] == "2"


def test_resolve_dispatch_passes_the_bare_tool_name(wp_manager: Any) -> None:
    s = _session(wp_manager, n=1)
    seen: list[tuple[Any, ...]] = []

    class _Gate:
        def resolve_dispatch(self, tid: Any, name: Any = None) -> Any:
            seen.append((tid, name))
            raise RuntimeError("boom")

    s.gate = _Gate()  # type: ignore[assignment]
    assert asyncio.run(s._resolve_dispatch("T1", "probe")) is None  # an exception refuses (I2)
    assert seen == [("T1", "probe")]


def test_every_scigent_tool_a_definition_names_is_served_by_bs_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent-def parity: B's one ``scigent_tools`` server serves every ``mcp__scigent_tools__*`` name its
    children's definitions list — the tools AND the internal expand / meta tools."""
    import types as _t

    from scigent.tools import mcp_server

    captured: dict[str, Any] = {}

    def build(specs: list[Any], *, extra_tools: Any = None, dispatch_resolver: Any = None, **_: Any) -> Any:
        captured["names"] = {s.name for s in specs} | {t.name for t in (extra_tools or [])}
        captured["resolver"] = dispatch_resolver
        return "server"

    monkeypatch.setattr(mcp_server, "build_mcp_server", build)
    prefix = f"mcp__{mcp_server.SERVER_NAME}__"
    names = ("pubmed", "expand_tool_result", "find_tools", "request_tool")
    child = _t.SimpleNamespace(
        tool_specs=(_t.SimpleNamespace(name="pubmed"),),
        definition=_t.SimpleNamespace(tools=("Read", *(prefix + n for n in names))),
    )
    session = fanout.FanoutSession.__new__(fanout.FanoutSession)
    session.request = _t.SimpleNamespace(children=[child])
    session._resolve_dispatch = lambda tid, name: None  # type: ignore[method-assign]
    assert session._mcp_servers() == {mcp_server.SERVER_NAME: "server"}
    assert set(names) <= captured["names"] and captured["resolver"] is not None


def test_in_host_children_hold_a_single_delegate_permit_until_terminal() -> None:
    import types as _t

    store, published = FakeStore(), []
    held: list[Any] = []

    class _Sem:
        def acquire(self, weight: float, *, kind: str, label: str = "") -> Any:
            permit = _t.SimpleNamespace(kind=kind, weight=weight, released=False)
            permit.release = lambda p=permit: setattr(p, "released", True)
            held.append(permit)
            return permit

    cap = _t.SimpleNamespace(
        semaphore=_Sem(), in_host_subagent_weight_mb=lambda: 30.0
    )
    live = _Live()
    ih = InHostDelegates(
        "host", live, timers=FanoutTimers(dispatch_s=10.0), capacity=cap,  # type: ignore[arg-type]
        bridge_factory=lambda me: FanoutBridge(
            fanout_id=me.fanout_id, parent_session_id="host", store=store,
            publish=lambda e: published.append(e) or True, mode="in_host",
        ),
        gate_factory=lambda me: CoordinatorTestGate(me),
    )  # fmt: skip
    a, b = make_child("b0"), make_child("b1")
    for s in (a, b):
        store.mint(s.child_session_id)
        ih.mint(s)
    assert [(p.kind, p.weight) for p in held] == [("single_delegate", 30.0), ("single_delegate", 30.0)]
    ih.bridge.finalize_child(a.child_session_id, None, "fanout_stalled")
    ih.tick()
    assert held[0].released and not held[1].released
    ih.sweep("fanout_process_lost")
    assert all(p.released for p in held)
