"""The Subagents tab's status colours (the accent-derived family on node BORDERS over one uniform fill:
running = the accent, breathing; failed red, interrupted yellow, done green, other grey; pills and
parents follow their most current member) and its auto-focus on the CURRENT work (user, 2026-12-23)."""

from __future__ import annotations

import dataclasses
import time

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QPainter
from PySide6.QtWidgets import QStyleOptionGraphicsItem

from scigent.platforms.qt import flash
from scigent.platforms.qt.contracts import ChildSummary
from scigent.platforms.qt.delegation.graph import ChildCardItem, FanoutPillItem, SubagentsGraphView
from scigent.platforms.qt.delegation.model import (
    ActivitySummary,
    ChildTreeModel,
    DotStatusRole,
    SubtreeCounts,
    urgent_status,
)
from scigent.platforms.qt.delegation.pulse import PULSE_MIN, PulseClock, pulse_opacity
from scigent.platforms.qt.delegation.status_line import DelegationStatusLine
from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel
from scigent.platforms.qt.flash import FlashTracker
from scigent.platforms.qt.rendering import theme

ROOT = "sess_focus"


def _c(cid: str, parent: str = ROOT, **kw) -> ChildSummary:
    base = {"root_id": ROOT, "title": f"Task {cid}", "started_at": time.time()}
    base.update(kw)
    return ChildSummary(id=cid, parent_id=parent, **base)


@pytest.fixture
def motion(monkeypatch):
    """``motion(True/False)``: allow or reduce motion for what is built next."""

    def set_motion(on: bool) -> None:
        monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "0" if on else "1")

    set_motion(False)
    return set_motion


def _view(qtbot, children, *, size=(420, 300)) -> tuple[ChildTreeModel, SubagentsGraphView]:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.apply_snapshot(children)
    view = SubagentsGraphView(model, FlashTracker(animate=False))
    qtbot.addWidget(view)
    view.resize(*size)
    view.show()
    qtbot.waitExposed(view)
    view.relayout(animate=False)
    qtbot.wait(20)
    return model, view


def _set_status(model: ChildTreeModel, cid: str, status: str, **kw) -> None:
    model.upsert(dataclasses.replace(model.child(cid), status=status, **kw))
    model.flush()


def _in_view(view: SubagentsGraphView, key: str) -> bool:
    r = view.node_view_rect(key)
    return r is not None and view.viewport().rect().adjusted(-2, -2, 2, 2).contains(r.toRect())


# ------------------------------------------------------------------------------------ colour roles
@pytest.mark.parametrize(
    ("word", "role"),
    [
        ("running", "subagent_running"),
        ("launching", "subagent_running"),
        ("queued", "subagent_running"),
        ("failed", "subagent_failed"),
        ("interrupted", "subagent_interrupted"),
        ("stopped", "subagent_interrupted"),
        ("completed", "subagent_done"),
        ("done", "subagent_done"),
        ("idle", "needs_you"),
        ("cancelled", "subagent_other"),
        ("skipped", "subagent_other"),
        ("", "subagent_other"),
    ],
)
def test_status_words_map_to_the_subagent_roles(word: str, role: str) -> None:
    assert theme.subagent_role(word) == role


@pytest.mark.parametrize("dark", [False, True])
def test_running_is_the_accent_and_each_state_has_its_own_card(dark: bool) -> None:
    assert theme.subagent_color("running", dark=dark) == theme.accent_color(dark=dark)
    borders = {w: theme.subagent_card_colors(w, dark=dark)[1].name() for w in ("running", "failed", "stopped")}
    assert borders["running"] == theme.subagent_color("running", dark=dark).name()
    assert borders["failed"] == theme.subagent_color("failed", dark=dark).name()
    assert borders["stopped"] == theme.subagent_color("interrupted", dark=dark).name()
    assert len(set(borders.values())) == 3
    # one uniform interior for every state; the border alone carries the status
    words = ("running", "launching", "idle", "failed", "stopped", "completed", "mystery")
    assert {theme.subagent_card_colors(w, dark=dark)[0].name() for w in words} == {
        theme.subagent_card_fill(dark=dark).name()
    }
    assert theme.subagent_card_colors("completed", dark=dark)[1] == theme.subagent_color("done", dark=dark)


