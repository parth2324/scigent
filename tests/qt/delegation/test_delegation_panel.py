"""Delegation panels against FakeCore: tree shape, live fan-out, stop / resume, transcripts, throughput."""

from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtCore import QElapsedTimer, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import QLabel, QMainWindow, QSplitter

from scigent.platforms.qt import panels
from scigent.platforms.qt.contracts import ChildProgress, ChildSummary, SystemNotice, ToolCall, UserText
from scigent.platforms.qt.delegation.model import (
    COL_COST,
    COL_ELAPSED,
    COL_PROGRESS,
    COL_STATUS,
    COL_TASK,
    ChildRole,
    ChildTreeModel,
    DetailRole,
    KindRole,
    StatusRole,
    format_cost,
    format_elapsed,
    merge_progress,
)
from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel
from scigent.platforms.qt.delegation.transcript import (
    ChatTranscriptAdapter,
    ChildTranscriptTab,
    FallbackTranscriptView,
    make_transcript_view,
)
from scigent.platforms.qt.shell.center_tabs import CenterTabs

ROOT = "sess_test"


def _center_tabs(qtbot, core, hub, *, owned: bool = True) -> CenterTabs:
    """The chat pane's tabs as the main window wires them: an opened child is a ``subagent`` tab
    (``owned=False``: the caller parents it, so qtbot must not close it again)."""
    import scigent.platforms.qt.delegation.panels as dpanels

    dpanels.register()
    tabs = CenterTabs(QLabel("chat"), core, hub)
    if owned:
        qtbot.addWidget(tabs)
    hub.openChildRequested.connect(lambda cid: tabs.open(hub.active_session_id, "subagent", cid))
    return tabs


def _child(cid: str, parent: str = ROOT, **kw) -> ChildSummary:
    base = {"root_id": ROOT, "title": f"Task {cid}", "persona": "bio_analyst", "started_at": time.time()}
    base.update(kw)
    return ChildSummary(id=cid, parent_id=parent, **base)


def _walk(model, parent=QModelIndex()):  # noqa: B008
    for row in range(model.rowCount(parent)):
        idx = model.index(row, 0, parent)
        yield idx
        yield from _walk(model, idx)


def _children_by_title(model) -> dict[str, ChildSummary]:
    return {idx.data(ChildRole).title: idx.data(ChildRole) for idx in _walk(model) if idx.data(KindRole) == "child"}


def _make_panel(qtbot, core, hub, session: str, *, size=(560, 520)) -> SubagentsPanel:
    panel = SubagentsPanel(core, hub)
    panel.set_view_mode("list")  # these are the List (tree) view's tests; the graph: test_subagents_graph.py
    qtbot.addWidget(panel)
    panel.resize(*size)
    panel.show()
    hub.set_active_session(session)
    return panel


# --------------------------------------------------------------------------------------- model only
def test_formatting_helpers() -> None:
    assert format_elapsed(None) == "" and format_elapsed(5.2) == "5s"
    assert format_elapsed(125) == "2m 05s" and format_elapsed(3725) == "1h 02m"
    assert format_cost(0) == "—" and format_cost(0.21) == "$0.21" and format_cost(0.004) == "$0.004"
    c = _child("c1", progress=0.1, iterations_used=1)
    merged = merge_progress(c, ChildProgress("c1", ROOT, progress=0.5, current_tool="plot", cost_usd=0.3))
    assert (merged.progress, merged.current_tool, merged.cost_usd, merged.iterations_used) == (0.5, "plot", 0.3, 1)
    assert merge_progress(c, ChildProgress("c1", ROOT)) is c


def test_model_groups_fanouts_nests_and_adopts_orphans(qapp) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.upsert(_child("a", fanout_id="f1"))
    model.upsert(_child("b", fanout_id="f1"))
    model.upsert(_child("solo"))
    # a grandchild whose parent arrives later sits at the root, then moves under its parent
    model.upsert(_child("gc", parent="late"))
    assert model.rowCount() == 3  # group, solo, orphan gc
    model.upsert(_child("late"))
    model.flush()
    late = model.index_for("late")
    assert model.rowCount(late) == 1 and model.index(0, 0, late).data(ChildRole).id == "gc"
    group = model.index(0, 0)
    assert group.data(KindRole) == "group" and model.rowCount(group) == 2
    assert group.data(Qt.ItemDataRole.DisplayRole) == "Fan-out · 2 tasks"
    # not this tree → ignored
    assert not model.upsert(ChildSummary(id="x", parent_id="other", root_id="other", title="x"))
    assert model.summary.running == 5 and model.summary.text().startswith("5 running")


