"""Hit-testing strokes by the ink of their drawn points."""
from __future__ import annotations

import math
from collections.abc import Sequence

from scigent.whiteboard.model import WIDTHS, Board, Point

HIT_PX = 3.0
SIMPLIFY_PX = 4.0


def segment_distance(p: Point, a: Point, b: Point) -> float:
    """The distance from ``p`` to the segment ``a``-``b``."""
    vx, vy = b[0] - a[0], b[1] - a[1]
    length = vx * vx + vy * vy
    u = 0.0 if length == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / length))
    return math.hypot(p[0] - a[0] - u * vx, p[1] - a[1] - u * vy)


def _cross(o: Point, a: Point, b: Point) -> float:
    """The z component of the cross product of ``o``-``a`` and ``o``-``b``."""
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def segments_distance(a: Point, b: Point, c: Point, d: Point) -> float:
    """The distance between the segments ``a``-``b`` and ``c``-``d``, zero when they cross."""
    if _cross(c, d, a) * _cross(c, d, b) < 0 and _cross(a, b, c) * _cross(a, b, d) < 0:
        return 0.0
    ends = (segment_distance(a, c, d), segment_distance(b, c, d), segment_distance(c, a, b), segment_distance(d, a, b))
    return min(ends)


def polyline_distance(p: Point, poly: Sequence[Point]) -> float:
    """The distance from ``p`` to the polyline, or to its only vertex."""
    if len(poly) == 1:
        return math.dist(p, poly[0])
    return min(segment_distance(p, a, b) for a, b in zip(poly, poly[1:]))


def hit_test(board: Board, p: Point, tolerance: float) -> str | None:
    """The id of the nearest stroke within ``tolerance`` board units of ``p``, topmost on a tie."""
    best: str | None = None
    best_d = math.inf
    for stroke in board.strokes:
        pts = stroke.placed_points()
        if not pts:
            continue
        d = polyline_distance(p, pts)
        if d <= tolerance + WIDTHS[stroke.width] / 2 and d <= best_d:
            best, best_d = stroke.id, d
    return best


def hits_along(board: Board, a: Point, b: Point, tolerance: float) -> list[str]:
    """The ids of every stroke within ``tolerance`` board units of the segment ``a``-``b``, bottom first."""
    found: list[str] = []
    for stroke in board.strokes:
        pts = stroke.placed_points()
        if not pts:
            continue
        reach = tolerance + WIDTHS[stroke.width] / 2
        pairs = list(zip(pts, pts[1:])) or [(pts[0], pts[0])]
        if any(segments_distance(a, b, p, q) <= reach for p, q in pairs):
            found.append(stroke.id)
    return found
