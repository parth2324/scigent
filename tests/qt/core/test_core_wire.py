"""WireTranslator + projections: session-host frames / read shapes -> Qt contracts (pure, no DB)."""

from __future__ import annotations

import dataclasses
import inspect
import json
from typing import Any

import pytest

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.core import projections, wire


class PostLog:
    """A HubLike recording ``post`` / ``post_delta`` calls in order."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, tuple[Any, ...]]] = []

    def post(self, name: str, *args: Any) -> None:
        self.posts.append((name, args))

    def post_delta(self, session_id: str, item_id: str, kind: str, delta: str) -> None:
        self.posts.append(("transcriptDelta", (session_id, item_id, kind, delta)))

    def names(self) -> list[str]:
        return [n for n, _ in self.posts]

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [a for n, a in self.posts if n == name]


S = "sess_1"


def _turn_frames() -> list[tuple[str, dict]]:
    """The frame sequence the session host's turn runner publishes for a think -> speak -> tool -> speak turn."""
    return [
        (wire.EVT_SESSION_STATUS, {"status": "running", "conversation_id": S}),
        (
            wire.EVT_INPUT_CONSUMED,
            {
                "data": {
                    "item_id": "msg_7",
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                }
            },
        ),
        (wire.EVT_RESPONSE_CREATED, {"response": {"id": "resp_row_7"}}),
        (wire.EVT_SESSION_PHASE, {"conversation_id": S, "label": "compressed", "data": {}}),
        (wire.EVT_REASONING_STARTED, {}),
        (wire.EVT_REASONING_DELTA, {"delta": "pondering "}),
        (wire.EVT_REASONING_DELTA, {"delta": "more"}),
        (wire.EVT_TEXT_DELTA, {"delta": "Hello "}),
        (wire.EVT_TEXT_DELTA, {"delta": "world"}),
        (
            wire.EVT_ITEM_DONE,
            {
                "item": {
                    "type": "function_call",
                    "name": "read_file",
                    "call_id": "toolu_1",
                    "arguments": "{}",
                    "status": "in_progress",
                    "model": "scigent_host",
                    "response_id": "resp_row_7",
                }
            },
        ),
        (wire.EVT_RESPONSE_HEARTBEAT, {"response": {"id": "resp_row_7"}}),
        (
            wire.EVT_ITEM_DONE,
            {
                "item": {
                    "type": "function_call_output",
                    "call_id": "toolu_1",
                    "output": "ok",
                    "response_id": "resp_row_7",
                }
            },
        ),
        (wire.EVT_TEXT_DELTA, {"delta": "Done."}),
        (
            wire.EVT_ITEM_DONE,
            {
                "item": {
                    "type": "message",
                    "id": "msg_9",
                    "response_id": "resp_row_7",
                    "content": [{"type": "output_text", "text": "Done."}],
                }
            },
        ),
        (wire.EVT_RESPONSE_COMPLETED, {"response": {"id": "resp_row_7"}}),
        (wire.EVT_USAGE, {"conversation_id": S, "total_cost_usd": 0.12}),
        (wire.EVT_SESSION_PHASE, {"conversation_id": S, "label": None, "data": {}}),
        (wire.EVT_SESSION_STATUS, {"status": "idle", "conversation_id": S}),
    ]


def test_wire_vocabulary_matches_the_host() -> None:
    """``scigent.session_host.frames`` owns the frame vocabulary; ``wire`` mirrors it import-light."""
    from scigent.session_host import frames

    for name, value in wire.WIRE_EVENTS.items():
        assert getattr(frames, name) == value, name
    assert "scigent.session_host.frames" in inspect.getsource(wire).split("EVT_TEXT_DELTA =")[0]


