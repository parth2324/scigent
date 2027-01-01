"""Contract tests: FakeCore implements CoreFacade faithfully and emits the documented EventHub signals."""

from __future__ import annotations

import inspect
import re

import pytest

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.fake_core import FANOUT_TASKS, REPLY_MARKDOWN, FakeCore

WAIT_MS = 8000


def _final_state(recorder, session_id: str) -> str | None:
    states = recorder.turn_states(session_id)
    return states[-1] if states else None


# ---------------------------------------------------------------------------------------- structure


def test_fake_core_satisfies_the_facade_protocol() -> None:
    core = FakeCore(delay_scale=0, start_delay_s=0)
    assert isinstance(core, c.CoreFacade)
    assert c.FACADE_METHODS, "FACADE_METHODS must enumerate the protocol"
    for name in c.FACADE_METHODS:
        proto = inspect.signature(getattr(c.CoreFacade, name))
        impl = inspect.signature(getattr(FakeCore, name))
        assert list(impl.parameters) == list(proto.parameters), name
        for pname, param in proto.parameters.items():
            assert impl.parameters[pname].kind == param.kind, (name, pname)


def test_contract_dataclasses_are_frozen() -> None:
    item = c.UserText(id="m1", session_id="s", text="hi")
    with pytest.raises(AttributeError):
        item.text = "x"  # type: ignore[misc]
    assert c.TRANSCRIPT_ITEM_TYPES == tuple(c.TranscriptItem.__args__)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------------------- sessions


def test_seeded_sessions_and_archive(fake_core, recorder, qtbot) -> None:
    rows = fake_core.list_sessions()
    ids = [r.id for r in rows]
    assert "sess_archived" not in ids
    assert ids == ["sess_question", "sess_fanout", "sess_blank", "sess_lactate"]
    assert [r.updated_at for r in rows] == sorted((r.updated_at for r in rows), reverse=True)
    assert "sess_archived" in [r.id for r in fake_core.list_sessions(include_archived=True)]

    archived = fake_core.archive_session("sess_blank")
    assert archived.archived
    qtbot.waitUntil(lambda: any(a[0].id == "sess_blank" for a in recorder.named("sessionUpserted")), timeout=WAIT_MS)
    with pytest.raises(c.SessionNotFound):
        fake_core.archive_session("nope")
    with pytest.raises(c.CoreError):
        fake_core.rename_session("sess_lactate", "   ")


def test_create_session_applies_runtime_controls(fake_core) -> None:
    s = fake_core.create_session(runtime={"host_effort": "xhigh"})
    assert s.title is None and s.status == "idle"
    rc = fake_core.get_runtime_controls(s.id)
    assert rc.host_effort == "xhigh" and not hasattr(rc, "auto_mode")
    with pytest.raises(c.CoreError):  # auto mode is gone (LEDGER_ONLY.md D3)
        fake_core.set_runtime_controls(s.id, {"auto_mode": True})
    with pytest.raises(c.CoreError):
        fake_core.set_runtime_controls(s.id, {"host_model": "gpt-99"})
    with pytest.raises(c.CoreError):
        fake_core.set_runtime_controls(s.id, {"colour": "blue"})
    assert fake_core.set_runtime_controls(s.id, {"specialist_effort": "low"}).specialist_effort == "low"


def test_contracts_profiles_use_known_vocabulary() -> None:
    names = [p.name for p in c.RUNTIME_PROFILES]
    assert names == ["Balanced", "Deep", "Fast"] and len(set(names)) == len(names)
    for p in c.RUNTIME_PROFILES:
        assert p.host_model in c.MODELS and p.host_effort in c.EFFORTS
        assert p.specialist_model is None or p.specialist_model in c.MODELS
        assert p.specialist_effort is None or p.specialist_effort in c.EFFORTS
        assert set(p.changes()) <= c.RUNTIME_CONTROL_KEYS
    partial = c.RuntimeProfile("Host only", "claude-opus-5", "low")
    assert partial.changes() == {"host_model": "claude-opus-5", "host_effort": "low"}


def test_throttle_mode_vocabulary() -> None:
    assert [int(m) for m in c.ThrottleMode] == [0, 1, 2, 3]
    assert c.DEFAULT_THROTTLE_MODE is c.ThrottleMode.AUTONOMOUS
    assert [m.label for m in c.ThrottleMode] == ["Step-by-step", "Plan first", "Checkpoints", "Autonomous"]
    assert all(m.description and "\n" not in m.description for m in c.ThrottleMode)


def test_runtime_profiles_and_match(fake_core) -> None:
    sid = "sess_lactate"
    profiles = fake_core.list_runtime_profiles(sid)
    assert [p.name for p in profiles] == ["Balanced", "Deep", "Fast"]
    controls = fake_core.get_runtime_controls(sid)
    assert c.match_profile(controls, profiles).name == "Balanced"  # == FakeCore's seed controls
    changed = fake_core.set_runtime_controls(sid, {"host_effort": "low"})
    assert c.match_profile(changed, profiles) is None  # "Custom"
    fast = next(p for p in profiles if p.name == "Fast")
    assert c.match_profile(fake_core.set_runtime_controls(sid, fast.changes()), profiles) is fast
    with pytest.raises(c.SessionNotFound):
        fake_core.list_runtime_profiles("nope")


