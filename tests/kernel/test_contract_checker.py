"""Contract checker (Ledger v2, plan section 6): deterministic pass, batching, governor, failure path.

No model calls: the router is a fake, the store is a fake over B1's check-input models, and time is a
fake clock driven by hand (a ``threaded=False`` checker drained with ``process_due``).
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from scigent.kernel import contract_checker as cc
from scigent.prompts import load_prompt
from scigent.runtime import usage_governor
from scigent.state.session_ledger import (
    LEDGER_VERDICTS,
    LedgerCheckCriterion,
    LedgerCheckResult,
    LedgerUnitCheckInput,
    LedgerVerdictCreate,
)

REPO = Path(__file__).resolve().parents[2]

# -- fakes -----------------------------------------------------------------------------------------


class FakeDB:
    """Holds check inputs per unit; records verdict writes and folds their passes back in."""

    def __init__(self) -> None:
        self.units: dict[tuple[str, str], LedgerUnitCheckInput] = {}
        self.writes: list[tuple[str, list[LedgerVerdictCreate]]] = []
        self.fail_load = False

    def add_unit(
        self,
        session_id: str,
        unit_id: str,
        criteria: list[str],
        results: list[tuple[str, str, list[str]]] = (),  # type: ignore[assignment]
        *,
        passes: dict[int, tuple[str, ...]] | None = None,
    ) -> LedgerUnitCheckInput:
        check = LedgerUnitCheckInput(
            session_id=session_id,
            unit_id=unit_id,
            contract_id=f"{unit_id}-contract",
            contract_title=f"Contract {unit_id}",
            contract_detail=f"Do the {unit_id} work.",
            criteria=tuple(
                LedgerCheckCriterion(criterion_id=f"{unit_id}-c{i}", text=text, passes=tuple((passes or {}).get(i, ())))
                for i, text in enumerate(criteria)
            ),
            results=tuple(
                LedgerCheckResult(node_id=f"{unit_id}-r{i}", kind=kind, msg=msg, evidence=tuple(ev))
                for i, (kind, msg, ev) in enumerate(results)
            ),
        )
        self.units[(session_id, unit_id)] = check
        return check

    def ledger_unit_check_input(self, session_id: str, unit_id: str) -> LedgerUnitCheckInput:
        if self.fail_load:
            raise RuntimeError("db down")
        return self.units[(session_id, unit_id)]

    def add_ledger_verdicts(self, session_id: str, verdicts: list[LedgerVerdictCreate]) -> int:
        self.writes.append((session_id, list(verdicts)))
        for v in verdicts:
            for key, check in list(self.units.items()):
                crit = tuple(
                    c.model_copy(update={"passes": tuple(sorted({*c.passes, v.pass_}))})
                    if c.criterion_id == v.criterion_id
                    else c
                    for c in check.criteria
                )
                self.units[key] = check.model_copy(update={"criteria": crit})
        return len(verdicts)

    def ledger_units_pending_check(self, session_id: str) -> list[str]:
        return [
            uid
            for (sid, uid), check in self.units.items()
            if sid == session_id and any(not ({"llm", "skip"} & set(c.passes)) for c in check.criteria)
        ]

    def all_verdicts(self) -> list[LedgerVerdictCreate]:
        return [v for _, vs in self.writes for v in vs]


class FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeRouter:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> FakeResponse:
        self.calls.append(kwargs)
        reply = self.replies.pop(0) if self.replies else '{"verdicts": []}'
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply(kwargs)
        return FakeResponse(reply)


def all_met(kwargs: dict[str, Any]) -> str:
    """A reply marking every criterion of the request met."""
    payload = json.loads(kwargs["messages"][0]["content"])
    return json.dumps(
        {
            "verdicts": [
                {"unit": u["unit"], "criterion": c["criterion"], "verdict": "met", "reason": "Shown by the tests."}
                for u in payload["units"]
                for c in u["criteria"]
            ]
        }
    )


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _sample(util: float | None) -> dict[str, Any] | None:
    if util is None:
        return None
    return {"observed_at": time.time(), "windows": {"five_hour": {"utilization": util}}}


@pytest.fixture
def usage() -> dict[str, Any]:
    """A real ``UsageGovernor`` reading a mutable sample, installed as the process governor."""
    holder: dict[str, Any] = {"sample": None}
    usage_governor.reset_for_tests()
    gov = usage_governor.UsageGovernor(sample_source=lambda: holder["sample"], error_source=lambda: None)
    holder["gov"] = gov
    original = usage_governor.get_governor
    usage_governor.get_governor = lambda: gov  # type: ignore[assignment]
    try:
        yield holder
    finally:
        usage_governor.get_governor = original  # type: ignore[assignment]
        usage_governor.reset_for_tests()


@pytest.fixture
def checker(usage: dict[str, Any]) -> tuple[cc._Checker, Clock]:
    clock = Clock()
    chk = cc._install_for_tests(cc._Checker(clock=clock, threaded=False))
    try:
        yield chk, clock
    finally:
        cc.shutdown_for_tests()


def _schedule(db: FakeDB, router: FakeRouter, session_id: str, unit_id: str, roots: list[Path]) -> None:
    cc.schedule_unit_check(state_db=db, router=router, session_id=session_id, unit_id=unit_id, evidence_roots=roots)


# -- pointer_exists --------------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(
        "X = 1\n\nclass Box:\n    def open(self):\n        pass\n\n    @property\n    def size(self):\n"
        "        return 1\n\n    def size(self, v):\n        pass\n\ndef helper():\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mod.py").write_text(
        "import pytest\n\nclass TestBox:\n    def test_open(self):\n        pass\n\n"
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_size(n):\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "notes.md").write_text("# Notes\n", encoding="utf-8")
    return tmp_path


def test_pointer_exists_paths(tree: Path) -> None:
    roots = [tree]
    assert cc.pointer_exists("pkg/mod.py", roots) is True
    assert cc.pointer_exists("pkg\\mod.py", roots) is True
    assert cc.pointer_exists("notes.md", roots) is True
    assert cc.pointer_exists("`pkg/mod.py`", roots) is True
    assert cc.pointer_exists("pkg/mod.py:12", roots) is True
    assert cc.pointer_exists(str(tree / "pkg" / "mod.py"), roots) is True  # absolute, inside a root
    assert cc.pointer_exists("pkg/gone.py", roots) is False
    assert cc.pointer_exists("gone.py", roots) is False
    # A second root also counts.
    other = tree / "pkg"
    assert cc.pointer_exists("mod.py", [tree / "tests", other]) is True


def test_pointer_exists_not_a_pointer(tree: Path) -> None:
    roots = [tree]
    assert cc.pointer_exists("all tests pass", roots) is None
    assert cc.pointer_exists("version 1.2", roots) is None
    assert cc.pointer_exists("1.2", roots) is None
    assert cc.pointer_exists("https://example.com/a.py", roots) is None
    assert cc.pointer_exists("", roots) is None
    assert cc.pointer_exists("TestBox::test_open", roots) is None


def test_pointer_exists_region_ids(tree: Path) -> None:
    roots = [tree]
    assert cc.pointer_exists("pkg/mod.py::Box::open", roots) is True
    assert cc.pointer_exists("pkg/mod.py::Box::size#2", roots) is True
    assert cc.pointer_exists("pkg/mod.py::Box::@shell", roots) is True
    assert cc.pointer_exists("pkg/mod.py::@global", roots) is True
    assert cc.pointer_exists(f"{(tree / 'pkg' / 'mod.py').as_posix()}::helper", roots) is True
    assert cc.pointer_exists("pkg/mod.py::Box::close", roots) is False  # a missing segment
    assert cc.pointer_exists("pkg/mod.py::Bo", roots) is False  # whole words only
    assert cc.pointer_exists("pkg/gone.py::helper", roots) is False
    assert cc.pointer_exists("pkg/::helper", roots) is False  # a directory has no segments
    assert cc.pointer_exists("pkg::helper", roots) is None  # not path-like


def test_pointers_resolve_only_under_the_evidence_roots(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pointers are model output: a UNC path (SMB/NTLM leak on Windows), an absolute path outside the
    roots or a ``..`` escape is never probed on disk and is unverifiable (``None``), not missing."""
    root = tree / "pkg"
    outside = tree / "notes.md"  # exists, but outside the root
    probed: list[str] = []
    real_exists = Path.exists

    def spy(self: Path, *a: Any, **k: Any) -> bool:
        probed.append(str(self))
        return real_exists(self, *a, **k)

    monkeypatch.setattr(Path, "exists", spy)
    for ptr in (
        "\\\\attacker.example\\share\\proof.py",
        "//attacker.example/share/proof.py",
        "\\\\attacker.example\\share\\proof.py::helper",
        "\\\\?\\UNC\\attacker.example\\share\\proof.py",
        str(outside),
        "../notes.md",
        "..\\notes.md",
        "sub/../../notes.md::Notes",
    ):
        assert cc.pointer_exists(ptr, [root]) is None, ptr
    assert not any("attacker" in p for p in probed)
    assert not any(Path(p).name == "notes.md" for p in probed)
    # Inside the root, both forms still resolve.
    assert cc.pointer_exists("mod.py", [root]) is True
    assert cc.pointer_exists(str(root / "mod.py"), [root]) is True
    assert cc.pointer_exists("sub/../mod.py", [root]) is True


