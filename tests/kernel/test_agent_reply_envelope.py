"""Ledger v2 kernel wiring (LEDGER_V2_PLAN.md section 4.2): asking for the reply envelope on root
worker sends only, feeding a completed turn's envelopes to ``kernel.ledger_units`` and scheduling the
async contract check when a unit closes.

Agents are attribute shells (``__new__``). ``scigent.model.reply_envelope`` (B2) and
``scigent.kernel.contract_checker`` (B4) are replaced by small fakes, so this runs whether or not
those modules have landed. No model call.
"""

from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import scigent.kernel as kernel_pkg
import scigent.model as model_pkg
from scigent.kernel import ledger_units
from scigent.kernel.agent import ScigentAgent

SCHEMA = {"type": "object", "properties": {"kind": {}, "msg": {}, "info": {}}}


def _home_roots(tmp_path: Path) -> list[Path]:
    return [tmp_path / "home" / "scratchpad", tmp_path / "home" / "artifacts"]


def _install(monkeypatch: pytest.MonkeyPatch, package: Any, dotted: str, module: types.ModuleType) -> None:
    monkeypatch.setitem(sys.modules, dotted, module)
    monkeypatch.setattr(package, dotted.rsplit(".", 1)[1], module, raising=False)


@pytest.fixture
def envelope_mod(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    mod = types.ModuleType("scigent.model.reply_envelope")

    def parse_envelope(obj: Any) -> Any:
        if isinstance(obj, dict) and isinstance(obj.get("kind"), str) and isinstance(obj.get("msg"), str):
            return SimpleNamespace(kind=obj["kind"], msg=obj["msg"], info=tuple(obj.get("info") or ()))
        return None

    mod.reply_schema = lambda: dict(SCHEMA)  # type: ignore[attr-defined]
    mod.parse_envelope = parse_envelope  # type: ignore[attr-defined]
    _install(monkeypatch, model_pkg, "scigent.model.reply_envelope", mod)
    return mod


@pytest.fixture
def checker_mod(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    mod = types.ModuleType("scigent.kernel.contract_checker")
    mod.calls = []  # type: ignore[attr-defined]
    mod.sweeps = []  # type: ignore[attr-defined]
    mod.schedule_unit_check = lambda **kw: mod.calls.append(kw)  # type: ignore[attr-defined]
    mod.sweep_pending = lambda **kw: mod.sweeps.append(kw) or 0  # type: ignore[attr-defined]
    _install(monkeypatch, kernel_pkg, "scigent.kernel.contract_checker", mod)
    return mod


class _DB:
    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self.row


def _agent(
    tmp_path: Path,
    *,
    parent: str | None = None,
    delegate: bool = False,
    unattended: bool = False,
    row: dict[str, Any] | None = None,
) -> Any:
    agent = ScigentAgent.__new__(ScigentAgent)
    agent.session_id = "S1"
    agent.parent_session_id = parent
    agent._session_is_delegate = delegate
    agent.state_db = _DB(row)
    agent.router = object()
    agent.session_home = tmp_path / "home"
    agent._turn_id = 4
    agent._turn_user_message_id = 42
    agent._turn_unattended = unattended
    return agent


# ---------------------------------------------------------------- asking for the envelope


def test_reply_envelope_is_wanted_for_every_root_worker_send(tmp_path: Path) -> None:
    # DECISIONS 2026-12-24 "Ledger v2 follow-ups": the text-only hand-back carries the schema too, so
    # whether a send has it depends only on role and session, never on the send mode.
    root = _agent(tmp_path)
    assert root._wants_reply_envelope("worker")
    assert "suppress_tools" not in inspect.signature(ScigentAgent._wants_reply_envelope).parameters
    assert "tool_mode" not in inspect.signature(ScigentAgent._with_reply_schema).parameters
    assert not root._wants_reply_envelope("compression")
    assert not _agent(tmp_path, parent="P1")._wants_reply_envelope("worker")
    assert not _agent(tmp_path, delegate=True)._wants_reply_envelope("worker")


def test_with_reply_schema_sets_the_key_only_when_wanted(tmp_path: Path, envelope_mod: types.ModuleType) -> None:
    assert _agent(tmp_path)._with_reply_schema({"cwd": "x"}, "worker") == {"cwd": "x", "reply_schema": SCHEMA}
    assert _agent(tmp_path, delegate=True)._with_reply_schema({"cwd": "x"}, "worker") == {"cwd": "x"}
    assert _agent(tmp_path, parent="P1")._with_reply_schema({}, "worker") == {}


def test_missing_schema_module_degrades_to_a_plain_send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = types.ModuleType("scigent.model.reply_envelope")  # no reply_schema attribute
    _install(monkeypatch, model_pkg, "scigent.model.reply_envelope", broken)
    assert _agent(tmp_path)._with_reply_schema({"cwd": "x"}, "worker") == {"cwd": "x"}


def test_both_worker_extra_build_sites_in_call_llm_ask_for_the_envelope() -> None:
    source = inspect.getsource(ScigentAgent._call_llm)
    assert source.count("self._with_reply_schema(") == 2
    assert source.count("self._worker_extra()") == 2  # each wrapped by the helper, none bare
    for chunk in source.split("self._worker_extra()")[:-1]:
        assert chunk.rstrip().endswith("self._with_reply_schema(")
    # The text-only hand-back asks too (one schema for every root send: no fingerprint change).
    text_only = inspect.getsource(ScigentAgent._call_llm_text_only)
    assert "self._with_reply_schema(self._worker_extra(), role)" in text_only
    assert text_only.count("self._worker_extra()") == 1


@pytest.mark.parametrize("kind", ["result", "update", "question", "criteria"])
def test_budget_pause_records_the_last_envelope_as_an_update(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # DECISIONS 2026-12-24 "No wrap-up": the exhausted turn's LAST envelope is posted as kind=update.
    pytest.importorskip("scigent.model.reply_envelope")
    seen: list[Any] = []
    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", lambda db, sid, envs, **kw: seen.extend(envs))
    response = SimpleNamespace(
        reply_envelopes=[{"kind": "update", "msg": "first", "info": []}, {"kind": kind, "msg": "last", "info": ["x"]}]
    )
    text = _agent(tmp_path)._post_budget_update(response, "prose", 7)
    assert text == "prose"
    assert [(e.kind, e.msg, e.info) for e in seen] == [("update", "last", ())]


def test_budget_pause_without_a_reply_posts_the_deterministic_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("scigent.model.reply_envelope")
    from scigent.runtime.park import budget_pause_update

    seen: list[Any] = []
    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", lambda db, sid, envs, **kw: seen.extend(envs))
    text = _agent(tmp_path)._post_budget_update(SimpleNamespace(reply_envelopes=[]), "  ", 3)
    assert text == budget_pause_update(3)
    assert [(e.kind, e.msg) for e in seen] == [("update", budget_pause_update(3))]


def test_kernel_applies_envelopes_on_accepted_completion_before_leaving_the_loop() -> None:
    source = inspect.getsource(ScigentAgent._kernel)
    accept = source.index("ContinuationAction.ACCEPT_COMPLETION:")
    apply_at = source.index("self._apply_reply_envelopes(response)", accept)
    assert source.index("self.checkpoint_completed_iteration()", accept) < apply_at
    assert apply_at < source.index("break", apply_at)
    assert source.count("self._apply_reply_envelopes(") == 1


# ---------------------------------------------------------------- applying the envelope


def test_apply_parses_envelopes_and_hands_them_to_ledger_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, envelope_mod: types.ModuleType
) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ledger_units,
        "apply_reply_envelopes",
        lambda db, sid, envs, **kw: seen.append({"db": db, "sid": sid, "envs": envs, **kw}),
    )
    agent = _agent(tmp_path)
    response = SimpleNamespace(
        reply_envelopes=[
            {"kind": "criteria", "msg": "Do X", "info": ["x works"]},
            {"kind": 3, "msg": "invalid"},
            {"kind": "result", "msg": "Done", "info": ["src/x.py"]},
        ]
    )
    agent._apply_reply_envelopes(response)
    [call] = seen
    assert call["db"] is agent.state_db and call["sid"] == "S1"
    assert [(e.kind, e.msg, e.info) for e in call["envs"]] == [
        ("criteria", "Do X", ("x works",)),
        ("result", "Done", ("src/x.py",)),
    ]
    assert (call["turn_id"], call["message_id"], call["user_turn"]) == (4, 42, True)
    assert call["on_unit_closed"] == agent._schedule_contract_check
    assert call["on_result_attached"] == agent._schedule_contract_check  # live progress check


def test_headless_wake_is_not_a_user_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, envelope_mod: types.ModuleType
) -> None:
    seen: list[bool] = []
    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", lambda *a, **kw: seen.append(kw["user_turn"]))
    _agent(tmp_path, unattended=True)._apply_reply_envelopes(
        SimpleNamespace(reply_envelopes=[{"kind": "update", "msg": "fyi"}])
    )
    assert seen == [False]


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(),  # a provider without the field
        SimpleNamespace(reply_envelopes=[]),  # no structured output this turn
        SimpleNamespace(reply_envelopes=[{"kind": 1}]),  # nothing valid
    ],
)
def test_no_valid_envelope_means_no_ledger_call(
    response: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, envelope_mod: types.ModuleType
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", lambda *a, **kw: called.append(a))
    _agent(tmp_path)._apply_reply_envelopes(response)
    assert called == []


def test_apply_failure_never_fails_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, envelope_mod: types.ModuleType
) -> None:
    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", boom)
    _agent(tmp_path)._apply_reply_envelopes(SimpleNamespace(reply_envelopes=[{"kind": "result", "msg": "x"}]))