def test_throttle_mode_round_trip(fake_core) -> None:
    sid = "sess_lactate"
    assert fake_core.get_throttle_mode(sid) is c.DEFAULT_THROTTLE_MODE
    assert fake_core.set_throttle_mode(sid, 1) is c.ThrottleMode.PLAN_FIRST
    assert fake_core.get_throttle_mode(sid) is c.ThrottleMode.PLAN_FIRST
    assert fake_core.get_throttle_mode("sess_blank") is c.DEFAULT_THROTTLE_MODE  # per session
    assert fake_core.set_throttle_mode(sid, c.ThrottleMode.CHECKPOINTS) is c.ThrottleMode.CHECKPOINTS
    assert ("set_throttle_mode", (sid, 2)) in fake_core.calls
    for bad in (4, -1, "1", True):
        with pytest.raises(c.CoreError):
            fake_core.set_throttle_mode(sid, bad)  # type: ignore[arg-type]
    assert fake_core.get_throttle_mode(sid) is c.ThrottleMode.CHECKPOINTS
    with pytest.raises(c.SessionNotFound):
        fake_core.get_throttle_mode("nope")
    with pytest.raises(c.SessionNotFound):
        fake_core.set_throttle_mode("nope", 0)


# ---------------------------------------------------------------------------------------- transcript


def test_transcript_paging_covers_every_item_variant(fake_core) -> None:
    full = fake_core.load_transcript("sess_lactate", limit=200)
    kinds = {type(it) for it in full.items}
    assert kinds >= {c.UserText, c.Thinking, c.ToolCall, c.ToolResult, c.AssistantText, c.ImageItem, c.SystemNotice}
    assert all(isinstance(it, c.TRANSCRIPT_ITEM_TYPES) for it in full.items)
    assert not full.has_more_older and full.older_cursor is None

    last3 = fake_core.load_transcript("sess_lactate", limit=3)
    assert last3.items == full.items[-3:] and last3.has_more_older
    older = fake_core.load_transcript("sess_lactate", before=last3.older_cursor, limit=100)
    assert older.items + last3.items == full.items

    # The model asks in plain chat (no ask_user picker): the turn ended and the user types an answer.
    q = fake_core.load_transcript("sess_question").items
    assert isinstance(q[-1], c.AssistantText) and "Which normalisation" in q[-1].text
    assert fake_core.turn_status("sess_question").state == "idle"


def test_default_turn_streams_and_settles(fake_core, recorder, qtbot) -> None:
    sid = "sess_blank"
    result = fake_core.send_message(sid, "Fit the growth curves")
    assert result.accepted and not result.queued and result.item_id
    qtbot.waitUntil(lambda: _final_state(recorder, sid) == "idle", timeout=WAIT_MS)

    names = recorder.names()
    assert names.index("transcriptItemAppended") < names.index("turnStateChanged")
    assert recorder.turn_states(sid)[0] == "running"
    appended = [a[1] for a in recorder.named("transcriptItemAppended") if a[0] == sid]
    assert isinstance(appended[0], c.UserText) and appended[0].id == result.item_id
    assistant = next(it for it in appended if isinstance(it, c.AssistantText))
    assert assistant.streaming
    deltas = "".join(a[3] for a in recorder.named("transcriptDelta") if a[1] == assistant.id)
    assert deltas == REPLY_MARKDOWN
    final = [a[1] for a in recorder.named("transcriptItemUpdated") if a[1].id == assistant.id][-1]
    assert final.text == REPLY_MARKDOWN and not final.streaming
    assert any(isinstance(it, c.ImageItem) for it in appended)
    assert ("sess_blank", "files") in recorder.named("workspaceChanged")
    # The new figure becomes a ledger ``artifact`` node (source ``file``), hence an Artifact.
    fig = next(n for n in fake_core.get_ledger(sid).nodes if n.kind == "artifact")
    assert (fig.source_kind, fig.source_ref, fig.detail) == (
        "file",
        "file:figures/growth_curve_v2.png",
        "figures/growth_curve_v2.png",
    )
    assert [a.path for a in fake_core.list_artifacts(sid)] == ["figures/growth_curve_v2.png"]
    # the durable transcript matches what was streamed
    stored = fake_core.load_transcript(sid, limit=100).items
    assert [it.id for it in stored] == [it.id for it in appended]
    assert next(it for it in stored if it.id == assistant.id).text == REPLY_MARKDOWN
    # first message titles the session
    assert next(s for s in fake_core.list_sessions() if s.id == sid).title == "Fit the growth curves"


def test_message_while_busy_is_queued(fake_core_factory, recorder, qtbot) -> None:
    core = fake_core_factory(delay_scale=0.2)
    sid = "sess_blank"
    assert core.send_message(sid, "first").accepted
    queued = core.send_message(sid, "second")
    assert queued.accepted and queued.queued
    assert not core.send_message(sid, "with file", attachments=["a.csv"]).accepted
    qtbot.waitUntil(
        lambda: len([a for a in recorder.named("transcriptItemAppended") if isinstance(a[1], c.UserText)]) == 2,
        timeout=WAIT_MS,
    )
    core.interrupt(sid)


def test_interrupt_closes_open_items(fake_core_factory, recorder, qtbot) -> None:
    core = fake_core_factory(delay_scale=1.0)
    sid = "sess_blank"
    core.send_message(sid, "Fit the growth curves")
    qtbot.waitUntil(lambda: bool(recorder.named("transcriptDelta")), timeout=WAIT_MS)
    assert core.interrupt(sid)
    qtbot.waitUntil(lambda: _final_state(recorder, sid) == "idle", timeout=WAIT_MS)
    assert "interrupting" in recorder.turn_states(sid)
    items = core.load_transcript(sid, limit=100).items
    assert isinstance(items[-1], c.SystemNotice) and items[-1].kind == "interrupted"
    assert not any(getattr(it, "streaming", False) for it in items)
    assert not any(isinstance(it, c.ToolCall) and it.status == "in_progress" for it in items)
    assert core.interrupt(sid) is False  # nothing left to interrupt


