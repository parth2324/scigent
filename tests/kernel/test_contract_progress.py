"""Contract progress n/m (DECISIONS_2026-12-24, "Contract progress on Subagents nodes").

``open_unit_progress`` / ``StateDB.ledger_unit_progress`` over a real SQLite store, the
``on_result_attached`` hook of ``apply_reply_envelopes`` and the open-unit contract check it triggers
(deterministic first, batched, re-judging only criteria not yet met). No model call: the router is a fake.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from state.ledger_support import add_message, add_session, make_sqlite_state_db

from scigent.kernel import contract_checker as cc
from scigent.kernel import ledger_units as LU
from scigent.model.reply_envelope import ReplyEnvelope
from scigent.runtime import usage_governor
from scigent.state.session_ledger import LedgerVerdictCreate, open_unit_progress


class _Resp:
    def __init__(self, text: str) -> None:
        self.text = text


class _Router:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> _Resp:
        self.calls.append(kwargs)
        reply = self.replies.pop(0) if self.replies else '{"verdicts": []}'
        return _Resp(reply(kwargs) if callable(reply) else reply)


def _payload(call: dict[str, Any]) -> dict[str, Any]:
    return json.loads(call["messages"][0]["content"])


def _verdicts(*words: str):
    def reply(kwargs: dict[str, Any]) -> str:
        crit = _payload(kwargs)["units"][0]["criteria"]
        return json.dumps(
            {
                "verdicts": [
                    {"unit": 0, "criterion": c["criterion"], "verdict": w, "reason": "r"}
                    for c, w in zip(crit, words, strict=False)
                ]
            }
        )

    return reply


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def checker() -> Any:
    usage_governor.reset_for_tests()
    gov = usage_governor.UsageGovernor(sample_source=lambda: None, error_source=lambda: None)
    original = usage_governor.get_governor
    usage_governor.get_governor = lambda: gov  # type: ignore[assignment]
    clock = _Clock()
    chk = cc._install_for_tests(cc._Checker(clock=clock, threaded=False))
    try:
        yield chk, clock
    finally:
        cc.shutdown_for_tests()
        usage_governor.get_governor = original  # type: ignore[assignment]
        usage_governor.reset_for_tests()


class _Session:
    def __init__(self, on_result_attached: Any = None) -> None:
        self.db = make_sqlite_state_db()
        add_session(self.db, "s1")
        self.n = 0
        self.on_result_attached = on_result_attached

    def turn(self, *envs: tuple[str, str, tuple[str, ...]], message_id: int | None = None) -> None:
        self.n += 1
        mid = (
            message_id if message_id is not None else add_message(self.db, "s1", role="user", turn_id=self.n, text="x")
        )
        LU.apply_reply_envelopes(
            self.db,
            "s1",
            [ReplyEnvelope(kind=k, msg=m, info=i) for k, m, i in envs],
            turn_id=self.n,
            message_id=mid,
            user_turn=True,
            on_result_attached=self.on_result_attached,
        )

    def criteria(self) -> list[str]:
        return [c.node_id for c in self.db.get_ledger_unit_state("s1").criteria]


def test_progress_counts_the_latest_criteria_version_and_the_newest_verdict() -> None:
    s = _Session()
    assert s.db.ledger_unit_progress("s1") == (0, 0)  # no open unit
    s.turn(("criteria", "Task A", ("a1", "a2")))
    assert s.db.ledger_unit_progress("s1") == (0, 2)
    v1 = s.criteria()
    s.db.add_ledger_verdicts("s1", [LedgerVerdictCreate(criterion_id=v1[0], verdict="met", pass_="llm")])
    assert s.db.ledger_unit_progress("s1") == (1, 2)
    s.turn(("criteria", "Task A v2", ("a1", "a2", "a3")))  # refinement: only v2 counts
    assert s.db.ledger_unit_progress("s1") == (0, 3)
    c = s.criteria()
    s.db.add_ledger_verdicts("s1", [LedgerVerdictCreate(criterion_id=c[1], verdict="unmet", pass_="llm", round="r1")])
    assert s.db.ledger_unit_progress("s1") == (0, 3)
    s.db.add_ledger_verdicts("s1", [LedgerVerdictCreate(criterion_id=c[1], verdict="met", pass_="llm", round="r2")])
    assert s.db.ledger_unit_progress("s1") == (1, 3)  # a newer round's verdict wins
    s.db.add_ledger_verdicts("s1", [LedgerVerdictCreate(criterion_id=c[1], verdict="unmet", pass_="skip", round="r3")])
    assert s.db.ledger_unit_progress("s1") == (0, 3)
    # the db method is the pure function over the session's nodes
    assert open_unit_progress(s.db.get_ledger_view("s1").nodes) == s.db.ledger_unit_progress("s1")
    assert s.db.ledger_unit_progress("nope") == (0, 0)


def test_result_attach_calls_the_hook_with_the_open_contract_once() -> None:
    seen: list[str] = []
    s = _Session(seen.append)
    s.turn(("result", "no unit yet", ()))
    assert seen == []
    s.turn(("criteria", "Task A", ("a1",)))
    assert seen == []
    contract = s.db.get_ledger_unit_state("s1").open_contract.node_id
    mid = add_message(s.db, "s1", role="user", turn_id=99, text="r")
    s.turn(("update", "progress", ()), ("result", "done", ()), ("sub_result", "part", ()), message_id=mid)
    assert seen == [contract, contract]
    s.n -= 1
    s.turn(("update", "progress", ()), ("result", "done", ()), ("sub_result", "part", ()), message_id=mid)
    assert seen == [contract, contract]  # an idempotent re-apply writes nothing, so no new check


def test_result_attach_runs_the_check_and_progress_moves(checker: Any, tmp_path: Path) -> None:
    chk, clock = checker
    router = _Router(_verdicts("met", "unmet"), _verdicts("met"))
    db_holder: dict[str, Any] = {}

    def schedule(unit_id: str) -> None:
        cc.schedule_unit_check(
            state_db=db_holder["db"], router=router, session_id="s1", unit_id=unit_id, evidence_roots=[tmp_path]
        )

    s = _Session(schedule)
    db_holder["db"] = s.db
    s.turn(("criteria", "Task A", ("a1 holds", "report in out/missing.txt")))
    s.turn(("result", "first", ("out/missing.txt",)))
    assert cc._checker().pending() == 1 and router.calls == []  # queued, batched after the window
    clock.t += cc.BATCH_WINDOW_S + 0.1
    assert chk.process_due() == 1
    [first] = router.calls
    sent = _payload(first)["units"][0]["criteria"]
    assert [c["text"] for c in sent] == ["a1 holds", "report in out/missing.txt"]
    assert sent[1]["det"].startswith("unmet: ")  # the deterministic pass ran first
    assert s.db.ledger_unit_progress("s1") == (1, 2)

    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "missing.txt").write_text("ok", encoding="utf-8")
    s.turn(("result", "second", ("out/missing.txt",)))
    clock.t += cc.BATCH_WINDOW_S + 0.1
    assert chk.process_due() == 1
    second = router.calls[1]
    # only the criterion not yet met is re-judged; the met one stays settled
    assert [c["text"] for c in _payload(second)["units"][0]["criteria"]] == ["report in out/missing.txt"]
    assert s.db.ledger_unit_progress("s1") == (2, 2)


def test_open_unit_check_defers_under_soft_usage(checker: Any, tmp_path: Path) -> None:
    chk, clock = checker
    router = _Router(_verdicts("met"))
    levels = iter([usage_governor.UsageLevel.SOFT, usage_governor.UsageLevel.OK])

    class _Gov:
        def current(self) -> Any:
            return type("S", (), {"level": next(levels)})()

        def subscribe(self, _cb: Any) -> Any:
            return lambda: None

    chk._governor = lambda: _Gov()
    s = _Session(
        lambda uid: cc.schedule_unit_check(
            state_db=s.db, router=router, session_id="s1", unit_id=uid, evidence_roots=[tmp_path]
        )
    )
    s.turn(("criteria", "Task A", ("a1",)))
    s.turn(("result", "done", ()))
    clock.t += cc.BATCH_WINDOW_S + 0.1
    chk.process_due()
    assert router.calls == [] and cc._checker().pending() == 1  # deferred, still queued
    clock.t += cc.RETRY_S + 0.1
    chk.process_due()
    assert len(router.calls) == 1 and s.db.ledger_unit_progress("s1") == (1, 1)
