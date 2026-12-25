"""The ledger v2 unit state machine (LEDGER_V2_PLAN.md section 4): ``kernel.ledger_units``.

The rule table is pinned against a hand-built state. The plan and state types are owned by
``scigent.state.session_ledger`` (B1); until they land, small stand-ins are installed on that module
so the planner's outputs can be inspected. The apply path runs over a fake store here and over a
real SQLite ``StateDB`` once the store API exists. No model call.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.kernel import ledger_units as LU
from scigent.state import session_ledger as SL

# ---------------------------------------------------------------- B1 stand-ins (only when absent)


@dataclass(frozen=True)
class _ContractDraft:
    title: str
    detail: str
    criteria: tuple[str, ...]


@dataclass(frozen=True)
class _CriteriaDraft:
    contract_id: str
    criteria: tuple[str, ...]
    version: int


@dataclass(frozen=True)
class _AttachDraft:
    kind: str
    title: str
    detail: str
    parent_contract_id: str | None


@dataclass(frozen=True)
class _UnitPlan:
    base_ref: str
    anchor_turn_id: int | None = None
    anchor_message_id: int | None = None
    resolve_question_ids: tuple[str, ...] = ()
    close_contract_id: str | None = None
    open_contract: Any = None
    refine: Any = None
    attach: Any = None


def _compose_evidence_detail(msg: str, evidence: Any) -> str:
    return msg + ("\n\nEvidence:\n" + "\n".join(f"- {p}" for p in evidence) if evidence else "")


_STANDINS = {
    "LedgerContractDraft": _ContractDraft,
    "LedgerCriteriaDraft": _CriteriaDraft,
    "LedgerAttachDraft": _AttachDraft,
    "LedgerUnitPlan": _UnitPlan,
    "compose_evidence_detail": _compose_evidence_detail,
}

B1_LANDED = all(hasattr(SL, name) for name in _STANDINS) and hasattr(SL, "LedgerUnitState")


@pytest.fixture(autouse=True)
def _b1_types(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, standin in _STANDINS.items():
        if not hasattr(SL, name):
            monkeypatch.setattr(SL, name, standin, raising=False)
    LU._reset_ledger_units_failure_counts_for_tests()


# ---------------------------------------------------------------- helpers


@dataclass(frozen=True)
class Env:
    kind: str
    msg: str
    info: tuple[str, ...] = ()


def _contract(node_id: str = "c1") -> Any:
    return SimpleNamespace(node_id=node_id)


def _state(*, unit: Any = None, results: int = 0, version: int = 0, questions: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(
        open_contract=unit,
        criteria_version=None,
        criteria=(),
        criteria_version_number=version,
        result_count=results,
        open_question_ids=questions,
    )


def _plan(state: Any, env: Env, *, resolve: bool = False, base: str = "m7:0") -> Any:
    return LU.plan_reply_envelope(
        state, env, base_ref=base, anchor_turn_id=3, anchor_message_id=7, resolve_questions=resolve
    )


# ---------------------------------------------------------------- the rule table


def test_criteria_without_an_open_unit_opens_one() -> None:
    plan = _plan(_state(), Env("criteria", "Build the parser\nwith tests", ("parses x", "tests pass")))
    assert plan.open_contract.title == "Build the parser"
    assert plan.open_contract.detail == "Build the parser\nwith tests"
    assert tuple(plan.open_contract.criteria) == ("parses x", "tests pass")
    assert plan.close_contract_id is None and plan.refine is None and plan.attach is None
    assert (plan.base_ref, plan.anchor_turn_id, plan.anchor_message_id) == ("m7:0", 3, 7)


def test_criteria_with_blank_msg_falls_back_to_a_contract_title_and_empty_info_still_opens() -> None:
    plan = _plan(_state(), Env("criteria", "   ", ()))
    assert plan.open_contract.title == "Contract" and tuple(plan.open_contract.criteria) == ()


def test_criteria_before_any_result_refines_the_open_unit() -> None:
    plan = _plan(_state(unit=_contract("c1"), version=2), Env("criteria", "revised", ("a", "b")))
    assert plan.refine.contract_id == "c1" and plan.refine.version == 3
    assert tuple(plan.refine.criteria) == ("a", "b")
    assert plan.open_contract is None and plan.close_contract_id is None


def test_criteria_after_a_result_is_a_switch_over() -> None:
    plan = _plan(_state(unit=_contract("c1"), results=1, version=1), Env("criteria", "Next task", ("z",)))
    assert plan.close_contract_id == "c1"
    assert plan.open_contract.title == "Next task" and tuple(plan.open_contract.criteria) == ("z",)
    assert plan.refine is None


def test_sub_result_does_not_count_toward_switch_over() -> None:
    # ``result_count`` counts only ``result``: a unit with sub_results only still refines.
    state = _state(unit=_contract("c1"), results=0, version=1)
    sub = _plan(state, Env("sub_result", "half done"))
    assert sub.attach.kind == "sub_result"
    assert _plan(state, Env("criteria", "more", ("q",))).refine is not None


@pytest.mark.parametrize("kind", ["result", "sub_result", "update", "issue"])
def test_unit_kinds_attach_under_the_open_unit_with_evidence(kind: str) -> None:
    plan = _plan(_state(unit=_contract("c9")), Env(kind, "Done: parser\nmore", ("src/p.py", "tests/t.py::test_a")))
    assert plan.attach.kind == kind and plan.attach.parent_contract_id == "c9"
    assert plan.attach.title == "Done: parser"
    assert plan.attach.detail == SL.compose_evidence_detail("Done: parser\nmore", ("src/p.py", "tests/t.py::test_a"))
    assert plan.open_contract is None and plan.refine is None and plan.close_contract_id is None


@pytest.mark.parametrize("kind", ["result", "sub_result", "update", "issue"])
def test_quick_reply_without_a_unit_touches_nothing(kind: str) -> None:
    assert _plan(_state(), Env(kind, "The answer is 4.")) is None


def test_question_attaches_to_the_open_unit_else_stands_alone() -> None:
    under = _plan(_state(unit=_contract("c1")), Env("question", "Which format?"))
    assert under.attach.kind == "question" and under.attach.parent_contract_id == "c1"
    alone = _plan(_state(), Env("question", "Which format?"))
    assert alone.attach.kind == "question" and alone.attach.parent_contract_id is None


def test_open_questions_resolve_only_when_asked_and_ride_any_plan() -> None:
    state = _state(questions=("q1", "q2"))
    # A quick answer with no unit: otherwise empty, still applied to resolve the questions.
    only = _plan(state, Env("result", "ok"), resolve=True)
    assert tuple(only.resolve_question_ids) == ("q1", "q2")
    assert only.attach is None and only.open_contract is None
    assert _plan(state, Env("result", "ok"), resolve=False) is None
    opened = _plan(state, Env("criteria", "x", ("c",)), resolve=True)
    assert tuple(opened.resolve_question_ids) == ("q1", "q2") and opened.open_contract is not None
    assert tuple(_plan(state, Env("criteria", "x"), resolve=False).resolve_question_ids) == ()


def test_unknown_kind_has_no_effect() -> None:
    assert _plan(_state(unit=_contract()), Env("banter", "hi")) is None


def test_base_ref_prefers_the_message_id() -> None:
    assert LU.envelope_base_ref(message_id=12, turn_id=4, ordinal=1) == "m12:1"
    assert LU.envelope_base_ref(message_id=None, turn_id=4, ordinal=0) == "t4:0"
    assert LU.envelope_base_ref(message_id=None, turn_id=None, ordinal=0) is None


# ---------------------------------------------------------------- apply over a fake store


class FakeUnitDB:
    """A tiny in-memory model of the store's unit semantics (section 3.9), enough for ordering."""

    def __init__(self) -> None:
        self.open: str | None = None
        self.results = 0
        self.version = 0
        self.questions: list[str] = []
        self.plans: list[Any] = []
        self.units: list[str] = []
        self.fail_on: int | None = None
        self._n = 0

    def get_ledger_unit_state(self, session_id: str) -> Any:
        return _state(
            unit=_contract(self.open) if self.open else None,
            results=self.results,
            version=self.version,
            questions=tuple(self.questions),
        )

    def apply_ledger_unit_plan(self, session_id: str, plan: Any) -> Any:
        if self.fail_on is not None and len(self.plans) == self.fail_on:
            self.plans.append(None)
            raise RuntimeError("db down")
        self.plans.append(plan)
        closed = None
        opened = None
        self.questions = [q for q in self.questions if q not in plan.resolve_question_ids]
        if plan.close_contract_id:
            self._n += 1
            closed = f"u{self._n}"
            self.units.append(closed)
            self.open = None
        if plan.open_contract is not None:
            self._n += 1
            opened = self.open = f"c{self._n}"
            self.results, self.version = 0, 1
        if plan.refine is not None:
            self.version = plan.refine.version
        if plan.attach is not None:
            if plan.attach.kind == "result":
                self.results += 1
            if plan.attach.kind == "question":
                self._n += 1
                self.questions.append(f"q{self._n}")
        return SimpleNamespace(closed_unit_id=closed, opened_contract_id=opened, written=1)


