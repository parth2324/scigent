"""Ledger v2 in the Qt core (LEDGER_V2_PLAN.md 9.1): the ``contracts.Ledger`` unit helpers and the
verdict projection of ``core.projections.ledger_from_view``. Pure: no Qt widgets, no model calls."""

from __future__ import annotations

from typing import Any

import pytest

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.core import projections

S = "sess_v2"
_TS = "2026-12-24T10:00:00+00:00"


def _sl() -> Any:
    from scigent.state import session_ledger as sl

    return sl


def _state_node(node_id: str, seq: int, kind: str, **kw: Any) -> Any:
    sl = _sl()
    return sl.LedgerNode(
        node_id=node_id,
        kind=kind,
        title=kw.pop("title", f"{kind} {seq}"),
        source_kind=kw.pop("source_kind", "envelope"),
        anchor=sl.LedgerAnchor(session_id=S, turn_id=1, message_id=100 + seq),
        created_at=_TS,
        updated_at=_TS,
        seq=seq,
        **kw,
    )


def _unit_view() -> Any:
    """A closed unit (criteria v1 superseded by v2: met / unmet / pending) and an open unit."""
    n = _state_node
    nodes = (
        n("c000000001", 1, "contract", title="Fit the model", status="resolved", folded_into="c000000099"),
        n("c000000002", 2, "criteria", parent_id="c000000001", status="superseded", superseded_by="c000000004"),
        n("c000000003", 3, "criterion", parent_id="c000000002", status="superseded", superseded_by="c000000004"),
        n("c000000004", 4, "criteria", parent_id="c000000001"),
        n("c000000005", 5, "criterion", parent_id="c000000004", title="converges"),
        n("c000000006", 6, "criterion", parent_id="c000000004", title="CI per arm"),
        n("c000000007", 7, "criterion", parent_id="c000000004", title="plot saved"),
        n("c000000008", 8, "result", parent_id="c000000001", detail="fit\n\nEvidence:\n- fit.py"),
        n("c000000009", 9, "verdict", parent_id="c000000005", title="unmet", source_kind="check", detail="early"),
        n("c00000000a", 10, "verdict", parent_id="c000000005", title="met", source_kind="check", detail="fit.py ran"),
        n("c00000000b", 11, "verdict", parent_id="c000000006", title="unmet", source_kind="check", detail="no CI"),
        n("c000000099", 12, "unit", title="Fit the model", source_kind="fold", source_ref="unit:c000000001"),
        n("c000000010", 13, "contract", title="Power analysis"),
        n("c000000011", 14, "criteria", parent_id="c000000010"),
        n("c000000012", 15, "criterion", parent_id="c000000011"),
        n("c000000013", 16, "question", parent_id="c000000010"),
        n("c000000014", 17, "artifact", detail="figures/x.png", source_kind="file"),  # root artifact
        n("c000000015", 18, "result", source_kind="tool"),  # legacy tool node
    )
    return _sl().SessionLedgerView(session_id=S, revision=9, nodes=nodes, total=len(nodes))


