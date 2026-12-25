"""Exactly-once terminal ownership (plan §3.3.1, acceptance A6/A7/A9-A11) and fail-closed joins."""

from __future__ import annotations

import threading

import pytest
from fanout_bridge.bridge_support import Clock, FakeStore, brief_of_call, feed, load_events

from scigent.delegation.fanout_bridge import FanoutBridge

BRIEFS = ("b0", "b1", "b2", "b3")


def _bridge(store: FakeStore, published: list, clock: Clock | None = None) -> FanoutBridge:
    def publish(event) -> bool:
        published.append(event)
        return True

    bridge = FanoutBridge(fanout_id="fo-1", parent_session_id="host", store=store, publish=publish, clock=clock or Clock())
    for b in BRIEFS:
        store.mint(f"child-{b}")
        bridge.register_child(child_session_id=f"child-{b}", brief_id=b, persona="data_specialist")
    return bridge


@pytest.fixture
def events():
    return load_events()


def _upto_first(events, name: str):
    k = next(i for i, e in enumerate(events) if e.name == name)
    return events[:k], events[k:]


def _events_per_child(published) -> dict[str, int]:
    out: dict[str, int] = {}
    for e in published:
        out[e.child_session_id] = out.get(e.child_session_id, 0) + 1
    return out


def test_process_lost_races_task_notification_one_event_per_child(events) -> None:
    """A6: a B ProcessError sweep racing the CLI's own terminal messages → exactly one event each."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    started, rest = _upto_first(events, "SubagentStop")
    feed(bridge, started)
    barrier = threading.Barrier(2)

    def sweep() -> None:
        barrier.wait()
        bridge.sweep("fanout_process_lost")

    def stream() -> None:
        barrier.wait()
        feed(bridge, rest)

    threads = [threading.Thread(target=sweep), threading.Thread(target=stream)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert _events_per_child(published) == {f"child-{b}": 1 for b in BRIEFS}
    assert sum(1 for c in store.cas_calls if c[3]) == 4
    for b in BRIEFS:
        assert store.rows[f"child-{b}"]["status"] in {"completed", "stopped", "error", "interrupted"}


def test_task_updated_only_completion_finalizes(events) -> None:
    """A6: background completion reported ONLY by TaskUpdated (no notification, no SubagentStop)."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    feed(bridge, [e for e in events if e.name not in ("TaskNotificationMessage", "SubagentStop")])
    assert {b: store.rows[f"child-{b}"]["status"] for b in BRIEFS} == {
        "b0": "completed",
        "b1": "completed",
        "b2": "stopped",
        "b3": "error",
    }
    assert _events_per_child(published) == {f"child-{b}": 1 for b in BRIEFS}