def test_urgent_status_puts_live_work_first() -> None:
    assert urgent_status(SubtreeCounts()) == ""
    assert urgent_status(SubtreeCounts(total=3, running=1, failed=1, done=1)) == "running"
    assert urgent_status(SubtreeCounts(total=2, needs_you=1, failed=1)) == "idle"
    assert urgent_status(SubtreeCounts(total=2, failed=1, stopped=1)) == "failed"
    assert urgent_status(SubtreeCounts(total=2, stopped=1, done=1)) == "stopped"
    assert urgent_status(SubtreeCounts(total=2, done=2)) == "done"
    assert urgent_status(ActivitySummary(running=1, failed=2)) == "running"


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (("running", "failed", "completed"), "running"),
        (("failed", "stopped", "completed"), "failed"),
        (("interrupted", "completed"), "stopped"),
        (("completed", "completed"), "done"),
    ],
)
def test_fanout_pill_follows_its_most_current_member(qtbot, motion, statuses, expected) -> None:
    kids = [_c(f"m{i}", fanout_id="f1", status=s) for i, s in enumerate(statuses)]
    _model, view = _view(qtbot, [_c("p", status="completed"), *[dataclasses.replace(k, parent_id="p") for k in kids]])
    pill = next(i for i in view.items_by_id.values() if isinstance(i, FanoutPillItem))
    assert pill.status == expected
    assert pill.status_line_color() == theme.subagent_card_colors(expected, dark=False)[1]


# ------------------------------------------------------------------------------------ breathing borders
def test_pulse_opacity_breathes_between_min_and_one() -> None:
    values = [pulse_opacity(t / 10) for t in range(17)]
    assert min(values) == pytest.approx(PULSE_MIN, abs=0.02) and max(values) == pytest.approx(1.0, abs=0.02)
    assert PulseClock(animate=False).opacity() == 1.0


def test_graph_running_border_breathes_only_while_on_screen(qtbot, motion, monkeypatch) -> None:
    motion(True)
    model, view = _view(qtbot, [_c("r"), _c("d", status="completed")])
    assert view.pulse.animate
    qtbot.waitUntil(lambda: view.pulse.running, timeout=1000)
    card = view.items_by_id["r"]
    assert isinstance(card, ChildCardItem) and card.pulsing and not view.items_by_id["d"].pulsing
    # the status line's alpha follows the breath; the fill never changes
    fill, border = card.colors()[0], card.status_line_color()
    assert border.alphaF() == pytest.approx(view.pulse.opacity(), abs=0.05)
    assert fill == theme.subagent_card_fill(dark=False)
    repainted: list[QRectF] = []
    monkeypatch.setattr(card, "update", lambda *a: repainted.append(a[0] if a else QRectF()))
    view._pulse_tick()
    assert repainted == [card.pulse_rect()]  # the running node only, never the finished one
    _set_status(model, "r", "completed", finished_at=time.time())
    view._pulse_tick()
    assert not view.pulse.running
    view.hide()
    _set_status(model, "d", "running")
    view._sync_pulse()
    assert not view.pulse.running  # hidden: no timer


def test_reduced_motion_never_starts_the_breath(qtbot, motion) -> None:
    motion(False)
    _model, view = _view(qtbot, [_c("r")])
    view._sync_pulse()
    assert not view.pulse.animate and not view.pulse.running and view.pulse.opacity() == 1.0
    assert view.items_by_id["r"].status_line_color().alphaF() == 1.0  # a steady accent status line