def test_model_coalesces_progress_into_timed_flushes(qtbot) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    for i in range(4):
        model.upsert(_child(f"c{i}", fanout_id="f"))
    model.flush()
    changed: list[int] = []
    model.dataChanged.connect(lambda tl, br, roles=(): changed.append(tl.row()))
    flushes = model.flushes
    for tick in range(50):  # 200 updates in one burst
        for i in range(4):
            model.apply_progress(ChildProgress(f"c{i}", ROOT, progress=tick / 50, current_tool="run_python"))
    assert changed == []  # nothing until the flush timer fires
    qtbot.waitUntil(lambda: model.flushes > flushes, timeout=1000)
    assert model.flushes == flushes + 1
    assert len(changed) == 5  # 4 children + their group, once each
    assert model.child("c3").progress == pytest.approx(49 / 50)


def test_snapshot_does_not_overwrite_newer_live_state(qapp) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.begin_snapshot()
    model.upsert(_child("a", status="completed", progress=1.0))  # live, newer
    model.apply_snapshot([_child("a", status="running", progress=0.2), _child("b")])
    assert model.child("a").status == "completed" and model.child("b") is not None


# --------------------------------------------------------------------------------------- with FakeCore
def test_seeded_fanout_tree_shape_and_summary(qtbot, hub, fake_core, shot) -> None:
    panel = _make_panel(qtbot, fake_core, hub, "sess_fanout")
    qtbot.waitUntil(lambda: panel.model.summary.total == 8, timeout=3000)
    model = panel.model
    assert model.rowCount() == 1
    group = model.index(0, 0)
    assert group.data(KindRole) == "group" and model.rowCount(group) == 6
    kids = _children_by_title(model)
    hif = model.index_for(kids["Knockout HIF1A: transcript panel"].id)
    assert model.rowCount(hif) == 2  # nested grandchildren
    s = panel.model.summary
    assert (s.running, s.done, s.failed, s.stopped) == (0, 6, 1, 1)
    assert panel.accessibleDescription().startswith("0 running · 6 done · 1 failed · 1 stopped")
    assert panel.findChild(QLabel, "subagentsStrip") is None  # counts are not redisplayed in the header
    failed = model.index_for(kids["Knockout MPC1: pyruvate import"].id)
    assert failed.siblingAtColumn(COL_STATUS).data() == "Failed"
    assert "Assay table missing" in failed.data(DetailRole)
    assert failed.siblingAtColumn(COL_COST).data() == "$0.21"
    assert failed.siblingAtColumn(COL_PROGRESS).data() == "5/12"
    assert panel.tree.isExpanded(group) and panel.tree.isExpanded(hif)
    # selecting a failed child enables resume, not stop
    panel.select_child(failed.data(ChildRole).id)
    assert panel.act_resume.isEnabled() and not panel.act_stop.isEnabled() and panel.act_open.isEnabled()
    shot(panel, "delegation_seeded_fanout")


def test_events_for_other_sessions_are_ignored(qtbot, hub, fake_core) -> None:
    panel = _make_panel(qtbot, fake_core, hub, "sess_blank")
    qtbot.waitUntil(lambda: fake_core.calls.count(("list_children", ("sess_blank",))) == 1, timeout=2000)
    hub.post(
        "childUpserted", "sess_other", ChildSummary(id="z", parent_id="sess_other", root_id="sess_other", title="z")
    )
    qtbot.wait(50)
    assert panel.model.rowCount() == 0 and panel.placeholder.isVisible() and not panel.tree.isVisible()
    assert panel.accessibleDescription() == "No subagents in this session"


