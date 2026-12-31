"""The ported stroke simplifier keeps the research algorithm's behaviour."""

from __future__ import annotations

import importlib.util
import math
import random
import sys
from pathlib import Path

import pytest

from scigent.whiteboard.simplify import max_deviation, simplify

RESEARCH = Path(__file__).resolve().parents[2] / "research" / "whiteboard" / "stroke_simplify.py"


def _square() -> list[tuple[float, float]]:
    rng = random.Random(0)
    sq = [(x, 0) for x in range(0, 100, 3)] + [(100, y) for y in range(0, 100, 3)]
    sq += [(x, 100) for x in range(100, 0, -3)] + [(0, y) for y in range(100, -6, -3)]
    return [(x + rng.gauss(0, 0.8), y + rng.gauss(0, 0.8)) for x, y in sq]


def _circle() -> list[tuple[float, float]]:
    return [(50 + 40 * math.cos(a / 30), 50 + 40 * math.sin(a / 30)) for a in range(0, 190)]


@pytest.mark.parametrize("tol", [5, 10, 15])
@pytest.mark.parametrize("make", [_square, _circle])
def test_closed_shapes_come_out_closed_within_tolerance(make, tol: int) -> None:
    r = simplify(make(), tol)
    assert r.closed and r.vertices[0] == r.vertices[-1]
    assert max_deviation(r) <= r.tol_used + 1e-9
    assert len(r.vertices) < 20


def test_straight_line_gives_two_vertices() -> None:
    r = simplify([(float(x), 0.0) for x in range(50)], 4)
    assert r.vertices == [(0.0, 0.0), (49.0, 0.0)] and not r.closed


def test_one_point_stays_one_point() -> None:
    assert simplify([(3.0, 4.0)], 4).vertices == [(3.0, 4.0)]


@pytest.mark.skipif(not RESEARCH.is_file(), reason="the research simplifier is not in this checkout")
def test_vertices_match_the_research_module(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("research_stroke_simplify", RESEARCH)
    research = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, research)
    spec.loader.exec_module(research)
    rng = random.Random(7)
    for _ in range(50):
        x, y, heading = 0.0, 0.0, rng.uniform(0, 2 * math.pi)
        stroke = []
        for _ in range(rng.randint(2, 200)):
            heading += rng.gauss(0, 0.4)
            step = rng.uniform(0.5, 4.0)
            x, y = x + step * math.cos(heading), y + step * math.sin(heading)
            stroke.append((x, y))
        tol = rng.choice([2.0, 4.0, 8.0])
        ours, theirs = simplify(stroke, tol), research.simplify(stroke, tol)
        assert ours.vertices == theirs.vertices and ours.closed == theirs.closed