def test_duplicate_subagent_stop_publishes_once(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    stops = [e for e in events if e.name == "SubagentStop"]
    feed(bridge, events + stops + stops)
    assert _events_per_child(published) == {f"child-{b}": 1 for b in BRIEFS}


def test_blocked_subagent_stop_is_not_terminal(events) -> None:
    """A re-driven stop (``stop_hook_active``: memo retry / review) never finalizes (§3.3.1)."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    first_stop = next(i for i, e in enumerate(events) if e.name == "SubagentStop")
    feed(bridge, events[:first_stop])
    blocked = dict(events[first_stop].payload, stop_hook_active=True)
    bridge.handle_hook(blocked)
    assert published == []


def test_sweep_after_b_killed_mid_run(events) -> None:
    """A9: kill B once every child started → each child interrupted/fanout_process_lost, one event each."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    feed(bridge, _upto_first(events, "SubagentStop")[0])
    assert sorted(bridge.sweep("fanout_process_lost")) == [f"child-{b}" for b in BRIEFS]
    assert bridge.sweep("fanout_process_lost") == []
    for b in BRIEFS:
        assert (store.rows[f"child-{b}"]["status"], store.rows[f"child-{b}"]["exit_reason"]) == (
            "interrupted",
            "fanout_process_lost",
        )
    assert all(not e.ok and e.error == "fanout_process_lost" for e in published) and len(published) == 4


def test_sweep_falls_back_to_error_until_cas_accepts_interrupted(events) -> None:
    store, published = FakeStore(accept_interrupted=False), []
    bridge = _bridge(store, published)
    feed(bridge, _upto_first(events, "SubagentStop")[0])
    bridge.sweep("fanout_process_lost")
    assert {store.rows[f"child-{b}"]["status"] for b in BRIEFS} == {"error"}
    assert len(published) == 4


def test_dispatch_failed_sweep_before_any_start() -> None:
    """A10: the coordinator never dispatched → every minted child is swept as fanout_dispatch_failed."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    bridge.sweep("fanout_dispatch_failed")
    assert {(r["status"], r["exit_reason"]) for r in store.rows.values()} == {("error", "fanout_dispatch_failed")}
    assert len(published) == 4


def test_cas_lost_to_an_existing_terminal_publishes_nothing(events) -> None:
    """A stop_delegation / boot reconcile already terminalized the row: the bridge never overwrites it."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    store.rows["child-b0"].update(status="stopped", exit_reason="interrupted_by_user")
    feed(bridge, events)
    assert store.rows["child-b0"]["exit_reason"] == "interrupted_by_user"
    assert "child-b0" not in _events_per_child(published)
    assert store.costs_for("child-b0") == []


def test_cas_exception_leaves_child_retryable(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    real = store.finalize_deferred_delegate_outcome
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return real(*a, **kw)

    store.finalize_deferred_delegate_outcome = flaky  # type: ignore[method-assign]
    assert bridge.finalize_child("child-b0", None, "fanout_stalled") is False
    assert bridge.finalize_child("child-b0", None, "fanout_stalled") is True
    assert len(published) == 1


def test_supervisor_stop_reason_wins_over_plain_stopped(events) -> None:
    """A11: the supervisor stops a stalled child; the CLI's ``killed``/``stopped`` lands as fanout_stalled."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    bridge.note_stop_requested("child-b2", "fanout_stalled")
    feed(bridge, events)
    assert (store.rows["child-b2"]["status"], store.rows["child-b2"]["exit_reason"]) == ("error", "fanout_stalled")


def test_idle_children_for_stall_timer(events) -> None:
    clock = Clock()
    store, published = FakeStore(), []
    bridge = _bridge(store, published, clock)
    feed(bridge, _upto_first(events, "SubagentStop")[0])
    assert bridge.idle_children(900) == []
    clock.now += 901
    assert sorted(c.brief_id for c in bridge.idle_children(900)) == list(BRIEFS)


# -- fail-closed joins (A7) ---------------------------------------------------------------------------


def _pre(agent_id, tool_name, tool_use_id, tool_input=None):
    hook = {"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input or {}, "tool_use_id": tool_use_id}
    if agent_id is not None:
        hook["agent_id"] = agent_id
    return hook


def _denied(out: dict) -> bool:
    return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def test_unknown_agent_is_denied_and_reported_for_stop() -> None:
    clock = Clock()
    store, published = FakeStore(), []
    bridge = _bridge(store, published, clock)
    assert _denied(bridge.handle_hook(_pre("a-unknown", "Read", "toolu_x")))
    assert not bridge.check_tool_call("a-unknown", "toolu_x").allow
    assert bridge.expired_unbound_agents() == []
    clock.now += 31
    assert bridge.expired_unbound_agents() == ["a-unknown"]
    assert published == []  # no child row to finalize


def test_unknown_and_reissued_brief_ids_are_denied() -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    assert _denied(bridge.handle_hook(_pre(None, "Agent", "P9", {"prompt": "BRIEF:nope do it"})))
    assert _denied(bridge.handle_hook(_pre(None, "Agent", "P8", {"prompt": "no tag"})))
    assert _denied(bridge.handle_hook(_pre(None, "Agent", "P7", {"prompt": "BRIEF:b0 BRIEF:b1"})))
    assert bridge.handle_hook(_pre(None, "Agent", "P1", {"prompt": "BRIEF:b0 go"})) == {}
    assert bridge.handle_hook(_pre(None, "Agent", "P1", {"prompt": "BRIEF:b0 go"})) == {}  # idempotent
    assert _denied(bridge.handle_hook(_pre(None, "Agent", "P2", {"prompt": "BRIEF:b0 again"})))
    assert store.runtime_history["child-b0"] == ["minted", "dispatched"]


def test_messages_before_the_join_are_buffered_then_flushed(events) -> None:
    """A forwarded subagent message that arrives before TaskStarted is held, never misattributed."""
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    calls = brief_of_call(events)
    first_child_msg = next(
        i for i, e in enumerate(events) if e.name == "AssistantMessage" and e.payload.parent_tool_use_id is not None
    )
    moved = events[first_child_msg]
    owner = calls[moved.payload.parent_tool_use_id]
    started_at = next(
        i for i, e in enumerate(events) if e.name == "TaskStartedMessage" and e.payload.tool_use_id == moved.payload.parent_tool_use_id
    )
    reordered = events[:started_at] + [moved] + [e for i, e in enumerate(events) if i >= started_at and i != first_child_msg]
    feed(bridge, reordered[: started_at + 1])
    assert f"child-{owner}" not in store.messages
    feed(bridge, reordered[started_at + 1 :])
    assert store.messages[f"child-{owner}"][0]["role"] == "assistant"
    assert bridge.join_errors == []


def test_contradicting_transcript_meta_never_finalizes(events, tmp_path) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    first_stop = next(i for i, e in enumerate(events) if e.name == "SubagentStop")
    feed(bridge, events[:first_stop])
    stop = dict(events[first_stop].payload)
    fake = tmp_path / "agent-x.jsonl"
    fake.write_text("", encoding="utf-8")
    (tmp_path / "agent-x.meta.json").write_text('{"toolUseId": "toolu_someone_else"}', encoding="utf-8")
    stop["agent_transcript_path"] = str(fake)
    bridge.handle_hook(stop)
    assert published == [] and any("meta toolUseId" in e for e in bridge.join_errors)