def test_full_turn_translates_in_order() -> None:
    log = PostLog()
    turn_ends: list[str] = []
    usage: list[tuple[str, float]] = []
    statuses: list[tuple[str, str]] = []
    tr = wire.WireTranslator(
        log,
        on_turn_end=turn_ends.append,
        on_usage=lambda s, v: usage.append((s, v)),
        on_status=lambda s, st: statuses.append((s, st)),
    )
    for evt, data in _turn_frames():
        tr.publish(S, evt, data)

    states = [a[0].state for a in log.named("turnStateChanged")]
    assert states[0] == "running" and states[-1] == "idle"
    assert c.TurnStatus(S, "running", phase="compressed") in [a[0] for a in log.named("turnStateChanged")]

    appended = [a[1] for a in log.named("transcriptItemAppended")]
    kinds = [type(i).__name__ for i in appended]
    assert kinds == ["UserText", "Thinking", "AssistantText", "ToolCall", "ToolResult", "AssistantText"]
    user = appended[0]
    assert user.id == "msg_7" and user.text == "hi" and not user.pending

    deltas = log.named("transcriptDelta")
    thinking_id, text1_id = appended[1].id, appended[2].id
    assert ("sess_1", thinking_id, "thinking", "pondering ") in deltas
    assert ("sess_1", text1_id, "text", "world") in deltas

    updated = {a[1].id: a[1] for a in log.named("transcriptItemUpdated")}
    assert updated[thinking_id].text == "pondering more" and not updated[thinking_id].streaming
    assert updated[text1_id].text == "Hello world" and not updated[text1_id].streaming
    assert updated["live_call_toolu_1"].status == "completed"
    assert updated[appended[5].id].text == "Done."

    # Every live item is closed before the reset; the reset comes once, after completion.
    assert log.names().count("transcriptReset") == 1
    reset_at = log.names().index("transcriptReset")
    assert all(n != "transcriptItemAppended" for n in log.names()[reset_at:])
    assert turn_ends == [S]
    assert usage == [(S, 0.12)]
    assert statuses[0] == (S, "running") and statuses[-1] == (S, "idle")
    assert tr.turn_status(S) == c.TurnStatus(S, "idle")


def test_delta_never_reorders_against_append() -> None:
    """The append for a new segment is posted BEFORE its first delta (EventHub keeps post order)."""
    log = PostLog()
    tr = wire.WireTranslator(log)
    tr.publish(S, wire.EVT_RESPONSE_CREATED, {"response": {"id": "r1"}})
    tr.publish(S, wire.EVT_TEXT_DELTA, {"delta": "a"})
    names = log.names()
    assert names.index("transcriptItemAppended") < names.index("transcriptDelta")


def test_failed_turn_posts_error_notice_and_failed_state() -> None:
    log = PostLog()
    tr = wire.WireTranslator(log)
    tr.publish(S, wire.EVT_SESSION_STATUS, {"status": "running", "conversation_id": S})
    tr.publish(S, wire.EVT_RESPONSE_CREATED, {"response": {"id": "r1"}})
    tr.publish(S, wire.EVT_TEXT_DELTA, {"delta": "par"})
    tr.publish(
        S, wire.EVT_RESPONSE_FAILED, {"response": {"id": "r1"}, "error": {"type": "provider_error", "message": "boom"}}
    )
    tr.publish(S, wire.EVT_SESSION_STATUS, {"status": "failed", "conversation_id": S})
    notices = [a[1] for a in log.named("transcriptItemAppended") if isinstance(a[1], c.SystemNotice)]
    assert notices and notices[0].level == "error" and notices[0].text == "boom"
    final = log.named("turnStateChanged")[-1][0]
    assert final == c.TurnStatus(S, "failed", error="boom")
    assert tr.turn_status(S).state == "failed"


def test_stale_terminal_is_ignored() -> None:
    log = PostLog()
    tr = wire.WireTranslator(log)
    tr.publish(S, wire.EVT_RESPONSE_CREATED, {"response": {"id": "r2"}})
    tr.publish(S, wire.EVT_TEXT_DELTA, {"delta": "live"})
    tr.publish(S, wire.EVT_RESPONSE_COMPLETED, {"response": {"id": "r1"}})
    assert "transcriptReset" not in log.names()


