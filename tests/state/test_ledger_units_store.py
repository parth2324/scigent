"""Ledger v2 contract units: the store API (``StateDB.apply_ledger_unit_plan`` and friends) and the
pure helpers in ``scigent.state.session_ledger`` (docs/plans/LEDGER_V2_PLAN.md s3.3-3.9, s7).

No model calls and no Postgres: the store runs on the sqlite StateDB harness (``ledger_support.py``),
with real CHECKs, FKs and the partial unique index.
"""

from __future__ import annotations

import itertools

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.state.db import StateDB
from scigent.state.session_ledger import (
    AUTHORED_LEDGER_NODE_KINDS,
    COLLAPSED_LEDGER_KINDS,
    LEDGER_NODE_KINDS,
    LEDGER_SOURCE_KINDS,
    LEDGER_VERDICT_STATES,
    LEDGER_VERDICTS,
    MAX_LEDGER_DETAIL_CHARS,
    LedgerAnchor,
    LedgerAttachDraft,
    LedgerContractDraft,
    LedgerCriteriaDraft,
    LedgerError,
    LedgerNode,
    LedgerNodeCreate,
    LedgerUnitPlan,
    LedgerVerdictCreate,
    SessionLedgerView,
    aggregate_verdict,
    compose_evidence_detail,
    criterion_verdict,
    fold_members,
    latest_verdicts,
    ledger_evidence,
    ledger_graph_visible,
    plan_ledger_folds,
    regroup_title_detail,
    render_ledger,
    split_evidence_detail,
    top_level_nodes,
    unit_tally,
)

SID = "s1"


@pytest.fixture
def db() -> StateDB:
    state = make_sqlite_state_db()
    add_session(state, SID)
    return state


def _open(db: StateDB, base: str, title: str = "Build the parser", criteria=("parses a", "parses b"), **kw):
    plan = LedgerUnitPlan(
        base_ref=base,
        anchor_turn_id=kw.pop("turn", 1),
        anchor_message_id=kw.pop("message", 1),
        open_contract=LedgerContractDraft(title=title, detail=f"{title}\nfull ask", criteria=tuple(criteria)),
        **kw,
    )
    return db.apply_ledger_unit_plan(SID, plan)


def _attach(db: StateDB, base: str, contract_id: str | None, kind: str = "result", msg: str = "done", info=()):
    plan = LedgerUnitPlan(
        base_ref=base,
        anchor_turn_id=2,
        anchor_message_id=2,
        attach=LedgerAttachDraft(
            kind=kind,  # type: ignore[arg-type]
            title=msg,
            detail=compose_evidence_detail(msg, info),
            parent_contract_id=contract_id,
        ),
    )
    return db.apply_ledger_unit_plan(SID, plan)


def _nodes(db: StateDB) -> tuple[LedgerNode, ...]:
    return db.get_ledger_view(SID).nodes


def _by_kind(db: StateDB, kind: str) -> list[LedgerNode]:
    return [n for n in _nodes(db) if n.kind == kind]


# ---- vocabularies -------------------------------------------------------------------------------


def test_vocabularies_match_section_3_2() -> None:
    assert LEDGER_NODE_KINDS == (
        "goal",
        "question",
        "decision",
        "fact",
        "result",
        "artifact",
        "note",
        "group",
        "contract",
        "criteria",
        "criterion",
        "sub_result",
        "update",
        "issue",
        "verdict",
        "unit",
    )
    assert LEDGER_SOURCE_KINDS == ("turn", "tool", "delegation", "user", "file", "fold", "envelope", "check")
    assert AUTHORED_LEDGER_NODE_KINDS == ("goal", "question", "decision", "fact", "result", "artifact", "note")
    assert COLLAPSED_LEDGER_KINDS == ("group", "unit")
    assert LEDGER_VERDICTS == ("met", "unmet", "unknown")
    assert LEDGER_VERDICT_STATES == ("met", "unmet", "unknown", "pending")


