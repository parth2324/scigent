"""Linear-time simplification of a hand-drawn stroke into a few line segments."""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

Point = tuple[float, float]

FRAC = 0.08
CLOSE_FRAC = 0.2
CORNER_DEG = 65


@dataclass
class Simplified:
    """A simplified stroke: its polyline, closure, tolerance used, corners and the input points it covers."""

    vertices: list[Point]
    closed: bool
    tol_used: float
    corners: list[Point] = field(default_factory=list)
    kept: list[Point] = field(default_factory=list)


def _wrap(a: float) -> float:
    """The angle ``a`` wrapped into [-pi, pi)."""
    return (a + math.pi) % (2 * math.pi) - math.pi


def _bbox_diag(s: list[Point]) -> float:
    """The diagonal of the points' bounding box."""
    xs, ys = [p[0] for p in s], [p[1] for p in s]
    return math.hypot(max(xs) - min(xs), max(ys) - min(ys))


def _path_len(s: list[Point]) -> float:
    """The length of the polyline through the points."""
    return sum(math.dist(a, b) for a, b in zip(s, s[1:]))


def _close_stroke(s: list[Point], tol: float) -> tuple[list[Point], bool]:
    """The stroke with any short overshoot trimmed, and whether it closes into a loop."""
    n = len(s)
    if n < 5:
        return s, False
    diag, length = _bbox_diag(s), _path_len(s)
    ctol = max(tol, CLOSE_FRAC * diag)
    if diag < 4 or length < 2.2 * diag:
        return s, False
    k0 = int(n * 0.6)
    j = min(range(k0, n), key=lambda k: math.dist(s[k], s[0]))
    i = min(range(0, n - k0), key=lambda k: math.dist(s[k], s[j]))
    if math.dist(s[i], s[j]) > ctol or j - i < 4:
        return s, False
    dropped = _path_len(s[:i + 1]) + _path_len(s[j:])
    if dropped > max(ctol, 0.1 * length):
        return s, False
    return s[i:j + 1], True


def _corners(s: list[Point], t: float) -> list[int]:
    """Indices of sharp corners, one per run of high turning, in linear time."""
    n = len(s)
    if n < 5:
        return []
    cum = [0.0]
    for a, b in zip(s, s[1:]):
        cum.append(cum[-1] + math.dist(a, b))
    w = min(2 * t, 0.06 * cum[-1])
    if w < 1:
        return []
    turn = [0.0] * n
    lo = hi = 0
    for i in range(n):
        while cum[i] - cum[lo] > w:
            lo += 1
        while hi < n - 1 and cum[hi] - cum[i] < w:
            hi += 1
        if lo == i or hi == i or cum[i] - cum[lo] < w / 2 or cum[hi] - cum[i] < w / 2:
            continue
        a1 = math.atan2(s[i][1] - s[lo][1], s[i][0] - s[lo][0])
        a2 = math.atan2(s[hi][1] - s[i][1], s[hi][0] - s[i][0])
        turn[i] = abs(_wrap(a2 - a1))
    thr = math.radians(CORNER_DEG)
    out, i = [], 0
    while i < n:
        if turn[i] > thr:
            j = i
            while j + 1 < n and turn[j + 1] > thr:
                j += 1
            out.append(max(range(i, j + 1), key=lambda k: turn[k]))
            i = j + 1
        else:
            i += 1
    return [c for c in out if 0 < c < n - 1]


def _cone(piece: list[Point], t: float) -> list[Point]:
    """Cone simplification of one corner-free piece, constant work per point."""
    out = [piece[0]]
    ax, ay = piece[0]
    ref = None
    lo = hi = maxd = 0.0
    prev_ok, prev = False, None
    i = 1
    while i < len(piece):
        px, py = piece[i]
        d = math.hypot(px - ax, py - ay)
        if d <= t:
            i += 1
            continue
        th, half = math.atan2(py - ay, px - ax), math.asin(t / d)
        if ref is None:
            ref, lo, hi, maxd = th, -half, half, d
            prev_ok, prev = True, (px, py)
            i += 1
            continue
        r = _wrap(th - ref)
        ok_here = lo <= r <= hi and d >= maxd
        nlo, nhi = max(lo, r - half), min(hi, r + half)
        if nlo <= nhi:
            lo, hi, maxd = nlo, nhi, max(maxd, d)
            prev_ok, prev = ok_here, (px, py)
            i += 1
            continue
        if prev_ok:
            v = prev
        else:
            phi = ref + (lo + hi) / 2
            v = (ax + maxd * math.cos(phi), ay + maxd * math.sin(phi))
        out.append(v)
        ax, ay = v
        ref = None
    if ref is not None and not (prev_ok and prev == piece[-1]):
        phi = ref + (lo + hi) / 2
        out.append((ax + maxd * math.cos(phi), ay + maxd * math.sin(phi)))
    if out[-1] != piece[-1]:
        out.append(piece[-1])
    return out


def simplify(stroke: Sequence[Point], tol: float) -> Simplified:
    """Simplify one stroke to within ``tol`` units, or less for small strokes."""
    stroke = [(p[0], p[1]) for p in stroke]
    if len(stroke) < 2:
        return Simplified(list(stroke), False, tol, [], list(stroke))
    t = min(tol, max(1.0, FRAC * _bbox_diag(stroke)))
    s, closed = _close_stroke(stroke, tol)
    cs = _corners(s, t)
    cuts = [0] + cs + [len(s) - 1]
    out = [s[0]]
    for a, b in zip(cuts, cuts[1:]):
        if b > a:
            out += _cone(s[a:b + 1], t)[1:]
    if closed and out[-1] != out[0]:
        out.append(out[0])
    return Simplified(out, closed, t, [s[c] for c in cs], s)


def max_deviation(result: Simplified) -> float:
    """The largest distance from a kept input point to the simplified polyline."""
    def seg_dist(p: Point, a: Point, b: Point) -> float:
        vx, vy = b[0] - a[0], b[1] - a[1]
        L = vx * vx + vy * vy
        u = 0.0 if L == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / L))
        return math.hypot(p[0] - a[0] - u * vx, p[1] - a[1] - u * vy)
    v = result.vertices
    if len(v) < 2:
        return 0.0
    return max(min(seg_dist(p, a, b) for a, b in zip(v, v[1:])) for p in result.kept)