def test_unverifiable_pointer_never_blames_a_criterion(tree: Path) -> None:
    db = FakeDB()
    unc = "\\\\attacker.example\\share\\proof.py"
    check = db.add_unit(
        "s1", "u1", ["proof.py is added", "../notes.md updated"], [("result", "ok", [unc, "../notes.md"])]
    )
    assert cc.deterministic_verdicts(check, [tree / "pkg"]) == []


def test_missing_pointer_matches_criteria_on_token_boundaries(tree: Path) -> None:
    db = FakeDB()
    check = db.add_unit(
        "s1",
        "u1",
        [
            "Refactor src/metadata.py to use the cache",  # 'data.py' only inside 'metadata.py'
            "Keep data.pyc out of git",  # glued suffix
            "the my-data.py helper",  # glued with '-'
            "tests/data.py covers the loader",  # mentions it (slash before is a boundary)
            "Add data.py.",  # sentence-final dot is a boundary
            "Region tests/gone.py::Box is new",  # full region pointer
        ],
        [("result", "Done.", ["tests/data.py", "tests/gone.py::Box"])],
    )
    by_id = {v.criterion_id: v.reason for v in cc.deterministic_verdicts(check, [tree])}
    assert set(by_id) == {"u1-c3", "u1-c4", "u1-c5"}
    assert by_id["u1-c3"] == "Evidence pointer not found: tests/data.py"


