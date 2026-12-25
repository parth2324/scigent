"""Ledger v2 end to end (mocked SDK only; see ``tests/support/ledger_v2_e2e.py``).

criteria -> refinement -> result -> result -> new criteria: the switch-over closes unit 1 into one
``unit`` node, the deterministic pass marks the criterion whose evidence pointer is missing unmet,
and the async contract check is deferred while usage is above the soft line, then runs through the
router's ``contract`` role and appends the verdicts. A quick result with no open unit and a malformed
structured output leave the ledger alone.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from support.ledger_v2_e2e import (  # noqa: E402
    CRIT_NEXT,
    CRIT_V1,
    CRIT_V2,
    FIT_CRITERION,
    REPORT_CRITERION,
    RESULT_1,
    RESULT_2,
    Harness,
    ScriptedClient,
    harness,
    make_tree,
    plain_turn,
    reply_turn,
    usage_sample,
    verdict_reply,
)

from scigent.kernel import contract_checker  # noqa: E402
from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL  # noqa: E402
from scigent.state.session_ledger import latest_verdicts, unit_tally  # noqa: E402

S = "root"


def _active(view: Any, kind: str) -> list[Any]:
    return [n for n in view.nodes if n.kind == kind and n.status != "superseded"]


def _contract_calls() -> list[dict[str, Any]]:
    # The contract role runs on Haiku; the worker never does (identify calls by model, not schema).
    return [s for s in ScriptedClient.seen if "haiku" in str(s["options"].model)]


def _turn(h: Harness, env: dict[str, Any], tool_id: str) -> None:
    resp, chunks = h.turn_once(S, reply_turn(env, tool_id=tool_id))
    assert resp.text == env["msg"] and resp.reply_envelopes == [env]
    assert "".join(chunks) == env["msg"]  # streamed live from the partial JSON, nothing twice
    assert len(chunks) > 1 and not any('"kind"' in c or '"info"' in c for c in chunks)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return make_tree(tmp_path)


def test_full_unit_lifecycle_through_router_provider_store_and_checker(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with harness(tree, monkeypatch) as h:
        # T1 opens unit 1: contract + criteria v1 + one criterion.
        _turn(h, CRIT_V1, "t0")
        st = h.state(S)
        assert st.open_contract is not None and st.criteria_version_number == 1 and len(st.criteria) == 1
        contract_id = st.open_contract.node_id
        opts = ScriptedClient.seen[-1]["options"]
        assert opts.output_format is not None and opts.include_partial_messages is True
        assert STRUCTURED_OUTPUT_TOOL in opts.allowed_tools
        # 1M context is on: the worker model is wired with ``[1m]``, the Haiku contract model never is.
        assert h.router.resolve("worker")[1].endswith("[1m]")
        assert "haiku" in h.router.resolve("contract")[1] and "[1m]" not in h.router.resolve("contract")[1]

        # T2 refines (no results yet): v2 appended, v1 superseded, same contract.
        _turn(h, CRIT_V2, "t1")
        st = h.state(S)
        assert st.open_contract.node_id == contract_id and st.criteria_version_number == 2
        assert [c.title for c in st.criteria] == [FIT_CRITERION, REPORT_CRITERION]
        assert len([n for n in h.view(S).nodes if n.kind == "criteria"]) == 2  # append-only

        # T3, T4 attach two results; the unit stays open (collapse waits for the switch-over). Each
        # attach queues the open unit's progress check (one job: the second is the same unit).
        _turn(h, RESULT_1, "t2")
        _turn(h, RESULT_2, "t3")
        st = h.state(S)
        assert st.open_contract.node_id == contract_id and st.result_count == 2
        assert not _active(h.view(S), "unit") and h.checker.pending() == 1

        # T5: new criteria after >= 1 result -> switch-over: unit 1 closes into ONE node, unit 2 opens.
        h.usage["sample"] = usage_sample(0.85)  # above the soft line before the check can run
        h.governor.evaluate()
        _turn(h, CRIT_NEXT, "t4")
        view = h.view(S)
        (unit,) = _active(view, "unit")
        old = next(n for n in view.nodes if n.node_id == contract_id)
        assert old.folded_into == unit.node_id and old.status == "resolved"
        st = h.state(S)
        assert st.open_contract is not None and st.open_contract.node_id != contract_id
        assert [c.title for c in st.criteria] == ["figures/residuals.png exists"]
        # scheduled by the kernel seam, not run on the turn (+ the open-unit check, which yields to it)
        assert h.checker.pending() == 2

        # Async check, SOFT: the deterministic pass writes its unmet; the model call is deferred.
        criteria = {c.text: c.criterion_id for c in h.db.ledger_unit_check_input(S, unit.node_id).criteria}
        fit, report = criteria[FIT_CRITERION], criteria[REPORT_CRITERION]
        h.clock.t += contract_checker.BATCH_WINDOW_S
        h.checker.process_due()
        assert _contract_calls() == []
        latest = latest_verdicts(h.view(S).nodes)
        assert latest[report].title == "unmet" and "analysis/report.md" in latest[report].detail
        assert fit not in latest  # an existing pointer settles nothing on its own
        assert h.checker.pending() == 1

        # Usage drops: the governor's reset event makes the deferred job due without the 60 s wait.
        ScriptedClient.scripts.append(verdict_reply())
        h.usage["sample"] = usage_sample(0.10)
        h.governor.evaluate()
        assert h.checker.process_due() == 1
        (call,) = _contract_calls()
        # The provider declares the enforced reply-schema seam: the verdict schema is enforced, not prompted.
        assert "haiku" in call["options"].model
        assert call["options"].output_format == {"type": "json_schema", "schema": contract_checker.verdict_schema()}
        view = h.view(S)
        latest = latest_verdicts(view.nodes)
        assert latest[fit].title == "met" and latest[report].title == "unmet"
        assert unit_tally(view.nodes, unit.node_id)[:2] == (1, 1)
        assert h.db.ledger_units_pending_check(S) == []


def test_quick_result_without_an_open_unit_leaves_the_ledger_untouched(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with harness(tree, monkeypatch) as h:
        h.session("quick")
        before = h.db.get_ledger_revision("quick")
        resp, chunks = h.turn_once("quick", reply_turn(RESULT_1, tool_id="q1"))
        assert resp.text == RESULT_1["msg"] and "".join(chunks) == RESULT_1["msg"]
        assert h.db.get_ledger_revision("quick") == before and h.view("quick").nodes == ()


@pytest.mark.parametrize("structured", [None, "not an object", {"kind": "bogus", "msg": "x", "info": []}])
def test_malformed_structured_output_falls_back_to_plain_text(
    tree: Path, monkeypatch: pytest.MonkeyPatch, structured: Any
) -> None:
    with harness(tree, monkeypatch) as h:
        resp, chunks = h.turn_once("plain", plain_turn("Plain answer.", structured=structured))
        assert resp.reply_envelopes == [] and resp.text == "Plain answer." and chunks == ["Plain answer."]
        assert h.view("plain").nodes == ()