def test_failed_turn(fake_core, recorder, qtbot) -> None:
    fake_core.send_message("sess_blank", "please fail")
    qtbot.waitUntil(lambda: _final_state(recorder, "sess_blank") == "failed", timeout=WAIT_MS)
    assert any(
        a[1].level == "error" for a in recorder.named("transcriptItemAppended") if isinstance(a[1], c.SystemNotice)
    )


def test_ask_in_plain_chat(fake_core, recorder, qtbot) -> None:
    sid = "sess_blank"
    fake_core.send_message(sid, "ask me which method")
    qtbot.waitUntil(lambda: _final_state(recorder, sid) == "idle", timeout=WAIT_MS)
    items = fake_core.load_transcript(sid, limit=50).items
    assert isinstance(items[-1], c.AssistantText) and "1. Blank-subtracted OD600" in items[-1].text
    assert not hasattr(fake_core, "pending_question") and not hasattr(fake_core, "answer_ask_user")


def test_slash_commands(fake_core, recorder, qtbot) -> None:
    names = [cmd.name for cmd in fake_core.list_slash_commands()]
    assert "workflow" not in names and "plot" in names
    assert not fake_core.run_slash_command("sess_blank", "nope").accepted
    assert fake_core.run_slash_command("sess_blank", "plot", "results.csv").accepted
    qtbot.waitUntil(lambda: _final_state(recorder, "sess_blank") == "idle", timeout=WAIT_MS)
    first = recorder.named("transcriptItemAppended")[0][1]
    assert first.text == "/plot results.csv"


# ---------------------------------------------------------------------------------------- delegation


def test_fanout_tree_progress_and_finish(fake_core, recorder, qtbot) -> None:
    sid = "sess_blank"
    fake_core.send_message(sid, "fan out the knockout screen")
    qtbot.waitUntil(lambda: _final_state(recorder, sid) == "idle", timeout=WAIT_MS)

    children = fake_core.list_children(sid)
    assert len(children) == len(FANOUT_TASKS) + 2  # six + two grandchildren
    top = [ch for ch in children if ch.depth == 1]
    assert len({ch.fanout_id for ch in top}) == 1 and top[0].fanout_id
    seen = set()
    for ch in children:  # parents precede children
        assert ch.parent_id == sid or ch.parent_id in seen
        seen.add(ch.id)
    statuses = sorted(ch.status for ch in children)
    assert statuses.count("failed") == 1 and statuses.count("completed") == len(children) - 1
    failed = next(ch for ch in children if ch.status == "failed")
    assert failed.error and not failed.can_stop
    # contract progress n/m: a running child shows mid-progress; a finished one met everything
    upserts = [a[1] for a in recorder.named("childUpserted")]
    assert any(u.status == "running" and 0 < u.contract_met < u.contract_total for u in upserts)
    assert all(ch.contract_met == ch.contract_total == 3 for ch in children if ch.status == "completed")
    assert failed.contract_total == 3 and failed.contract_met < 3

    finished_ids = {a[1].id for a in recorder.named("childFinished")}
    assert finished_ids == {ch.id for ch in children}
    progress = recorder.named("childProgress")
    assert progress and all(isinstance(a[1], c.ChildProgress) for a in progress)
    assert all(ch.cost_usd > 0 for ch in children)
    assert any(n.kind == "child_finished" for (n,) in recorder.named("notification"))

    page = fake_core.load_child_transcript(top[0].id)
    assert isinstance(page.items[0], c.UserText) and page.items[0].text.startswith("Task brief")
    with pytest.raises(c.SessionNotFound):
        fake_core.load_child_transcript("sess_blank")
    assert not fake_core.send_message(top[0].id, "hi").accepted  # machine-driven


def test_stop_and_relay_child(fake_core_factory, recorder, qtbot) -> None:
    core = fake_core_factory(delay_scale=0.5)
    sid = "sess_blank"
    core.send_message(sid, "fan out")
    qtbot.waitUntil(lambda: any(a[1].status == "running" for a in recorder.named("childUpserted")), timeout=WAIT_MS)
    target = next(ch for ch in core.list_children(sid) if ch.status == "running")
    assert core.relay_to_child(target.id, "  ") is False
    assert core.relay_to_child(target.id, "Also look up golgi.")
    relayed = core.load_child_transcript(target.id).items
    assert isinstance(relayed[-1], c.UserText) and relayed[-1].text == "Also look up golgi."
    assert core.stop_child(target.id)
    qtbot.waitUntil(
        lambda: any(a[1].id == target.id and a[1].status == "stopped" for a in recorder.named("childFinished")),
        timeout=WAIT_MS,
    )
    stopped = next(ch for ch in core.list_children(sid) if ch.id == target.id)
    assert not stopped.can_stop and not hasattr(core, "resume_child")
    assert core.stop_child(target.id) is False
    assert core.relay_to_child(target.id, "too late") is False
    with pytest.raises(c.SessionNotFound):
        core.relay_to_child("nope", "hi")
    core.interrupt(sid)


def test_seeded_fanout_has_mixed_terminal_states(fake_core) -> None:
    children = fake_core.list_children("sess_fanout")
    assert {ch.status for ch in children} == {"completed", "failed", "stopped"}
    top = {ch.status: ch for ch in children if ch.depth == 1 and ch.status != "completed"}
    assert (top["failed"].contract_met, top["failed"].contract_total) == (1, 3)
    assert (top["stopped"].contract_met, top["stopped"].contract_total) == (2, 4)
    assert any(ch.contract_total == 0 for ch in children)  # a child with no criteria keeps the plain line
    assert max(ch.depth for ch in children) == 2


# ---------------------------------------------------------------------------------------- workspace


