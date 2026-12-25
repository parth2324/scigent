"""Replay a RECORDED Claude Code fan-out stream (CLI 2.1.337 + mock API) through the bridge.

Fixture ``fixtures/fanout4`` (regenerate with ``recorder.py``): a coordinator dispatches 4 background
``Agent`` calls tagged ``BRIEF:b0..b3``; b0 Writes (a ``can_use_tool`` with ``agent_id``) then
answers, b1 Reads then answers, b2 is stopped with ``stop_task``, b3's second model call fails.
"""

from __future__ import annotations

import pytest
from fanout_bridge.bridge_support import FANOUT4, Clock, FakeStore, brief_of_call, feed, load_events, load_meta

from scigent.delegation.fanout_bridge import FanoutBridge, price_transcript, subagent_transcript_path
from scigent.model.cost import get_model_pricing

BRIEFS = ("b0", "b1", "b2", "b3")
HAIKU = get_model_pricing("claude-haiku-4-5-20251001")


def _usd(inp: int, out: int, cache_read: int = 0, cache_create: int = 0) -> float:
    return (inp * HAIKU["input"] + out * HAIKU["output"] + cache_read * HAIKU["cache_read"] + cache_create * HAIKU["cache_create"]) / 1e6


#: Expected per-child spend from the fixture's transcripts (tool round 50/10 + the final answer's usage).
EXPECTED_CHILD_USD = {
    "b0": _usd(50 + 1000, 10 + 200, cache_read=5000),
    "b1": _usd(50 + 2000, 10 + 400, cache_create=3000),
    "b2": 0.0,  # stopped before its first message completed
    "b3": _usd(50, 10),  # the API-error turn is a <synthetic> message: not billed
}


class Recorder:
    def __init__(self) -> None:
        self.published: list = []
        self.beats: list = []
        self.sink_calls: list[tuple[str, str]] = []


def _bridge(store: FakeStore, rec: Recorder, **kw) -> FanoutBridge:
    from scigent.delegation.fanout_bridge import FanoutSink

    class Sink(FanoutSink):
        def child_started(self, child):
            rec.sink_calls.append(("started", child.brief_id))

        def stream_text(self, child, text):
            rec.sink_calls.append(("text", child.brief_id))

        def child_released(self, child):
            rec.sink_calls.append(("released", child.brief_id))

    def publish(event) -> bool:
        rec.published.append(event)
        return True

    bridge = FanoutBridge(
        fanout_id="fo-1",
        parent_session_id="host",
        store=store,
        sink=Sink(),
        emit_activity=rec.beats.append,
        publish=publish,
        clock=kw.pop("clock", Clock()),
        **kw,
    )
    for b in BRIEFS:
        store.mint(f"child-{b}")
        bridge.register_child(child_session_id=f"child-{b}", brief_id=b, persona="data_specialist", background_task_id=f"task-{b}")
    return bridge


@pytest.fixture
def events():
    return load_events()


@pytest.fixture
def replayed(events):
    store, rec = FakeStore(), Recorder()
    bridge = _bridge(store, rec)
    results = feed(bridge, events)
    return bridge, store, rec, results


def test_fixture_is_a_real_recording(events) -> None:
    meta = load_meta()
    assert meta["cli"] == "2.1.337" and len(meta["started"]) == 4
    names = {e.name for e in events}
    assert {"TaskStartedMessage", "TaskProgressMessage", "TaskNotificationMessage", "TaskUpdatedMessage"} <= names
    assert {"SubagentStart", "SubagentStop", "PreToolUse", "PostToolUse", "can_use_tool"} <= names


def test_deterministic_join(replayed, events) -> None:
    bridge, _store, _rec, _ = replayed
    meta = load_meta()
    call_brief = brief_of_call(events)
    assert bridge.join_errors == []
    for task_id, call_id in meta["started"].items():
        child = bridge.child_by_brief(call_brief[call_id])
        assert child.call_id == call_id
        assert child.agent_id == task_id  # agent_id == task_id on CLI 2.1.337
        assert child.agent_type == "fanout_child"


def test_terminal_outcomes_and_exactly_one_event_per_child(replayed) -> None:
    _bridge_, store, rec, _ = replayed
    pairs = {b: (store.rows[f"child-{b}"]["status"], store.rows[f"child-{b}"]["exit_reason"]) for b in BRIEFS}
    assert pairs == {
        "b0": ("completed", "completion"),
        "b1": ("completed", "completion"),
        "b2": ("stopped", "fanout_stopped"),
        "b3": ("error", "error_subagent_failed"),
    }
    by_child = {e.child_session_id: e for e in rec.published}
    assert len(rec.published) == 4 == len(by_child)
    assert by_child["child-b0"].ok and "RESULT b0" in by_child["child-b0"].result_text
    assert by_child["child-b1"].ok and by_child["child-b1"].background_task_id == "task-b1"
    assert not by_child["child-b2"].ok and by_child["child-b2"].error == "fanout_stopped"
    assert not by_child["child-b3"].ok and "API error" in (by_child["child-b3"].error or "")
    # Several terminal sources fired per child (SubagentStop, TaskUpdated, TaskNotification): one CAS won.
    assert [c for c in store.cas_calls if c[3]] and len([c for c in store.cas_calls if c[3]]) == 4


