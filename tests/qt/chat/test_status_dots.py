"""Tool / delegation rows show a status DOT (no tick / cross): green done, red failed, breathing gray running."""

from __future__ import annotations

from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.model import ROW_ROLE
from scigent.platforms.qt.chat.render import PULSE_MIN, PULSE_PERIOD_S, RowRenderer
from scigent.platforms.qt.chat.transcript import TranscriptView
from scigent.platforms.qt.contracts import ToolCall, ToolResult
from scigent.platforms.qt.flash import REDUCE_MOTION_ENV
from scigent.platforms.qt.rendering.theme import status_color


def _calls() -> list:
    return [
        ToolCall(
            id="t_done", session_id="test", name="delegate_parallel", title="Delegated 6 tasks", status="completed"
        ),
        ToolCall(id="t_fail", session_id="test", name="read_file", status="failed"),
        ToolCall(id="t_run", session_id="test", name="bash", status="in_progress"),
        ToolResult(id="r_err", session_id="test", call_id="zz", output="boom", is_error=True),
    ]


def _dot_pixel(renderer: RowRenderer, status: str) -> QColor:
    img = QImage(20, 20, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    renderer._status_mark(p, QPointF(10, 10), status)
    p.end()
    return img.pixelColor(10, 10)


def test_dot_colours_follow_the_theme_status_palette(qapp) -> None:
    r = RowRenderer()
    dark = r.theme.dark
    assert _dot_pixel(r, "completed").name() == status_color("done", dark=dark).name()
    assert _dot_pixel(r, "failed").name() == status_color("failed", dark=dark).name()
    r.pulse_fixed = 1.0
    gray = status_color("stopped", dark=dark).name()
    assert _dot_pixel(r, "in_progress").name() == gray  # running is gray (it pulses instead)
    assert _dot_pixel(r, "stopped").name() == gray
    # a dot is a filled disc: the edge of the old tick/cross bounding box stays empty
    img = QImage(20, 20, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    r._status_mark(p, QPointF(10, 10), "completed")
    p.end()
    assert img.pixelColor(14, 6).alpha() == 0


def test_running_dot_breathes_slowly(qapp) -> None:
    r = RowRenderer()
    assert abs(r.pulse_opacity(0.0) - PULSE_MIN) < 1e-6
    assert abs(r.pulse_opacity(PULSE_PERIOD_S / 2) - 1.0) < 1e-6
    assert abs(r.pulse_opacity(PULSE_PERIOD_S) - PULSE_MIN) < 1e-6
    r.pulse_fixed = 1.0
    assert r.pulse_opacity(0.0) == 1.0


def _view(fake_core, hub, qtbot) -> TranscriptView:
    view = TranscriptView(fake_core, hub)
    view.resize(700, 400)
    view.show()
    qtbot.waitExposed(view)
    view.set_items_for_test(_calls())
    QApplication.processEvents()
    return view


def test_pulse_runs_only_while_a_running_dot_is_visible(fake_core, hub, qtbot, monkeypatch) -> None:
    monkeypatch.setenv(REDUCE_MOTION_ENV, "0")
    view = _view(fake_core, hub, qtbot)
    try:
        view.viewport().repaint()
        assert view._pulse_timer.isActive()
        assert len(view.running_dot_rects()) == 1
        # the call finishes -> the next tick finds no running dot and stops the timer
        idx = view.model_.index_for_id("t_run")
        row = idx.data(ROW_ROLE)
        row.item = ToolCall(id="t_run", session_id="test", name="bash", status="completed")
        row.bump()
        assert view.running_dot_rects() == []
        view._pulse_tick()
        assert not view._pulse_timer.isActive()
    finally:
        view.close()


def test_reduced_motion_keeps_the_running_dot_static(fake_core, hub, qtbot, monkeypatch) -> None:
    monkeypatch.setenv(REDUCE_MOTION_ENV, "1")
    view = _view(fake_core, hub, qtbot)
    try:
        view.viewport().repaint()
        assert not view._pulse_timer.isActive()
        assert view.renderer.pulse_opacity() == 1.0
    finally:
        view.close()