def test_files_listing_reading_and_search(fake_core) -> None:
    sid = "sess_lactate"
    root = fake_core.list_files(sid)
    assert [e.name for e in root if e.is_dir] == ["analysis", "figures", "reports"]
    assert any(e.path == "README.md" and e.kind == "markdown" for e in root)
    figures = {e.name: e for e in fake_core.list_files(sid, "figures")}
    assert figures["growth_curve.png"].kind == "image" and figures["pathway.svg"].kind == "svg"

    py = fake_core.read_file(sid, "analysis/fit_model.py")
    assert py.kind == "code" and py.language == "python" and "def logistic" in (py.text or "")
    png = fake_core.read_file(sid, "figures/growth_curve.png")
    assert png.data is not None and png.data.startswith(b"\x89PNG")
    pdf = fake_core.read_file(sid, "reports/report_brief.pdf")
    assert pdf.kind == "pdf" and pdf.data is not None and pdf.data.startswith(b"%PDF")
    svg = fake_core.read_file(sid, "figures/pathway.svg")
    assert svg.kind == "svg" and svg.data is not None and b"<svg" in svg.data
    assert fake_core.file_path(sid, "figures/pathway.svg").is_file()
    assert fake_core.file_path(sid, "nope.txt") is None
    with pytest.raises(c.CoreError):
        fake_core.read_file(sid, "nope.txt")
    assert [e.path for e in fake_core.search_files(sid, "fit")] == ["analysis/fit_model.py"]
    assert fake_core.list_files("sess_blank") == []


def test_research_workspace_reads(fake_core) -> None:
    sid = "sess_lactate"
    for gone in ("get_brief", "get_memo", "save_memo", "list_reports", "render_report"):
        assert not hasattr(fake_core, gone), gone
    ledger = fake_core.get_ledger(sid)
    assert ledger.nodes and ledger.total == len(ledger.nodes)
    assert ledger.active_total == sum(1 for n in ledger.nodes if n.status == "active")
    # Artifacts are the ledger's artifact nodes naming workspace files (RealCore parity), seq order.
    arts = fake_core.list_artifacts(sid)
    expected = [n for n in ledger.nodes if n.kind == "artifact" and n.status != "superseded"]
    assert [(a.ref, a.label, a.path) for a in arts] == [(n.node_id, n.title, n.detail) for n in expected]
    assert {a.kind for a in arts} >= {"image", "svg"}
    assert all(fake_core.file_path(sid, a.path) is not None for a in arts)
    # The generic PDF is an ordinary workspace file (no report object).
    assert fake_core.read_file(sid, "reports/report_brief.pdf").kind == "pdf"
    blank = fake_core.get_ledger("sess_blank")  # every session has a ledger, possibly empty
    assert blank.nodes == () and blank.revision == 0 and blank.forkable
    assert fake_core.list_artifacts("sess_blank") == []


def test_core_status_lifecycle(hub, recorder, qtbot) -> None:
    core = FakeCore(delay_scale=0, start_delay_s=0)
    core.start(hub)
    core.shutdown()
    qtbot.waitUntil(lambda: len(recorder.named("coreStatusChanged")) == 3, timeout=WAIT_MS)
    assert [a[0].state for a in recorder.named("coreStatusChanged")] == ["starting", "ready", "stopped"]
    assert recorder.named("sessionsChanged") == [()]


def test_fake_core_reports_usage_and_capacity(fake_core) -> None:
    snap = fake_core.usage_snapshot([s.id for s in fake_core.list_sessions()])
    assert snap is not None and snap.capacity is not None and snap.capacity.pressure == "green"
    assert any(u.total_tokens for u in snap.sessions)


# ---------------------------------------------------------------------------------------- session ledger


def test_seeded_ledger_is_a_realistic_downward_graph(fake_core) -> None:
    ledger = fake_core.get_ledger("sess_lactate")
    by_id = {n.node_id: n for n in ledger.nodes}
    roots = [n for n in ledger.nodes if n.parent_id is None]
    assert [r.kind for r in roots] == ["goal"]  # the user's ask, on top (legacy history)
    assert all(n.parent_id is None or n.parent_id in by_id for n in ledger.nodes)
    assert {n.source_kind for n in ledger.nodes} <= set(c.LEDGER_SOURCE_KINDS)  # no "memo" any more
    # the legacy lactate history plus the v2 demo (sess_question) cover the whole vocabulary
    demo = fake_core.get_ledger("sess_question")
    assert {n.kind for n in (*ledger.nodes, *demo.nodes)} == set(c.LEDGER_NODE_KINDS)
    assert {n.source_kind for n in demo.nodes} == {"envelope", "check", "fold"}
    assert {n.status for n in ledger.nodes} == set(c.LEDGER_NODE_STATUSES)
    assert max(len(ledger.ancestors(n.node_id)) for n in ledger.nodes) >= 2  # deeper than one level
    old = next(n for n in ledger.nodes if n.status == "superseded")
    assert old.superseded_by in by_id and by_id[old.superseded_by].status == "active"
    assert all(re.fullmatch(r"[0-9a-f]{10}", n.node_id) for n in ledger.nodes)
    # Every node is anchored to a real transcript message of its session.
    ids = {it.id for it in fake_core.load_transcript("sess_lactate", limit=200).items}
    assert all(n.session_id == "sess_lactate" and n.anchored for n in ledger.nodes)
    assert all(f"msg_{n.message_id:05d}" in ids for n in ledger.nodes)
    assert roots[0].turn_id == 1 and roots[0].title == "Compare lactate across the three oxygen conditions."
    assert {n.verdict for n in ledger.nodes} == {None}
    assert fake_core.get_ledger("sess_fanout").nodes and fake_core.get_ledger("sess_question").nodes


