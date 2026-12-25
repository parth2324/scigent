"""The Subagents pane as a graph growing to the RIGHT (docs/SUBAGENTS_GRAPH.md §6): mirror of the model,
live growth, click → transcript, right-click → menu led by Stop (existing cascade), flashes, badges,
colours, elapsed, collapse rules, Graph | List, performance. The List (tree) view keeps its own tests
(``test_delegation_panel.py`` / ``test_delegation_tree_polish.py``, run with ``view_mode="list"``)."""

from __future__ import annotations

import dataclasses
import threading
import time
import types

import pytest
from PySide6.QtCore import QElapsedTimer, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QStyleOptionGraphicsItem, QWidget

from scigent.platforms.qt import flash
from scigent.platforms.qt.contracts import ChildProgress, ChildSummary
from scigent.platforms.qt.delegation import model as model_mod
from scigent.platforms.qt.delegation.graph import (
    AUTO_COLLAPSE_DONE_AT,
    PILL_BREADTH,
    SUBAGENT_PARAMS,
    ChildCardItem,
    FanoutPillItem,
    SubagentsGraphView,
)
from scigent.platforms.qt.delegation.model import ChildTreeModel, KeyRole
from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel
from scigent.platforms.qt.flash import PULSE_MS, PULSES, FlashTracker
from scigent.platforms.qt.graph.layout import Orientation
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell.center_tabs import CenterTabs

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
        self.lock = threading.Lock()
        self.refuse = False

    def list_children(self, session_id: str) -> list[ChildSummary]:
        with self.lock:
            return list(self.children.values())

    def stop_child(self, child_id: str) -> bool:
        self.calls.append(("stop_child", child_id))
        return not self.refuse and not self.children[child_id].terminal

    def resume_child(self, child_id: str) -> bool:
        self.calls.append(("resume_child", child_id))
        return True


def _panel(qtbot, hub, core, *, confirm: bool = True, size=(760, 480)) -> SubagentsPanel:
    panel = SubagentsPanel(core, hub)
    panel.set_view_mode("graph")
    panel.confirm_cascade = confirm
    qtbot.addWidget(panel)
    panel.resize(*size)
    panel.show()
    hub.set_active_session(ROOT)
    qtbot.waitUntil(lambda: panel.model.summary.total == len(core.children), timeout=3000)
    qtbot.waitUntil(lambda: set(panel.graph.items_by_id) >= set(core.children), timeout=3000)
    _settle(qtbot, panel.graph)
    return panel


def _settle(qtbot, view) -> None:
    qtbot.waitUntil(lambda: not view.animator.running, timeout=2000)


def _model_keys(model: ChildTreeModel) -> set[str]:
    from scigent.platforms.qt.delegation.graph import _walk

    return {i.data(KeyRole) for i in _walk(model)}


def _right_click(panel: SubagentsPanel, key: str) -> None:
    graph = panel.graph
    graph.ensure_node_visible(key)
    local = graph.node_view_rect(key).center().toPoint()
    graph.contextMenuEvent(
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local, graph.viewport().mapToGlobal(local))
    )


def _click(panel: SubagentsPanel, key: str, mods=Qt.KeyboardModifier.NoModifier) -> None:
    graph = panel.graph
    graph.ensure_node_visible(key)
    QTest.mouseClick(
        graph.viewport(), Qt.MouseButton.LeftButton, mods, pos=graph.node_view_rect(key).center().toPoint()
    )