# ---- evidence detail ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("msg", "evidence"),
    [
        ("All tests pass.", ("tests/test_a.py::test_x", "src/a.py")),
        ("multi\nline\n\nmessage", ("a/b.py::f#2",)),
        ("no evidence", ()),
        ("", ("only/pointer.py",)),
    ],
)
def test_evidence_detail_round_trips(msg: str, evidence: tuple[str, ...]) -> None:
    detail = compose_evidence_detail(msg, evidence)
    assert ledger_evidence(detail) == evidence
    assert split_evidence_detail(detail) == (msg, evidence)
    if evidence and msg:
        assert detail == msg + "\n\nEvidence:\n" + "\n".join(f"- {p}" for p in evidence)


def test_evidence_detail_clips_the_message_never_the_evidence() -> None:
    ptrs = tuple(f"src/module_{i}.py" for i in range(20))
    detail = compose_evidence_detail("x" * (MAX_LEDGER_DETAIL_CHARS * 2), ptrs)
    assert len(detail) <= MAX_LEDGER_DETAIL_CHARS
    assert ledger_evidence(detail) == ptrs
    assert split_evidence_detail(detail)[0].endswith("…")


def test_evidence_pointers_are_flattened_and_blank_ones_dropped() -> None:
    detail = compose_evidence_detail("m", ("a\nb.py", "  ", "c.py"))
    assert ledger_evidence(detail) == ("a b.py", "c.py")
    assert ledger_evidence("plain text, no block") == ()


# ---- visibility + verdict helpers ---------------------------------------------------------------

_ids = (f"{i:010x}" for i in itertools.count(1))


def _n(kind: str, *, parent: LedgerNode | None = None, source_kind: str = "envelope", **kw) -> LedgerNode:
    nid = next(_ids)
    return LedgerNode(
        node_id=nid,
        parent_id=parent.node_id if parent else None,
        kind=kind,  # type: ignore[arg-type]
        title=kw.pop("title", kind),
        source_kind=source_kind,  # type: ignore[arg-type]
        anchor=LedgerAnchor(session_id=SID, turn_id=1, message_id=1),
        created_at="2026-12-24T00:00:00+00:00",
        updated_at="2026-12-24T00:00:00+00:00",
        seq=int(nid, 16),
        **kw,
    )


def test_graph_visibility_predicate() -> None:
    contract = _n("contract")
    assert ledger_graph_visible(contract, {})
    assert not ledger_graph_visible(_n("result", source_kind="tool"), {})
    assert not ledger_graph_visible(_n("result", source_kind="delegation"), {})
    assert not ledger_graph_visible(_n("verdict", source_kind="check"), {})
    assert not ledger_graph_visible(_n("artifact", source_kind="file"), {})
    assert ledger_graph_visible(_n("artifact", parent=contract, source_kind="file"), {})
    assert not ledger_graph_visible(_n("group", source_kind="fold", source_ref="fold:leaf:0000000001"), {})
    assert ledger_graph_visible(_n("group", source_kind="fold", source_ref="fold:era:0000000001"), {})
    assert ledger_graph_visible(_n("goal", source_kind="turn"), {})  # legacy goals stay as history


def _unit_fixture() -> tuple[list[LedgerNode], LedgerNode, list[LedgerNode]]:
    contract = _n("contract", status="resolved")
    version = _n("criteria", parent=contract)
    crits = [_n("criterion", parent=version, title=f"c{i}") for i in range(4)]
    unit = _n("unit", source_kind="fold", source_ref=f"unit:{contract.node_id}")
    contract = contract.model_copy(update={"folded_into": unit.node_id})
    verdicts = [
        _n("verdict", parent=crits[0], source_kind="check", title="unmet", source_ref="verdict:x:det"),
        _n("verdict", parent=crits[0], source_kind="check", title="met", source_ref="verdict:x:llm"),  # newer wins
        _n("verdict", parent=crits[1], source_kind="check", title="unmet"),
        _n("verdict", parent=crits[2], source_kind="check", title="unknown"),
    ]
    return [contract, version, *crits, unit, *verdicts], unit, crits