def test_seeded_ledger_has_a_fold_group_with_ordered_members(fake_core) -> None:
    """The seed carries one legacy leaf fold (LEDGER_ONLY.md 4.3 shape): the group hangs under the goal
    and is anchored at its first member. Ledger v2: a tool-step fold and its tool members are history
    kept in the data (the node window lists them), not graph nodes."""
    ledger = fake_core.get_ledger("sess_lactate")
    (group,) = [n for n in ledger.nodes if n.kind == "group"]
    goal = next(n for n in ledger.nodes if n.kind == "goal")
    members = ledger.members(group.node_id)
    assert group.source_kind == "fold" and group.source_ref == f"fold:leaf:{goal.node_id}"
    assert group.parent_id == goal.node_id and group.folded_into is None
    assert [m.title for m in members] == [
        "contract_read succeeded",
        "contract_bash succeeded",
        "contract_bash succeeded",
        "contract_search succeeded",
    ]
    assert all(m.parent_id == goal.node_id and m.source_kind == "tool" for m in members)  # never reparented
    assert (group.turn_id, group.message_id) == (members[0].turn_id, members[0].message_id)
    assert group.title.startswith("4 tool steps:") and ledger.folded_count(group.node_id) == 4
    top = ledger.top_level()
    assert not ledger.graph_visible(group) and group not in top and not any(m in top for m in members)
    assert ledger.nodes.index(group) > ledger.nodes.index(members[-1])  # minted last
    newer = [n for n in ledger.children_of(goal.node_id) if n.kind == "result" and n.folded_into is None]
    assert newer and not any(n in top for n in newer)  # unfolded tool steps are hidden too
    with pytest.raises(c.CoreError):  # only the fold pass mints groups
        fake_core.add_ledger_node("sess_lactate", title="x", kind="group")


def test_ledger_user_writes_and_status(fake_core, recorder, qtbot) -> None:
    sid = "sess_lactate"
    goal = fake_core.get_ledger(sid).nodes[0]
    rev = fake_core.get_ledger(sid).revision
    note = fake_core.add_ledger_node(
        sid, title="  Check   plate edge effects ", detail="Wells A1/H12", parent_id=goal.node_id
    )
    assert (note.title, note.kind, note.source_kind, note.parent_id) == (
        "Check plate edge effects",
        "note",
        "user",
        goal.node_id,
    )
    assert (note.turn_id, note.message_id) == (goal.turn_id, goal.message_id)  # inherits the parent's anchor
    root = fake_core.add_ledger_node(sid, title="Top-level note")
    assert root.parent_id is None and (root.turn_id, root.message_id) == (1, goal.message_id)  # latest user msg
    assert fake_core.get_ledger(sid).revision == rev + 2
    qtbot.waitUntil(lambda: (sid, "ledger") in recorder.named("workspaceChanged"), timeout=WAIT_MS)
    resolved = fake_core.set_ledger_node_status(sid, note.node_id, "resolved")
    assert resolved.status == "resolved" and fake_core.get_ledger_node(sid, note.node_id) == resolved
    with pytest.raises(c.CoreError):
        fake_core.set_ledger_node_status(sid, note.node_id, "superseded")
    with pytest.raises(c.CoreError):
        fake_core.add_ledger_node(sid, title="   ")
    with pytest.raises(c.CoreError):
        fake_core.add_ledger_node(sid, title="x", parent_id="ffffffffff")
    assert fake_core.get_ledger_node(sid, "ffffffffff") is None


def test_a_new_turn_writes_no_goal_node(fake_core, recorder, qtbot) -> None:
    """Ledger v2 (RealCore parity): the ask is not a ledger node; a figure the turn writes becomes a
    ROOT artifact (no open contract), which only the Artifacts tab shows."""
    sid = fake_core.create_session().id
    assert fake_core.get_ledger(sid).nodes == ()
    fake_core.send_message(sid, "Plot the growth curves\nwith error bars")
    assert fake_core.wait_quiet(10.0)
    ledger = fake_core.get_ledger(sid)
    (art,) = ledger.nodes
    assert (art.kind, art.parent_id, art.source_kind, art.turn_id) == ("artifact", None, "file", 1)
    assert ledger.top_level() == () and not ledger.graph_visible(art)
    assert [a.ref for a in fake_core.list_artifacts(sid)] == [art.node_id]


