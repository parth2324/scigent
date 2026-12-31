"""The snapshot renderer: scale, geometry, pixels and events."""

from __future__ import annotations

import io

import pytest

PIL = pytest.importorskip("PIL")

from PIL import Image  # noqa: E402

from scigent.whiteboard import render  # noqa: E402
from scigent.whiteboard.model import Board  # noqa: E402


def _square(x: float, y: float, side: float) -> list[tuple[float, float]]:
    return [(x, y), (x + side, y), (x + side, y + side), (x, y + side), (x, y)]


def test_empty_board_has_no_picture_but_keeps_events() -> None:
    b = Board.new(now=0)
    b.add_stroke(_square(0, 0, 10), 4, now=1)
    b.clear(now=2)
    snap = render.snapshot(b, since_seq=1)
    assert snap.png == b"" and (snap.width, snap.height) == (0, 0)
    assert snap.scale == 1.0 and snap.origin == (0.0, 0.0) and snap.bounds is None
    assert [e.kind for e in snap.events] == ["clear"] and snap.seq == 2


def test_one_square_is_drawn_at_detail_size() -> None:
    b = Board.new(now=0)
    b.add_stroke(_square(0, 0, 100), 4)
    snap = render.snapshot(b, since_seq=0)
    assert snap.scale == pytest.approx(render.DETAIL_PX / 104)
    assert (snap.width, snap.height) == (64 + 2 * render.PADDING_PX, 64 + 2 * render.PADDING_PX)
    assert snap.origin == pytest.approx((-2 - render.PADDING_PX / snap.scale,) * 2)
    assert snap.stroke_count == 1 and snap.bounds == (-2.0, -2.0, 102.0, 102.0)


def test_busy_board_uses_object_size() -> None:
    b = Board.new(now=0)
    for i in range(render.DETAIL_MAX_STROKES + 1):
        b.add_stroke(_square(i % 5 * 120, i // 5 * 120, 100), 4)
    assert render.target_scale(b) == pytest.approx(render.OBJECT_PX / 104)


def test_huge_board_is_shrunk_to_fit() -> None:
    b = Board.new(now=0)
    b.add_stroke(_square(0, 0, 20), 4)
    b.add_stroke(_square(20000, 5000, 20), 4)
    snap = render.snapshot(b, since_seq=0)
    assert max(snap.width, snap.height) <= render.MAX_SIDE
    assert Image.open(io.BytesIO(snap.png)).size == (snap.width, snap.height)


def test_scale_is_capped() -> None:
    b = Board.new(now=0)
    b.add_stroke(_square(0, 0, 5), 4)
    assert render.target_scale(b) == render.MAX_SCALE


def test_png_is_rgb_with_white_corners_and_dark_ink() -> None:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (100.0, 0.0)], 4)
    snap = render.snapshot(b, since_seq=0)
    img = Image.open(io.BytesIO(snap.png))
    assert img.mode == "RGB"
    w, h = img.size
    for corner in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]:
        assert img.getpixel(corner) == (255, 255, 255)
    line_y = round((0 - snap.origin[1]) * snap.scale)
    for x in range(render.PADDING_PX + 4, w - render.PADDING_PX - 4, 7):
        darkest = min(sum(img.getpixel((x, y))) for y in range(line_y - 2, line_y + 3))
        assert darkest < 3 * 140


def test_events_are_those_after_since() -> None:
    b = Board.new(now=0)
    b.add_stroke(_square(0, 0, 10), 4, now=1)
    b.move(["s1"], 5, 5, now=2)
    b.set_pen(colour="red", now=3)
    snap = render.snapshot(b, since_seq=1)
    assert list(snap.events) == b.events_after(1)