def test_status_line_is_a_steady_green_dot_while_active_and_grey_zero_otherwise(qtbot, motion) -> None:
    motion(True)
    line = DelegationStatusLine()
    qtbot.addWidget(line)
    line.show()
    assert line.isVisible() and line.text() == "0 active" and line.dot_status == "other"  # always shown, calm
    assert line.dot_color() == theme.subagent_color("other")
    line.set_summary(ActivitySummary(running=1, failed=2, worst="failed"))
    assert line.text() == "1 active" and line.dot_status == "done"
    line.set_flash_phase(None, None)
    assert line.dot_color() == theme.subagent_color("done")  # steady green, no breathing
    assert not hasattr(line, "pulse")
    line.set_summary(ActivitySummary(failed=1, stopped=1, done=2, worst="failed"))
    assert line.text() == "0 active" and line.dot_status == "other"


def test_status_line_flashes_once_then_settles(qtbot, motion) -> None:
    motion(True)
    line = DelegationStatusLine()
    qtbot.addWidget(line)
    line.show()
    line.set_summary(ActivitySummary(running=2, worst="running"))
    assert line.flash_kind == "started"
    qtbot.waitUntil(lambda: line.flash_kind is None, timeout=3000)  # one ~600 ms flash, then off
    assert line.dot_color() == theme.subagent_color("done")
    line.set_summary(ActivitySummary(running=1, failed=1, worst="failed"))
    assert line.flash_kind == "failed"
    line.set_summary(ActivitySummary(running=0, failed=1, stopped=1, worst="failed"))
    assert line.flash_kind == "interrupted"
    line.set_flash_phase("interrupted", 0.5)  # the peak: the flash hue itself
    assert line.dot_color() == theme.subagent_color("interrupted")
    line.set_flash_phase("failed", 0.5)
    assert line.dot_color() == theme.subagent_color("failed")
    line.set_flash_phase("started", 0.5)
    assert line.dot_color() == theme.subagent_color("running")
    line.set_flash_phase(None, None)
    assert line.dot_color() == theme.subagent_color("other")


def test_status_line_reduced_motion_shows_only_the_steady_state(qtbot, motion) -> None:
    motion(False)
    line = DelegationStatusLine()
    qtbot.addWidget(line)
    line.set_summary(ActivitySummary(running=3, worst="running"))
    line.set_summary(ActivitySummary(running=2, failed=1, worst="failed"))
    assert line.flash_kind is None and line.dot_color() == theme.subagent_color("done")


def test_status_line_session_switch_does_not_flash_old_failures(qtbot, motion) -> None:
    motion(True)
    line = DelegationStatusLine()
    qtbot.addWidget(line)
    line.set_summary(ActivitySummary(done=6, failed=1, stopped=1, worst="failed"))  # from empty
    assert line.flash_kind is None


@pytest.mark.parametrize(
    ("own", "below", "expected"),
    [
        ("completed", ("failed", "running"), "running"),  # live work outranks a failure below
        ("completed", ("failed", "interrupted"), "failed"),
        ("failed", ("running",), "running"),
        ("completed", ("interrupted", "completed"), "stopped"),
        ("running", ("failed",), "running"),
    ],
)
def test_parent_card_dot_uses_the_pills_urgency_rule(qtbot, motion, own, below, expected) -> None:
    kids = [_c(f"k{i}", parent="p", status=s) for i, s in enumerate(below)]
    _model, view = _view(qtbot, [_c("p", status=own), *kids])
    card = view.items_by_id["p"]
    assert isinstance(card, ChildCardItem) and card.status == own
    assert theme.subagent_role(card.dot_status) == theme.subagent_role(expected)
    assert card.status_line_color() == theme.subagent_color(expected, dark=False)  # the status LINE carries it
    # the list's status edge follows the same rule (one rule: model.urgent_status)
    assert theme.subagent_role(_model.index_for("p").data(DotStatusRole)) == theme.subagent_role(expected)
    assert urgent_status(SubtreeCounts(total=1, failed=1), own="running") == "running"