def test_latest_verdict_tally_and_aggregate() -> None:
    nodes, unit, crits = _unit_fixture()
    latest = latest_verdicts(nodes)
    assert [criterion_verdict(c.node_id, latest) for c in crits] == ["met", "unmet", "unknown", "pending"]
    assert unit_tally(nodes, unit.node_id) == (1, 1, 1, 1)
    contract = next(n for n in nodes if n.kind == "contract")
    assert unit_tally(nodes, contract.node_id) == (1, 1, 1, 1)
    assert unit_tally(nodes, "ffffffffff") == (0, 0, 0, 0)
    assert aggregate_verdict((1, 1, 1, 1)) == "unmet"
    assert aggregate_verdict((1, 0, 1, 1)) == "pending"
    assert aggregate_verdict((3, 0, 0, 0)) == "met"
    assert aggregate_verdict((2, 0, 1, 0)) == "unknown"
    assert aggregate_verdict((0, 0, 0, 0)) == "unknown"


# ---- render (section 7) -------------------------------------------------------------------------


def _view(nodes: list[LedgerNode]) -> SessionLedgerView:
    return SessionLedgerView(session_id=SID, revision=9, nodes=tuple(nodes), total=len(nodes), active_total=0)


def test_render_unit_one_liner_with_tally_and_hidden_verdicts() -> None:
    nodes, unit, crits = _unit_fixture()
    tool = _n("result", source_kind="tool", title="run_python succeeded")
    out = render_ledger(_view([*nodes, tool]), char_budget=4000)
    assert f"- [unit {unit.node_id}] unit (criteria: 1 met, 1 unmet, 2 open)" in out
    assert "folded)" not in out
    assert "[verdict " not in out and tool.node_id not in out
    assert all(c.node_id not in out for c in crits)  # collapsed


def test_get_on_a_unit_expands_with_verdict_suffixes() -> None:
    nodes, unit, crits = _unit_fixture()
    out = render_ledger(_view(nodes), char_budget=4000, root_node_id=unit.node_id)
    assert out.startswith(f'<ledger-ref session="{SID}" node="{unit.node_id}"')
    assert f"[criterion {crits[0].node_id}] c0 (met)" in out
    assert f"[criterion {crits[1].node_id}] c1 (unmet)" in out
    assert f"[criterion {crits[2].node_id}] c2 (unknown)" in out
    assert out.count(f"[criterion {crits[3].node_id}] c3\n") == 1  # pending: no suffix
    assert "[verdict " not in out


def test_fold_planner_never_folds_or_retitles_units() -> None:
    nodes, unit, _crits = _unit_fixture()
    goals = [_n("goal", source_kind="turn", title=f"ask {i}", status="resolved") for i in range(30)]
    contract = _n("contract", title="open contract")
    plan = plan_ledger_folds([*nodes, contract, *goals])
    folded = {m for g in plan.groups for m in g.add_members}
    assert unit.node_id not in folded and contract.node_id not in folded
    assert not any(g.source_ref.startswith("unit:") for g in plan.groups)
    assert regroup_title_detail(unit, [nodes[0]], {n.node_id: n for n in nodes}) is None
    assert unit in top_level_nodes(nodes)
    assert [m.kind for m in fold_members(nodes, unit.node_id)] == ["contract"]


# ---- the store ----------------------------------------------------------------------------------


