"""IterationBudget — bounded turn count + grace warning."""

from __future__ import annotations


class IterationBudget:
    """Track remaining LLM call iterations.

    The kernel decrements on every LLM round trip; exhaustion pauses the session
    (a park, resumable) rather than looping on.
    """

    def __init__(self, max_iterations: int) -> None:
        self._max = max_iterations
        self._remaining = max_iterations

    @property
    def remaining(self) -> int:
        return self._remaining

    @property
    def used(self) -> int:
        return self._max - self._remaining

    def consume(self, n: int = 1) -> int:
        self._remaining = max(0, self._remaining - n)
        return self._remaining

    def refund(self, n: int = 1) -> int:
        self._remaining = min(self._max, self._remaining + n)
        return self._remaining

    def reset(self) -> None:
        self._remaining = self._max