def test_child_frames_notification_and_progress() -> None:
    from scigent.session_host.activity import child_spawned_delta

    log = PostLog()
    activity: list[tuple[str, str]] = []
    notes: list[c.Notification] = []
    tr = wire.WireTranslator(
        log,
        on_child_activity=lambda h, ch: activity.append((h, ch)),
        on_notification=notes.append,
        parent_of=lambda sid: "host" if sid == "child_1" else None,
    )
    evt, data = child_spawned_delta("host", "child_1", "Analyst")
    tr.publish("host", evt, data)
    assert activity == [("host", "child_1")]
    assert log.named("childProgress")[0][1].child_id == "child_1"

    # A host's own self-row delta is ignored (turn state carries it).
    tr.publish(
        "host",
        wire.EVT_CHILD_SESSION_UPDATED,
        {"conversation_id": "host", "child_session_id": "host", "child": {"busy": False}},
    )
    assert len(activity) == 1

    # A message relayed to a child re-reads the child's transcript page (its new user row).
    tr.publish(
        "host",
        wire.EVT_CHILD_SESSION_UPDATED,
        {"conversation_id": "host", "child_session_id": "child_1", "child": {"relayed": True}},
    )
    assert log.named("transcriptReset") == [("child_1",)] and len(activity) == 1

    # A child's own tool card ticks the parent's tree row too.
    tr.publish(
        "child_1",
        wire.EVT_ITEM_DONE,
        {"item": {"type": "function_call", "name": "fit_model", "call_id": "c9", "arguments": "{}"}},
    )
    progress = [a for a in log.named("childProgress") if a[1].current_tool]
    assert progress and progress[0][0] == "host" and progress[0][1].current_tool == "fit_model"

    tr.publish(
        "host",
        wire.EVT_NOTIFICATION,
        {"conversation_id": "host", "kind": "child_finished", "run_id": "7", "summary": "Run 7 finished — SUCCESS"},
    )
    assert notes and notes[0].kind == "child_finished" and notes[0].run_id == "7"
    assert log.named("notification")[0][0] == notes[0]


def test_children_of_either_placement_are_separate_boxes() -> None:
    def row(cid: str, runtime: dict) -> wire.ChildRowView:
        return wire.ChildRowView(
            row={
                "kind": "delegate",
                "id": cid,
                "parent_session_id": "host",
                "started_at": "2026-01-01 00:00:00",
                "ended_at": None,
                "delegate_runtime": json.dumps(runtime),
            },
            summary={"tool": "Analyst", "busy": True},
            durable_status="active",
        )

    same = [row(f"s{k}", {"fanout_id": "host:host", "mode": "in_host", "brief_id": f"b{k}"}) for k in range(2)]
    new = [row(f"n{k}", {"fanout_id": "fo-1", "mode": "fresh", "brief_id": f"c{k}"}) for k in range(2)]
    kids = [wire.child_summary_from_row(v, root_id="host", host_id="host", depth=1) for v in same + new]
    assert [k.id for k in kids] == ["s0", "s1", "n0", "n1"]
    assert [k.fanout_id for k in kids] == [None, None, "fo-1", "fo-1"]
    assert all(k.can_stop and k.status == "running" for k in kids)


def test_removed_events_are_not_translated() -> None:
    """Ledger-only: the artifact / story / elicitation frames are gone from the wire (LEDGER_ONLY.md 1)."""
    log = PostLog()
    tr = wire.WireTranslator(log)
    for evt in ("session.artifact.updated", "session.story.updated", "response.elicitation_request"):
        tr.publish(S, evt, {"conversation_id": S, "elicitation_id": "scigent_ask_user:1"})
    assert log.posts == []
    assert not any(name in wire.WIRE_EVENTS for name in ("EVT_ARTIFACT_UPDATED", "EVT_STORY_UPDATED"))
    assert "EVT_ELICITATION_REQUEST" not in wire.WIRE_EVENTS


def test_malformed_frames_never_raise() -> None:
    log = PostLog()
    tr = wire.WireTranslator(log)
    for evt in wire.WIRE_EVENTS.values():
        tr.publish(S, evt, {"response": "nope", "item": 3, "data": [], "delta": None, "child": "x"})
    tr.publish(S, "unknown.event", {})