def test_apply_walks_a_full_unit_lifecycle_and_reports_each_close_once() -> None:
    db = FakeUnitDB()
    closed: list[str] = []

    def turn(mid: int, *envs: Env, user: bool = True) -> None:
        LU.apply_reply_envelopes(
            db, "s1", list(envs), turn_id=mid, message_id=mid, user_turn=user, on_unit_closed=closed.append
        )

    turn(1, Env("criteria", "Task A", ("a1",)))
    turn(2, Env("criteria", "Task A v2", ("a1", "a2")))  # refinement
    turn(3, Env("update", "working"), Env("result", "done A", ("x.py",)))  # steer: two envelopes
    turn(4, Env("result", "done A again"))  # many results may be awaited: no collapse
    assert closed == []
    turn(5, Env("criteria", "Task B", ("b1",)))  # switch-over
    assert closed == ["u2"] and db.open is not None
    assert [p.base_ref for p in db.plans] == ["m1:0", "m2:0", "m3:0", "m3:1", "m4:0", "m5:0"]
    assert db.plans[1].refine.version == 2
    assert db.plans[5].close_contract_id == "c1"


def test_questions_resolve_only_on_user_turns_and_ordinal_zero() -> None:
    db = FakeUnitDB()
    LU.apply_reply_envelopes(db, "s1", [Env("question", "Which?")], turn_id=1, message_id=1, user_turn=True)
    assert db.questions == ["q1"]
    # A headless wake leaves the question open.
    LU.apply_reply_envelopes(db, "s1", [Env("result", "fyi")], turn_id=2, message_id=None, user_turn=False)
    assert db.questions == ["q1"]
    assert db.plans[-1].base_ref == "m1:0"  # the headless quick result had no effect at all
    # The user's next message answers it, but only through the first envelope.
    LU.apply_reply_envelopes(
        db,
        "s1",
        [Env("update", "thanks"), Env("question", "And then?"), Env("result", "ok")],
        turn_id=3,
        message_id=9,
        user_turn=True,
    )
    assert [p.base_ref for p in db.plans[1:]] == ["m9:0", "m9:1"]
    assert tuple(db.plans[1].resolve_question_ids) == ("q1",)
    assert tuple(db.plans[2].resolve_question_ids) == ()
    assert db.questions == ["q2"]