def test_live_fanout_streams_into_tree(qtbot, hub, fake_core_factory, shot) -> None:
    core = fake_core_factory(delay_scale=0.3)
    panel = _make_panel(qtbot, core, hub, "sess_blank")
    statuses_seen: dict[str, set[str]] = {}
    panel.model.childChanged.connect(lambda c: statuses_seen.setdefault(c.title, set()).add(c.status))
    assert core.send_message("sess_blank", "fan out the knockout screen").accepted
    qtbot.waitUntil(lambda: panel.model.summary.running >= 6, timeout=5000)
    qtbot.wait(150)
    running = next(c for c in panel.model.children_list() if c.status == "running")
    # a child first seen live is timed by the local clock (FakeCore's clock is not wall time)
    elapsed = panel.model.index_for(running.id).siblingAtColumn(COL_ELAPSED).data()
    assert elapsed.endswith("s") and "m" not in elapsed and "h" not in elapsed, elapsed
    shot(panel, "delegation_live_fanout_running")
    qtbot.waitUntil(lambda: panel.model.summary.total == 8 and panel.model.summary.running == 0, timeout=20000)
    s = panel.model.summary
    assert (s.done, s.failed) == (7, 1)
    kids = _children_by_title(panel.model)
    assert kids["Knockout MPC1: pyruvate import"].status == "failed"
    assert "running" in statuses_seen["Knockout LDHA: lactate flux"]
    group = panel.model.index(0, 0)
    # subtree denominator, matching the "7/8 done, 1 failed" subtitle (grandchildren count)
    assert group.siblingAtColumn(COL_PROGRESS).data() == "7/8"
    assert group.data(StatusRole) == "failed"
    shot(panel, "delegation_live_fanout_done")


def test_stop_then_resume_a_running_child(qtbot, hub, fake_core_factory) -> None:
    # children live for seconds, so Stop lands before they finish even on a loaded machine
    core = fake_core_factory(delay_scale=4.0)
    panel = _make_panel(qtbot, core, hub, "sess_blank")
    core.send_message("sess_blank", "fan out")
    qtbot.waitUntil(lambda: any(c.status == "running" for c in panel.model.children_list()), timeout=10000)
    # a leaf (HIF1A spawns grandchildren; stopping a parent asks for confirmation — see the polish tests)
    target = next(
        c for c in panel.model.children_list() if c.status == "running" and c.depth == 1 and "HIF1A" not in c.title
    )
    panel.select_child(target.id)
    assert panel.act_stop.isEnabled()
    panel.act_stop.trigger()
    assert panel.model.index_for(target.id).siblingAtColumn(COL_STATUS).data() == "Stopping…"
    qtbot.waitUntil(lambda: panel.model.child(target.id).status == "stopped", timeout=10000)
    assert ("stop_child", (target.id,)) in core.calls
    qtbot.waitUntil(lambda: panel.act_resume.isEnabled(), timeout=2000)
    panel.act_resume.trigger()
    qtbot.waitUntil(lambda: panel.model.child(target.id).status == "running", timeout=10000)
    assert ("resume_child", (target.id,)) in core.calls
    core.interrupt("sess_blank")  # tear the rest down quickly


def test_stop_refused_shows_message(qtbot, hub, fake_core) -> None:
    panel = _make_panel(qtbot, fake_core, hub, "sess_fanout")
    qtbot.waitUntil(lambda: panel.model.summary.total == 8, timeout=3000)
    done = next(c for c in panel.model.children_list() if c.status == "completed")
    panel.stop_child(done.id)  # FakeCore returns False for terminal children
    qtbot.waitUntil(lambda: panel.message.isVisible(), timeout=2000)
    assert "Could not stop" in panel.message.text()
    assert panel.model.index_for(done.id).siblingAtColumn(COL_STATUS).data() == "Completed"


def test_open_transcript_tab_from_tree_and_live_updates(qtbot, hub, fake_core_factory, shot) -> None:
    core = fake_core_factory(delay_scale=4.0)
    window = QMainWindow()
    qtbot.addWidget(window)
    tree = SubagentsPanel(core, hub)
    center = _center_tabs(qtbot, core, hub, owned=False)
    split = QSplitter()
    split.addWidget(center)
    split.addWidget(tree)
    window.setCentralWidget(split)
    window.resize(1100, 560)
    window.show()
    hub.set_active_session("sess_blank")
    core.send_message("sess_blank", "fan out")
    qtbot.waitUntil(lambda: any(c.status == "running" for c in tree.model.children_list()), timeout=10000)
    target = next(c for c in tree.model.children_list() if c.status == "running")
    idx = tree.model.index_for(target.id)
    assert not center.bar_visible()  # only the chat: no tab bar
    tree.tree.doubleClicked.emit(idx)  # → hub.request_open_child → a chat-pane tab
    tab = center.widget_for("subagent", target.id)
    assert isinstance(tab, ChildTranscriptTab) and len(center.entries()) == 1 and center.bar_visible()
    assert center.current_widget() is tab
    view = tab.view
    assert isinstance(view, ChatTranscriptAdapter)  # the chat workstream's TranscriptView, child mode
    assert view.view.child and view.view.session_id == target.id
    qtbot.waitUntil(lambda: len(view.item_ids()) >= 2, timeout=10000)  # brief + live tool calls
    items = [view.item(i) for i in view.item_ids()]
    assert isinstance(items[0], UserText) and any(isinstance(i, ToolCall) for i in items)
    assert tab.stop_btn.isEnabled() and tab.stop_btn.isVisible()
    # re-opening focuses the same tab
    hub.request_open_child(target.id)
    assert len(center.entries()) == 1
    qtbot.wait(200)
    shot(window, "delegation_transcript_live")
    tab.stop()
    qtbot.waitUntil(lambda: tab.summary is not None and tab.summary.status == "stopped", timeout=10000)
    qtbot.waitUntil(lambda: any(isinstance(view.item(i), SystemNotice) for i in view.item_ids()), timeout=3000)
    assert tab.resume_btn.isVisible() and tab.resume_btn.isEnabled()
    assert "Stopped" in tab.detail.text()
    center.close_current()
    # the last item closed: no empty pane is left behind, the chat fills the pane again
    assert center.entries() == [] and not center.bar_visible() and center.current_widget() is center.chat
    core.interrupt("sess_blank")


