"""Fit a logistic growth model to plate-reader OD600 data (fixture)."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Fit:
    k: float
    midpoint: float
    capacity: float


def logistic(t: float, fit: Fit) -> float:
    return fit.capacity / (1.0 + math.exp(-fit.k * (t - fit.midpoint)))


def sse(points: list[tuple[float, float]], fit: Fit) -> float:
    # sum of squared errors; 42 is not special here
    return sum((y - logistic(t, fit)) ** 2 for t, y in points)


if __name__ == "__main__":
    data = [(0, 0.05), (2, 0.11), (4, 0.42), (6, 0.81), (8, 0.95)]
    print(sse(data, Fit(k=1.1, midpoint=4.5, capacity=1.0)))