def test_open_writes_contract_criteria_version_and_criteria(db: StateDB) -> None:
    applied = _open(db, "m1:0")
    assert applied.opened_contract_id and applied.closed_unit_id is None and applied.written == 4
    state = db.get_ledger_unit_state(SID)
    assert state.open_contract is not None and state.open_contract.node_id == applied.opened_contract_id
    assert state.open_contract.title == "Build the parser" and state.open_contract.source_ref == "env:m1:0:contract"
    assert state.criteria_version is not None and state.criteria_version.title == "Acceptance criteria (v1)"
    assert state.criteria_version.detail == "parses a\nparses b"
    assert [c.title for c in state.criteria] == ["parses a", "parses b"]
    assert [c.source_ref for c in state.criteria] == ["env:m1:0:criterion:0", "env:m1:0:criterion:1"]
    assert state.criteria_version_number == 1 and state.result_count == 0
    assert db.get_ledger_revision(SID) == 1  # bumped once for four nodes


def test_reapply_is_idempotent_and_does_not_bump(db: StateDB) -> None:
    first = _open(db, "m1:0")
    again = _open(db, "m1:0")
    assert again.written == 0 and again.opened_contract_id == first.opened_contract_id
    assert db.get_ledger_revision(SID) == 1 and len(_nodes(db)) == 4


def test_refine_supersedes_version_and_children_append_only(db: StateDB) -> None:
    cid = _open(db, "m1:0").opened_contract_id
    assert cid is not None
    old = db.get_ledger_unit_state(SID)
    plan = LedgerUnitPlan(
        base_ref="m2:0",
        anchor_turn_id=2,
        anchor_message_id=2,
        refine=LedgerCriteriaDraft(contract_id=cid, criteria=("parses a", "parses c", "  "), version=2),
    )
    applied = db.apply_ledger_unit_plan(SID, plan)
    assert applied.written == 4  # version + 2 criteria + one supersede update
    state = db.get_ledger_unit_state(SID)
    assert state.criteria_version is not None and state.criteria_version.title == "Acceptance criteria (v2)"
    assert state.criteria_version_number == 2 and [c.title for c in state.criteria] == ["parses a", "parses c"]
    by_id = {n.node_id: n for n in _nodes(db)}
    for stale in (old.criteria_version, *old.criteria):
        assert stale is not None
        row = by_id[stale.node_id]
        assert row.status == "superseded" and row.superseded_by == state.criteria_version.node_id
        assert row.title == stale.title and row.detail == stale.detail  # never edited in place
    assert db.apply_ledger_unit_plan(SID, plan).written == 0
    assert db.get_ledger_revision(SID) == 2


def test_attach_result_and_switch_over_closes_the_unit(db: StateDB) -> None:
    cid = _open(db, "m1:0").opened_contract_id
    _attach(db, "m2:0", cid, "sub_result", "half done")
    assert db.get_ledger_unit_state(SID).result_count == 0  # sub_result is partial
    _attach(db, "m3:0", cid, "result", "All done.", ("src/a.py",))
    state = db.get_ledger_unit_state(SID)
    assert state.result_count == 1
    (result,) = _by_kind(db, "result")
    assert result.parent_id == cid and result.source_ref == "env:m3:0:result"
    assert ledger_evidence(result.detail) == ("src/a.py",)

    plan = LedgerUnitPlan(
        base_ref="m4:0",
        anchor_turn_id=4,
        anchor_message_id=4,
        close_contract_id=cid,
        open_contract=LedgerContractDraft(title="Next ask", detail="Next ask", criteria=("x",)),
    )
    applied = db.apply_ledger_unit_plan(SID, plan)
    assert applied.closed_unit_id and applied.opened_contract_id and applied.opened_contract_id != cid
    nodes = {n.node_id: n for n in _nodes(db)}
    unit = nodes[applied.closed_unit_id]
    contract = nodes[cid]
    assert unit.kind == "unit" and unit.source_kind == "fold" and unit.source_ref == f"unit:{cid}"
    assert unit.title == "Build the parser" and unit.detail == "Closed unit: 2 criteria, 1 results."
    # The unit is anchored at its switch-over (message 4), so a fork cut before it keeps the unit open.
    assert unit.parent_id is None and (unit.anchor.turn_id, unit.anchor.message_id) == (4, 4)
    assert contract.status == "resolved" and contract.folded_into == unit.node_id
    state = db.get_ledger_unit_state(SID)
    assert state.open_contract is not None and state.open_contract.node_id == applied.opened_contract_id
    assert state.result_count == 0
    # idempotent re-apply returns the existing ids and writes nothing
    rev = db.get_ledger_revision(SID)
    again = db.apply_ledger_unit_plan(SID, plan)
    assert (again.closed_unit_id, again.opened_contract_id, again.written) == (
        applied.closed_unit_id,
        applied.opened_contract_id,
        0,
    )
    assert db.get_ledger_revision(SID) == rev
    # pre-context: the closed unit is a one-liner; the open contract (the focus root) wins the budget
    view = db.get_ledger_view(SID)
    out = render_ledger(view, char_budget=4000)
    unit_line = f"- [unit {unit.node_id}] Build the parser (criteria: 0 met, 0 unmet, 2 open)"
    assert unit_line in out and "[result " not in out  # the unit's members stay collapsed
    tight = render_ledger(view, char_budget=len(out) - len(unit_line) + 10)
    assert unit.node_id not in tight and f"[contract {applied.opened_contract_id}]" in tight