def test_seeded_ledger_v2_units(fake_core) -> None:
    """The demo ledger's v2 part (LEDGER_V2_PLAN.md 9.1): one closed unit, one open unit, one
    standalone question; verdicts are set on criterion / contract / unit nodes."""
    ledger = fake_core.get_ledger("sess_question")
    by_id = {n.node_id: n for n in ledger.nodes}
    roots = [n.kind for n in ledger.nodes if n.parent_id is None]
    assert roots == ["question", "contract", "unit", "contract"]  # standalone, closed (+ its unit), open
    (unit,) = [n for n in ledger.nodes if n.kind == "unit"]
    closed = ledger.unit_contract(unit.node_id)
    assert closed is not None and closed.status == "resolved" and closed.folded_into == unit.node_id
    assert unit.source_kind == "fold" and unit.source_ref == f"unit:{closed.node_id}" and unit.parent_id is None
    assert unit.title == closed.title and unit.detail == "Closed unit: 3 criteria, 2 results."
    assert (unit.verdict, closed.verdict) == ("unmet", "unmet")

    # criteria v1 superseded by v2 (the version AND its criteria point at the new version)
    versions = [n for n in ledger.children_of(closed.node_id) if n.kind == "criteria"]
    assert [(v.title, v.status) for v in versions] == [
        ("Acceptance criteria (v1)", "superseded"),
        ("Acceptance criteria (v2)", "active"),
    ]
    v1, v2 = versions
    assert v1.superseded_by == v2.node_id
    assert all(x.status == "superseded" and x.superseded_by == v2.node_id for x in ledger.children_of(v1.node_id))
    crits = ledger.children_of(v2.node_id)
    assert [x.verdict for x in crits] == ["met", "unmet", "pending"]
    assert crits[0].verdict_reason and crits[1].verdict_reason and crits[2].verdict_reason == ""
    # the verdict history: append-only children, hidden from the graph; none for the pending one
    for crit in crits:
        history = [n for n in ledger.children_of(crit.node_id) if n.kind == "verdict"]
        assert [h.title for h in history] == ([crit.verdict] if crit.verdict != "pending" else [])
        assert all(h.source_kind == "check" and not ledger.graph_visible(h) for h in history)
    results = [n for n in ledger.children_of(closed.node_id) if n.kind == "result"]
    assert len(results) == 2 and all("\n\nEvidence:\n- " in r.detail for r in results)
    assert ledger.unit_tally(unit.node_id) == (1, 1, 0, 1)
    inside = ledger.unit_nodes(unit.node_id)
    assert inside[0].node_id == closed.node_id and all(n.folded_into is None for n in inside)
    assert {n.kind for n in inside} >= {"criteria", "criterion", "result", "sub_result", "issue"}

    # the open unit: a contract with criteria, an update and an open question
    (open_c,) = [n for n in ledger.nodes if n.kind == "contract" and n.folded_into is None]
    assert open_c.status == "active" and open_c.verdict == "pending"
    kids = {n.kind: n for n in ledger.children_of(open_c.node_id)}
    assert set(kids) == {"criteria", "update", "question"} and kids["question"].status == "active"
    assert ledger.unit_tally(open_c.node_id) == (0, 0, 0, 2)
    # a standalone question, outside every unit
    (standalone,) = [
        n for n in ledger.nodes if n.kind == "question" and n.source_kind == "envelope" and not n.parent_id
    ]
    assert standalone.status == "active"

    # top level: the unit stands in for its contract subtree; hidden machine nodes are gone
    top = ledger.top_level()
    assert unit in top and closed not in top and not any(n.node_id in {x.node_id for x in inside} for n in top)
    assert open_c in top and standalone in top
    assert all(ledger.graph_visible(n) for n in top) and not any(n.source_kind == "tool" for n in top)
    assert all(n.session_id == "sess_question" and n.anchored for n in by_id.values())
    ids = {it.id for it in fake_core.load_transcript("sess_question", limit=50).items}
    assert all(f"msg_{n.message_id:05d}" in ids for n in by_id.values())


def _two_turn_session(core) -> str:
    sid = core.create_session().id
    for text in ("Load the plate-reader export.", "Now compare lactate across conditions."):
        core.send_message(sid, text)
        assert core.wait_quiet(10.0)
    # the first turn writes a figure (recorded once as an artifact node); the asks write nothing
    assert [n.kind for n in core.get_ledger(sid).nodes] == ["artifact"]
    return sid


def test_fork_from_ledger_node_cuts_at_the_anchor_turn(fake_core, recorder, qtbot) -> None:
    sid = _two_turn_session(fake_core)
    first_art = fake_core.get_ledger(sid).nodes[0]
    assert first_art.turn_id == 1
    note = fake_core.add_ledger_node(sid, title="Edge wells look odd", parent_id=first_art.node_id)
    new_sid = fake_core.fork_from_ledger_node(sid, note.node_id)
    assert new_sid != sid
    qtbot.waitUntil(lambda: any(a[0].id == new_sid for a in recorder.named("sessionUpserted")), timeout=WAIT_MS)
    items = fake_core.load_transcript(new_sid, limit=200).items
    users = [it for it in items if isinstance(it, c.UserText)]
    assert len(users) == 1 and not isinstance(items[-1], c.UserText)  # the whole first turn, nothing after
    forked = fake_core.get_ledger(new_sid)
    first_turn = [n.node_id for n in fake_core.get_ledger(sid).nodes if n.turn_id == 1]
    assert [n.node_id for n in forked.nodes] == first_turn  # inside the cut + ancestors
    assert note.node_id in first_turn
    assert {n.turn_id for n in forked.nodes} == {1} and forked.revision == len(forked.nodes)
    assert len(fake_core.load_transcript(sid, limit=200).items) > len(items)  # the source is untouched

    # a fork is never placed: it lists on top of a reordered bucket
    src = next(s for s in fake_core.list_sessions() if s.id == sid)
    fake_core.reorder_sessions(
        src.project_id, [s.id for s in fake_core.list_sessions() if s.project_id == src.project_id]
    )
    again = fake_core.fork_from_ledger_node(sid, note.node_id)
    assert _bucket(fake_core, src.project_id)[0] == again

    child_id = next(ch.id for ch in fake_core.list_children("sess_fanout"))
    child = fake_core.get_ledger(child_id)
    assert not child.forkable and child.fork_block_reason
    with pytest.raises(c.CoreError):
        fake_core.fork_from_ledger_node(child_id, "0123456789")
    with pytest.raises(c.CoreError):
        fake_core.fork_from_ledger_node(sid, "ffffffffff")


# ---------------------------------------------------------------------------------------- share export
def test_fake_core_export_share_is_a_deterministic_static_document(fake_core: FakeCore) -> None:
    core = fake_core
    first = core.export_share("sess_lactate")
    assert isinstance(first, c.ShareExport)
    assert first == core.export_share("sess_lactate")  # deterministic for a given state
    assert first.filename.startswith("scigent-session-") and first.filename.endswith(".html")
    assert first.html.startswith("<!DOCTYPE html>") and "<script" not in first.html.lower()
    assert "Content-Security-Policy" in first.html
    assert "succeeded</li>" not in first.html  # legacy tool steps (and their fold) are not graph nodes
    demo = core.export_share("sess_question").html
    assert "<details>" in demo  # the seeded closed unit is a collapsible section
    assert "(1 met · 1 unmet · 1 open)" in demo  # ... with its criteria tally
    assert first.report_summary
    with pytest.raises(c.SessionNotFound):
        core.export_share("nope")


