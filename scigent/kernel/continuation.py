"""ContinuationPolicy — the kernel's explicit stop/continue decision (SOFT-1514 h5).

Replaces two hardcoded decisions in ``ScigentAgent._kernel``:
  * "stop on the first tool-less turn" -> :meth:`ContinuationPolicy.on_completion`
  * "hard-stop at budget zero"          -> :meth:`ContinuationPolicy.on_exhaustion`

Pure + side-effect-free so it is unit-testable without the kernel. The kernel acts on the
returned :class:`ContinuationDecision` (it owns the budget pause, a park; DECISIONS 2026-12-24
"No wrap-up"). The
``goal_eval`` hook is OFF by default (``None``) — wiring a real evaluator is a future change
on this seam, not a manifest/config flag (which would gate nothing until the eval exists).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum


class ContinuationAction(Enum):
    ACCEPT_COMPLETION = "accept_completion"
    CONTINUE = "continue"
    PAUSE = "pause"


@dataclass(frozen=True)
class ContinuationContext:
    """Read-only snapshot the policy decides on (minimal + forward-compatible)."""

    final_text: str = ""
    task_brief: str = ""
    turns_used: int = 0


@dataclass(frozen=True)
class ContinuationDecision:
    action: ContinuationAction
    exit_reason: str
    nudge: str | None = None


@dataclass(frozen=True)
class GoalVerdict:
    """What a future ``goal_eval`` returns (the seam's contract). Unused while ``goal_eval`` is None."""

    satisfied: bool
    missing: str = ""


class ContinuationPolicy:
    """One instance per ``_kernel`` run; tracks the goal-continue budget internally."""

    def __init__(
        self,
        *,
        goal_eval: Callable[[ContinuationContext], GoalVerdict] | None = None,
        max_goal_continues: int = 2,
    ) -> None:
        self._goal_eval = goal_eval
        self._max_goal_continues = max_goal_continues
        self._goal_continues = 0

    def on_completion(self, ctx: ContinuationContext) -> ContinuationDecision:
        """The worker emitted no tool calls. v1 (``goal_eval=None``) always accepts the stop."""
        if self._goal_eval is None:
            return ContinuationDecision(ContinuationAction.ACCEPT_COMPLETION, "completion")
        if self._goal_continues >= self._max_goal_continues:
            return ContinuationDecision(ContinuationAction.ACCEPT_COMPLETION, "completion_goal_uncertain")
        verdict = self._goal_eval(ctx)
        if verdict.satisfied:
            return ContinuationDecision(ContinuationAction.ACCEPT_COMPLETION, "completion")
        self._goal_continues += 1
        return ContinuationDecision(ContinuationAction.CONTINUE, "goal_continue", nudge=verdict.missing)

    def on_exhaustion(self, ctx: ContinuationContext) -> ContinuationDecision:
        """Budget hit zero mid-task: pause the session (a soft checkpoint, not a cutoff). No model call."""
        return ContinuationDecision(ContinuationAction.PAUSE, "budget_exhausted")
