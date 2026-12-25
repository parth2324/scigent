"""Subagents tree polish (layout spec, 2026-12-22): subtree aggregates + worst colour, cascade stop with one
confirmation, row flashes (stopping / started / finished), auto-expand, and the one-line status."""

from __future__ import annotations

import dataclasses
import threading
import time

import pytest
from PySide6.QtCore import QModelIndex
from PySide6.QtWidgets import QMessageBox

from scigent.platforms.qt.contracts import ChildSummary
from scigent.platforms.qt.delegation.model import (
    COL_STATUS,
    ActivitySummary,
    AggregateRole,
    ChildTreeModel,
    DetailRole,
    DotStatusRole,
    StatusRole,
    SubtreeCounts,
    worst_role,
)
from scigent.platforms.qt.delegation.status_line import DelegationStatusLine, summary_text
from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel
from scigent.platforms.qt.flash import PULSE_MS, PULSES, FlashTracker
from scigent.platforms.qt.rendering.theme import flash_color

ROOT = "sess_tree"


def _c(cid: str, parent: str = ROOT, **kw) -> ChildSummary:
    base = {"root_id": ROOT, "title": f"Task {cid}", "started_at": time.time()}
    base.update(kw)
    return ChildSummary(id=cid, parent_id=parent, **base)


# a -> (a1 running, a2 failed -> (a2x completed)), b completed (leaf)
TREE = [
    _c("a"),
    _c("a1", "a", depth=2),
    _c("a2", "a", depth=2, status="failed", can_stop=False, can_resume=True),
    _c("a2x", "a2", depth=3, status="completed", can_stop=False),
    _c("b", status="completed", can_stop=False),
]


class StubCore:
    """Just the delegation surface; stop cascades like both real cores do."""

    def __init__(self, children: list[ChildSummary]) -> None:
        self.children = {c.id: c for c in children}
        self.calls: list[tuple[str, str]] = []
        self.hub = None
        self.lock = threading.Lock()

    def list_children(self, session_id: str) -> list[ChildSummary]:
        with self.lock:
            return list(self.children.values())

    def stop_child(self, child_id: str) -> bool:
        self.calls.append(("stop_child", child_id))
        return not self.children[child_id].terminal

    def resume_child(self, child_id: str) -> bool:
        self.calls.append(("resume_child", child_id))
        return True


def _panel(qtbot, hub, core, *, confirm: bool = True) -> SubagentsPanel:
    panel = SubagentsPanel(core, hub)
    panel.set_view_mode("list")  # these are the List (tree) view's tests; the graph: test_subagents_graph.py
    panel.confirm_cascade = confirm
    qtbot.addWidget(panel)
    panel.resize(620, 420)
    panel.show()
    hub.set_active_session(ROOT)
    qtbot.waitUntil(lambda: panel.model.summary.total == len(core.children), timeout=3000)
    return panel


# ------------------------------------------------------------------------------------- model only
def test_subtree_aggregate_and_worst_status(qapp) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.apply_snapshot(TREE)
    a = model.index_for("a")
    counts = a.data(AggregateRole)
    assert counts == SubtreeCounts(total=3, done=1, running=1, failed=1)
    assert counts.text() == "1/3 done, 1 running, 1 failed"
    assert a.data(DetailRole).startswith("1/3 done, 1 running, 1 failed")
    # the status colour follows the graph's urgency rule (model.urgent_status): live work below a
    # parent leads, then needs-you, then a failure; its own label stays its own
    assert a.data(StatusRole) == "running" and a.data(DotStatusRole) == "running"
    assert a.siblingAtColumn(COL_STATUS).data() == "Working"
    assert model.index_for("a2").data(DotStatusRole) == "failed"
    assert model.index_for("a1").data(AggregateRole) is None  # leaf
    assert model.summary.worst == "failed"
    assert worst_role(["done", "stopped", "running", "needs_you"]) == "needs_you"
    assert worst_role(["done", "stopped"]) == "stopped"
    assert [c.id for c in model.descendants("a")] == ["a1", "a2", "a2x"]
    assert [c.id for c in model.descendants("a", active_only=True)] == ["a1"]
    model.upsert(_c("a", status="completed"))
    model.upsert(_c("a1", "a", depth=2, status="completed"))
    model.flush()
    assert model.index_for("a").data(DotStatusRole) == "failed"  # nothing running: the failure shows


def test_live_transitions_drive_started_and_finished(qapp) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    edges: list[tuple[str, str]] = []
    model.transition.connect(lambda key, kind: edges.append((key, kind)))
    model.apply_snapshot([_c("old")])  # snapshots never flash
    assert edges == []
    model.upsert(_c("new"))
    model.upsert(dataclasses.replace(model.child("new"), status="completed"))
    model.upsert(dataclasses.replace(model.child("old"), status="stopped"))  # stopped: no green
    model.upsert(dataclasses.replace(model.child("old"), status="running"))  # resumed
    assert edges == [("new", "started"), ("new", "finished"), ("old", "started")]


