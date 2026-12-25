"""The animated black-hole S behind the Subagents pane (``delegation.backdrop``; user, 2026-12-23: moved
from the session rail, more visible, spanning the pane) and the List view's status edges."""

from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QPainter, QTransform
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt import flash
from scigent.platforms.qt.contracts import ChildSummary, TurnStatus
from scigent.platforms.qt.delegation import backdrop as backdrop_mod
from scigent.platforms.qt.delegation.backdrop import MARK_FILL, RENDER_MAX_H, mark_rect
from scigent.platforms.qt.delegation.delegates import ChildItemDelegate
from scigent.platforms.qt.delegation.model import COL_TASK
from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell import logo_orbit

ROOT = "sess_backdrop"


def _c(cid: str, parent: str = ROOT, **kw) -> ChildSummary:
    base = {"root_id": ROOT, "title": f"Task {cid}", "started_at": time.time()}
    base.update(kw)
    return ChildSummary(id=cid, parent_id=parent, **base)


class _Core:
    def __init__(self, children: list[ChildSummary]) -> None:
        self.children = {c.id: c for c in children}

    def list_children(self, session_id: str) -> list[ChildSummary]:
        return list(self.children.values())


@pytest.fixture
def motion(monkeypatch):
    def set_motion(on: bool) -> None:
        monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "0" if on else "1")

    set_motion(False)
    return set_motion


def _panel(qtbot, hub, children, *, mode="graph", size=(560, 420)) -> SubagentsPanel:
    panel = SubagentsPanel(_Core(children), hub)
    qtbot.addWidget(panel)
    panel.set_view_mode(mode)
    panel.resize(*size)
    panel.show()
    qtbot.waitExposed(panel)
    hub.set_active_session(ROOT)
    if children:
        qtbot.waitUntil(lambda: panel.model.summary.total == len(children), timeout=3000)
    QApplication.processEvents()
    return panel


def _calls(monkeypatch, panel) -> list[tuple[QTransform, QRect]]:
    seen: list[tuple[QTransform, QRect]] = []

    def record(painter: QPainter, area: QRect) -> None:
        seen.append((painter.worldTransform(), QRect(area)))

    monkeypatch.setattr(panel.backdrop, "paint", record)
    return seen


# ------------------------------------------------------------------------------------------ geometry
@pytest.mark.parametrize("size", [(600, 400), (300, 700), (800, 800)])
def test_the_mark_is_centred_and_spans_the_area(size) -> None:
    area = QRect(0, 0, *size)
    rect = mark_rect(area)
    side = min(size)
    assert max(rect.width(), rect.height()) >= 0.85 * side * (min(1.0, logo_orbit.mark_aspect()))
    assert rect.height() <= MARK_FILL * size[1] + 1 and rect.width() <= MARK_FILL * size[0] + 1
    assert abs(rect.center().x() - area.center().x()) <= 1 and abs(rect.center().y() - area.center().y()) <= 1
    assert mark_rect(QRect(0, 0, 40, 40)).isEmpty()  # too small: nothing


def test_frames_render_small_and_are_scaled_up(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, [])
    w, h = panel.backdrop.render_size(QRect(0, 0, 1600, 1500))
    assert h <= RENDER_MAX_H and w <= RENDER_MAX_H * 2  # a background does not need a 4k loop


def test_the_mark_is_more_visible_than_the_old_rail_watermark() -> None:
    old_rail = 0.30
    assert theme.subagents_mark_alpha(dark=True) > old_rail
    assert theme.subagents_mark_alpha(dark=False) >= old_rail
    assert theme.subagents_mark_alpha(dark=True) < 0.5  # still a background


