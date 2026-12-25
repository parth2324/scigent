"""Contract progress on the Subagents graph's status line (DECISIONS_2026-12-24): the first met/total
solid in the status colour, the rest faint with a pulse travelling left to right while the node runs
(per-node phase from its id); static under reduced motion or when not running; m = 0 unchanged."""

from __future__ import annotations

import time
import zlib

import pytest
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QStyleOptionGraphicsItem

from scigent.platforms.qt import flash
from scigent.platforms.qt.contracts import ChildSummary
from scigent.platforms.qt.delegation import graph as graph_mod
from scigent.platforms.qt.delegation.graph import FanoutPillItem, SubagentsGraphView, contract_phase
from scigent.platforms.qt.delegation.model import ChildTreeModel
from scigent.platforms.qt.delegation.pulse import PulseClock
from scigent.platforms.qt.flash import FlashTracker
from scigent.platforms.qt.rendering import theme

ROOT = "sess_progress"


def _c(cid: str, parent: str = ROOT, **kw) -> ChildSummary:
    base = {"root_id": ROOT, "title": "", "started_at": time.time()}
    base.update(kw)
    return ChildSummary(id=cid, parent_id=parent, **base)


@pytest.fixture(autouse=True)
def reduced_motion(monkeypatch):
    monkeypatch.setenv(flash.REDUCE_MOTION_ENV, "1")


def _view(qtbot, children) -> SubagentsGraphView:
    model = ChildTreeModel()
    model.reset(ROOT)
    model.apply_snapshot(children)
    view = SubagentsGraphView(model, FlashTracker(animate=False))
    qtbot.addWidget(view)
    view.resize(520, 320)
    view.show()
    qtbot.waitExposed(view)
    view.relayout(animate=False)
    qtbot.wait(20)
    return view


def _render(item) -> QImage:
    w, h = item.size
    img = QImage(int(w) + 8, int(h) + 8, QImage.Format.Format_ARGB32)
    img.fill(QColor("#808080"))
    p = QPainter(img)
    p.translate(4, 4)
    item.paint(p, QStyleOptionGraphicsItem(), None)
    p.end()
    return img


def _line_px(item, img: QImage, share: float) -> QColor:
    """The status line's pixel at ``share`` of its length."""
    x0, x1, y = item._status_line_span(item.frame_rect())
    return img.pixelColor(4 + int(x0 + share * (x1 - x0)), 4 + int(y))


def _row(item, img: QImage, a: float, b: float) -> list[str]:
    x0, x1, y = item._status_line_span(item.frame_rect())
    return [img.pixelColor(4 + x, 4 + int(y)).name() for x in range(int(x0 + a * (x1 - x0)), int(x0 + b * (x1 - x0)))]


def _running_clock() -> PulseClock:
    clock = PulseClock(animate=True)
    clock.want(True)
    return clock


def test_solid_fraction_in_the_status_colour_and_a_faint_static_rest_when_not_running(qtbot) -> None:
    view = _view(qtbot, [_c("x", status="completed", contract_met=1, contract_total=4)])
    card = view.items_by_id["x"]
    assert (card.contract_met, card.contract_total) == (1, 4)
    img = _render(card)
    hue = theme.subagent_color("completed", dark=False)
    fill = theme.subagent_card_fill(dark=False)
    assert _line_px(card, img, 0.1) == hue  # the solid first quarter
    assert _line_px(card, img, 0.2) == hue
    faint = _line_px(card, img, 0.7)
    assert faint != hue and faint != fill  # the rest: the hue faint over the fill
    expected = theme.with_alpha(hue, graph_mod.CONTRACT_FAINT)
    blend = [
        expected.alphaF() * getattr(hue, ch)() + (1 - expected.alphaF()) * getattr(fill, ch)()
        for ch in ("red", "green", "blue")
    ]
    assert all(abs(getattr(faint, ch)() - v) <= 3 for ch, v in zip(("red", "green", "blue"), blend, strict=True))
    assert card.contract_travel() is None  # not running: no travelling pulse
    assert _render(card) == img  # static