def test_questions_standalone_and_resolution(db: StateDB) -> None:
    _attach(db, "t5:0", None, "question", "Which cohort?")
    (q,) = _by_kind(db, "question")
    assert q.parent_id is None and q.source_ref == "env:t5:0:question"
    assert db.get_ledger_unit_state(SID).open_question_ids == (q.node_id,)
    applied = db.apply_ledger_unit_plan(
        SID, LedgerUnitPlan(base_ref="m6:0", resolve_question_ids=(q.node_id, "ffffffffff"))
    )
    assert applied.written == 1
    assert db.get_ledger_unit_state(SID).open_question_ids == ()
    assert (
        db.apply_ledger_unit_plan(SID, LedgerUnitPlan(base_ref="m6:0", resolve_question_ids=(q.node_id,))).written == 0
    )


def test_bad_ids_raise_and_roll_back(db: StateDB) -> None:
    with pytest.raises(LedgerError) as err:
        _attach(db, "m1:0", None, "result")
    assert err.value.code == "invalid_request"
    with pytest.raises(LedgerError) as err:
        _attach(db, "m1:0", "ffffffffff", "result")
    assert err.value.code == "unknown_parent"
    with pytest.raises(LedgerError) as err:
        db.apply_ledger_unit_plan(
            SID,
            LedgerUnitPlan(
                base_ref="m2:0",
                open_contract=LedgerContractDraft(title="t", criteria=()),
                close_contract_id="ffffffffff",
            ),
        )
    assert err.value.code == "unknown_node"
    assert _nodes(db) == () and db.get_ledger_revision(SID) == 0
    with pytest.raises(KeyError):
        db.get_ledger_unit_state("nope")


def test_generic_add_refuses_unit_machine_kinds(db: StateDB) -> None:
    for kind, source in (("unit", "turn"), ("contract", "turn"), ("verdict", "turn"), ("note", "envelope")):
        with pytest.raises(LedgerError) as err:
            db.add_ledger_node(SID, LedgerNodeCreate(kind=kind, title="x", source_kind=source))  # type: ignore[arg-type]
        assert err.value.code == "invalid_request"
    cid = _open(db, "m1:0").opened_contract_id
    assert cid is not None
    with pytest.raises(LedgerError):
        db.supersede_ledger_node(SID, cid, LedgerNodeCreate(kind="note", title="x", source_kind="user"))