def test_apply_with_the_real_parser_when_b2_has_landed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = pytest.importorskip("scigent.model.reply_envelope")
    seen: list[Any] = []
    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", lambda db, sid, envs, **kw: seen.extend(envs))
    _agent(tmp_path)._apply_reply_envelopes(
        SimpleNamespace(reply_envelopes=[{"kind": "result", "msg": "ok", "info": []}, {"kind": "nope"}])
    )
    assert [type(e) for e in seen] == [real.ReplyEnvelope] and seen[0].msg == "ok"


# ---------------------------------------------------------------- scheduling the contract check


def test_schedule_contract_check_passes_active_dir_then_scratchpad_and_artifacts(
    tmp_path: Path, checker_mod: types.ModuleType
) -> None:
    agent = _agent(tmp_path, row={"active_dir": str(tmp_path / "repo")})
    agent._schedule_contract_check("u1")
    [call] = checker_mod.calls
    assert call["state_db"] is agent.state_db and call["router"] is agent.router
    assert (call["session_id"], call["unit_id"]) == ("S1", "u1")
    assert call["evidence_roots"] == [tmp_path / "repo", *_home_roots(tmp_path)]


def test_evidence_roots_without_active_dir_or_row(tmp_path: Path) -> None:
    assert _agent(tmp_path, row={"active_dir": None})._evidence_roots() == _home_roots(tmp_path)
    assert _agent(tmp_path, row=None)._evidence_roots() == _home_roots(tmp_path)

    class Broken(_DB):
        def get_session(self, session_id: str) -> dict[str, Any] | None:
            raise RuntimeError("db down")

    agent = _agent(tmp_path)
    agent.state_db = Broken()
    assert agent._evidence_roots() == _home_roots(tmp_path)