def test_persisted_items_map_to_contracts() -> None:
    from scigent.session_host.frames import messages_to_items

    rows = [
        {"id": 1, "role": "user", "content": "plot it"},
        {
            "id": 2,
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Sure."},
                {"type": "tool_use", "id": "tu1", "name": "plot", "input": {"x": 1}},
            ],
            "thinking": "hmm",
            "thinking_duration_s": 3.5,
        },
        {
            "id": 3,
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "saved", "is_error": True}],
        },
    ]
    wire_items = [i.to_api_dict() for i in messages_to_items(list(reversed(rows)), order="desc")]
    items = wire.wire_items_oldest_first(S, wire_items, newest_first=True)
    kinds = [type(i).__name__ for i in items]
    assert kinds == ["UserText", "Thinking", "AssistantText", "ToolCall", "ToolResult"]
    assert items[0].id == "msg_1" and items[0].text == "plot it"
    assert items[1].duration_s == 3.5
    assert items[3].call_id == items[4].call_id == "tu1" and items[3].name == "plot"
    assert items[4].is_error and items[4].output == "saved"
    assert len({i.response_id for i in items}) == 1


def test_hidden_host_tool_reloads_as_a_notice_only() -> None:
    from scigent.session_host.frames import messages_to_items

    result = json.dumps({"ok": True, "active_dir": "C:/data", "notice": "Active directory set to C:/data"})
    rows = [
        {"id": 1, "role": "user", "content": "look in C:/data"},
        {
            "id": 2,
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "tu1", "name": "set_active_dir", "input": {"path": "C:/data"}},
                {"type": "tool_use", "id": "tu2", "name": "expand_tool_result", "input": {"key": "k"}},
            ],
        },
        {
            "id": 3,
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tu1", "content": result},
                {"type": "tool_result", "tool_use_id": "tu2", "content": "expanded"},
            ],
        },
    ]
    wire_items = [i.to_api_dict() for i in messages_to_items(rows)]
    items = wire.wire_items_oldest_first(S, wire_items, newest_first=False)
    assert [type(i).__name__ for i in items] == ["UserText", "SystemNotice"]
    assert items[1].text == "Active directory set to C:/data"


def test_hidden_host_tool_streams_as_a_notice_only() -> None:
    from scigent.kernel.activity import ActivityEvent
    from scigent.session_host.activity import _CallIdCorrelator, translate_beat

    def beat(status: str, result: str | None = None) -> ActivityEvent:
        return ActivityEvent(
            session_id=S, agent_id="scigent_host", tool_name="set_active_dir", status=status, call_id="tu1",
            result=result,
        )

    corr = _CallIdCorrelator()
    assert translate_beat(beat("starting"), corr, "resp_row_7") is None
    assert translate_beat(beat("error", "refused"), corr, "resp_row_7") is None
    done = beat("done", '{"ok": true, "notice": "Active directory set to C:/data"}')
    frame = translate_beat(done, corr, "resp_row_7")
    assert frame is not None
    log = PostLog()
    wire.WireTranslator(log).publish(S, *frame)
    (notice,) = [a[1] for a in log.named("transcriptItemAppended")]
    assert isinstance(notice, c.SystemNotice) and notice.text == "Active directory set to C:/data"


def test_only_set_active_dir_top_level_notice_is_shown() -> None:
    from scigent.kernel.activity import ActivityEvent
    from scigent.session_host.activity import _CallIdCorrelator, translate_beat
    from scigent.session_host.frames import hidden_call_notice, messages_to_items

    nested = json.dumps({"ok": True, "data": {"notice": "Dataset deprecated"}})
    foreign = json.dumps({"ok": True, "notice": "Dataset deprecated"})
    assert hidden_call_notice("set_active_dir", nested) is None
    assert hidden_call_notice("set_active_dir", "not json") is None
    assert hidden_call_notice("expand_tool_result", foreign) is None
    rows = [
        {"id": 1, "role": "user", "content": "expand it"},
        {"id": 2, "role": "assistant", "content": [
            {"type": "tool_use", "id": "tu1", "name": "expand_tool_result", "input": {"key": "k"}},
            {"type": "tool_use", "id": "tu2", "name": "set_active_dir", "input": {"path": "C:/data"}},
        ]},
        {"id": 3, "role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu1", "content": foreign},
            {"type": "tool_result", "tool_use_id": "tu2", "content": nested},
        ]},
    ]
    assert [i.type for i in messages_to_items(rows)] == ["message"]
    beat = ActivityEvent(
        session_id=S, agent_id="scigent_host", tool_name="expand_tool_result", status="done", call_id="tu1",
        result=foreign,
    )
    assert translate_beat(beat, _CallIdCorrelator(), "resp_row_7") is None


