"""The "Fork from here" action on a session-ledger node (SESSION_LEDGER.md section 6, fork gate + fork API).

``branch_session(user_initiated=True)`` bypasses the ``SCIGENT_FORK_PRIMITIVE`` kill switch while
every automatic caller stays gated; ``ScigentGateway.branch_at_ledger_node`` cuts the fork at the
node's source anchor. Runs against fake StateDBs (no Postgres in this dev env); the ledger-prefix
copy inside ``create_fork_session`` is the schema-tool stream's and is tested there.
"""

from __future__ import annotations

from typing import Any

import pytest

from scigent.gateway.runner import ScigentGateway, SessionNotFoundError
from scigent.sessions import fork as F
from scigent.state.session_ledger import LedgerAnchor, LedgerNode


class FakeStateDB:
    def __init__(
        self,
        row: dict[str, Any] | None,
        *,
        nodes: dict[str, LedgerNode] | None = None,
        transcript: list[dict[str, Any]] | None = None,
    ) -> None:
        self.row = row
        self.nodes = nodes or {}
        self.transcript = transcript or []
        self.created: list[dict[str, Any]] = []

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.row

    def fork_state_inputs(self, sid: str, **kw: Any) -> F.ComplexStateInputs:
        self.inputs_kw = kw
        return F.ComplexStateInputs()

    def create_fork_session(self, source: str, **kw: Any) -> str:
        self.created.append({"source": source, **kw})
        return "fork0001"

    def get_ledger_node(self, sid: str, node_id: str) -> LedgerNode | None:
        return self.nodes.get(node_id)

    def load_transcript(self, sid: str) -> list[dict[str, Any]]:
        return list(self.transcript)


def _node(node_id: str, *, turn_id: int | None, message_id: int | None, uuid: str | None = None) -> LedgerNode:
    return LedgerNode(
        node_id=node_id,
        kind="decision",
        title="pick the estimator",
        source_kind="user",
        anchor=LedgerAnchor(session_id="S1", turn_id=turn_id, message_id=message_id, message_uuid=uuid),
        created_at="2026-12-22T00:00:00Z",
        updated_at="2026-12-22T00:00:00Z",
        seq=1,
    )


_TRANSCRIPT = [
    {"id": 10, "turn_id": 1, "role": "user"},
    {"id": 11, "turn_id": 1, "role": "assistant"},
    {"id": 20, "turn_id": 2, "role": "user"},
    {"id": 21, "turn_id": 2, "role": "assistant"},
    {"id": 22, "turn_id": 2, "role": "user"},
    {"id": 23, "turn_id": 2, "role": "assistant"},
    {"id": 30, "turn_id": 3, "role": "user"},
]


@pytest.fixture
def gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(F.FORK_PRIMITIVE_ENV, raising=False)


# --- the gate -----------------------------------------------------------------------------------


def test_automatic_branch_stays_gated(gate_off: None) -> None:
    db = FakeStateDB({"id": "S1", "spawn_kind": None})
    with pytest.raises(F.ForkPrimitiveDisabled):
        F.branch_session(db, "S1", message_watermark=5)  # type: ignore[arg-type]
    assert db.created == []


def test_user_initiated_branch_bypasses_the_gate(gate_off: None) -> None:
    db = FakeStateDB({"id": "S1", "spawn_kind": None, "active_agent_id": "scigent_host"})
    assert F.branch_session(db, "S1", message_watermark=5, user_initiated=True) == "fork0001"  # type: ignore[arg-type]
    (made,) = db.created
    assert made["fork_mode"] == "branch" and made["message_watermark"] == 5


def test_user_initiated_branch_still_refuses_a_delegate(gate_off: None) -> None:
    db = FakeStateDB({"id": "C", "spawn_kind": "delegate"})
    with pytest.raises(F.ForkError, match="delegated worker"):
        F.branch_session(db, "C", message_watermark=None, user_initiated=True)  # type: ignore[arg-type]


# --- the gateway API ----------------------------------------------------------------------------


def _gateway(db: FakeStateDB, monkeypatch: pytest.MonkeyPatch) -> tuple[ScigentGateway, list[Any]]:
    gw = ScigentGateway.__new__(ScigentGateway)
    gw._state_db = db  # type: ignore[assignment]
    gw._agents = {}  # type: ignore[assignment]
    made: list[Any] = []

    def _make_agent(ctx: Any, *, session_id: str | None) -> Any:
        agent = type("Agent", (), {"session_id": session_id})()
        made.append(("make", session_id))
        return agent

    monkeypatch.setattr(gw, "_make_agent", _make_agent)
    monkeypatch.setattr(gw, "_insert", lambda agent: made.append(("insert", agent.session_id)))
    monkeypatch.setattr(gw, "is_running", lambda sid: False)
    return gw, made