def test_fanout_state_machine_and_runtime_merge(replayed) -> None:
    _b, store, rec, _ = replayed
    import json

    for b in BRIEFS:
        assert store.runtime_history[f"child-{b}"] == ["minted", "dispatched", "started"]
        runtime = json.loads(store.rows[f"child-{b}"]["delegate_runtime"])
        # Spawn-time keys survive the merge; fan-out identity is stamped.
        assert runtime["tool_grant"] == ["Read"] and runtime["brief_id"] == b
        assert runtime["backend"] == "cc_subagent" and runtime["fanout_id"] == "fo-1"
    assert [c for c in rec.sink_calls if c[0] == "started"] == [("started", b) for b in BRIEFS]
    assert sorted(c[1] for c in rec.sink_calls if c[0] == "released") == list(BRIEFS)


def test_child_transcript_rows_and_tool_cards_share_the_real_call_id(replayed) -> None:
    _b, store, rec, _ = replayed
    rows = store.messages["child-b0"]
    tool_uses = [blk for r in rows if r["role"] == "assistant" for blk in r["content"] if blk["type"] == "tool_use"]
    results = [blk for r in rows if r["role"] == "user" for blk in r["content"] if blk["type"] == "tool_result"]
    assert [t["name"] for t in tool_uses] == ["Write"]
    assert results and results[0]["tool_use_id"] == tool_uses[0]["id"]
    assert any(blk.get("text", "").startswith("RESULT b0") for r in rows for blk in r["content"])
    beats = [(e.status, e.call_id) for e in rec.beats if e.session_id == "child-b0"]
    assert beats == [("starting", tool_uses[0]["id"]), ("done", tool_uses[0]["id"])]
    assert all(e.parent_session_id == "host" and e.agent_id == "data_specialist" for e in rec.beats)
    audited = {(t["session_id"], t["tool_name"], t["success"]) for t in store.tool_calls}
    assert audited == {("child-b0", "Write", True), ("child-b1", "Read", True), ("child-b3", "Read", True)}
    assert "child-b2" not in store.messages  # nothing was said before the stop


def test_recorded_permission_request_resolves_to_its_child(replayed) -> None:
    _b, _s, _r, results = replayed
    permission = [(e, v) for e, v in results if e.src == "can_use_tool"]
    assert len(permission) == 1
    event, verdict = permission[0]
    assert event.payload["tool_name"] == "Write"
    assert verdict.allow and verdict.child.brief_id == "b0"
    # No recorded hook was denied: every subagent call joined.
    assert all(r == {} for e, r in results if e.src == "hook")


def test_per_child_cost_from_transcripts(replayed) -> None:
    _b, store, rec, _ = replayed
    for b, usd in EXPECTED_CHILD_USD.items():
        rows = store.costs_for(f"child-{b}")
        if usd == 0:
            assert rows == []
            continue
        assert len(rows) == 1 and rows[0]["provider"] == "claude_code" and rows[0]["role"] == "delegate"
        assert rows[0]["usd"] == pytest.approx(usd)
        assert {e.child_session_id: e.cost_usd for e in rec.published}[f"child-{b}"] == pytest.approx(usd)
    rollups = store.costs_for("host", "fanout")
    assert sorted(r["usd"] for r in rollups) == pytest.approx(sorted(u for u in EXPECTED_CHILD_USD.values() if u))
    assert all(r["provider"] == "delegation" for r in rollups)


def test_coordinator_cost_is_direct_host_spend(replayed, events) -> None:
    _b, store, _r, _ = replayed
    coord = store.costs_for("host", "fanout_coordinator")
    assert coord and all(c["provider"] == "claude_code" for c in coord)
    final_total = [e.payload.total_cost_usd for e in events if e.name == "ResultMessage"][-1]
    children = sum(EXPECTED_CHILD_USD.values())
    # Coordinator = Σ Δ cumulative − children's transcript-priced spend (b2's killed partial stream stays here).
    assert sum(c["usd"] for c in coord) == pytest.approx(final_total - children, abs=1e-9)
    # Direct spend counts the coordinator row and excludes the provider='delegation' rollups.
    assert store.session_cost_usd_direct("host") == pytest.approx(sum(c["usd"] for c in coord))


def test_price_transcript_dedupes_split_records_and_skips_synthetic(replayed) -> None:
    bridge, _s, _r, _ = replayed
    b0 = bridge.child_by_brief("b0")
    cost = price_transcript(b0.transcript_path)
    assert cost.messages == 2 and cost.usd == pytest.approx(EXPECTED_CHILD_USD["b0"])
    assert cost.model == "claude-haiku-4-5"
    # The coordinator's main JSONL repeats one API message per Agent block: priced once.
    main = next(FANOUT4.glob("cfg/projects/*/*.jsonl"))
    coordinator = price_transcript(main, sidechain=False)
    assert coordinator.messages == 5 and coordinator.input_tokens == 250
    b3 = bridge.child_by_brief("b3")
    derived = subagent_transcript_path(str(main), b3.agent_id)
    assert price_transcript(derived).messages == 1  # the <synthetic> API-error record is skipped


def test_rebuild_coordinator_cost_after_crash(events) -> None:
    """B died before any ResultMessage: B's own JSONL prices the coordinator."""
    store, rec = FakeStore(), Recorder()
    bridge = _bridge(store, rec)
    feed(bridge, [e for e in events if e.name != "ResultMessage"])
    assert store.costs_for("host", "fanout_coordinator") == []
    missing = bridge.rebuild_coordinator_cost()
    assert missing == pytest.approx(_usd(250, 50))
    assert bridge.rebuild_coordinator_cost() == 0.0  # idempotent


def test_mute_children_skips_beats_but_keeps_durable_rows(events) -> None:
    store, rec = FakeStore(), Recorder()
    bridge = _bridge(store, rec, mute_children=True)
    feed(bridge, events)
    assert rec.beats == [] and len(rec.published) == 4 and store.tool_calls