def test_session_list_item_mapping() -> None:
    s = wire.session_list_item_to_summary(
        {
            "id": "a",
            "title": "T",
            "status": "running",
            "archived": False,
            "created_at": 10,
            "updated_at": 11,
            "project_name": "P",
            "display_name": "Scigent",
        },
        total_cost_usd=1.5,
    )
    assert s == c.SessionSummary(
        id="a", title="T", status="running", created_at=10.0, updated_at=11.0, project_name="P", total_cost_usd=1.5
    )


@pytest.mark.parametrize(
    ("durable", "current", "busy", "expected"),
    [
        ("completed", None, False, "completed"),
        ("error", None, False, "failed"),
        ("timeout", None, False, "failed"),
        ("interrupted", None, False, "interrupted"),
        ("stopped", None, False, "stopped"),
        ("active", "launching", True, "launching"),
        ("active", None, True, "running"),
        ("active", None, False, "idle"),
    ],
)
def test_child_status_mapping(durable: str, current: str | None, busy: bool, expected: str) -> None:
    assert wire.child_status(durable_status=durable, current_task_status=current, busy=busy) == expected


def test_child_summary_from_row_reads_fanout_and_lineage() -> None:
    view = wire.ChildRowView(
        row={
            "kind": "delegate",
            "id": "c1",
            "parent_session_id": "host",
            "started_at": "2026-01-01 00:00:00",
            "ended_at": None,
            "delegate_runtime": '{"fanout_id": "fan_1", "fanout_state": "running"}',
            "current_span": "fit_model",
        },
        summary={"tool": "Analyst", "busy": True, "current_task_status": None, "last_message_preview": "working"},
        durable_status="active",
        cost_usd=0.5,
    )
    child = wire.child_summary_from_row(view, root_id="host", host_id="host", depth=1)
    assert child.status == "running" and child.fanout_id == "fan_1" and child.parent_id == "host"
    assert child.current_tool == "fit_model" and child.cost_usd == 0.5 and child.started_at > 0
    assert child.can_stop and not hasattr(child, "can_resume")
    done = wire.child_summary_from_row(
        wire.ChildRowView(
            row={**view.row, "ended_at": "2026-01-01 00:01:00"}, summary=view.summary, durable_status="completed"
        ),
        root_id="host",
        host_id="host",
        depth=1,
    )
    assert done.terminal and not done.can_stop
    assert (done.contract_met, done.contract_total) == (0, 0)  # no criteria by default
    live = wire.child_summary_from_row(
        dataclasses.replace(view, contract_progress=(2, 5)), root_id="host", host_id="host", depth=1
    )
    assert (live.contract_met, live.contract_total) == (2, 5)


def test_classification() -> None:
    assert wire.classify_path("a/b.py") == "code" and wire.language_for("a/b.py") == "python"
    assert wire.classify_path("x.svg") == "svg" and wire.classify_path("r.pdf") == "pdf"
    assert wire.classify_path("d", is_dir=True) == "dir" and wire.classify_path("blob.bin") == "binary"


# ---------------------------------------------------------------------------------------- projections