def _closed_unit(db: StateDB) -> tuple[str, str, list[str]]:
    cid = _open(db, "m1:0").opened_contract_id
    assert cid is not None
    crits = [c.node_id for c in db.get_ledger_unit_state(SID).criteria]
    _attach(db, "m2:0", cid, "result", "Parser done.", ("src/parser.py", "tests/test_parser.py::test_a"))
    _attach(db, "m3:0", cid, "sub_result", "Half of b.")
    _attach(db, "m3:1", cid, "update", "progress")
    applied = db.apply_ledger_unit_plan(
        SID,
        LedgerUnitPlan(
            base_ref="m4:0",
            close_contract_id=cid,
            open_contract=LedgerContractDraft(title="Next", criteria=()),
        ),
    )
    assert applied.closed_unit_id is not None
    return applied.closed_unit_id, cid, crits


def test_update_and_resolve_refuse_unit_machine_kinds(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """The model's ledger tool (op=update/resolve) and the Qt status toggle both reach
    ``update_ledger_node``; neither may regrade a verdict, rewrite a criterion or close a contract."""
    from scigent.kernel.session_context import active_session_scope
    from scigent.tools import ledger_tools

    unit_id, cid, crits = _closed_unit(db)
    db.add_ledger_verdicts(SID, [LedgerVerdictCreate(criterion_id=crits[0], verdict="unmet", pass_="llm")])
    (verdict,) = _by_kind(db, "verdict")
    open_cid = db.get_ledger_unit_state(SID).open_contract.node_id  # type: ignore[union-attr]
    (version,) = [n for n in _by_kind(db, "criteria") if n.parent_id == cid]
    before = {n.node_id: (n.title, n.detail, n.status) for n in _nodes(db)}
    rev = db.get_ledger_revision(SID)
    for node_id in (verdict.node_id, crits[0], version.node_id, cid, unit_id, open_cid):
        with pytest.raises(LedgerError) as err:
            db.update_ledger_node(SID, node_id, title="met")
        assert err.value.code == "invalid_request"
        with pytest.raises(LedgerError):
            db.update_ledger_node(SID, node_id, detail="rewritten criterion")
        with pytest.raises(LedgerError):
            db.set_ledger_node_status(SID, node_id, "resolved")
    monkeypatch.setattr(ledger_tools, "get_state_db", lambda: db)
    with active_session_scope(SID):
        assert ledger_tools.ledger(op="update", node_id=verdict.node_id, title="met")["ok"] is False
        assert ledger_tools.ledger(op="resolve", node_id=open_cid)["ok"] is False
    assert {n.node_id: (n.title, n.detail, n.status) for n in _nodes(db)} == before
    assert db.get_ledger_revision(SID) == rev
    assert criterion_verdict(crits[0], latest_verdicts(_nodes(db))) == "unmet"
    assert db.get_ledger_unit_state(SID).open_contract.node_id == open_cid  # type: ignore[union-attr]
    # Authored kinds stay editable.
    (result,) = _by_kind(db, "result")
    assert db.update_ledger_node(SID, result.node_id, title="Parser done, all green").title == "Parser done, all green"


def test_verdicts_are_idempotent_and_newest_wins(db: StateDB) -> None:
    unit_id, _cid, crits = _closed_unit(db)
    rev = db.get_ledger_revision(SID)
    n = db.add_ledger_verdicts(
        SID,
        [
            LedgerVerdictCreate(criterion_id=crits[0], verdict="unmet", pass_="det", reason="Evidence pointer missing"),
            LedgerVerdictCreate(criterion_id="ffffffffff", verdict="met", pass_="llm"),
            LedgerVerdictCreate(criterion_id=unit_id, verdict="met", pass_="llm"),  # not a criterion
        ],
    )
    assert n == 1 and db.get_ledger_revision(SID) == rev + 1
    assert db.add_ledger_verdicts(SID, [LedgerVerdictCreate(criterion_id=crits[0], verdict="unmet", pass_="det")]) == 0
    assert db.get_ledger_revision(SID) == rev + 1
    db.add_ledger_verdicts(
        SID,
        [
            LedgerVerdictCreate.model_validate({"criterion_id": crits[0], "verdict": "met", "pass": "llm"}),
            LedgerVerdictCreate(criterion_id=crits[1], verdict="unknown", pass_="skip", reason="Not checked."),
        ],
    )
    nodes = _nodes(db)
    (v,) = [x for x in nodes if x.kind == "verdict" and x.source_ref == f"verdict:{crits[0]}:llm"]
    assert v.parent_id == crits[0] and v.source_kind == "check" and v.title == "met"
    assert unit_tally(nodes, unit_id) == (1, 0, 1, 0)


def test_check_input_and_pending_sweep(db: StateDB) -> None:
    unit_id, cid, crits = _closed_unit(db)
    assert db.ledger_units_pending_check(SID) == [unit_id]
    db.add_ledger_verdicts(SID, [LedgerVerdictCreate(criterion_id=crits[0], verdict="unmet", pass_="det")])
    check = db.ledger_unit_check_input(SID, unit_id)
    assert (check.session_id, check.unit_id, check.contract_id) == (SID, unit_id, cid)
    assert check.contract_title == "Build the parser" and "full ask" in check.contract_detail
    assert [(c.criterion_id, c.text, c.verdict, c.passes) for c in check.criteria] == [
        (crits[0], "parses a", "unmet", ("det",)),
        (crits[1], "parses b", "pending", ()),
    ]
    assert [(r.kind, r.msg, r.evidence) for r in check.results] == [
        ("result", "Parser done.", ("src/parser.py", "tests/test_parser.py::test_a")),
        ("sub_result", "Half of b.", ()),
    ]
    # a det verdict does not settle the sweep; llm / skip do
    assert db.ledger_units_pending_check(SID) == [unit_id]
    db.add_ledger_verdicts(
        SID,
        [
            LedgerVerdictCreate(criterion_id=crits[0], verdict="met", pass_="llm"),
            LedgerVerdictCreate(criterion_id=crits[1], verdict="unknown", pass_="skip"),
        ],
    )
    assert db.ledger_units_pending_check(SID) == []
    with pytest.raises(LedgerError):
        db.ledger_unit_check_input(SID, crits[0])


def test_view_hides_nothing_but_render_hides_verdicts(db: StateDB) -> None:
    unit_id, cid, crits = _closed_unit(db)
    db.add_ledger_verdicts(SID, [LedgerVerdictCreate(criterion_id=crits[0], verdict="met", pass_="llm")])
    view = db.get_ledger_view(SID)
    assert any(n.kind == "verdict" for n in view.nodes)  # the read model carries verdict history
    expanded = render_ledger(view, char_budget=6000, root_node_id=unit_id, with_detail=True)
    assert "[verdict " not in expanded and f"[criterion {crits[0]}] parses a (met)" in expanded
    assert "Evidence:" in expanded and "- src/parser.py" in expanded
    assert f"[contract {cid}]" in expanded


def test_apply_ledger_folds_never_folds_a_unit_or_contract(db: StateDB) -> None:
    unit_id, cid, _crits = _closed_unit(db)
    open_cid = db.get_ledger_unit_state(SID).open_contract
    assert open_cid is not None
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        for i in range(30):
            conn.execute(
                sa.text(
                    "INSERT INTO session_ledger_nodes(session_id, node_id, kind, status, title, detail, "
                    "source_kind, created_at, updated_at, title_pinned) VALUES (:s, :n, 'goal', 'resolved', :t, '', "
                    "'turn', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"
                ),
                {"s": SID, "n": f"{0xA000 + i:010x}", "t": f"old ask {i}"},
            )
    db.apply_ledger_folds(SID, plan_ledger_folds)
    nodes = {n.node_id: n for n in _nodes(db)}
    assert nodes[unit_id].folded_into is None and nodes[cid].folded_into == unit_id
    assert nodes[open_cid.node_id].folded_into is None