def test_apply_never_raises_counts_failures_and_continues() -> None:
    db = FakeUnitDB()
    db.fail_on = 0
    LU.apply_reply_envelopes(
        db, "s1", [Env("criteria", "A", ("x",)), Env("question", "?")], turn_id=1, message_id=1, user_turn=True
    )
    assert LU.ledger_units_failure_counts() == {"apply": 1}
    assert db.plans[1].attach.kind == "question"

    class Broken:
        def get_ledger_unit_state(self, session_id: str) -> Any:
            raise RuntimeError("no store")

    LU.apply_reply_envelopes(Broken(), "s1", [Env("result", "x")], turn_id=1, message_id=1, user_turn=True)
    assert LU.ledger_units_failure_counts() == {"apply": 2}


def test_a_failing_close_callback_is_counted_not_raised() -> None:
    db = FakeUnitDB()
    db.open, db.results = "c0", 1

    def boom(unit_id: str) -> None:
        raise RuntimeError("checker down")

    LU.apply_reply_envelopes(
        db, "s1", [Env("criteria", "B", ("b",))], turn_id=1, message_id=1, user_turn=True, on_unit_closed=boom
    )
    assert db.units == ["u1"]
    assert LU.ledger_units_failure_counts() == {"unit_closed_callback": 1}