def test_ledger_projection_from_the_real_view() -> None:
    """``SessionLedgerView`` (the StateDB read model) -> ``contracts.Ledger`` with flattened anchors."""
    from scigent.state import session_ledger as sl

    anchor = sl.LedgerAnchor(session_id=S, turn_id=3, message_id=118, message_uuid="9b1d-uuid")
    goal = sl.LedgerNode(
        node_id="0a1b2c3d4e",
        kind="goal",
        title="Fit the dose curve",
        detail="Use a 4PL model.",
        source_kind="user",
        source_ref="message:118",
        anchor=anchor,
        created_at="2026-12-01T10:00:00+00:00",
        updated_at="2026-12-01T10:05:00Z",
        seq=1,
    )
    old = sl.LedgerNode(
        node_id="9f8e7d6c5b",
        parent_id=goal.node_id,
        kind="fact",
        status="superseded",
        superseded_by="1234567890",
        title="EC50 = 3 uM",
        source_kind="turn",
        source_ref=None,
        anchor=sl.LedgerAnchor(session_id=S),
        created_at="2026-12-01T10:01:00+00:00",
        updated_at="2026-12-01T10:02:00+00:00",
        seq=2,
    )
    view = sl.SessionLedgerView(session_id=S, revision=5, nodes=(goal, old), total=7, active_total=1, truncated=True)
    ledger = projections.ledger_from_view(S, view)
    assert (ledger.session_id, ledger.revision, ledger.total, ledger.active_total, ledger.truncated) == (
        S,
        5,
        7,
        1,
        True,
    )
    assert ledger.forkable and ledger.fork_block_reason is None
    g, f = ledger.nodes
    assert (g.node_id, g.parent_id, g.kind, g.status, g.title, g.detail) == (
        "0a1b2c3d4e",
        None,
        "goal",
        "active",
        "Fit the dose curve",
        "Use a 4PL model.",
    )
    assert (g.session_id, g.turn_id, g.message_id, g.message_uuid) == (S, 3, 118, "9b1d-uuid")
    assert g.created_at == 1796119200.0 and g.updated_at == g.created_at + 300 and g.anchored
    assert (f.parent_id, f.status, f.superseded_by, f.source_kind, f.source_ref) == (
        goal.node_id,
        "superseded",
        "1234567890",
        "turn",
        None,
    )
    assert (f.turn_id, f.message_id, f.message_uuid) == (None, None, None) and not f.anchored
    assert ledger.node("9f8e7d6c5b") == f and ledger.children_of(goal.node_id) == (f,)
    assert ledger.subtree(goal.node_id) == ((f, 1),) and ledger.ancestors(f.node_id) == (g,)

    assert (g.folded_into, g.title_pinned) == (None, False)

    blocked = projections.ledger_from_view(S, sl.SessionLedgerView(session_id=S), forkable=False)
    assert blocked.nodes == () and blocked.revision == 0 and not blocked.forkable
    assert blocked.fork_block_reason == c.LEDGER_FORK_BLOCK_DELEGATE


def _sl_node(sl, node_id: str, seq: int, **kw):
    return sl.LedgerNode(
        node_id=node_id,
        kind=kw.pop("kind", "result"),
        title=kw.pop("title", node_id),
        source_kind=kw.pop("source_kind", "tool"),
        anchor=sl.LedgerAnchor(session_id=S, turn_id=1, message_id=10 + seq),
        created_at="2026-12-01T10:00:00+00:00",
        updated_at="2026-12-01T10:00:00+00:00",
        seq=seq,
        **kw,
    )


