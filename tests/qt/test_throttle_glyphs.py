"""Throttle-mode glyph legibility (UI_POLISH §5a.6, UI_PHASE_B §2.2): a HARD requirement.

A glance at the action button must tell which mode is active. The glyphs are the user's approved
design (2026-12-22, ``branding/throttle/*.svg``): one up-arrow over an open cup, plus a mode mark on
its right (a bar ABOVE the arrow for step-by-step; a two-row checklist, a diamond or a double
chevron beside it). Because the arrow and cup are shared on purpose, legibility lives in the MARK,
so the checks are:

* step-by-step and the running ``stop`` outline differ from everything as whole silhouettes;
* plan / checkpoints / autonomous differ in the mark region (the right part of the glyph) at the
  sizes the app really draws: 24 px on the action button and 16 px in the mode picker. At 12 px a
  mark is only ~8 pixels, so the old whole-glyph 12 px squint test no longer applies (measured,
  reported to the user). Measured mark-region IoU, 16 px / 24 px: plan~checkpoint 0.31 / 0.31,
  plan~auto 0.30 / 0.41, checkpoint~auto 0.52 / 0.57 (the closest pair: outline diamond vs open
  chevrons). The limit below pins the approved design against regressions; it is not a fit target;
* the code paths match the reference SVGs (``test_glyphs_match_the_reference_svgs``).
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

from scigent.platforms.qt import chrome
from scigent.platforms.qt.rendering import theme

BUTTON_PX = 24  # theme.SHAPE.action_glyph
PICKER_PX = 16
MIN_COVERAGE = 0.08
MAX_IOU = 0.5  # whole silhouettes (step, stop vs the rest)
MAX_MARK_IOU = 0.6  # mark region of the arrow+cup family (measured worst 0.57, checkpoint~auto at 24 px)
MARK_FRAC = 0.4  # the mark lives in the right 40 % of the glyph box
MODES = chrome.THROTTLE_GLYPHS
FAMILY = ("throttle_plan", "throttle_checkpoint", "throttle_auto")
SVG_DIR = Path(__file__).resolve().parents[2] / "branding" / "throttle"
SVG_OF = {
    "throttle_step": "step-by-step",
    "throttle_plan": "plan-first",
    "throttle_checkpoint": "checkpoints",
    "throttle_auto": "autonomous",
    "stop": "running-stop",
}


def _mask(name: str, size: int, *, x_from: float = 0.0) -> frozenset[tuple[int, int]]:
    img = chrome.render_glyph(name, size, QColor(0, 0, 0))
    assert (img.width(), img.height()) == (size, size)
    x0 = int(size * x_from)
    return frozenset((x, y) for x in range(x0, size) for y in range(size) if img.pixelColor(x, y).alpha() >= 128)


def _iou(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b)


def test_mode_order_matches_the_throttle_modes() -> None:
    assert MODES == ("throttle_step", "throttle_plan", "throttle_checkpoint", "throttle_auto")
    assert [chrome.throttle_glyph_name(m) for m in range(4)] == list(MODES)
    assert set(MODES) <= chrome.GLYPH_NAMES and "stop" in chrome.GLYPH_NAMES
    for bad in (-1, 4, "x", None):
        with pytest.raises(ValueError):
            chrome.throttle_glyph_name(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("size", [PICKER_PX, BUTTON_PX])
def test_every_glyph_has_enough_ink(qapp, size: int) -> None:
    for name in (*MODES, "stop"):
        coverage = len(_mask(name, size)) / size**2
        assert coverage >= MIN_COVERAGE, (name, size, round(coverage, 3))


@pytest.mark.parametrize("size", [PICKER_PX, BUTTON_PX])
def test_step_and_stop_are_distinct_silhouettes(qapp, size: int) -> None:
    masks = {name: _mask(name, size) for name in (*MODES, "stop")}
    pairs = [("throttle_step", m) for m in FAMILY] + [(m, "stop") for m in MODES]
    report = {f"{a}~{b}": round(_iou(masks[a], masks[b]), 3) for a, b in pairs}
    assert all(v < MAX_IOU for v in report.values()), report


@pytest.mark.parametrize("size", [PICKER_PX, BUTTON_PX])
def test_mode_marks_are_distinct(qapp, size: int) -> None:
    marks = {name: _mask(name, size, x_from=1.0 - MARK_FRAC) for name in FAMILY}
    report = {f"{a}~{b}": round(_iou(marks[a], marks[b]), 3) for a, b in itertools.combinations(FAMILY, 2)}
    assert all(v < MAX_MARK_IOU for v in report.values()), report


def _svg_mask(stem: str, size: int) -> frozenset[tuple[int, int]]:
    """The reference SVG drawn the way chrome draws it: one scale for the family, centred."""
    r = QSvgRenderer(str(SVG_DIR / f"{stem}.svg"))
    assert r.isValid(), stem
    vb = r.viewBoxF()
    scale = size / (24.0 if stem == "running-stop" else 28.0)
    w, h = vb.width() * scale, vb.height() * scale
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    r.render(p, QRectF((size - w) / 2, (size - h) / 2, w, h))
    p.end()
    return frozenset((x, y) for x in range(size) for y in range(size) if img.pixelColor(x, y).alpha() >= 128)


def test_glyphs_match_the_reference_svgs(qapp) -> None:
    """chrome.py is the runtime home of the glyphs; the user-approved SVGs are the reference."""
    size = 96
    report = {name: round(_iou(_mask(name, size), _svg_mask(stem, size)), 3) for name, stem in SVG_OF.items()}
    assert all(v >= 0.9 for v in report.values()), report


def _luminance(c: QColor) -> float:
    def chan(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * chan(c.red()) + 0.7152 * chan(c.green()) + 0.0722 * chan(c.blue())


def _contrast(a: QColor, b: QColor) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


@pytest.mark.parametrize("dark", [False, True])
def test_on_accent_glyphs_read_on_the_accent_fill_at_20_px(qapp, dark: bool) -> None:
    """Each glyph, drawn in ``on_accent`` on the accent body, has a solid core at >= 4.5:1."""
    t = theme.palette(dark)
    size = theme.SHAPE.primary_glyph
    accent = QColor(t.accent)
    for name in (*MODES, "stop", "send"):
        glyph = chrome.render_glyph(name, size, QColor(t.on_accent))
        canvas = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(accent)
        p = QPainter(canvas)
        p.drawImage(0, 0, glyph)
        p.end()
        core = [
            canvas.pixelColor(x, y) for x in range(size) for y in range(size) if glyph.pixelColor(x, y).alpha() >= 250
        ]
        assert len(core) >= 6, (name, dark, len(core))  # a real, fully-inked core
        assert min(_contrast(c, accent) for c in core) >= 4.5, (name, dark)
    assert canvas.pixelColor(0, 0) == accent  # the corner stays the body fill