# ---------------------------------------------------------------------------------------- projects


def test_seeded_projects_and_filing(fake_core) -> None:
    assert [(p.id, p.name) for p in fake_core.list_projects()] == [
        ("proj_hypoxia", "Hypoxia"),
        ("proj_methods", "Methods"),
    ]
    by_id = {s.id: s for s in fake_core.list_sessions(include_archived=True)}
    assert by_id["sess_lactate"].project_id == by_id["sess_fanout"].project_id == "proj_hypoxia"
    assert by_id["sess_question"].project_id == "proj_methods"
    assert by_id["sess_blank"].project_id is None and by_id["sess_blank"].project_name is None


def test_project_crud_move_and_delete_keeps_sessions(fake_core, recorder, qtbot) -> None:
    p = fake_core.create_project("  Imaging  ")
    assert p.name == "Imaging" and p in fake_core.list_projects()
    qtbot.waitUntil(lambda: bool(recorder.named("projectsChanged")), timeout=WAIT_MS)
    for bad in ("", "   ", "a\nb", "x" * 81, "hypoxia"):  # empty, multi-line, too long, duplicate (casefold)
        with pytest.raises(c.CoreError):
            fake_core.create_project(bad)

    moved = fake_core.move_session_to_project("sess_blank", p.id)
    assert moved.project_id == p.id and moved.project_name == "Imaging"
    qtbot.waitUntil(
        lambda: any(a[0].id == "sess_blank" and a[0].project_id == p.id for a in recorder.named("sessionUpserted")),
        timeout=WAIT_MS,
    )
    renamed = fake_core.rename_project(p.id, "Microscopy")
    assert renamed.name == "Microscopy"
    assert {s.id: s for s in fake_core.list_sessions()}["sess_blank"].project_name == "Microscopy"
    with pytest.raises(c.CoreError):
        fake_core.rename_project(p.id, "Methods")
    with pytest.raises(c.CoreError):
        fake_core.move_session_to_project("sess_blank", "proj_nope")

    before = len(fake_core.list_sessions(include_archived=True))
    assert fake_core.delete_project("proj_hypoxia") == ["sess_lactate", "sess_fanout"]
    rows = {s.id: s for s in fake_core.list_sessions(include_archived=True)}
    assert len(rows) == before and rows["sess_lactate"].project_id is None and rows["sess_fanout"].project_name is None
    assert "proj_hypoxia" not in [x.id for x in fake_core.list_projects()]
    assert fake_core.move_session_to_project("sess_blank", None).project_id is None
    with pytest.raises(c.CoreError):
        fake_core.delete_project("proj_hypoxia")


def _bucket(core, project_id, *, include_archived: bool = False) -> list[str]:
    return [s.id for s in core.list_sessions(include_archived=include_archived) if s.project_id == project_id]


def test_manual_order_keys_rule() -> None:
    current = [("a", None), ("b", 5.0), ("c", None), ("d", 2.0)]
    # named members take 0..n-1; other PLACED members follow in their current order; unplaced stay
    # unplaced; unknown and repeated ids are ignored
    assert c.manual_order_keys(current, ["c", "zz", "a", "c"]) == {"c": 0.0, "a": 1.0, "b": 2.0, "d": 3.0}
    assert c.manual_order_keys(current, []) == {"b": 0.0, "d": 1.0}
    assert c.manual_order_keys([], ["a"]) == {}


def test_sorted_by_sort_key_lists_unplaced_rows_first_in_natural_order_then_placed_by_key() -> None:
    rows = [
        c.ProjectSummary(pid, pid, sort_key=key)
        for pid, key in (("n1", None), ("k2", 2.0), ("n2", None), ("k0", 0.0), ("k2b", 2.0))
    ]
    # unplaced first (incoming order kept), then ascending keys, ties in incoming order
    assert [p.id for p in c.sorted_by_sort_key(rows)] == ["n1", "n2", "k0", "k2", "k2b"]
    assert c.sorted_by_sort_key([]) == []


def test_reorder_sessions_within_a_bucket(fake_core, recorder, qtbot) -> None:
    assert _bucket(fake_core, "proj_hypoxia") == ["sess_fanout", "sess_lactate"]  # natural: newest first
    fake_core.reorder_sessions("proj_hypoxia", ["sess_lactate", "sess_fanout", "sess_question", "nope"])
    assert _bucket(fake_core, "proj_hypoxia") == ["sess_lactate", "sess_fanout"]
    keys = {s.id: s.sort_key for s in fake_core.list_sessions(include_archived=True)}
    assert keys["sess_lactate"] == 0.0 and keys["sess_fanout"] == 1.0
    assert keys["sess_question"] is None  # another bucket's member is ignored
    qtbot.waitUntil(lambda: bool(recorder.named("sessionsChanged")), timeout=WAIT_MS)
    assert ("reorder_sessions", ("proj_hypoxia", ["sess_lactate", "sess_fanout", "sess_question", "nope"])) in (
        fake_core.calls
    )

    # "no project" is a bucket too; a new (unplaced) session lists on top of the placed ones
    fake_core.reorder_sessions(None, ["sess_blank"])
    fresh = fake_core.create_session()
    assert _bucket(fake_core, None) == [fresh.id, "sess_blank"]
    newer = fake_core.create_session()
    assert _bucket(fake_core, None) == [newer.id, fresh.id, "sess_blank"]  # unplaced: newest first
    with pytest.raises(c.CoreError):
        fake_core.reorder_sessions("proj_nope", ["sess_lactate"])