def test_folded_ledger_projection_matches_the_state_top_level() -> None:
    """A fold group + members project with ``folded_into`` / ``title_pinned``; ``Ledger.top_level`` and
    ``Ledger.members`` agree with ``state.session_ledger.top_level_nodes`` / ``fold_members``."""
    from scigent.state import session_ledger as sl

    # graph-visible members (turn results under an era fold): a tool-step leaf fold is hidden in v2
    turn = {"source_kind": "turn"}
    goal = _sl_node(sl, "a000000001", 1, kind="goal", source_kind="user", title="Fit it")
    m1 = _sl_node(sl, "a000000002", 2, parent_id=goal.node_id, title="k fitted", folded_into="a000000009", **turn)
    leaf = _sl_node(sl, "a000000003", 3, parent_id=m1.node_id, kind="note", source_kind="turn")  # under a member
    m2 = _sl_node(sl, "a000000004", 4, parent_id=goal.node_id, title="CI computed", folded_into="a000000009", **turn)
    recent = _sl_node(sl, "a000000005", 5, parent_id=goal.node_id, title="plot saved", **turn)
    group = _sl_node(
        sl,
        "a000000009",
        9,
        parent_id=goal.node_id,
        kind="group",
        source_kind="fold",
        source_ref=f"fold:era:{m1.node_id}",
        title="Pinned title",
        title_pinned=True,
    )
    view = sl.SessionLedgerView(session_id=S, revision=3, nodes=(group, goal, m1, leaf, m2, recent), total=6)
    ledger = projections.ledger_from_view(S, view)
    assert [n.node_id for n in ledger.nodes] == [n.node_id for n in (goal, m1, leaf, m2, recent, group)]  # seq order
    g = ledger.node(group.node_id)
    assert g is not None and g.is_group and g.title_pinned and g.source_kind == "fold"
    assert ledger.node(m1.node_id).folded_into == group.node_id

    # the folded top level: same SET as the state helper; the group sorts at its first member
    assert {n.node_id for n in ledger.top_level()} == {n.node_id for n in sl.top_level_nodes(view)}
    assert [n.node_id for n in ledger.top_level()] == [goal.node_id, group.node_id, recent.node_id]
    assert [n.node_id for n in ledger.members(group.node_id)] == [
        n.node_id for n in sl.fold_members(view, group.node_id)
    ]
    assert ledger.folded_count(group.node_id) == 3  # two members + the note under one of them


def test_legacy_tool_nodes_and_leaf_folds_leave_the_graph() -> None:
    """Ledger v2: tool / delegation nodes and a ``fold:leaf:`` tool-step group are history, not graph."""
    from scigent.state import session_ledger as sl

    goal = _sl_node(sl, "b000000001", 1, kind="goal", source_kind="user", title="Fit it")
    m1 = _sl_node(sl, "b000000002", 2, parent_id=goal.node_id, folded_into="b000000009")
    deleg = _sl_node(sl, "b000000003", 3, parent_id=goal.node_id, source_kind="delegation")
    group = _sl_node(
        sl,
        "b000000009",
        9,
        parent_id=goal.node_id,
        kind="group",
        source_kind="fold",
        source_ref=f"fold:leaf:{goal.node_id}",
    )
    ledger = projections.ledger_from_view(S, sl.SessionLedgerView(session_id=S, nodes=(group, goal, m1, deleg)))
    assert [n.node_id for n in ledger.top_level()] == [goal.node_id]
    assert not any(
        ledger.graph_visible(n) for n in (ledger.node(x) for x in (m1.node_id, deleg.node_id, group.node_id))
    )
    assert ledger.members(group.node_id) == (ledger.node(m1.node_id),)  # data kept for the node window


def test_qt_ledger_vocabularies_match_the_core() -> None:
    """``contracts`` duplicates the ledger vocabularies as plain data; they must not drift."""
    from scigent.platforms.qt.fake_core import LEDGER_MAX_DEPTH
    from scigent.state import session_ledger as sl

    assert c.LEDGER_NODE_KINDS == sl.LEDGER_NODE_KINDS
    assert c.AUTHORED_LEDGER_NODE_KINDS == sl.AUTHORED_LEDGER_NODE_KINDS
    assert c.LEDGER_SOURCE_KINDS == sl.LEDGER_SOURCE_KINDS
    assert c.LEDGER_NODE_STATUSES == sl.LEDGER_NODE_STATUSES
    # ledger v2 (LEDGER_V2_PLAN.md 3.2): the authored set stays exactly the seven
    assert c.AUTHORED_LEDGER_NODE_KINDS == ("goal", "question", "decision", "fact", "result", "artifact", "note")
    assert c.COLLAPSED_LEDGER_KINDS == sl.COLLAPSED_LEDGER_KINDS
    assert c.LEDGER_VERDICTS == sl.LEDGER_VERDICTS
    assert c.LEDGER_VERDICT_STATES == sl.LEDGER_VERDICT_STATES
    assert set(c.LEDGER_GRAPH_HIDDEN_KINDS) <= set(sl.LEDGER_NODE_KINDS)
    assert set(c.LEDGER_GRAPH_HIDDEN_SOURCES) <= set(sl.LEDGER_SOURCE_KINDS)
    assert set(c.LEDGER_USER_STATUSES) < set(sl.LEDGER_NODE_STATUSES)
    assert LEDGER_MAX_DEPTH == sl.MAX_LEDGER_DEPTH
    token = c.ledger_ref_token("0a1b2c3d4e")
    assert sl.LEDGER_REF_TOKEN_RE.findall(f"see {token} please") == ["0a1b2c3d4e"]