# ------------------------------------------------------------------------------------- flashes
def test_flash_tracker_pulses_twice_then_stops(qapp, qtbot) -> None:
    tracker = FlashTracker(animate=True)
    updates: list[frozenset] = []
    tracker.updated.connect(updates.append)
    tracker.flash("x", "started")
    assert tracker.kind("x") == "started"
    qtbot.wait(PULSE_MS // 2)
    color = tracker.color("x", dark=False)
    assert color is not None and color.rgb() == flash_color("started", dark=False).rgb()
    assert 0.5 < color.alphaF() <= 1.0  # mid-pulse: near full
    qtbot.waitUntil(lambda: not tracker.active, timeout=PULSE_MS * PULSES + 800)
    assert len(updates) > 3  # animated: repeated row repaints
    assert tracker.color("x") is None

    tracker.flash("s", "stopping")
    qtbot.wait(PULSE_MS * PULSES + 200)
    assert tracker.kind("s") == "stopping"  # continuous until stopped
    tracker.flash("s", "started")  # a late "started" never hides a stop in flight
    assert tracker.kind("s") == "stopping"
    tracker.stop("s")
    assert not tracker.active


def test_reduced_motion_shows_a_static_border(qapp, qtbot) -> None:
    tracker = FlashTracker(animate=False)
    tracker.flash("x", "finished")
    assert tracker.alpha("x") == 1.0
    qtbot.wait(150)
    assert tracker.alpha("x") == 1.0  # no pulsing
    qtbot.waitUntil(lambda: not tracker.active, timeout=PULSE_MS * PULSES + 800)


def test_reduce_motion_env_override(monkeypatch) -> None:
    from scigent.platforms.qt import flash

    monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "1")
    assert flash.animations_enabled() is False
    monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "0")
    assert flash.animations_enabled() is True


# ----------------------------------------------------------------------------------- the panel
def test_tree_expands_and_has_expand_collapse_all(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, StubCore(TREE))
    a, a2 = panel.model.index_for("a"), panel.model.index_for("a2")
    assert panel.tree.isExpanded(a) and panel.tree.isExpanded(a2)  # arbitrary depth
    panel.act_collapse.trigger()
    assert not panel.tree.isExpanded(a)
    panel.act_expand.trigger()
    assert panel.tree.isExpanded(a) and panel.tree.isExpanded(a2)
    panel.act_collapse.trigger()
    # a newly running grandchild auto-expands its ancestors
    panel.model.upsert(_c("a1z", "a1", depth=3))
    assert panel.tree.isExpanded(a) and panel.tree.isExpanded(panel.model.index_for("a1"))