def test_pointer_exists_pytest_ids(tree: Path) -> None:
    roots = [tree]
    assert cc.pointer_exists("tests/test_mod.py::TestBox::test_open", roots) is True
    assert cc.pointer_exists("tests/test_mod.py::test_size[1]", roots) is True
    assert cc.pointer_exists("tests/test_mod.py::test_size[n-2]", roots) is True
    assert cc.pointer_exists("tests/test_mod.py::test_missing[1]", roots) is False


def test_pointer_exists_large_file_skips_segment_check(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "MAX_READ_BYTES", 8)
    assert cc.pointer_exists("pkg/mod.py::NoSuchName", [tree]) is True


# -- deterministic pass ----------------------------------------------------------------------------


def test_det_unmet_only_for_a_mentioned_missing_pointer(tree: Path) -> None:
    db = FakeDB()
    check = db.add_unit(
        "s1",
        "u1",
        [
            "gone.py is added",  # mentions the missing pointer by basename
            "pkg/mod.py keeps Box.open",  # mentions an existing pointer
            "the behaviour is documented",  # mentions nothing
            "src/gone.py is wired",  # mentions it, but already settled by the LLM
            "pkg/mod.py::Box::close exists",  # full region id, missing segment
            "gone2.py defines f",  # a region id whose whole file is missing: the basename counts
        ],
        [
            (
                "result",
                "Done.",
                ["src/gone.py", "pkg/mod.py", "pkg/mod.py::Box::close", "src/gone2.py::f", "not a pointer"],
            )
        ],
        passes={3: ("llm",)},
    )
    verdicts = cc.deterministic_verdicts(check, [tree])
    by_id = {v.criterion_id: v for v in verdicts}
    assert set(by_id) == {"u1-c0", "u1-c4", "u1-c5"}
    assert all(v.verdict == "unmet" and v.pass_ == "det" for v in verdicts)
    assert by_id["u1-c0"].reason == "Evidence pointer not found: src/gone.py"
    assert "met" not in {v.verdict for v in verdicts}


def test_det_never_writes_met_when_everything_exists(tree: Path) -> None:
    db = FakeDB()
    check = db.add_unit("s1", "u1", ["pkg/mod.py has helper"], [("result", "ok", ["pkg/mod.py::helper"])])
    assert cc.deterministic_verdicts(check, [tree]) == []