# ------------------------------------------------------------------------------ fixer regressions
def test_live_items_and_republish_snapshot_the_open_segments() -> None:
    log = PostLog()
    tr = wire.WireTranslator(log)
    tr.publish(S, wire.EVT_RESPONSE_CREATED, {"response": {"id": "r1"}})
    tr.publish(S, wire.EVT_TEXT_DELTA, {"delta": "Hel"})
    tr.publish(S, wire.EVT_TEXT_DELTA, {"delta": "lo"})
    tr.publish(S, wire.EVT_ITEM_DONE, {"item": {"type": "function_call", "call_id": "k", "name": "fit"}})
    tr.publish(S, wire.EVT_TEXT_DELTA, {"delta": "More"})
    items = tr.live_items(S)
    assert [type(i).__name__ for i in items] == ["ToolCall", "AssistantText"]
    assert items[-1].text == "More" and items[-1].streaming and c.is_live_item_id(items[-1].id)
    log.posts.clear()
    assert tr.republish_live(S) == 2
    assert [n for n in log.names()] == ["transcriptItemUpdated", "transcriptItemUpdated"]
    assert tr.live_items("nobody") == ()


def test_per_session_streams_are_bounded() -> None:
    tr = wire.WireTranslator(PostLog())
    for i in range(wire.MAX_TRACKED_STREAMS + 50):
        tr.publish(f"child_{i}", wire.EVT_SESSION_STATUS, {"status": "idle"})
    assert len(tr._streams) <= wire.MAX_TRACKED_STREAMS + 1  # noqa: SLF001
    tr.publish("child_last", wire.EVT_SESSION_STATUS, {"status": "idle"})
    assert tr.turn_status("child_last") is not None


def test_project_index_hides_the_default_and_files_rows_by_label() -> None:
    from scigent.platforms.qt.contracts import SessionSummary
    from scigent.platforms.qt.core import wire as w

    index = w.project_index(
        {
            "data": [
                {"id": 1, "name": "default", "display_name": "default", "is_default": True},
                {"id": 4, "name": "a3f9c2", "display_name": "Hypoxia", "is_default": False},
            ],
            "default_id": 1,
        }
    )
    assert [(p.id, p.name) for p in index.projects] == [("4", "Hypoxia")]
    assert index.facade_id(1) is None and index.facade_id(4) == "4"
    filed = w.file_summary(SessionSummary("s", "t", project_name="Hypoxia"), index)
    assert (filed.project_id, filed.project_name) == ("4", "Hypoxia")
    unfiled = w.file_summary(SessionSummary("s", "t", project_name="default"), index)
    assert (unfiled.project_id, unfiled.project_name) == (None, None)
    assert w.file_summary(unfiled, None) is unfiled


def test_plan_usage_from_store_orders_windows_and_tolerates_junk() -> None:
    from scigent.platforms.qt.core import wire as w

    assert w.plan_usage_from_store(None) is None
    assert w.plan_usage_from_store({"windows": {"five_hour": {"utilization": "x"}}}) is None
    usage = w.plan_usage_from_store(
        {
            "windows": {
                "seven_day": {"utilization": 0.2, "resets_at": None},
                "five_hour": {"utilization": 1.2, "resets_at": 10, "status": "rejected"},
            },
            "observed_at": 3,
        }
    )
    assert [(x.key, x.utilization, x.resets_at, x.status) for x in usage.windows] == [
        ("five_hour", 1.2, 10.0, "rejected"),
        ("seven_day", 0.2, None, "allowed"),
    ]
    assert usage.observed_at == 3.0