def test_open_child_from_elsewhere_looks_up_summary(qtbot, hub, fake_core, shot) -> None:
    hub.set_active_session("sess_fanout")
    titles: list[str] = []
    child = next(c for c in fake_core.list_children("sess_fanout") if c.status == "failed")
    tab = ChildTranscriptTab(fake_core, hub, child.id, session_id="sess_fanout")
    qtbot.addWidget(tab)
    tab.titleChanged.connect(titles.append)
    tab.resize(520, 460)
    tab.show()
    qtbot.waitUntil(lambda: tab.summary is not None, timeout=2000)
    qtbot.waitUntil(lambda: len(tab.view.item_ids()) >= 2, timeout=2000)
    assert tab.title.text() == child.title and "Failed" in tab.detail.text()
    assert tab.resume_btn.isEnabled() and not tab.stop_btn.isVisible()
    assert titles == [child.title]  # the chat-pane tab retitles from the child id to its title
    shot(tab, "delegation_transcript_seeded_failed")


def test_child_tab_reports_a_missing_child(qtbot, hub, fake_core) -> None:
    hub.set_active_session("sess_fanout")
    tab = ChildTranscriptTab(fake_core, hub, "child_gone", session_id="sess_fanout")
    qtbot.addWidget(tab)
    with qtbot.waitSignal(tab.itemMissing, timeout=2000):
        pass


def test_make_transcript_view_falls_back_without_chat(qtbot, hub, fake_core) -> None:
    view = make_transcript_view(fake_core, hub, "child_x", None, candidates=("scigent.platforms.qt.chat.nope:Nope",))
    qtbot.addWidget(view)
    assert isinstance(view, FallbackTranscriptView)
    qtbot.waitUntil(lambda: "Could not load" in view.status.text(), timeout=2000)  # unknown child id


def test_make_transcript_view_falls_back_on_other_constructor(qtbot, hub, fake_core) -> None:
    import types

    from PySide6.QtWidgets import QWidget

    mod = types.ModuleType("scigent_test_fake_chat")
    mod.View = lambda core, hub, parent=None: QWidget(parent)  # no ``child=`` keyword
    import sys

    sys.modules[mod.__name__] = mod
    try:
        view = make_transcript_view(fake_core, hub, "child_x", None, candidates=(f"{mod.__name__}:View",))
    finally:
        del sys.modules[mod.__name__]
    qtbot.addWidget(view)
    assert isinstance(view, FallbackTranscriptView)


def test_fallback_view_renders_seeded_child_and_streams_live(qtbot, hub, fake_core_factory, shot) -> None:
    core = fake_core_factory(delay_scale=4.0)
    hub.set_active_session("sess_blank")
    core.send_message("sess_blank", "fan out")
    seen: list[ChildSummary] = []
    hub.childUpserted.connect(lambda _p, c: seen.append(c))
    qtbot.waitUntil(lambda: any(c.status == "running" for c in seen), timeout=10000)
    target = next(c for c in seen if c.status == "running")
    view = FallbackTranscriptView(core, hub, target.id)
    qtbot.addWidget(view)
    view.resize(480, 420)
    view.show()
    qtbot.waitUntil(lambda: len(view.item_ids()) >= 2, timeout=10000)
    assert isinstance(view.item(view.item_ids()[0]), UserText)
    shot(view, "delegation_fallback_transcript")
    core.interrupt("sess_blank")


