"""Hit-testing strokes by the ink of their drawn points."""

from __future__ import annotations

import math

from scigent.whiteboard.hit import HIT_PX, hit_test, hits_along, polyline_distance, segment_distance, segments_distance
from scigent.whiteboard.model import WIDTHS, Board


def _board(*strokes: list[tuple[float, float]]) -> Board:
    b = Board.new(now=0)
    for s in strokes:
        b.add_stroke(s, 4)
    return b


def test_segment_and_polyline_distance() -> None:
    assert segment_distance((5, 3), (0, 0), (10, 0)) == 3
    assert segment_distance((-3, 4), (0, 0), (10, 0)) == 5
    assert segment_distance((1, 1), (0, 0), (0, 0)) == math.sqrt(2)
    assert polyline_distance((12, 5), [(0, 0), (10, 0), (10, 10)]) == 2
    assert polyline_distance((3, 4), [(0, 0)]) == 5


def test_hit_within_tolerance_plus_half_width_and_miss_outside() -> None:
    b = _board([(0.0, 0.0), (100.0, 0.0)])
    reach = HIT_PX + WIDTHS["medium"] / 2
    assert HIT_PX == 3
    assert hit_test(b, (50, reach), HIT_PX) == "s1"
    assert hit_test(b, (50, reach + 0.1), HIT_PX) is None


def test_segments_distance_is_zero_when_crossing() -> None:
    assert segments_distance((0, -5), (0, 5), (-5, 0), (5, 0)) == 0
    assert segments_distance((0, 0), (10, 0), (5, 3), (5, 10)) == 3
    assert segments_distance((0, 0), (0, 0), (3, 4), (3, 4)) == 5


def test_hits_along_finds_every_stroke_a_long_segment_crosses() -> None:
    b = _board([(50.0, 0.0), (50.0, 100.0)], [(60.0, 0.0), (60.0, 100.0)], [(500.0, 0.0), (500.0, 100.0)])
    b.add_stroke([(10.0, 10.0)], 4)
    assert hits_along(b, (0, 50), (100, 50), HIT_PX) == ["s1", "s2"]
    assert hits_along(b, (10, 15), (10, 15), HIT_PX) == ["s4"]
    assert hits_along(b, (10, 20), (10, 20), HIT_PX) == []


def test_nearest_wins_and_topmost_wins_a_tie() -> None:
    b = _board([(0.0, 0.0), (100.0, 0.0)], [(0.0, 10.0), (100.0, 10.0)])
    assert hit_test(b, (50, 3), 6) == "s1"
    assert hit_test(b, (50, 6), 6) == "s2"
    assert hit_test(b, (50, 5), 6) == "s2"


def test_moved_strokes_are_hit_where_they_are_placed() -> None:
    b = _board([(0.0, 0.0), (100.0, 0.0)])
    b.move(["s1"], 0, 200)
    assert hit_test(b, (50, 0), 6) is None
    assert hit_test(b, (50, 200), 6) == "s1"


def test_dot_is_hit_near_its_point() -> None:
    b = _board([(10.0, 10.0)])
    assert hit_test(b, (14, 10), 3) == "s1"
    assert hit_test(b, (20, 10), 3) is None


def test_hits_measure_to_the_drawn_points_not_a_coarse_hull() -> None:
    b = Board.new(now=0)
    pts = [(float(x), 0.0012 * (x - 100) ** 2) for x in range(0, 201, 2)]
    stroke = b.add_stroke(pts, 16)
    assert stroke is not None
    far = max(pts, key=lambda q: polyline_distance(q, stroke.hull))
    assert polyline_distance(far, stroke.hull) > HIT_PX + WIDTHS["medium"]
    assert hit_test(b, far, HIT_PX) == stroke.id
    assert hits_along(b, (far[0] - 1, far[1]), (far[0] + 1, far[1]), HIT_PX) == [stroke.id]