def _paint(item, size=(240, 100)) -> QPixmap:
    pm = QPixmap(*size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.translate(8, 8)
    item.paint(p, QStyleOptionGraphicsItem())
    p.end()
    return pm


# --------------------------------------------------------------------------------------- mirror
def test_graph_is_the_default_and_mirrors_the_seeded_fanout(qtbot, hub, fake_core, shot) -> None:
    panel = SubagentsPanel(fake_core, hub)
    panel.set_view_mode("graph")
    qtbot.addWidget(panel)
    panel.resize(820, 560)
    panel.show()
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: panel.model.summary.total == 8, timeout=3000)
    graph = panel.graph
    qtbot.waitUntil(lambda: set(graph.items_by_id) == _model_keys(panel.model), timeout=3000)
    _settle(qtbot, graph)
    assert panel.views.currentWidget() is graph and panel.view_mode == "graph"
    assert graph.params is SUBAGENT_PARAMS and graph.params.orientation is Orientation.LEFT_RIGHT
    pills = [k for k, i in graph.items_by_id.items() if isinstance(i, FanoutPillItem)]
    assert len(pills) == 1 and graph.layout_result.sizes[pills[0]] == (SUBAGENT_PARAMS.node_w, PILL_BREADTH)
    lay = graph.layout_result
    for child, parent in lay.parent.items():
        if parent is not None:  # grows to the RIGHT: every child right of its parent's right edge
            assert lay.positions[child][0] > lay.positions[parent][0] + lay.sizes[parent][0]
    shot(panel, "subagents_graph_seeded_light")


@pytest.mark.parametrize("size", [(820, 560), (420, 740)], ids=["fits", "narrow"])
def test_the_seeded_fanout_opens_fully_in_view_when_readable(qtbot, hub, fake_core, size) -> None:
    """The start view: the whole graph at a readable zoom when it fits (no horizontal scroll bar);
    in a drawer too narrow for that, the height fitted (<= 100 %) and anchored at the root, left."""
    panel = SubagentsPanel(fake_core, hub)
    panel.set_view_mode("graph")
    qtbot.addWidget(panel)
    panel.resize(*size)
    panel.show()
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: panel.model.summary.total == 8, timeout=3000)
    graph = panel.graph
    qtbot.waitUntil(lambda: set(graph.items_by_id) == _model_keys(panel.model), timeout=3000)
    _settle(qtbot, graph)
    qtbot.wait(50)
    assert graph.untouched
    zoom, fitted = graph.start_zoom()
    assert graph.zoom() == pytest.approx(zoom)
    assert zoom >= graph.readable_floor() - 1e-9
    vp = graph.viewport().rect()
    rects = {k: graph.node_view_rect(k) for k in graph.items_by_id}
    if size == (820, 560):
        assert fitted and graph.horizontalScrollBar().maximum() == 0
        for key, r in rects.items():
            assert r.left() >= 0 and r.right() <= vp.width() and r.top() >= 0 and r.bottom() <= vp.height(), key
    else:
        root = min(rects.values(), key=lambda r: r.left())
        assert 0 <= root.left() <= 40 and root.top() >= 0  # anchored at the root, on the left
        for key, r in rects.items():  # every sibling is in view vertically (the height fits)
            assert r.top() >= 0 and r.bottom() <= vp.height(), key
        # the root's first child column is never cut at the right edge
        first_col_left = min(r.left() for r in rects.values() if r.left() > root.right())
        for key, r in rects.items():
            if abs(r.left() - first_col_left) < 1:
                assert r.right() <= vp.width(), (key, r.right(), vp.width())