def test_has_children_signal_is_edge_triggered(qtbot, hub, fake_core) -> None:
    panel = SubagentsPanel(fake_core, hub)
    qtbot.addWidget(panel)
    edges: list[bool] = []
    panel.hasChildrenChanged.connect(edges.append)
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: panel.model.summary.total == 8, timeout=3000)
    hub.set_active_session("sess_blank")
    qtbot.waitUntil(lambda: edges == [True, False], timeout=2000)
    assert not panel.has_children


def test_panels_register_and_build(qtbot, hub, fake_core) -> None:
    import scigent.platforms.qt.delegation.panels as dpanels

    dpanels.register()
    specs = {s.id: s for s in panels.load_builtin_panels()}
    assert "subagents" in specs and "subagent_transcripts" not in specs  # transcripts are chat-pane tabs
    assert specs["subagents"].group == "delegation" and not specs["subagents"].visible  # revealed on children
    widget = specs["subagents"].factory(fake_core, hub)
    qtbot.addWidget(widget)
    assert widget is not None
    kind = panels.item_kind("subagent")
    assert kind is not None and kind.glyph
    child = fake_core.list_children("sess_fanout")[0]
    tab = kind.build(fake_core, hub, "sess_fanout", child.id)
    qtbot.addWidget(tab)
    assert isinstance(tab, ChildTranscriptTab) and tab.child_id == child.id


# --------------------------------------------------------------------------------------- performance
def test_sixteen_children_at_ten_hz_stay_smooth(qtbot, hub, fake_core) -> None:
    """16 children × ~10 updates/s for 2 s, posted from a core thread: the GUI never stalls."""
    panel = _make_panel(qtbot, fake_core, hub, ROOT, size=(560, 760))
    n_children, hz, seconds = 16, 10, 2.0
    for i in range(n_children):
        hub.post("childUpserted", ROOT, _child(f"p{i:02d}", fanout_id="perf", iterations_max=40, status="running"))
    qtbot.waitUntil(lambda: panel.model.summary.total == n_children, timeout=2000)
    flushes_before = panel.model.flushes

    gaps: list[float] = []
    clock = QElapsedTimer()
    clock.start()
    last = [clock.elapsed()]

    def beat() -> None:
        now = clock.elapsed()
        gaps.append(now - last[0])
        last[0] = now

    heartbeat = QTimer()
    heartbeat.setInterval(10)
    heartbeat.timeout.connect(beat)
    heartbeat.start()

    stop = threading.Event()

    def producer() -> None:
        ticks = int(hz * seconds)
        for t in range(ticks):
            for i in range(n_children):
                hub.post(
                    "childProgress",
                    ROOT,
                    ChildProgress(
                        f"p{i:02d}",
                        ROOT,
                        progress=(t + 1) / ticks,
                        current_tool=("read_file", "run_python", "plot")[t % 3],
                        iterations_used=t + 1,
                        cost_usd=round(0.001 * (t + 1), 4),
                    ),
                )
            if stop.wait(1.0 / hz):
                return

    thread = threading.Thread(target=producer, daemon=True)
    paint_timer = QElapsedTimer()
    paint_timer.start()
    thread.start()
    qtbot.waitUntil(lambda: not thread.is_alive(), timeout=int(seconds * 1000) + 3000)
    stop.set()
    qtbot.wait(250)
    heartbeat.stop()

    ticks = int(hz * seconds)
    assert panel.model.child("p15").iterations_used == ticks
    assert panel.model.index_for("p15").siblingAtColumn(COL_PROGRESS).data() == f"{ticks}/40"
    flushes = panel.model.flushes - flushes_before
    # ~10 Hz coalescing: far fewer repaint batches than the 320 updates posted
    assert flushes <= seconds * 12 + 4, flushes
    worst = max(gaps[2:]) if len(gaps) > 3 else 0
    assert worst < 150, f"GUI thread stalled for {worst} ms"
    assert panel.tree.isVisible() and panel.model.index_for("p00").siblingAtColumn(COL_TASK).data() == "Task p00"


def test_stop_has_a_keyboard_shortcut_scoped_to_the_panel(qtbot, hub, fake_core) -> None:
    from PySide6.QtGui import QKeySequence

    panel = _make_panel(qtbot, fake_core, hub, "sess_blank")
    assert QKeySequence(Qt.Key.Key_Delete) in panel.act_stop.shortcuts()
    assert panel.act_stop.shortcutContext() == Qt.ShortcutContext.WidgetWithChildrenShortcut
    assert panel.act_stop in panel.actions()
    assert "Del" in panel.act_stop.toolTip()