# ------------------------------------------------------------------------------------------ fixed to the viewport
def test_the_graph_paints_it_in_viewport_coordinates_whatever_the_pan_or_zoom(qtbot, hub, monkeypatch) -> None:
    panel = _panel(qtbot, hub, [_c(f"k{i}") for i in range(30)])
    view = panel.graph
    seen = _calls(monkeypatch, panel)
    for step in range(3):
        view.scale(1.3, 1.3)
        view.verticalScrollBar().setValue(view.verticalScrollBar().maximum() * step // 2)
        seen.clear()
        view.viewport().repaint()
        assert seen, "drawBackground did not paint the backdrop"
        transform, area = seen[-1]
        assert transform.isIdentity() and area == view.viewport().rect()


def test_the_list_paints_it_under_the_rows_and_a_scroll_repaints_all(qtbot, hub, monkeypatch) -> None:
    panel = _panel(qtbot, hub, [_c(f"k{i}") for i in range(40)], mode="list")
    seen = _calls(monkeypatch, panel)
    panel.tree.viewport().repaint()
    assert seen and seen[-1][1] == panel.tree.viewport().rect()
    updates: list = []
    monkeypatch.setattr(panel.tree.viewport(), "update", lambda *a: updates.append(a))
    panel.tree.verticalScrollBar().setValue(5)
    assert () in updates  # the whole viewport, so the mark never scrolls with the rows


def test_with_no_children_it_shows_behind_the_placeholder(qtbot, hub, monkeypatch) -> None:
    panel = _panel(qtbot, hub, [])
    assert panel.placeholder.isVisible() and not panel.views.isVisible()
    seen = _calls(monkeypatch, panel)
    panel.repaint()
    assert seen and seen[-1][1] == panel.placeholder.geometry()
    widget, area = panel._backdrop_target()
    assert widget is panel and area == panel.placeholder.geometry()


def test_a_built_frame_actually_shows_in_the_graph(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, [_c("a", status="completed")])
    view = panel.graph
    rect = mark_rect(view.viewport().rect())
    bd = panel.backdrop
    bd._ensure_loop(rect)
    loop = bd.loop()
    loop.cancel()
    loop.build(loop.nearest_index(bd.orbit.angle))
    before = bd.paints
    view.viewport().repaint()
    assert bd.paints > before


# ------------------------------------------------------------------------------------------ motion
def test_busy_while_a_child_or_the_sessions_turn_runs(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, [_c("r", status="running")])
    assert panel.backdrop.busy
    panel.model.upsert(_c("r", status="completed"))
    panel.model.flush()
    assert not panel.backdrop.busy
    hub.turnStateChanged.emit(TurnStatus(session_id="other", state="running"))
    assert not panel.backdrop.busy  # another session's turn does not count
    hub.turnStateChanged.emit(TurnStatus(session_id=ROOT, state="running"))
    assert panel.backdrop.busy
    hub.turnStateChanged.emit(TurnStatus(session_id=ROOT, state="idle"))
    assert not panel.backdrop.busy


def test_paused_while_hidden_and_static_under_reduced_motion(qtbot, hub, motion) -> None:
    motion(True)
    panel = _panel(qtbot, hub, [_c("r", status="running")])
    panel.hide()
    assert not panel.backdrop.orbit.running
    motion(False)
    panel.show()
    panel.backdrop.orbit.set_busy(False)
    panel.backdrop.orbit.set_busy(True)  # re-sync under reduced motion
    assert not panel.backdrop.orbit.running and panel.backdrop.orbit.angle == logo_orbit.STATIC_ANGLE


def test_the_backdrop_module_reuses_the_logo_orbit_machinery() -> None:
    assert backdrop_mod.OrbitMark is logo_orbit.OrbitMark and backdrop_mod.OrbitLoop is logo_orbit.OrbitLoop


# ------------------------------------------------------------------------------------------ list status edges
def test_list_rows_show_a_status_edge_not_a_dot(qtbot, hub) -> None:
    panel = _panel(qtbot, hub, [_c("f", status="failed"), _c("d", status="completed")], mode="list")
    tree = panel.tree
    image = tree.viewport().grab().toImage()
    dpr = image.devicePixelRatio()
    for key, status in (("f", "failed"), ("d", "completed")):
        cell = tree.visualRect(panel.model.index_for(key, COL_TASK))
        edge = ChildItemDelegate.status_edge_rect(cell)
        assert edge.width() <= 4 and edge.height() >= cell.height() - 10
        c = edge.center()
        got = image.pixelColor(int(c.x() * dpr), int(c.y() * dpr))
        want = theme.subagent_color(status)
        assert max(abs(got.red() - want.red()), abs(got.green() - want.green()), abs(got.blue() - want.blue())) < 40


def test_list_running_rows_breathe_on_their_edge(qtbot, hub, motion) -> None:
    motion(True)
    panel = _panel(qtbot, hub, [_c("r", status="running"), _c("d", status="completed")], mode="list")
    rects = panel._visible_running_rows()
    cell = panel.tree.visualRect(panel.model.index_for("r", COL_TASK))
    assert rects == [ChildItemDelegate.status_edge_rect(cell).adjusted(-1, -1, 1, 1)]
    assert QRectF(rects[0]).width() < 10


# ------------------------------------------------------------------------------------------ first show
def test_the_fast_nearest_matches_the_brute_force_one() -> None:
    import numpy as np

    rng = np.random.default_rng(7)
    pts = rng.random((5000, 2)) * 300
    edge = rng.random((400, 2)) * 300
    dist, idx = logo_orbit._nearest(pts, edge)
    d2 = ((pts[:, None, :] - edge[None, :, :]) ** 2).sum(axis=2)
    assert (idx == d2.argmin(axis=1)).all()
    assert np.allclose(dist, np.sqrt(d2.min(axis=1)))


def test_the_first_paint_shows_a_stand_in_before_any_frame_is_built(qtbot, hub, monkeypatch, motion) -> None:
    motion(True)
    monkeypatch.setattr(logo_orbit.OrbitLoop, "fill", lambda *a, **k: None)  # no frame will ever land
    panel = _panel(qtbot, hub, [])
    bd = panel.backdrop
    panel.repaint()
    assert bd.loop() is not None and bd.loop().built_count() == 0
    assert bd.paints > 0, "nothing showed until the first frame was rendered"


def test_prewarm_starts_a_few_frames_before_the_pane_is_ever_shown(qtbot, hub, monkeypatch, motion) -> None:
    motion(True)
    limits: list = []
    monkeypatch.setattr(logo_orbit.OrbitLoop, "fill", lambda self, angle=None, *, limit=None: limits.append(limit))
    panel = SubagentsPanel(_Core([]), hub)
    qtbot.addWidget(panel)
    panel.resize(560, 420)
    assert not panel.isVisible()
    panel.backdrop.prewarm()
    assert panel.backdrop.loop() is not None and limits == [backdrop_mod.PREWARM_FRAMES]
    panel.show()
    qtbot.waitExposed(panel)
    hub.set_active_session(ROOT)
    QApplication.processEvents()
    panel.repaint()
    assert panel.backdrop.paints > 0
    assert limits[-1] is None  # shown: the rest of the loop fills


def test_prewarm_under_reduced_motion_renders_only_the_still_frame(qtbot, hub, monkeypatch, motion) -> None:
    limits: list = []
    monkeypatch.setattr(logo_orbit.OrbitLoop, "fill", lambda self, angle=None, *, limit=None: limits.append(limit))
    panel = SubagentsPanel(_Core([]), hub)
    qtbot.addWidget(panel)
    panel.backdrop.prewarm()
    assert limits == [1]


def test_the_still_frame_persists_and_the_next_launch_paints_it_without_rendering(
    qtbot, hub, monkeypatch, tmp_path, motion
) -> None:
    monkeypatch.setenv(logo_orbit.FRAME_CACHE_ENV, str(tmp_path))
    monkeypatch.setattr(logo_orbit.OrbitLoop, "fill", lambda *a, **k: None)  # frames only where built here
    panel = _panel(qtbot, hub, [], size=(160, 160))
    bd = panel.backdrop
    w, h = bd.render_size(mark_rect(panel.placeholder.geometry()))
    loop = logo_orbit.orbit_frames(w, h, dark=theme.is_dark())
    frame = loop.build(0)
    logo_orbit.save_still_frame(loop)
    qtbot.waitUntil(lambda: any(tmp_path.glob("still-*.bin")), timeout=5000)

    logo_orbit.clear_frame_cache()  # "the next launch"
    again = logo_orbit.orbit_frames(w, h, dark=theme.is_dark())
    assert again is not loop and again.built_count() == 0
    assert logo_orbit.load_still_frame(again)
    assert again.build(0).convertToFormat(frame.format()) == frame
    assert again.renders == 1  # stored, not rendered

    # and the pane's first paint uses it: no render on the GUI thread at all
    logo_orbit.clear_frame_cache()
    bd._loop = bd._loop_key = bd._fallback = bd._placeholder = None
    monkeypatch.setattr(backdrop_mod.logo_orbit, "render_orbit", lambda *a, **k: pytest.fail("rendered on paint"))
    before = bd.paints
    panel.repaint()
    assert bd.loop().built_count() == 1 and bd.paints > before


def test_a_stale_or_foreign_cache_file_is_ignored(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(logo_orbit.FRAME_CACHE_ENV, str(tmp_path))
    loop = logo_orbit.orbit_frames(84, 80, dark=theme.is_dark())
    path = logo_orbit._still_path(loop)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a frame")
    assert not logo_orbit.load_still_frame(loop) and loop.built_count() == 0
    monkeypatch.setenv(logo_orbit.FRAME_CACHE_ENV, "off")
    assert logo_orbit.frame_cache_dir() is None


def test_headless_runs_never_persist_frames(monkeypatch) -> None:
    monkeypatch.delenv(logo_orbit.FRAME_CACHE_ENV, raising=False)
    assert logo_orbit.frame_cache_dir() is None  # the suite runs on the offscreen platform