def test_live_grandchild_appears_right_of_its_parent_and_nothing_moves_sideways(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    graph = panel.graph
    before = {k: i.pos().x() for k, i in graph.items_by_id.items()}
    hub.post("childUpserted", ROOT, _c("a1z", "a1", depth=3))
    qtbot.waitUntil(lambda: "a1z" in graph.items_by_id, timeout=2000)
    _settle(qtbot, graph)
    lay = graph.layout_result
    assert lay.positions["a1z"][0] > lay.positions["a1"][0] + lay.sizes["a1"][0]
    assert {k: graph.items_by_id[k].pos().x() for k in before} == before


def test_one_snapshot_of_forty_rows_lays_out_once(qtbot) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    view = SubagentsGraphView(model, FlashTracker())
    qtbot.addWidget(view)
    view.resize(600, 400)
    view.show()
    qtbot.wait(20)
    n0 = view.applies
    model.apply_snapshot([_c(f"c{i:02d}", fanout_id="f" if i % 2 else None) for i in range(40)])
    qtbot.waitUntil(lambda: len(view.items_by_id) == 41, timeout=2000)
    qtbot.wait(30)
    assert view.applies == n0 + 1


# --------------------------------------------------------------------------------------- clicks
def test_left_click_opens_the_transcript_and_a_pill_toggles(qtbot, hub, fake_core) -> None:
    hub.set_active_session("sess_fanout")
    panel = SubagentsPanel(fake_core, hub)
    panel.set_view_mode("graph")
    import scigent.platforms.qt.delegation.panels as dpanels

    dpanels.register()
    center = CenterTabs(QWidget(), fake_core, hub)  # the chat pane's tabs, wired as the main window does
    hub.openChildRequested.connect(lambda cid: center.open(hub.active_session_id, "subagent", cid))
    qtbot.addWidget(panel)
    qtbot.addWidget(center)
    panel.resize(820, 560)
    panel.show()
    qtbot.waitUntil(lambda: panel.model.summary.total == 8, timeout=3000)
    graph = panel.graph
    qtbot.waitUntil(lambda: len(graph.items_by_id) == 9, timeout=3000)
    _settle(qtbot, graph)
    graph.set_zoom(1.0)
    card = next(k for k, i in graph.items_by_id.items() if isinstance(i, ChildCardItem))
    with qtbot.waitSignal(hub.openChildRequested, timeout=2000) as sig:
        _click(panel, card)
    assert sig.args == [card]
    assert center.widget_for("subagent", card) is not None and len(center.entries()) == 1
    assert graph.selected_keys() == {card} and panel.current_child().id == card
    pill = next(k for k, i in graph.items_by_id.items() if isinstance(i, FanoutPillItem))
    opened: list[str] = []
    hub.openChildRequested.connect(opened.append)
    _click(panel, pill)
    _settle(qtbot, graph)
    assert pill in graph.collapsed and opened == []
    assert graph.items_by_id[pill].badge_text().startswith("(+")
    assert set(graph.items_by_id) == {pill}  # its members are hidden
    _click(panel, pill)
    _settle(qtbot, graph)
    assert pill not in graph.collapsed and len(graph.items_by_id) == 9
    assert len(center.entries()) == 1


def test_ctrl_click_multi_selects_without_opening(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, StubCore(TREE))
    opened: list[str] = []
    hub.openChildRequested.connect(opened.append)
    panel.graph.set_zoom(1.0)
    _click(panel, "a1", Qt.KeyboardModifier.ControlModifier)
    _click(panel, "b", Qt.KeyboardModifier.ControlModifier)
    assert opened == [] and {c.id for c in panel.selected_children()} == {"a1", "b"}


# --------------------------------------------------------------------------------------- stop
def test_right_click_menu_is_led_by_stop_and_cascades_with_one_confirmation(qtbot, hub, shot) -> None:
    core = StubCore([*TREE, _c("a3", "a", depth=2)])
    panel = _panel(qtbot, hub, core)
    assert panel.right_click_stops is False
    _right_click(panel, "a")
    menu = panel.context_menu
    assert menu is not None and menu.defaultAction() is panel.act_stop
    assert menu.actions()[0] is panel.act_stop and panel.act_stop.isEnabled()
    assert "Del" in panel.act_stop.shortcuts()[0].toString()
    assert panel.graph.selected_keys() == {"a"}
    menu.close()
    panel.act_stop.trigger()
    box = panel.confirm_box
    assert isinstance(box, QMessageBox) and box.objectName() == "confirmCascadeStop"
    assert box.text() == "Stop Task a and its 2 running children?"
    stop = next(b for b in box.buttons() if b.text() == "Stop")
    stop.click()
    qtbot.waitUntil(lambda: ("stop_child", "a") in core.calls, timeout=2000)
    assert core.calls == [("stop_child", "a")]
    assert panel.flasher.keys() == {"a", "a1", "a3"}
    card = panel.graph.items_by_id["a"]
    assert card.badge_text() == "" and card._badge == "Stopping…" and card.pending == "stopping"
    qtbot.wait(PULSE_MS // 2)
    shot(panel, "subagents_graph_cascade_stopping")
    for cid in ("a1", "a3", "a"):
        hub.post("childFinished", ROOT, dataclasses.replace(core.children[cid], status="stopped"))
    qtbot.waitUntil(lambda: not panel.flasher.active, timeout=2000)


def test_a_leaf_stops_without_a_box_and_a_refusal_clears_everything(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    _right_click(panel, "a1")
    panel.context_menu.close()
    panel.context_menu.defaultAction().trigger()
    assert panel.confirm_box is None
    qtbot.waitUntil(lambda: ("stop_child", "a1") in core.calls, timeout=2000)
    assert panel.flasher.kind("a1") == "stopping"
    hub.post("childFinished", ROOT, dataclasses.replace(core.children["a1"], status="stopped"))
    qtbot.waitUntil(lambda: panel.flasher.kind("a1") is None, timeout=2000)

    core2 = StubCore(TREE)
    core2.refuse = True
    refused = _panel(qtbot, hub, core2, confirm=False)
    refused.graph.set_current("a", select=True)
    refused.stop_selected()
    qtbot.waitUntil(lambda: refused.message.isVisible(), timeout=2000)
    assert not refused.flasher.active
    assert refused.model.pending("a") is None and refused.model.pending("a1") is None


def test_right_click_stops_flag_skips_the_menu(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    panel.right_click_stops = True
    _right_click(panel, "a")
    assert panel.context_menu is None
    assert isinstance(panel.confirm_box, QMessageBox)  # a parent still confirms
    panel.confirm_box.button(QMessageBox.StandardButton.Cancel).click()
    _right_click(panel, "a1")  # a leaf stops at once
    qtbot.waitUntil(lambda: ("stop_child", "a1") in core.calls, timeout=2000)


def test_delete_with_the_graph_focused_stops_the_selection(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    panel.graph.set_current("a1", select=True)
    panel.activateWindow()
    panel.graph.setFocus()
    qtbot.waitUntil(lambda: panel.graph.hasFocus(), timeout=2000)
    QTest.keyClick(panel.graph, Qt.Key.Key_Delete)
    qtbot.waitUntil(lambda: ("stop_child", "a1") in core.calls, timeout=2000)


# --------------------------------------------------------------------------------------- flashes
def test_started_flash_pulses_on_the_card_then_ends(qtbot, hub, monkeypatch) -> None:
    monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "0")
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    assert panel.flasher.animate
    hub.post("childUpserted", ROOT, _c("c"))
    qtbot.waitUntil(lambda: "c" in panel.graph.items_by_id, timeout=2000)
    item = panel.graph.items_by_id["c"]
    qtbot.waitUntil(lambda: item.outline_color() is not None, timeout=PULSE_MS)
    assert item.outline_color().alpha() > 0
    repaints: list[int] = []
    monkeypatch.setattr(item, "update", lambda *a: repaints.append(1))
    qtbot.waitUntil(lambda: item.outline_color() is None, timeout=PULSE_MS * PULSES + 800)
    assert repaints  # the item was repainted by the flash ticks (and when it ended)


def test_stopping_ring_persists_until_terminal(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    panel.stop_child("a1")
    qtbot.wait(PULSE_MS * PULSES + 200)
    assert panel.graph.items_by_id["a1"].outline_color() is not None
    hub.post("childFinished", ROOT, dataclasses.replace(core.children["a1"], status="stopped"))
    qtbot.waitUntil(lambda: panel.graph.items_by_id["a1"].outline_color() is None, timeout=2000)


def test_reduced_motion_static_ring_and_no_animation(qtbot, hub, monkeypatch) -> None:
    monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "1")
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    assert not panel.flasher.animate
    panel.stop_child("a1")
    ring = panel.graph.items_by_id["a1"].outline_color()
    assert ring is not None and ring.alphaF() == pytest.approx(1.0)  # static
    hub.post("childUpserted", ROOT, _c("d"))
    qtbot.waitUntil(lambda: "d" in panel.graph.items_by_id, timeout=2000)
    assert not panel.graph.animator.running
    lay = panel.graph.layout_result
    pos = panel.graph.items_by_id["d"].pos()
    assert (pos.x(), pos.y()) == lay.positions["d"]


# --------------------------------------------------------------------------------------- badges / colours
@pytest.mark.parametrize("dark", [False, True])
def test_card_colours_badges_and_accent(qtbot, dark) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.apply_snapshot([_c("w", status="idle"), _c("r"), _c("f", status="failed"), _c("s", status="stopped")])
    view = SubagentsGraphView(model, FlashTracker(animate=False))
    view.set_dark(dark)
    qtbot.addWidget(view)
    view.relayout(animate=False)
    for key in ("w", "r", "f", "s"):
        item = view.items_by_id[key]
        assert item.status_line_color() == theme.subagent_card_colors(model.child(key).status, dark=dark)[1]
    assert view.items_by_id["w"]._badge == "Needs you" and view.items_by_id["r"]._badge == ""
    model.set_pending("r", "stopping")
    item = view.items_by_id["r"]
    assert item._badge == "Stopping…" and item.pending == "stopping"  # and the dot becomes a ring
    sel = view.items_by_id["f"]
    sel.set_state(selected=True)
    img = _paint(sel).toImage()
    accent = theme.accent_color(dark=dark)
    assert accent.name().upper() == ("#818CF8" if dark else "#4F46E5")
    top = img.pixelColor(8 + 108, 8 + 1)  # the card's top border, mid-width
    assert (
        abs(top.red() - accent.red()) < 30
        and abs(top.green() - accent.green()) < 30
        and abs(top.blue() - accent.blue()) < 30
    )


# --------------------------------------------------------------------------------------- elapsed
def test_elapsed_ticks_repaint_only_active_cards(qtbot, monkeypatch) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.upsert(_c("live"))
    model.upsert(_c("done", status="completed", finished_at=time.time()))
    model.flush()
    view = SubagentsGraphView(model, FlashTracker(animate=False))
    qtbot.addWidget(view)
    view.relayout(animate=False)
    real = time.monotonic
    monkeypatch.setattr(model_mod, "time", types.SimpleNamespace(monotonic=lambda: real() + 65.2, time=time.time))
    updates: dict[str, list] = {"live": [], "done": []}
    for key in updates:
        monkeypatch.setattr(view.items_by_id[key], "update", lambda *a, k=key: updates[k].append(a))
    model._tick_elapsed()
    live = view.items_by_id["live"]
    assert live.elapsed == "1m 05s"
    assert updates["done"] == [] and len(updates["live"]) == 1
    assert updates["live"][0] and updates["live"][0][0] == live.elapsed_rect()  # only the elapsed rect


# --------------------------------------------------------------------------------------- collapse rules
def test_collapse_rules(qtbot, hub) -> None:
    core = StubCore(TREE)
    panel = _panel(qtbot, hub, core)
    graph = panel.graph
    assert graph.collapsed == set()  # first snapshot: fully expanded
    panel.act_collapse.trigger()
    _settle(qtbot, graph)
    assert "a" in graph.collapsed and "a1" not in graph.items_by_id
    assert graph.items_by_id["a"].badge_text() == "(+3)"
    hub.post("childUpserted", ROOT, _c("a1z", "a1", depth=3))  # starts running: ancestors open
    qtbot.waitUntil(lambda: "a1z" in graph.items_by_id, timeout=2000)
    assert "a" not in graph.collapsed and "a1" not in graph.collapsed
    panel.act_expand.trigger()
    assert graph.collapsed == set()


def test_big_finished_fanout_auto_collapses_and_a_user_expand_sticks(qtbot) -> None:
    model = ChildTreeModel()
    model.reset(ROOT)
    n = AUTO_COLLAPSE_DONE_AT + 1
    model.apply_snapshot([_c(f"m{i:02d}", fanout_id="big") for i in range(n)])
    view = SubagentsGraphView(model, FlashTracker(animate=False))
    qtbot.addWidget(view)
    view.relayout(animate=False)
    key = "fanout:sess_tree:big"
    assert key not in view.collapsed  # still running
    for i in range(n):
        model.upsert(dataclasses.replace(model.child(f"m{i:02d}"), status="completed"))
    model.flush()
    qtbot.waitUntil(lambda: key in view.collapsed, timeout=2000)
    qtbot.waitUntil(lambda: set(view.items_by_id) == {key}, timeout=2000)
    assert view.items_by_id[key].badge_text() == f"(+{n})"
    view.toggle_collapsed(key)  # the user expands it ...
    model.upsert(dataclasses.replace(model.child("m00"), cost_usd=1.0))
    model.flush()
    qtbot.wait(30)
    assert key not in view.collapsed  # ... and that sticks
    small = ChildTreeModel()
    small.reset(ROOT)
    small.apply_snapshot([_c(f"s{i}", fanout_id="small", status="completed") for i in range(AUTO_COLLAPSE_DONE_AT)])
    v2 = SubagentsGraphView(small, None)
    qtbot.addWidget(v2)
    assert v2.collapsed == set()  # 12 members: never auto-collapsed


def test_keyboard_deeper_expands_a_collapsed_node(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, StubCore(TREE))
    graph = panel.graph
    graph.toggle_collapsed("a")
    graph.set_current("a", select=True)
    assert graph.navigate("deeper") == "a1" and "a" not in graph.collapsed
    assert "Task a1" in graph.accessible_text("a1") and "Working" in graph.accessible_text("a1")


# --------------------------------------------------------------------------------------- graph | list
def test_switching_views_keeps_the_selection_both_ways(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, StubCore(TREE))
    panel.graph.set_selected({"a1", "b"}, current="a1")
    panel.set_view_mode("list")
    assert panel.views.currentWidget() is panel.tree and panel.tree.isVisible()
    keys = {i.data(KeyRole) for i in panel.tree.selectionModel().selectedRows(0)}
    assert keys == {"a1", "b"} and panel.current_child().id == "a1"
    panel.tree.selectionModel().clearSelection()
    panel.select_child("a2")
    panel.set_view_mode("graph")
    assert panel.graph.selected_keys() == {"a2"} and panel.graph.current_key() == "a2"
    assert panel.view_buttons["graph"].isChecked() and not panel.view_buttons["list"].isChecked()
    panel.view_buttons["list"].click()
    assert panel.view_mode == "list"
    with pytest.raises(ValueError):
        panel.set_view_mode("cards")


def test_the_toggle_choice_is_remembered_for_new_panels(qtbot, hub) -> None:
    from scigent.platforms.qt.delegation import subagents_panel as sp

    core = StubCore(TREE)
    saved = sp._remembered_view_mode
    try:
        first = SubagentsPanel(core, hub)
        qtbot.addWidget(first)
        first.view_buttons["list"].click()
        second = SubagentsPanel(core, hub)
        qtbot.addWidget(second)
        assert second.view_mode == "list"
        second.set_view_mode("graph")  # programmatic: not remembered
        third = SubagentsPanel(core, hub)
        qtbot.addWidget(third)
        assert third.view_mode == "list"
    finally:
        sp._remembered_view_mode = saved


def test_toolbar_uses_variants_and_glyph_icons(qtbot, hub) -> None:
    panel = SubagentsPanel(StubCore(TREE), hub)
    qtbot.addWidget(panel)
    more = panel.buttons["more"]
    assert more.text() == "" and not more.icon().isNull() and more.accessibleName()
    assert more.toolTip() == "More"
    # only the three dots: no attached menu, so the style never draws a menu-indicator caret
    assert more.menu() is None and more.sizeHint().width() <= panel.buttons["refresh"].sizeHint().width()
    panel.show()
    more.click()
    assert panel.more_menu.isVisible() and panel.act_expand in panel.more_menu.actions()
    panel.more_menu.close()
    for name in ("open", "stop", "resume", "refresh", "more", "view_graph", "view_list"):
        assert panel.buttons[name].property("variant") == "icon", name
    assert not panel.view_buttons["graph"].icon().isNull() and panel.view_buttons["graph"].accessibleName()


# --------------------------------------------------------------------------------------- performance
def test_sixteen_children_at_ten_hz_stay_smooth_in_graph_mode(qtbot, hub, fake_core) -> None:
    panel = SubagentsPanel(fake_core, hub)
    panel.set_view_mode("graph")
    qtbot.addWidget(panel)
    panel.resize(760, 760)
    panel.show()
    hub.set_active_session("sess_test")
    n_children, hz, seconds = 16, 10, 2.0
    for i in range(n_children):
        hub.post(
            "childUpserted",
            "sess_test",
            _c(f"p{i:02d}", "sess_test", root_id="sess_test", fanout_id="perf", iterations_max=40),
        )
    qtbot.waitUntil(lambda: panel.model.summary.total == n_children, timeout=2000)
    qtbot.waitUntil(lambda: len(panel.graph.items_by_id) == n_children + 1, timeout=2000)
    flushes_before = panel.model.flushes
    applies_before = panel.graph.applies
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
                    "sess_test",
                    ChildProgress(
                        f"p{i:02d}",
                        "sess_test",
                        progress=(t + 1) / ticks,
                        current_tool="run_python",
                        iterations_used=t + 1,
                    ),
                )
            if stop.wait(1.0 / hz):
                return

    thread = threading.Thread(target=producer, daemon=True)
    thread.start()
    qtbot.waitUntil(lambda: not thread.is_alive(), timeout=int(seconds * 1000) + 3000)
    stop.set()
    qtbot.wait(250)
    heartbeat.stop()
    flushes = panel.model.flushes - flushes_before
    assert flushes <= seconds * 12 + 4, flushes
    assert panel.graph.applies == applies_before  # data changes never relayout
    worst = max(gaps[2:]) if len(gaps) > 3 else 0
    assert worst < 150, f"GUI thread stalled for {worst} ms"
    card = panel.graph.items_by_id["p15"]
    assert card.child.iterations_used == int(hz * seconds)


def test_three_hundred_children_in_thirty_fanouts_build_and_fit_quickly(qtbot) -> None:
    """Best of three fresh builds (a fresh model + view each time), so one slow run on a loaded machine
    does not fail the gate; the bound is on the best run, as in graph/test_graph_layout ``_best_of``."""
    children = [_c(f"q{i:03d}", fanout_id=f"f{i // 10:02d}") for i in range(300)]
    best = float("inf")
    for _ in range(3):
        model = ChildTreeModel()
        model.reset(ROOT)
        view = SubagentsGraphView(model, FlashTracker(animate=False))
        qtbot.addWidget(view)
        view.resize(800, 600)
        view.show()
        model.apply_snapshot(children)
        t = time.perf_counter()
        view.relayout(animate=False)
        view.fit_all()
        QApplication.processEvents()
        best = min(best, time.perf_counter() - t)
        assert len(view.items_by_id) == 330
        view.hide()
    assert best < 0.3, best


# --------------------------------------------------------------------------------------- screenshots
@pytest.mark.parametrize("dark", [False, True])
def test_screenshot_with_a_cascade_ring(qtbot, hub, shot, dark) -> None:
    from scigent.platforms.qt.app import apply_color_scheme

    if dark:
        theme.set_scheme_override("dark")
        apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Dark)
    try:
        core = StubCore(
            [
                *TREE,
                _c("a3", "a", depth=2, status="idle"),
                _c("g1", fanout_id="fx"),
                _c("g2", fanout_id="fx", progress=0.6),
            ]
        )
        panel = _panel(qtbot, hub, core, confirm=False)
        panel.graph.set_dark(dark)
        panel.stop_child("a")
        panel.graph.set_current("b", select=True)
        qtbot.wait(PULSE_MS // 2)
        shot(panel, f"subagents_graph_cascade_{'dark' if dark else 'light'}")
    finally:
        if dark:
            theme.set_scheme_override("system")
            apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def test_hover_card_shows_child_facts(qtbot, hub) -> None:
    core = StubCore(
        [*TREE[:2], _c("e", status="failed", error="Assay table missing", persona="analyst", cost_usd=0.21)]
    )
    panel = _panel(qtbot, hub, core)
    assert panel.hover.show_now("e")
    text = panel.hover_card.body.text()
    assert "Assay table missing" in text and "analyst" in text and "$0.21" in text and "e" in text
    assert "right-click to stop" in panel.hover_card.footer.text()
    assert panel.hover_card.orientation is Orientation.LEFT_RIGHT
    hub.set_active_session("")
    assert not panel.hover_card.isVisible()  # hidden on a session change