# ------------------------------------------------------------------------------ verdict projection
def test_projection_fills_verdicts_through_the_state_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The projection only WIRES the state helpers: criterion -> ``criterion_verdict`` + the latest
    verdict node's detail; contract / unit -> ``aggregate_verdict(unit_tally(...))``; others None.
    Stub helpers pin the wiring independently of the real rules."""
    sl = _sl()
    calls: list[tuple[str, Any]] = []

    def latest_verdicts(nodes: Any) -> dict[str, Any]:
        calls.append(("latest", len(tuple(nodes))))
        return {"c000000005": {"detail": "fit.py ran"}}

    def criterion_verdict(criterion_id: str, latest: Any) -> str:
        return "met" if criterion_id in latest else "pending"

    def unit_tally(nodes: Any, unit_or_contract_id: str) -> tuple[int, int, int, int]:
        calls.append(("tally", unit_or_contract_id))
        return (1, 0, 0, 0) if unit_or_contract_id == "c000000099" else (0, 0, 0, 1)

    def aggregate_verdict(tally: tuple[int, int, int, int]) -> str:
        return "met" if tally[0] and not any(tally[1:]) else "pending"

    for name, fn in (
        ("latest_verdicts", latest_verdicts),
        ("criterion_verdict", criterion_verdict),
        ("unit_tally", unit_tally),
        ("aggregate_verdict", aggregate_verdict),
    ):
        monkeypatch.setattr(sl, name, fn, raising=False)

    ledger = projections.ledger_from_view(S, _unit_view())
    by = {n.node_id: n for n in ledger.nodes}
    assert (by["c000000005"].verdict, by["c000000005"].verdict_reason) == ("met", "fit.py ran")
    assert (by["c000000006"].verdict, by["c000000006"].verdict_reason) == ("pending", "")
    assert by["c000000099"].verdict == "met" and by["c000000010"].verdict == "pending"
    assert by["c000000001"].verdict == "pending"  # the contract's own tally (stubbed)
    assert all(by[i].verdict is None for i in ("c000000004", "c000000008", "c000000009", "c000000013"))
    assert calls[0] == ("latest", len(by))  # one pass over the whole view
    assert {cid for kind, cid in calls if kind == "tally"} == {"c000000001", "c000000099", "c000000010"}


def test_projection_without_unit_kinds_never_touches_the_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    sl = _sl()

    def boom(*_a: Any) -> Any:
        raise AssertionError("verdict helpers must not run for a legacy-only view")

    monkeypatch.setattr(sl, "latest_verdicts", boom, raising=False)
    view = sl.SessionLedgerView(session_id=S, nodes=(_state_node("d000000001", 1, "goal", source_kind="user"),))
    (goal,) = projections.ledger_from_view(S, view).nodes
    assert goal.verdict is None and goal.verdict_reason == ""


def test_a_failing_helper_leaves_verdicts_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_nodes: Any) -> Any:
        raise ValueError("malformed")

    monkeypatch.setattr(_sl(), "latest_verdicts", broken, raising=False)
    for name in ("criterion_verdict", "unit_tally", "aggregate_verdict"):
        monkeypatch.setattr(_sl(), name, lambda *_a: "met", raising=False)
    ledger = projections.ledger_from_view(S, _unit_view())
    assert all(n.verdict is None for n in ledger.nodes)


def test_projection_with_the_real_state_helpers() -> None:
    sl = _sl()
    view = _unit_view()
    ledger = projections.ledger_from_view(S, view)
    by = {n.node_id: n for n in ledger.nodes}
    # the newest verdict by seq wins; its detail is the reason
    assert (by["c000000005"].verdict, by["c000000005"].verdict_reason) == ("met", "fit.py ran")
    assert (by["c000000006"].verdict, by["c000000006"].verdict_reason) == ("unmet", "no CI")
    assert (by["c000000007"].verdict, by["c000000007"].verdict_reason) == ("pending", "")
    expected = sl.aggregate_verdict(sl.unit_tally(view.nodes, "c000000099"))
    assert by["c000000099"].verdict == expected == "unmet"
    assert by["c000000010"].verdict == "pending"
    # the Qt tally counts the projected verdicts and agrees with the state tally
    assert ledger.unit_tally("c000000099") == tuple(sl.unit_tally(view.nodes, "c000000099")) == (1, 1, 0, 1)
    assert all(n.verdict in c.LEDGER_VERDICT_STATES for n in ledger.nodes if n.verdict is not None)


def test_graph_visible_mirrors_the_state_predicate() -> None:
    sl = _sl()
    view = _unit_view()
    extra = (
        _state_node("e000000001", 30, "group", source_kind="fold", source_ref="fold:leaf:c000000010"),
        _state_node("e000000002", 31, "group", source_kind="fold", source_ref="fold:era:c000000010"),
        _state_node("e000000003", 32, "artifact", parent_id="c000000010", source_kind="file"),
        _state_node("e000000004", 33, "result", source_kind="delegation"),
        _state_node("e000000005", 34, "goal", source_kind="user"),
    )
    nodes = (*view.nodes, *extra)
    by_id = {n.node_id: n for n in nodes}
    ledger = projections.ledger_from_view(S, sl.SessionLedgerView(session_id=S, nodes=nodes))
    for node in ledger.nodes:
        assert ledger.graph_visible(node) == sl.ledger_graph_visible(by_id[node.node_id], by_id), node.node_id


# ------------------------------------------------------------------------------ contracts.Ledger helpers
def _qt_ledger() -> c.Ledger:
    """The same unit shapes as Qt nodes with verdicts set directly (FakeCore style)."""

    def node(node_id: str, kind: str, parent: str | None = None, **kw: Any) -> c.LedgerNode:
        return c.LedgerNode(
            node_id=node_id,
            parent_id=parent,
            kind=kind,
            status=kw.pop("status", "active"),
            title=kw.pop("title", node_id),
            detail=kw.pop("detail", ""),
            source_kind=kw.pop("source_kind", "envelope"),
            source_ref=kw.pop("source_ref", None),
            session_id=S,
            turn_id=1,
            message_id=1,
            message_uuid=None,
            created_at=0.0,
            updated_at=0.0,
            **kw,
        )

    nodes = (
        node("q", "question", title="standalone"),
        node("k1", "contract", status="resolved", folded_into="u1", verdict="unmet"),
        node("v1", "criteria", "k1", status="superseded", superseded_by="v2"),
        node("x0", "criterion", "v1", status="superseded", superseded_by="v2", verdict="unknown"),
        node("v2", "criteria", "k1"),
        node("x1", "criterion", "v2", verdict="met", verdict_reason="ran"),
        node("x2", "criterion", "v2", verdict="unmet"),
        node("x3", "criterion", "v2", verdict="unknown"),
        node("x4", "criterion", "v2"),  # None counts as pending
        node("vd", "verdict", "x1", source_kind="check", title="met"),
        node("r1", "result", "k1"),
        node("t1", "result", "k1", source_kind="tool"),  # legacy machine node: hidden
        node("u1", "unit", source_kind="fold", source_ref="unit:k1", verdict="unmet"),
        node("k2", "contract", verdict="pending"),
        node("w1", "criteria", "k2"),
        node("y1", "criterion", "w1", verdict="pending"),
        node("a1", "artifact", detail="figures/a.png", source_kind="file"),  # root artifact: hidden
        node("a2", "artifact", "k2", detail="figures/b.png", source_kind="file"),
    )
    return c.Ledger(session_id=S, revision=3, nodes=nodes, total=len(nodes))


def test_top_level_drops_hidden_nodes_and_collapses_units() -> None:
    ledger = _qt_ledger()
    ids = [n.node_id for n in ledger.top_level()]
    # the unit stands in for its whole contract subtree, at the contract's seq
    assert ids == ["q", "u1", "k2", "w1", "y1", "a2"]
    with_superseded = [n.node_id for n in ledger.top_level(include_superseded=True)]
    assert with_superseded == ids  # superseded nodes live inside the unit
    assert ledger.is_collapsed(ledger.node("u1")) and not ledger.is_collapsed(ledger.node("k2"))
    assert all(ledger.is_collapsed(c.LedgerNode(**{**_kw(ledger.node("q")), "kind": k})) for k in ("group", "unit"))


def _kw(node: c.LedgerNode) -> dict[str, Any]:
    return {f: getattr(node, f) for f in c.LedgerNode.__slots__}


def test_graph_visible_rules() -> None:
    ledger = _qt_ledger()
    hidden = {n.node_id for n in ledger.nodes if not ledger.graph_visible(n)}
    assert hidden == {"vd", "t1", "a1"}
    leaf = c.LedgerNode(**{**_kw(ledger.node("q")), "kind": "group", "source_ref": "fold:leaf:q"})
    era = c.LedgerNode(**{**_kw(ledger.node("q")), "kind": "group", "source_ref": "fold:era:q"})
    deleg = c.LedgerNode(**{**_kw(ledger.node("r1")), "source_kind": "delegation"})
    assert not ledger.graph_visible(leaf) and ledger.graph_visible(era) and not ledger.graph_visible(deleg)


def test_unit_contract_nodes_and_tally() -> None:
    ledger = _qt_ledger()
    assert ledger.unit_contract("u1") == ledger.node("k1")
    assert ledger.unit_contract("k2") == ledger.node("k2")  # an open unit by its contract id
    assert ledger.unit_contract("q") is None and ledger.unit_contract("nope") is None

    nodes = ledger.unit_nodes("u1")
    # contract + visible descendants, seq order, superseded included; verdict / tool nodes left out
    assert [n.node_id for n in nodes] == ["k1", "v1", "x0", "v2", "x1", "x2", "x3", "x4", "r1"]
    assert all(n.folded_into is None for n in nodes)
    assert nodes[0] == ledger.node("k1").__class__(**{**_kw(ledger.node("k1")), "folded_into": None})
    # laid out as an ordinary tree: the only root is the contract
    assert [n.node_id for n in nodes if n.parent_id is None] == ["k1"]
    assert c.Ledger(session_id=S, revision=1, nodes=nodes).top_level()[0].node_id == "k1"

    assert ledger.unit_tally("u1") == (1, 1, 1, 1)  # superseded x0 not counted
    assert ledger.unit_tally("k2") == (0, 0, 0, 1)
    assert ledger.unit_nodes("q") == () and ledger.unit_tally("q") == (0, 0, 0, 0)


def test_contract_vocabulary_shapes() -> None:
    assert set(c.COLLAPSED_LEDGER_KINDS) <= set(c.LEDGER_NODE_KINDS)
    assert set(c.LEDGER_GRAPH_HIDDEN_KINDS) <= set(c.LEDGER_NODE_KINDS)
    assert set(c.LEDGER_GRAPH_HIDDEN_SOURCES) <= set(c.LEDGER_SOURCE_KINDS)
    assert c.LEDGER_VERDICT_STATES == (*c.LEDGER_VERDICTS, "pending")
    assert not set(c.AUTHORED_LEDGER_NODE_KINDS) & {"group", "unit", "contract", "criterion", "verdict"}
    blank = c.LedgerNode("n", None, "note", "active", "t", "", "user", None, S, None, None, None, 0.0, 0.0)
    assert blank.verdict is None and blank.verdict_reason == ""
