"""Ledger v2 fixtures for the Qt widget tests: a closed unit, an open unit and a standalone question.

Built from the real ``contracts.Ledger`` / ``contracts.LedgerNode`` (LEDGER_V2_PLAN 9.1: ``verdict`` /
``verdict_reason`` on the node, ``graph_visible`` / ``unit_nodes`` / ``unit_tally`` on the ledger),
with ``verdict`` set directly as the projection would.
"""

from __future__ import annotations

from typing import Any

from scigent.platforms.qt.contracts import Ledger, LedgerNode

SID = "sess_units"
T0 = 1_766_400_000.0


def v2_node(
    nid: str,
    parent: str | None = None,
    kind: str = "note",
    status: str = "active",
    title: str | None = None,
    detail: str = "",
    *,
    source_kind: str = "envelope",
    source_ref: str | None = None,
    turn: int | None = 1,
    message: int | None = 10,
    t: float = 0.0,
    superseded_by: str | None = None,
    folded_into: str | None = None,
    verdict: str | None = None,
    verdict_reason: str = "",
) -> Any:
    return LedgerNode(
        node_id=nid,
        parent_id=parent,
        kind=kind,
        status=status,
        title=title or f"{kind} {nid}",
        detail=detail,
        source_kind=source_kind,
        source_ref=source_ref,
        session_id=SID,
        turn_id=turn,
        message_id=message,
        message_uuid=None,
        created_at=T0 + t,
        updated_at=T0 + t,
        superseded_by=superseded_by,
        folded_into=folded_into,
        verdict=verdict,
        verdict_reason=verdict_reason,
    )


def v2_ledger(nodes: tuple[Any, ...], revision: int = 1, session: str = SID) -> Any:
    return Ledger(
        session_id=session,
        revision=revision,
        nodes=nodes,
        total=len(nodes),
        active_total=sum(1 for n in nodes if n.status == "active"),
    )


# ids of the demo ledger
UNIT, C1, V1, V2, K1, K2, K3, R1, R2 = "u1", "c1", "cv1", "cv2", "k1", "k2", "k3", "r1", "r2"
VD1, VD2, VD3 = "vd1", "vd2", "vd3"
C2, V3, K4, UP, Q1, QS, TOOL = "c2", "cv3", "k4", "up1", "q1", "qs", "tool1"


def units_nodes() -> tuple[Any, ...]:
    """One closed unit (criteria v1 superseded by v2; met / unmet / pending criteria; two results),
    one open unit (contract, criteria, an update, an open question), a standalone question and a
    legacy tool node (hidden from the graph)."""
    return (
        v2_node(
            C1,
            None,
            "contract",
            "resolved",
            "Fit the lactate curve",
            "Fit the lactate curve\nUse logistic growth.",
            folded_into=UNIT,
            verdict="unmet",
        ),
        v2_node(V1, C1, "criteria", "superseded", "Acceptance criteria (v1)", superseded_by=V2, t=1),
        v2_node(V2, C1, "criteria", title="Acceptance criteria (v2)", t=2),
        v2_node(K1, V2, "criterion", title="A fit script exists", verdict="met", verdict_reason="fit.py exists", t=3),
        v2_node(K2, V2, "criterion", title="Tests pass", verdict="unmet", verdict_reason="no test ran", t=4),
        v2_node(K3, V2, "criterion", title="Plot saved", verdict=None, t=5),
        v2_node(R1, C1, "result", title="Wrote fit.py", detail="Wrote fit.py\n\nEvidence:\n- fit.py", t=6),
        v2_node(R2, C1, "result", title="Ran the fit", t=7),
        v2_node(
            VD1,
            K1,
            "verdict",
            title="met",
            detail="fit.py exists",
            source_kind="check",
            source_ref=f"verdict:{K1}:det",
            t=8,
        ),
        v2_node(
            VD2,
            K2,
            "verdict",
            title="unknown",
            detail="no evidence pointer",
            source_kind="check",
            source_ref=f"verdict:{K2}:det",
            t=9,
        ),
        v2_node(
            VD3,
            K2,
            "verdict",
            title="unmet",
            detail="no test ran",
            source_kind="check",
            source_ref=f"verdict:{K2}:llm",
            t=10,
        ),
        v2_node(
            UNIT,
            None,
            "unit",
            title="Fit the lactate curve",
            detail="Closed unit: 3 criteria, 2 results.",
            source_kind="fold",
            source_ref=f"unit:{C1}",
            verdict="unmet",
            t=11,
        ),
        v2_node(C2, None, "contract", title="Draft the PI summary", detail="Draft the PI summary", t=12),
        v2_node(V3, C2, "criteria", title="Acceptance criteria (v1)", t=13),
        v2_node(K4, V3, "criterion", title="One page", t=14),
        v2_node(UP, C2, "update", title="Outline drafted", t=15),
        v2_node(Q1, C2, "question", title="Which cohort first?", t=16),
        v2_node(QS, None, "question", title="Is the severe arm underpowered?", t=17),
        v2_node(TOOL, C2, "result", title="run_python succeeded", source_kind="tool", t=18),
    )
