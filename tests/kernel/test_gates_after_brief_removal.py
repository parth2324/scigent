"""Gate polarity after the research-brief removal (LEDGER_ONLY.md section 2).

Layer -1 (research-brief readiness) and the memo-governed brief substitution are gone. Removing a
deny source must not open an allow path: every surviving layer still denies what it denied before.
Also pins the delegation-brief seam (``ChildSpec.tool_gate(brief_text=...)``), which is a different
concept from the removed research brief and must keep threading the child's task text to Layer 2.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from scigent.kernel import gates
from scigent.kernel.gates import ReviewedPlan, ToolGate


def _red_review(plan_text: str, tool_name: str = "") -> ReviewedPlan:
    return ReviewedPlan(
        verdict="red",
        issues=[{"text": "methodologically unsound", "severity": "blocking"}],
        suggested_revisions="",
        rationale="red",
        original_plan=plan_text,
    )


def _layer1_case(tmp_path: Path) -> tuple[ToolGate, str, dict[str, Any]]:
    gate = ToolGate(consequential={"analyze"})
    return gate, "analyze", {"code": "run a single-cell wilcoxon on every gene"}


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
    [(_layer1_case, "layer1"), (_layer2_case, "layer2-attended-red")],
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


def test_child_gate_threads_the_delegation_brief_into_the_reviewer_packet(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from scigent.delegation.child_spec import ChildSpec

    seen: list[str] = []

    def reviewer(plan_text: str, *, router: Any, user_request: str, tool_name: str = "") -> ReviewedPlan:
        seen.append(plan_text)
        return ReviewedPlan(verdict="green", issues=[], suggested_revisions="", rationale="ok", original_plan=plan_text)

    monkeypatch.setattr(gates, "review_plan_with_llm", reviewer)
    config = SimpleNamespace(reviewer_enabled=True, max_revise_rounds=3)
    child = ChildSpec(
        config=config, state_db=None, session_id="child", parent_session_id="host", agent_id="delegated_worker",
        manifest=None, tools=[SimpleNamespace(name="probe", compute_class="remote")], brief_prefix="",
        access=None, user_id="local", project_id="default", user_id_int=1, worker_model_override=None,
    )  # fmt: skip
    child.router = object()
    brief = "Measure the dose response of trametinib in the KRAS-mutant lines and return the EC50s."
    gate = child.tool_gate(brief_text=brief, brief_row_id=7)
    decision = gate.decide("probe", {"x": 1})
    assert decision.allow is True
    (packet,) = seen
    assert packet.startswith(f"USER REQUEST:\n{brief}")
    assert "WORKER IS ABOUT TO CALL:\nprobe" in packet
    # The removed research-brief packet sections never appear.
    assert "BOUND ANSWER CONTEXT" not in packet and "memo-governed" not in packet