def test_fork_from_node_cuts_at_the_end_of_its_turn(gate_off: None, monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeStateDB(
        {"id": "S1", "spawn_kind": None},
        nodes={"0a1b2c3d4e": _node("0a1b2c3d4e", turn_id=2, message_id=20)},
        transcript=_TRANSCRIPT,
    )
    gw, made = _gateway(db, monkeypatch)
    assert gw.branch_at_ledger_node("S1", "0a1b2c3d4e") == "fork0001"
    (created,) = db.created
    assert created["source"] == "S1"
    assert created["message_watermark"] == 23  # last message of turn 2, not the anchor user row
    assert created["forked_at_message_uuid"] is None  # no CLI uuid: the fork reseeds
    assert made == [("make", "fork0001"), ("insert", "fork0001")]


def test_fork_from_node_falls_back_to_the_anchor_message(gate_off: None, monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeStateDB(
        {"id": "S1", "spawn_kind": None},
        nodes={
            "aaaaaaaaaa": _node("aaaaaaaaaa", turn_id=None, message_id=11),
            "bbbbbbbbbb": _node("bbbbbbbbbb", turn_id=9, message_id=21),  # turn not in the transcript
        },
        transcript=_TRANSCRIPT,
    )
    gw, _ = _gateway(db, monkeypatch)
    gw.branch_at_ledger_node("S1", "aaaaaaaaaa")
    gw.branch_at_ledger_node("S1", "bbbbbbbbbb")
    assert [c["message_watermark"] for c in db.created] == [11, 21]


def test_fork_from_node_passes_the_cli_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def _branch(db: Any, sid: str, **kw: Any) -> str:
        seen.update(kw, sid=sid)
        return "fork0002"

    monkeypatch.setattr(F, "branch_session", _branch)
    db = FakeStateDB(
        {"id": "S1", "spawn_kind": None},
        nodes={"0a1b2c3d4e": _node("0a1b2c3d4e", turn_id=1, message_id=10, uuid="u-123")},
        transcript=_TRANSCRIPT,
    )
    gw, _ = _gateway(db, monkeypatch)
    assert gw.branch_at_ledger_node("S1", "0a1b2c3d4e") == "fork0002"
    assert seen == {"sid": "S1", "message_watermark": 11, "forked_at_message_uuid": "u-123", "user_initiated": True}


def test_fork_from_node_refusals(gate_off: None, monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeStateDB(
        {"id": "S1", "spawn_kind": None},
        nodes={"cccccccccc": _node("cccccccccc", turn_id=None, message_id=None)},
        transcript=_TRANSCRIPT,
    )
    gw, made = _gateway(db, monkeypatch)
    with pytest.raises(ValueError, match="unanchored"):
        gw.branch_at_ledger_node("S1", "cccccccccc")
    with pytest.raises(ValueError, match="not found"):
        gw.branch_at_ledger_node("S1", "dddddddddd")
    assert db.created == [] and made == []

    gw_missing, _ = _gateway(FakeStateDB(None), monkeypatch)
    with pytest.raises(SessionNotFoundError):
        gw_missing.branch_at_ledger_node("nope", "cccccccccc")

    delegate = FakeStateDB(
        {"id": "C", "spawn_kind": "delegate"},
        nodes={"eeeeeeeeee": _node("eeeeeeeeee", turn_id=1, message_id=10)},
        transcript=_TRANSCRIPT,
    )
    gw_delegate, made_d = _gateway(delegate, monkeypatch)
    with pytest.raises(F.ForkError, match="delegated worker"):
        gw_delegate.branch_at_ledger_node("C", "eeeeeeeeee")
    assert delegate.created == [] and made_d == []


def test_fork_from_node_refuses_the_running_turn_only(gate_off: None, monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeStateDB(
        {"id": "S1", "spawn_kind": None},
        nodes={
            "0a1b2c3d4e": _node("0a1b2c3d4e", turn_id=3, message_id=30),  # the running turn
            "1a1b2c3d4e": _node("1a1b2c3d4e", turn_id=2, message_id=20),  # a completed turn
        },
        transcript=_TRANSCRIPT,
    )
    gw, made = _gateway(db, monkeypatch)
    monkeypatch.setattr(gw, "is_running", lambda sid: True)
    with pytest.raises(F.ForkError, match="still running"):
        gw.branch_at_ledger_node("S1", "0a1b2c3d4e")
    assert db.created == []
    assert gw.branch_at_ledger_node("S1", "1a1b2c3d4e") == "fork0001"


def test_branch_reads_children_as_of_the_cut(gate_off: None) -> None:
    db = FakeStateDB({"id": "S1", "spawn_kind": None})
    F.branch_session(db, "S1", message_watermark=23, user_initiated=True)  # type: ignore[arg-type]
    assert db.inputs_kw == {"as_of_message_id": 23}


def test_fork_children_notice_names_the_stubbed_children() -> None:
    inputs = F.ComplexStateInputs(
        children=({"id": "c1", "status": "awaiting_background"}, {"id": "c2", "status": "completed"})
    )
    state = F.plan_fork_state("branch", inputs, source_session_id="S1")
    notice = F.fork_children_notice(state)
    assert notice.startswith(F.STUB_MARKER) and "c1" in notice and "c2" in notice and "S1" in notice
    assert F.fork_children_notice(F.plan_fork_state("branch", F.ComplexStateInputs(), source_session_id="S1")) == ""
    assert F.fork_children_notice(None) == ""


def test_fork_agent_load_path_injects_the_children_notice() -> None:
    from scigent.kernel import compression as C
    from scigent.state.session_ledger import SessionLedgerView

    inputs = F.ComplexStateInputs(children=({"id": "c9", "status": "awaiting_background"},))
    state = F.plan_fork_state("branch", inputs, source_session_id="S1")

    class _DB:
        def get_fork_info(self, sid: str) -> dict[str, Any]:
            return {"fork_state": state}

        def get_ledger_view(self, sid: str) -> SessionLedgerView:
            return SessionLedgerView(session_id=sid)  # empty ledger: the notice still rides

    agent = type("A", (), {"state_db": _DB(), "session_id": "fork1", "_compression_threshold_tokens": None})()
    block = C.render_ledger_block(agent)  # type: ignore[arg-type]
    assert "c9" in block and "S1" in block


# --- ledger v2: the fork prefix copy carries contract units like fold groups ----------------------


def test_fork_copy_carries_a_unit_with_its_contract_and_recounts_a_cut_unit() -> None:
    from state.ledger_support import add_message, add_session, make_sqlite_state_db

    from scigent.state.session_ledger import (
        LedgerAttachDraft,
        LedgerContractDraft,
        LedgerUnitPlan,
        LedgerVerdictCreate,
        render_ledger,
    )

    db = make_sqlite_state_db()
    add_session(db, "src")
    add_session(db, "cut")
    add_session(db, "full")
    m1 = add_message(db, "src", role="user", turn_id=1, text="build the parser")
    m2 = add_message(db, "src", role="user", turn_id=2, text="status?")
    m3 = add_message(db, "src", role="user", turn_id=3, text="next thing")
    first = db.apply_ledger_unit_plan(
        "src",
        LedgerUnitPlan(
            base_ref=f"m{m1}:0",
            anchor_turn_id=1,
            anchor_message_id=m1,
            open_contract=LedgerContractDraft(title="Build the parser", criteria=("parses a", "parses b")),
        ),
    )
    cid = first.opened_contract_id
    assert cid is not None
    crit = db.get_ledger_unit_state("src").criteria[0].node_id
    db.apply_ledger_unit_plan(
        "src",
        LedgerUnitPlan(
            base_ref=f"m{m2}:0",
            anchor_turn_id=2,
            anchor_message_id=m2,
            attach=LedgerAttachDraft(kind="result", title="done", parent_contract_id=cid),
        ),
    )
    closed = db.apply_ledger_unit_plan(
        "src",
        LedgerUnitPlan(
            base_ref=f"m{m3}:0",
            anchor_turn_id=3,
            anchor_message_id=m3,
            close_contract_id=cid,
            open_contract=LedgerContractDraft(title="Next thing", criteria=()),
        ),
    )
    unit_id = closed.closed_unit_id
    assert unit_id is not None
    db.add_ledger_verdicts("src", [LedgerVerdictCreate(criterion_id=crit, verdict="met", pass_="llm")])

    add_session(db, "after")
    with db._session() as session:
        db._copy_ledger_prefix_in_conn(session, src_session_id="src", dst_session_id="cut", max_message_id=m1)
        db._copy_ledger_prefix_in_conn(session, src_session_id="src", dst_session_id="full", max_message_id=None)
        db._copy_ledger_prefix_in_conn(session, src_session_id="src", dst_session_id="after", max_message_id=m3)

    # Cut before the switch-over: the unit is carried as it stood at the cut -- open, unfolded, no
    # verdicts (they were judged after the cut) -- so the fork's next result still attaches to it.
    cut = {n.node_id: n for n in db.get_ledger_view("cut").nodes}
    assert unit_id not in cut
    assert cut[cid].status == "active" and cut[cid].folded_into is None
    assert closed.opened_contract_id not in cut
    assert not any(n.kind in ("verdict", "result") for n in cut.values())
    state = db.get_ledger_unit_state("cut")
    assert state.open_contract is not None and state.open_contract.node_id == cid
    assert [c.node_id for c in state.criteria][0] == crit
    assert "[unit " not in render_ledger(db.get_ledger_view("cut"), char_budget=4000)

    # Cut at the switch-over: the closed unit travels with its contract, verdicts included.
    after = {n.node_id: n for n in db.get_ledger_view("after").nodes}
    assert unit_id in after and after[cid].folded_into == unit_id and after[cid].status == "resolved"
    assert any(n.kind == "verdict" for n in after.values())
    assert after[unit_id].detail == "Closed unit: 2 criteria, 1 results."
    assert "[unit " in render_ledger(db.get_ledger_view("after"), char_budget=4000)

    full = {n.node_id: n for n in db.get_ledger_view("full").nodes}
    assert full[unit_id].detail == "Closed unit: 2 criteria, 1 results."
    assert full[cid].folded_into == unit_id and closed.opened_contract_id in full
    assert db.get_ledger_unit_state("full").open_contract.node_id == closed.opened_contract_id  # type: ignore[union-attr]