@pytest.mark.parametrize(
    ("status", "pending", "dashed"),
    [("launching", None, True), ("running", "stopping", True), ("running", None, False), ("interrupted", None, False)],
)
def test_no_node_ever_has_a_dashed_border(qtbot, motion, status, pending, dashed) -> None:
    model, view = _view(qtbot, [_c("x", status=status)])
    if pending:
        model.set_pending("x", pending)
    card = view.items_by_id["x"]
    card.refresh()
    # user: no dashed borders, whatever the state -- the hook is gone, frames are always solid
    assert not hasattr(card, "frame_dashed")


def _render(item, size) -> QImage:
    img = QImage(int(size[0]) + 8, int(size[1]) + 8, QImage.Format.Format_ARGB32)
    img.fill(QColor("#808080"))
    p = QPainter(img)
    p.translate(4, 4)
    item.paint(p, QStyleOptionGraphicsItem(), None)
    p.end()
    return img


@pytest.mark.parametrize("status", ["running", "failed", "completed"])
def test_a_card_has_no_progress_line_and_a_uniform_interior(qtbot, motion, status) -> None:
    _model, view = _view(qtbot, [_c("x", status=status, progress=0.6, title="")])
    card = view.items_by_id["x"]
    card.refresh()
    img = _render(card, card.size)
    fill = theme.subagent_card_fill(dark=False)
    w, h = card.size
    # the status line (user, 2026-12-24): a 3 px line a little above the bottom border, in the status colour
    line = img.pixelColor(4 + int(w) // 2, 4 + int(h) - 5)
    assert line == theme.subagent_color(status, dark=False), (line.name(), status)
    # the start of the (empty) title line, where the status dot used to sit, is the plain fill too
    dot_y = int(card.PAD + QFontMetricsF(card._font).height() / 2)
    for x in range(int(card.PAD), int(card.PAD) + 10):
        assert img.pixelColor(4 + x, 4 + dot_y) == fill, (status, x)
    # and the border is the neutral hairline, not the status colour
    border = img.pixelColor(4 + int(w) // 2, 4)
    assert border != theme.subagent_color(status, dark=False), (border.name(), status)


def test_a_fanout_pill_has_the_uniform_fill_and_a_status_border(qtbot, motion) -> None:
    kids = [_c(f"m{i}", parent="p", fanout_id="f1", status=s) for i, s in enumerate(("failed", "completed"))]
    _model, view = _view(qtbot, [_c("p", status="completed"), *kids])
    pill = next(i for i in view.items_by_id.values() if isinstance(i, FanoutPillItem))
    fill, border = pill.colors()[0], pill.status_line_color()
    assert fill == theme.subagent_card_fill(dark=False) and border == theme.subagent_color("failed", dark=False)


# ------------------------------------------------------------------------------------ auto-focus
def _tall(n_done: int = 24) -> list[ChildSummary]:
    done = [_c(f"d{i:02d}", status="completed", finished_at=time.time() - 100 + i) for i in range(n_done)]
    return [*done, _c("live")]


def test_the_graph_opens_on_the_running_child_not_the_finished_ones(qtbot, motion) -> None:
    _model, view = _view(qtbot, _tall())
    assert view.untouched
    assert view.focus_keys() == ["live"]
    assert _in_view(view, "live")
    assert view.fit_all_zoom() - 1e-6 <= view.zoom() <= 1.0 + 1e-6
    assert not _in_view(view, "d00")  # the old work is not what it shows


def test_several_running_children_are_framed_together_with_their_fanout(qtbot, motion) -> None:
    kids = [_c(f"k{i}", "p", fanout_id="f1", depth=2) for i in range(3)]
    done = [_c(f"d{i:02d}", status="completed") for i in range(20)]
    _model, view = _view(qtbot, [*done, _c("p", status="completed"), *kids], size=(520, 360))
    keys = view.focus_keys()
    assert {"k0", "k1", "k2"} <= set(keys) and any(k.startswith("fanout:") for k in keys)
    for key in keys:
        assert _in_view(view, key), key


def test_nothing_running_focuses_the_most_recently_changed_child(qtbot, motion) -> None:
    children = _tall()
    children[-1] = dataclasses.replace(children[-1], status="completed", finished_at=time.time())
    model, view = _view(qtbot, children)
    assert view.focus_keys() == ["live"]  # the latest finish
    assert _in_view(view, "live")
    _set_status(model, "d03", "failed", finished_at=time.time() + 5)
    qtbot.wait(20)
    assert view.focus_keys() == ["d03"]


def test_a_manual_pan_is_kept_until_a_child_starts(qtbot, motion) -> None:
    model, view = _view(qtbot, _tall())
    bar = view.verticalScrollBar()
    bar.setValue(bar.minimum())  # the user scrolls back to the top
    assert not view.untouched
    before = bar.value()
    _set_status(model, "live", "completed", finished_at=time.time())  # a status change: the view stays
    qtbot.wait(30)
    assert bar.value() == before and not view.untouched
    _set_status(model, "d01", "running")  # a child starts: follow it again
    qtbot.wait(30)
    assert view.untouched and _in_view(view, "d01")


def test_fit_rearms_the_focus(qtbot, motion) -> None:
    model, view = _view(qtbot, _tall())
    view.verticalScrollBar().setValue(0)
    assert not view.untouched
    view.fit_all()
    assert view.untouched
    _set_status(model, "live", "completed", finished_at=time.time())
    _set_status(model, "d05", "running")
    qtbot.wait(30)
    assert _in_view(view, "d05")


def test_live_changes_ease_the_view_when_motion_is_allowed(qtbot, motion) -> None:
    motion(True)
    model, view = _view(qtbot, _tall())
    assert _in_view(view, "live")
    _set_status(model, "live", "completed", finished_at=time.time())
    _set_status(model, "d00", "running")
    qtbot.waitUntil(lambda: view.focusing, timeout=500)
    qtbot.waitUntil(lambda: not view.focusing, timeout=2000)
    assert _in_view(view, "d00")


def test_a_user_scroll_stops_the_focus_animation(qtbot, motion) -> None:
    motion(True)
    model, view = _view(qtbot, _tall())
    _set_status(model, "live", "completed", finished_at=time.time())
    _set_status(model, "d00", "running")
    qtbot.waitUntil(lambda: view.focusing, timeout=500)
    bar = view.verticalScrollBar()
    bar.setValue(bar.value() - 40 if bar.value() > bar.minimum() + 40 else bar.value() + 40)  # the user takes over
    assert not view.untouched
    where, zoom = bar.value(), view.zoom()
    qtbot.waitUntil(lambda: not view.focusing, timeout=1000)
    qtbot.wait(50)
    assert (bar.value(), view.zoom()) == (where, zoom)  # left where the user put it


def test_a_small_graph_still_shows_whole(qtbot, motion) -> None:
    _model, view = _view(qtbot, [_c("a", status="completed"), _c("b")], size=(700, 400))
    assert view.horizontalScrollBar().maximum() == 0 and view.verticalScrollBar().maximum() == 0
    assert _in_view(view, "a") and _in_view(view, "b")


class _Core:
    def __init__(self, children: list[ChildSummary]) -> None:
        self.children = {c.id: c for c in children}

    def list_children(self, session_id: str) -> list[ChildSummary]:
        return list(self.children.values())


def test_the_list_scrolls_to_the_current_row(qtbot, hub, motion) -> None:
    core = _Core(_tall(40))
    panel = SubagentsPanel(core, hub)
    qtbot.addWidget(panel)
    panel.set_view_mode("list")
    panel.resize(520, 260)
    panel.show()
    hub.set_active_session(ROOT)
    qtbot.waitUntil(lambda: panel.model.summary.total == 41, timeout=3000)
    idx = panel.model.index_for("live")
    qtbot.waitUntil(lambda: panel.tree.viewport().rect().intersects(panel.tree.visualRect(idx)), timeout=2000)
    assert panel.current_list_key() == "live"
