"""Gate polarity after the research-brief removal (LEDGER_ONLY.md section 2).

Layer -1 (research-brief readiness) and the memo-governed brief substitution are gone. Removing a
deny source must not open an allow path: every surviving layer still denies what it denied before.
Also pins the delegation-brief seam (``build_child_tool_gate(brief_text=...)``), which is a different
concept from the removed research brief and must keep threading the child's task text to Layer 2.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from scigent.kernel import gates
from scigent.kernel.fs_policy import WritePolicy
from scigent.kernel.gates import ReviewedPlan, ToolGate, build_child_tool_gate


def _red_review(plan_text: str, tool_name: str = "") -> ReviewedPlan:
    return ReviewedPlan(
        verdict="red",
        issues=[{"text": "methodologically unsound", "severity": "blocking"}],
        suggested_revisions="",
        rationale="red",
        original_plan=plan_text,
    )


def _layer0_case(tmp_path: Path) -> tuple[ToolGate, str, dict[str, Any]]:
    root = tmp_path / "sandbox"
    root.mkdir()
    gate = ToolGate(
        consequential=set(),
        write_policy=WritePolicy(roots=(root.resolve(),), cwd=root.resolve()),
    )
    outside = (tmp_path / "elsewhere.txt").resolve()
    return gate, "Write", {"file_path": str(outside), "content": "x"}


def _layer1_case(tmp_path: Path) -> tuple[ToolGate, str, dict[str, Any]]:
    gate = ToolGate(consequential={"run_python"})
    return gate, "run_python", {"code": "run a single-cell wilcoxon on every gene"}


def _layer2_case(tmp_path: Path) -> tuple[ToolGate, str, dict[str, Any]]:
    gate = ToolGate(
        consequential=set(),
        expensive={"probe"},
        reviewer=_red_review,
        reviewer_enabled=True,
        user_request="compare the two arms",
        unattended=False,
    )
    return gate, "probe", {"x": 1}


@pytest.mark.parametrize(
    ("build", "layer"),
    [(_layer0_case, "layer0"), (_layer1_case, "layer1"), (_layer2_case, "layer2-attended-red")],
)
def test_surviving_layers_still_deny(tmp_path: Path, build: Any, layer: str) -> None:
    gate, tool, args = build(tmp_path)
    decision = gate.decide(tool, args)
    assert decision.allow is False, layer
    assert decision.message, layer


def test_no_brief_readiness_seam_survives() -> None:
    """Layer -1 and its publication seam are gone; the per-batch seam is the open-ask reset only."""
    assert not hasattr(ToolGate, "set_brief_readiness")
    assert not hasattr(gates, "MemoGovernedBrief")
    assert hasattr(ToolGate, "begin_dispatch_batch")
    import typing

    assert typing.get_args(typing.get_type_hints(gates.OpenAsk)["origin"]) == ("activity",)


class _ChildAgent:
    """Stands in for ``ScigentAgent.headless_tool_gate``: builds the child's gate from the turn fields."""

    def __init__(self, reviewer: Any) -> None:
        self.reviewer = reviewer
        self.calls: list[dict[str, Any]] = []

    def headless_tool_gate(self, *, user_request: str, user_message_id: int | None, unattended: bool) -> ToolGate:
        self.calls.append({"user_request": user_request, "user_message_id": user_message_id, "unattended": unattended})
        return ToolGate(
            consequential=set(),
            expensive={"probe"},
            reviewer=self.reviewer,
            reviewer_enabled=True,
            user_request=user_request,
            user_message_id=user_message_id,
            unattended=unattended,
        )


def test_child_gate_threads_the_delegation_brief_into_the_reviewer_packet() -> None:
    seen: list[str] = []

    def reviewer(plan_text: str, tool_name: str = "") -> ReviewedPlan:
        seen.append(plan_text)
        return ReviewedPlan(verdict="green", issues=[], suggested_revisions="", rationale="ok", original_plan=plan_text)

    agent = _ChildAgent(reviewer)
    brief = "Measure the dose response of trametinib in the KRAS-mutant lines and return the EC50s."
    gate = build_child_tool_gate(agent, brief_text=brief, brief_row_id=7)
    assert agent.calls == [{"user_request": brief, "user_message_id": 7, "unattended": True}]
    decision = gate.decide("probe", {"x": 1})
    assert decision.allow is True
    (packet,) = seen
    assert packet.startswith(f"USER REQUEST:\n{brief}")
    assert "WORKER IS ABOUT TO CALL:\nprobe" in packet
    # The removed research-brief packet sections never appear.
    assert "BOUND ANSWER CONTEXT" not in packet and "memo-governed" not in packet