def test_a_running_rest_carries_a_pulse_travelling_left_to_right(qtbot, monkeypatch) -> None:
    view = _view(qtbot, [_c("x", status="running", contract_met=1, contract_total=4)])
    card = view.items_by_id["x"]
    card.pulse = _running_clock()
    hue = theme.subagent_color("running", dark=False)
    t0 = graph_mod.CONTRACT_TRAVEL_S * (1.0 - card.phase)  # travel 0 for this node
    shots = []
    for share in (0.2, 0.5, 0.8):
        monkeypatch.setattr(graph_mod.time, "monotonic", lambda s=share: t0 + s * graph_mod.CONTRACT_TRAVEL_S)
        assert card.contract_travel() == pytest.approx(share)
        shots.append(_render(card))
    # the solid quarter never moves; the rest changes as the pulse travels
    assert all(_line_px(card, img, 0.1) == hue for img in shots)
    rows = [_row(card, img, 0.3, 0.98) for img in shots]
    assert rows[0] != rows[1] != rows[2]

    def brightest(img: QImage) -> int:
        x0, x1, y = card._status_line_span(card.frame_rect())
        xs = range(int(x0 + 0.3 * (x1 - x0)), int(x1))
        return max(
            xs, key=lambda x: img.pixelColor(4 + x, 4 + int(y)).alpha() - img.pixelColor(4 + x, 4 + int(y)).lightness()
        )

    peaks = [brightest(img) for img in shots]
    assert peaks[0] < peaks[1] < peaks[2]  # left to right
    assert card.pulse_rect() == card.status_line_rect()  # a tick repaints only the line
    assert card.status_line_rect().height() < card.boundingRect().height() / 4


def test_phase_offsets_are_stable_per_id_and_differ_between_nodes(qtbot, monkeypatch) -> None:
    view = _view(
        qtbot,
        [
            _c("alpha", status="running", contract_met=0, contract_total=2),
            _c("beta", status="running", contract_met=0, contract_total=2),
        ],
    )
    a, b = view.items_by_id["alpha"], view.items_by_id["beta"]
    assert a.phase == contract_phase("alpha") == zlib.crc32(b"alpha") / 2**32
    assert a.phase != b.phase
    a.pulse = b.pulse = _running_clock()
    monkeypatch.setattr(graph_mod.time, "monotonic", lambda: 1234.5)
    assert a.contract_travel() != b.contract_travel()  # out of sync at the same moment


def test_reduced_motion_has_no_travelling_pulse(qtbot, monkeypatch) -> None:
    view = _view(qtbot, [_c("x", status="running", contract_met=1, contract_total=3)])
    card = view.items_by_id["x"]
    assert not view.pulse.animate and not view.pulse.running  # reduced motion: the clock never starts
    assert card.contract_travel() is None
    monkeypatch.setattr(graph_mod.time, "monotonic", lambda: 10.0)
    first = _render(card)
    monkeypatch.setattr(graph_mod.time, "monotonic", lambda: 11.3)
    assert _render(card) == first  # a static faint rest
    assert _line_px(card, first, 0.1) == theme.subagent_color("running", dark=False)


def test_no_criteria_keeps_the_plain_status_line(qtbot) -> None:
    view = _view(qtbot, [_c("x", status="completed"), _c("y", status="completed", contract_met=0, contract_total=0)])
    card = view.items_by_id["x"]
    img = _render(card)
    hue = theme.subagent_color("completed", dark=False)
    assert all(_line_px(card, img, s) == hue for s in (0.1, 0.5, 0.9))
    assert card.pulse_rect() == card.boundingRect()
    assert _render(view.items_by_id["y"]) == img


def test_fanout_pill_sums_its_members_or_stays_plain(qtbot) -> None:
    kids = [
        _c("m0", parent="p", fanout_id="f1", status="completed", contract_met=1, contract_total=3),
        _c("m1", parent="p", fanout_id="f1", status="completed", contract_met=2, contract_total=2),
        _c("m2", parent="p", fanout_id="f1", status="completed"),
        _c("n0", parent="q", fanout_id="f2", status="completed"),
        _c("n1", parent="q", fanout_id="f2", status="completed"),
    ]
    view = _view(qtbot, [_c("p", status="completed"), _c("q", status="completed"), *kids])
    pills = {i.key: i for i in view.items_by_id.values() if isinstance(i, FanoutPillItem)}
    by_progress = sorted((p.contract_met, p.contract_total) for p in pills.values())
    assert by_progress == [(0, 0), (3, 5)]