# -- the call, batching and parse ------------------------------------------------------------------


def test_two_units_batch_into_one_call(checker: tuple[cc._Checker, Clock], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a works", "gone.py exists"], [("result", "A done.", ["gone.py", "pkg/mod.py"])])
    db.add_unit("s1", "u2", ["b works"], [("sub_result", "B done.", [])])
    router = FakeRouter(all_met)
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += 1.0
    _schedule(db, router, "s1", "u2", [tree])
    clock.t += 0.9
    assert chk.process_due() == 0  # u1's window has not closed yet
    assert router.calls == []
    clock.t += 0.2
    assert chk.process_due() == 1
    assert len(router.calls) == 1

    call = router.calls[0]
    assert call["role"] == "contract"
    assert call["system"] == load_prompt("contract_check.md")
    assert "session_key" not in call and "session_id" not in call
    assert call["structured"] == json.loads(load_prompt("contract_verdict.schema.json")) and "extra" not in call
    payload = json.loads(call["messages"][0]["content"])
    assert [u["unit"] for u in payload["units"]] == [0, 1]
    u0 = payload["units"][0]
    assert u0["contract"] == {"title": "Contract u1", "detail": "Do the u1 work."}
    assert u0["results"][0]["evidence"] == [{"ptr": "gone.py", "exists": False}, {"ptr": "pkg/mod.py", "exists": True}]
    assert u0["criteria"][1]["det"] == "unmet: Evidence pointer not found: gone.py"
    assert "det" not in u0["criteria"][0]

    det = [v for v in db.all_verdicts() if v.pass_ == "det"]
    llm = [v for v in db.all_verdicts() if v.pass_ == "llm"]
    assert [(v.criterion_id, v.verdict) for v in det] == [("u1-c1", "unmet")]
    assert sorted(v.criterion_id for v in llm) == ["u1-c0", "u1-c1", "u2-c0"]
    assert {v.verdict for v in llm} == {"met"}
    assert chk.pending() == 0


def test_criteria_omitted_by_the_reply_are_settled_not_left_pending(
    checker: tuple[cc._Checker, Clock], tree: Path
) -> None:
    """A reply that skips some criteria settles them at once (``skip``: ``unknown``, or ``unmet`` when
    the deterministic pass found them unmet), so no sweep ever re-spends a call on them."""
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a works", "b works", "gone.py exists"], [("result", "ok", ["gone.py"])])
    db.add_unit("s1", "u2", ["c works", "d works"], [])
    reply = json.dumps(
        {
            "verdicts": [
                {"unit": 0, "criterion": 0, "verdict": "met", "reason": "ok"},
                {"unit": 1, "criterion": 1, "verdict": "unmet", "reason": "no"},
            ]
        }
    )
    router = FakeRouter(reply)
    _schedule(db, router, "s1", "u1", [tree])
    _schedule(db, router, "s1", "u2", [tree])
    clock.t += cc.BATCH_WINDOW_S + 0.1
    assert chk.process_due() == 1 and len(router.calls) == 1
    final = {v.criterion_id: (v.verdict, v.pass_) for v in db.all_verdicts() if v.pass_ in ("llm", "skip")}
    assert final == {
        "u1-c0": ("met", "llm"),
        "u1-c1": ("unknown", "skip"),
        "u1-c2": ("unmet", "skip"),
        "u2-c0": ("unknown", "skip"),
        "u2-c1": ("unmet", "llm"),
    }
    assert all(cc.REASON_OMITTED in v.reason for v in db.all_verdicts() if v.pass_ == "skip")
    assert chk.pending() == 0
    # Nothing is left for a restart sweep: re-scheduling makes no new call.
    _schedule(db, router, "s1", "u1", [tree])
    _schedule(db, router, "s1", "u2", [tree])
    clock.t += cc.BATCH_WINDOW_S + 0.1
    chk.process_due()
    assert len(router.calls) == 1


def test_different_sessions_get_separate_calls(checker: tuple[cc._Checker, Clock], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a"], [])
    db.add_unit("s2", "u2", ["b"], [])
    router = FakeRouter(all_met, all_met)
    _schedule(db, router, "s1", "u1", [tree])
    _schedule(db, router, "s2", "u2", [tree])
    _schedule(db, router, "s1", "u1", [tree])  # a duplicate is dropped
    clock.t += cc.BATCH_WINDOW_S
    assert chk.process_due() == 2
    assert len(router.calls) == 2


def test_settled_unit_makes_no_call(checker: tuple[cc._Checker, Clock], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a", "b"], [], passes={0: ("llm",), 1: ("det", "skip")})
    router = FakeRouter()
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += 5
    chk.process_due()
    assert router.calls == [] and db.writes == []


def test_parse_verdicts_validates_by_hand() -> None:
    text = (
        "```json\n"
        + json.dumps(
            {
                "verdicts": [
                    {"unit": 0, "criterion": 0, "verdict": "MET", "reason": " fine "},
                    {"unit": 0, "criterion": 0, "verdict": "unmet", "reason": "dup ignored"},
                    {"unit": 0, "criterion": 1, "verdict": "probably", "reason": "x"},
                    {"unit": 1, "criterion": 0, "verdict": "met", "reason": "unknown unit"},
                    {"unit": 0, "criterion": 9, "verdict": "met", "reason": "unknown criterion"},
                    {"unit": True, "criterion": 0, "verdict": "met", "reason": "bool index"},
                    "junk",
                ]
            }
        )
        + "\n```"
    )
    assert cc.parse_verdicts(text, [2]) == {(0, 0): ("met", "fine"), (0, 1): ("unknown", "x")}
    with pytest.raises(ValueError):
        cc.parse_verdicts("no json here", [1])
    with pytest.raises(ValueError):
        cc.parse_verdicts('{"other": []}', [1])


# -- governor --------------------------------------------------------------------------------------


def test_soft_defers_then_a_governor_reset_runs_the_call(
    checker: tuple[cc._Checker, Clock], usage: dict[str, Any], tree: Path
) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a"], [])
    router = FakeRouter(all_met)
    usage["sample"] = _sample(0.85)
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()
    assert router.calls == []
    assert db.writes == []
    assert chk.pending() == 1
    assert cc.STATS["deferred"] == 1

    gov = usage["gov"]
    gov.evaluate()  # ok -> soft: the soft event wakes the job, but the level is still soft
    chk.process_due()
    assert router.calls == []

    usage["sample"] = _sample(0.10)
    gov.evaluate()  # soft -> ok emits "reset": the deferred job becomes due without the 60 s wait
    assert chk.process_due() == 1
    assert len(router.calls) == 1
    assert [v.pass_ for v in db.all_verdicts()] == ["llm"]


def test_soft_defer_retries_on_the_timer(checker: tuple[cc._Checker, Clock], usage: dict[str, Any], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a"], [])
    router = FakeRouter(all_met)
    usage["sample"] = _sample(0.90)
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()
    usage["sample"] = _sample(0.20)  # dropped, but no governor event fired
    clock.t += cc.RETRY_S - 1
    assert chk.process_due() == 0
    clock.t += 1
    assert chk.process_due() == 1
    assert len(router.calls) == 1


def test_hard_writes_skip_unknown(checker: tuple[cc._Checker, Clock], usage: dict[str, Any], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a", "gone.py added", "c"], [("result", "r", ["gone.py"])], passes={2: ("llm",)})
    router = FakeRouter()
    usage["sample"] = _sample(0.97)
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()
    assert router.calls == []
    skip = {v.criterion_id: v for v in db.all_verdicts() if v.pass_ == "skip"}
    assert set(skip) == {"u1-c0", "u1-c1"}  # c2 already has an llm verdict
    assert skip["u1-c0"].verdict == "unknown"
    assert skip["u1-c0"].reason == cc.REASON_HARD
    # The newer skip node must not hide the deterministic unmet.
    assert skip["u1-c1"].verdict == "unmet"
    assert skip["u1-c1"].reason.startswith(cc.REASON_HARD)
    assert chk.pending() == 0


# -- failure ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("first,second", [("not json", "{still not"), (RuntimeError("boom"), RuntimeError("boom"))])
def test_failure_retries_once_then_writes_unknown(
    checker: tuple[cc._Checker, Clock], tree: Path, first: Any, second: Any
) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a", "b"], [])
    router = FakeRouter(first, second)
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()
    assert len(router.calls) == 1
    assert db.writes == []  # nothing written on the first failure
    assert chk.pending() == 1
    clock.t += cc.RETRY_S - 1
    chk.process_due()
    assert len(router.calls) == 1
    clock.t += 1
    chk.process_due()
    assert len(router.calls) == 2
    verdicts = db.all_verdicts()
    assert [(v.verdict, v.pass_, v.reason) for v in verdicts] == [("unknown", "skip", cc.REASON_FAILED)] * 2
    assert cc.STATS["failures"] == 2
    assert chk.pending() == 0


def test_retry_success_writes_llm(checker: tuple[cc._Checker, Clock], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a"], [])
    router = FakeRouter("garbage", all_met)
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()
    clock.t += cc.RETRY_S
    chk.process_due()
    assert [(v.verdict, v.pass_) for v in db.all_verdicts()] == [("met", "llm")]


def test_a_failing_store_never_raises(checker: tuple[cc._Checker, Clock], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.fail_load = True
    router = FakeRouter()
    _schedule(db, router, "s1", "u1", [tree])
    clock.t += cc.BATCH_WINDOW_S
    assert chk.process_due() == 1
    assert router.calls == []
    # A store without the API at all.
    cc.schedule_unit_check(state_db=object(), router=router, session_id="s1", unit_id="u9", evidence_roots=[tree])
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()


# -- sweep -----------------------------------------------------------------------------------------


def test_sweep_pending_requeues_unsettled_units(checker: tuple[cc._Checker, Clock], tree: Path) -> None:
    chk, clock = checker
    db = FakeDB()
    db.add_unit("s1", "u1", ["a"], [])
    db.add_unit("s1", "u2", ["b"], [], passes={0: ("llm",)})
    db.add_unit("s2", "u3", ["c"], [])
    router = FakeRouter(all_met)
    assert cc.sweep_pending(state_db=db, router=router, session_id="s1", evidence_roots=[tree]) == 1
    clock.t += cc.BATCH_WINDOW_S
    chk.process_due()
    assert [v.criterion_id for v in db.all_verdicts()] == ["u1-c0"]
    assert cc.sweep_pending(state_db=object(), router=router, session_id="s1", evidence_roots=[tree]) == 0


# -- never blocks the caller -----------------------------------------------------------------------


def test_schedule_returns_at_once_while_the_worker_is_busy(usage: dict[str, Any], tree: Path) -> None:
    release = threading.Event()
    entered = threading.Event()
    db = FakeDB()
    db.add_unit("s1", "u1", ["a"], [])
    db.add_unit("s1", "u2", ["b"], [])

    def slow(kwargs: dict[str, Any]) -> str:
        entered.set()
        release.wait(10)
        return all_met(kwargs)

    router = FakeRouter(slow, all_met)
    cc._install_for_tests(cc._Checker(window_s=0.0))
    try:
        _schedule(db, router, "s1", "u1", [tree])
        assert entered.wait(10)  # the worker is now inside the (blocked) call
        started = time.monotonic()
        _schedule(db, router, "s1", "u2", [tree])
        assert time.monotonic() - started < 0.5
        assert db.all_verdicts() == []
        release.set()
        deadline = time.monotonic() + 10
        while len(db.all_verdicts()) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sorted(v.criterion_id for v in db.all_verdicts()) == ["u1-c0", "u2-c0"]
    finally:
        release.set()
        cc.shutdown_for_tests()


# -- model-facing text: single homes ---------------------------------------------------------------


def test_prompt_and_schema_load_and_have_one_home() -> None:
    prompt = cc.system_prompt()
    schema = cc.verdict_schema()
    assert prompt == load_prompt("contract_check.md")
    assert list(schema["properties"]) == ["verdicts"]
    item = schema["properties"]["verdicts"]["items"]
    assert list(item["properties"]) == ["unit", "criterion", "verdict", "reason"]
    assert tuple(item["properties"]["verdict"]["enum"]) == LEDGER_VERDICTS

    descriptions = [schema["properties"]["verdicts"]["description"]] + [
        p["description"] for p in item["properties"].values()
    ]
    needles = [line.strip() for line in prompt.splitlines() if len(line.strip()) > 40] + descriptions
    homes = {
        (REPO / "scigent" / "prompts" / "contract_check.md").resolve(),
        (REPO / "scigent" / "prompts" / "contract_verdict.schema.json").resolve(),
    }
    offenders = []
    for path in (REPO / "scigent").rglob("*"):
        if path.suffix not in {".py", ".md", ".json", ".yaml", ".yml", ".txt"} or path.resolve() in homes:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        offenders += [f"{path}: {n[:40]}" for n in needles if n in text]
    assert offenders == []