def test_stopping_a_leaf_is_immediate_and_flashes_until_terminal(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    panel.select_child("a1")
    panel.act_stop.trigger()
    assert panel.confirm_box is None  # a leaf: no confirmation
    qtbot.waitUntil(lambda: ("stop_child", "a1") in core.calls, timeout=2000)
    assert panel.flasher.kind("a1") == "stopping"
    assert panel.model.index_for("a1").siblingAtColumn(COL_STATUS).data() == "Stopping…"
    hub.post("childFinished", ROOT, dataclasses.replace(core.children["a1"], status="stopped"))
    qtbot.waitUntil(lambda: panel.flasher.kind("a1") is None, timeout=2000)


def test_stopping_a_parent_confirms_once_and_cascades(qtbot, hub, shot) -> None:
    core = StubCore([*TREE, _c("a3", "a", depth=2)])
    panel = _panel(qtbot, hub, core)
    panel.select_child("a")
    panel.act_stop.trigger()
    box = panel.confirm_box
    assert isinstance(box, QMessageBox)
    assert box.text() == "Stop Task a and its 2 running children?"
    shot(panel, "delegation_cascade_confirm")
    box.button(QMessageBox.StandardButton.Cancel).click()
    qtbot.waitUntil(lambda: panel.confirm_box is None, timeout=2000)
    assert core.calls == [] and not panel.flasher.active

    panel.act_stop.trigger()
    stop = next(b for b in panel.confirm_box.buttons() if b.text() == "Stop")
    stop.click()
    qtbot.waitUntil(lambda: ("stop_child", "a") in core.calls, timeout=2000)
    assert core.calls == [("stop_child", "a")]  # ONE call: the core cascades the subtree
    # every active row of the subtree flashes red; terminal rows do not
    assert {k for k in panel.flasher.keys()} == {"a", "a1", "a3"}
    assert panel.model.summary.stopping == 3
    qtbot.wait(PULSE_MS // 2)
    shot(panel, "delegation_cascade_stopping")
    for cid in ("a1", "a3", "a"):
        hub.post("childFinished", ROOT, dataclasses.replace(core.children[cid], status="stopped"))
    qtbot.waitUntil(lambda: not panel.flasher.active, timeout=2000)
    qtbot.waitUntil(lambda: panel.model.summary.stopping == 0, timeout=2000)


def test_without_confirmation_parents_stop_directly(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core, confirm=False)
    panel.request_stop("a")
    qtbot.waitUntil(lambda: ("stop_child", "a") in core.calls, timeout=2000)


def test_refused_cascade_clears_the_flashes(qtbot, hub) -> None:
    core = StubCore(TREE)
    core.stop_child = lambda cid: core.calls.append(("stop_child", cid)) or False  # type: ignore[method-assign]
    panel = _panel(qtbot, hub, core, confirm=False)
    panel.stop_child("a")
    qtbot.waitUntil(lambda: panel.message.isVisible(), timeout=2000)
    assert not panel.flasher.active and panel.model.pending("a1") is None


def test_live_start_and_finish_flash_rows(qtbot, hub, shot) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    hub.post("childUpserted", ROOT, _c("c"))
    qtbot.waitUntil(lambda: panel.flasher.kind("c") == "started", timeout=2000)
    hub.post("childFinished", ROOT, dataclasses.replace(core.children["a"], status="completed"))
    qtbot.waitUntil(lambda: panel.flasher.kind("a") == "finished", timeout=2000)
    shot(panel, "delegation_flash_started_finished")
    qtbot.waitUntil(lambda: not panel.flasher.active, timeout=PULSE_MS * PULSES + 1500)


def test_flash_repaints_only_the_affected_rows(qtbot, hub, monkeypatch) -> None:
    panel = _panel(qtbot, hub, StubCore(TREE))
    rects = []
    viewport = panel.tree.viewport()
    original = viewport.update
    monkeypatch.setattr(viewport, "update", lambda *a: rects.append(a) or original(*a))
    panel._repaint_rows(frozenset({"a1"}))
    assert len(rects) == 1
    rect = rects[0][0]
    row = panel.tree.visualRect(panel.model.index_for("a1"))
    assert rect.top() == row.top() and rect.height() == row.height() and rect.width() == viewport.width()


# --------------------------------------------------------------------------------- one-line status
def test_status_line_shows_the_active_count_and_keeps_the_breakdown_for_a11y(qtbot) -> None:
    line = DelegationStatusLine(animate=False)
    qtbot.addWidget(line)
    line.show()
    line.set_summary(ActivitySummary())
    assert line.isVisible() and line.text() == "0 active"  # always shown: a stable slot
    assert line.accessibleName() == "Subagents: No subagents"
    line.set_summary(ActivitySummary(running=3, done=6, failed=1, stopped=1, worst="failed"))
    assert line.text() == "3 active" and "→" not in line.text()
    assert line.accessibleName() == "Subagents: 3 running · 6 done · 1 failed · 1 stopped"
    assert line.toolTip().startswith("3 running · 6 done · 1 failed · 1 stopped")
    assert line.accessibleDescription() == "Opens the Subagents tab"
    assert summary_text(ActivitySummary(running=1, failed=1, stopped=2)) == "1 running · 1 failed · 2 stopped"
    line.set_summary(ActivitySummary(done=3, worst="done"))
    assert line.text() == "0 active"
    clicked = []
    line.activated.connect(lambda: clicked.append(True))
    line.click()
    assert clicked == [True]


def test_status_line_slot_is_compact_and_stable(qtbot) -> None:
    line = DelegationStatusLine(animate=False)
    qtbot.addWidget(line)
    zero = line.sizeHint()
    line.set_summary(ActivitySummary(running=7, done=40, failed=3, worst="failed"))
    assert line.sizeHint() == zero and line.minimumSizeHint() == zero  # one digit: same slot
    assert line.text() == "7 active" and zero.width() < 96  # "N active": still a compact slot


@pytest.mark.parametrize("dark", [False, True])
def test_status_line_paints_in_both_schemes(qtbot, shot, dark) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from scigent.platforms.qt.app import apply_color_scheme

    apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light)
    try:
        line = DelegationStatusLine(animate=False)
        qtbot.addWidget(line)
        line.show()
        line.set_summary(ActivitySummary(running=3, done=4, failed=1, worst="failed"))
        shot(line, f"delegation_status_line_{'dark' if dark else 'light'}")
    finally:
        apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def test_model_index_helpers_survive_unknown_keys(qapp) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    assert model.descendants("nope") == [] and model.subtree("nope") == (SubtreeCounts(), None)
    assert not model.index_for("nope").isValid() and model.pending("nope") is None
    assert model.index_for("nope").parent() == QModelIndex()