def test_move_with_index_places_the_session_and_without_index_unplaces_it(fake_core, recorder, qtbot) -> None:
    fake_core.reorder_sessions("proj_hypoxia", ["sess_lactate", "sess_fanout"])
    moved = fake_core.move_session_to_project("sess_question", "proj_hypoxia", 1)
    assert moved.project_id == "proj_hypoxia" and moved.sort_key == 1.0
    assert _bucket(fake_core, "proj_hypoxia") == ["sess_lactate", "sess_question", "sess_fanout"]
    assert ("move_session_to_project", ("sess_question", "proj_hypoxia", 1)) in fake_core.calls

    # index past the end clamps to "last"; index 0 goes first
    fake_core.move_session_to_project("sess_blank", "proj_hypoxia", 99)
    assert _bucket(fake_core, "proj_hypoxia") == ["sess_lactate", "sess_question", "sess_fanout", "sess_blank"]
    fake_core.move_session_to_project("sess_blank", "proj_hypoxia", 0)
    assert _bucket(fake_core, "proj_hypoxia") == ["sess_blank", "sess_lactate", "sess_question", "sess_fanout"]

    # a move to the SAME bucket without an index keeps the position
    assert fake_core.move_session_to_project("sess_question", "proj_hypoxia").sort_key == 2.0
    assert _bucket(fake_core, "proj_hypoxia") == ["sess_blank", "sess_lactate", "sess_question", "sess_fanout"]

    # a move without an index keeps no position from the old bucket: it lists on top of the new one
    fake_core.reorder_sessions(None, [s.id for s in fake_core.list_sessions() if s.project_id is None])
    out = fake_core.move_session_to_project("sess_lactate", None)
    assert out.project_id is None and out.sort_key is None
    assert ("move_session_to_project", ("sess_lactate", None)) in fake_core.calls  # 2-arg log unchanged
    assert _bucket(fake_core, None)[0] == "sess_lactate"
    qtbot.waitUntil(lambda: bool(recorder.named("sessionsChanged")), timeout=WAIT_MS)

    # deleting a project unplaces its members (a position there means nothing in "no project")
    fake_core.delete_project("proj_hypoxia")
    assert all(s.sort_key is None for s in fake_core.list_sessions() if s.project_id is None)


def test_reorder_projects(fake_core, recorder, qtbot) -> None:
    assert [p.id for p in fake_core.list_projects()] == ["proj_hypoxia", "proj_methods"]
    fake_core.reorder_projects(["proj_methods", "proj_hypoxia", "proj_nope"])
    assert [(p.id, p.sort_key) for p in fake_core.list_projects()] == [("proj_methods", 0.0), ("proj_hypoxia", 1.0)]
    qtbot.waitUntil(lambda: bool(recorder.named("projectsChanged")), timeout=WAIT_MS)
    new = fake_core.create_project("Imaging")  # unplaced: on top of the placed ones
    newer = fake_core.create_project("Assays")  # unplaced ones keep creation order (not by name)
    assert [p.id for p in fake_core.list_projects()] == [new.id, newer.id, "proj_methods", "proj_hypoxia"]
    fake_core.reorder_projects(["proj_hypoxia", newer.id])
    assert [p.id for p in fake_core.list_projects()] == [new.id, "proj_hypoxia", newer.id, "proj_methods"]


def test_plan_usage_default_and_hook(fake_core) -> None:
    usage = fake_core.plan_usage()
    assert [(w.key, w.label, w.utilization) for w in usage.windows] == [
        ("five_hour", "5-hour", 0.42),
        ("seven_day", "Weekly", 0.18),
    ]
    assert all(w.resets_at for w in usage.windows)
    assert c.PLAN_USAGE_SOFT == 0.80 and c.PLAN_USAGE_HARD == 0.95
    fake_core.set_plan_usage(None)
    assert fake_core.plan_usage() is None
    custom = c.PlanUsage((c.PlanUsageWindow("five_hour", "5-hour", 0.9),))
    fake_core.set_plan_usage(custom)
    assert fake_core.plan_usage() is custom


def test_provider_usage_default_and_hook(fake_core) -> None:
    rows = fake_core.provider_usage()
    assert [(p.key, p.short, p.limit_known, p.ever_used) for p in rows] == [
        ("claude", "C", True, True),
        ("openai", "O", False, True),
        ("codex", "X", False, False),  # never used: the meter leaves it out
    ]
    assert [round(w.utilization, 2) for w in rows[0].windows] == [0.42, 0.18]
    assert all(p.tokens_today > 0 and p.tokens_total >= p.tokens_today for p in rows[:2])
    assert rows[2].tokens_today == rows[2].tokens_total == 0
    fake_core.set_plan_usage(None)  # Claude stays, without windows
    assert fake_core.provider_usage()[0].windows == () and not fake_core.provider_usage()[0].limit_known
    fake_core.set_provider_usage(())
    assert fake_core.provider_usage() == ()
    fake_core.set_provider_usage(None)
    assert len(fake_core.provider_usage()) == 3


def test_provider_usage_ever_used() -> None:
    assert not c.ProviderUsage("grok", "Grok", "G").ever_used
    assert c.ProviderUsage("grok", "Grok", "G", tokens_total=1).ever_used
    assert c.ProviderUsage("grok", "Grok", "G", tokens_today=1).ever_used
    assert c.ProviderUsage("claude", "Claude", "C", (c.PlanUsageWindow("five_hour", "5-hour", 0.0),)).ever_used