def test_no_stable_key_means_no_effect() -> None:
    db = FakeUnitDB()
    LU.apply_reply_envelopes(db, "s1", [Env("criteria", "A")], turn_id=None, message_id=None, user_turn=True)
    assert db.plans == []


# ---------------------------------------------------------------- apply over a real SQLite StateDB


@pytest.mark.skipif(not B1_LANDED, reason="B1 store API (apply_ledger_unit_plan) not landed yet")
def test_apply_over_sqlite_state_db_calls_on_unit_closed_exactly_once_at_switch_over() -> None:
    from state.ledger_support import add_message, add_session, make_sqlite_state_db

    reply_envelope = pytest.importorskip("scigent.model.reply_envelope")
    ReplyEnvelope = reply_envelope.ReplyEnvelope  # noqa: N806 - the pinned B2 type

    db = make_sqlite_state_db()
    if not hasattr(db, "apply_ledger_unit_plan"):
        pytest.skip("B1 store API not landed yet")
    add_session(db, "s1")
    closed: list[str] = []

    def turn(n: int, *envs: tuple[str, str, tuple[str, ...]]) -> None:
        mid = add_message(db, "s1", role="user", turn_id=n, text=f"ask {n}")
        LU.apply_reply_envelopes(
            db,
            "s1",
            [ReplyEnvelope(kind=k, msg=m, info=i) for k, m, i in envs],
            turn_id=n,
            message_id=mid,
            user_turn=True,
            on_unit_closed=closed.append,
        )

    turn(1, ("criteria", "Task A", ("a1",)))
    turn(2, ("criteria", "Task A v2", ("a1", "a2")))
    turn(3, ("result", "done A", ("x.py",)), ("result", "done A twice", ()))
    assert closed == []
    state = db.get_ledger_unit_state("s1")
    assert state.result_count == 2 and state.criteria_version_number == 2
    first_contract = state.open_contract.node_id
    turn(4, ("criteria", "Task B", ("b1",)))
    assert len(closed) == 1
    after = db.get_ledger_unit_state("s1")
    assert after.open_contract is not None and after.open_contract.node_id != first_contract
    assert after.result_count == 0
    unit = next(n for n in db.get_ledger_view("s1").nodes if n.node_id == closed[0])
    assert unit.kind == "unit"
    # A later headless result attaches to unit B and closes nothing.
    revision = db.get_ledger_revision("s1")
    LU.apply_reply_envelopes(
        db,
        "s1",
        [ReplyEnvelope(kind="result", msg="quick", info=())],
        turn_id=5,
        message_id=None,
        user_turn=False,
        on_unit_closed=closed.append,
    )
    assert len(closed) == 1 and db.get_ledger_revision("s1") == revision + 1