def test_schedule_and_sweep_never_raise(tmp_path: Path, checker_mod: types.ModuleType) -> None:
    def boom(**_: Any) -> None:
        raise RuntimeError("checker down")

    checker_mod.schedule_unit_check = boom  # type: ignore[attr-defined]
    checker_mod.sweep_pending = boom  # type: ignore[attr-defined]
    agent = _agent(tmp_path)
    agent._schedule_contract_check("u1")
    agent._sweep_contract_checks()


def test_sweep_passes_the_session_and_roots(tmp_path: Path, checker_mod: types.ModuleType) -> None:
    agent = _agent(tmp_path)
    agent._sweep_contract_checks()
    [call] = checker_mod.sweeps
    assert call["session_id"] == "S1" and call["evidence_roots"] == _home_roots(tmp_path)


def test_construction_sweeps_root_sessions_only() -> None:
    source = inspect.getsource(ScigentAgent.__init__)
    at = source.index("self._sweep_contract_checks()")
    guard = source.rindex("if ", 0, at)
    assert "self.parent_session_id is None and not self._session_is_delegate" in source[guard:at]


def test_closed_unit_reaches_the_checker_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    envelope_mod: types.ModuleType,
    checker_mod: types.ModuleType,
) -> None:
    """Real ``ledger_units`` over a fake store: a switch-over schedules exactly one check."""

    class Store(_DB):
        def get_ledger_unit_state(self, session_id: str) -> Any:
            return SimpleNamespace(
                open_contract=SimpleNamespace(node_id="c1"),
                criteria_version_number=1,
                result_count=1,
                open_question_ids=(),
            )

        def apply_ledger_unit_plan(self, session_id: str, plan: Any) -> Any:
            self.plan = plan
            return SimpleNamespace(closed_unit_id="u1" if plan.close_contract_id else None)

    from kernel.test_ledger_units import _STANDINS

    from scigent.state import session_ledger as SL

    for name, standin in _STANDINS.items():  # B1 plan types, only where not landed yet
        if not hasattr(SL, name):
            monkeypatch.setattr(SL, name, standin, raising=False)
    agent = _agent(tmp_path)
    agent.state_db = Store()
    agent._apply_reply_envelopes(SimpleNamespace(reply_envelopes=[{"kind": "criteria", "msg": "B", "info": ["b"]}]))
    assert agent.state_db.plan.close_contract_id == "c1"
    assert [c["unit_id"] for c in checker_mod.calls] == ["u1"]
