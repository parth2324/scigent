"""DECISIONS 2026-12-24 "No wrap-up; project memory in the prompt": iteration-budget exhaustion PAUSES
the session like a park (checkpoint + ``paused_budget`` + the turn's last update), with no extra model
call, and stays resumable by the user (next message) or, for a delegated child, by its parent.

Agents are attribute shells (``__new__``) driving the real ``_kernel``; the store is the sqlite StateDB
harness. No model call (the worker call is a counting double).
"""

from __future__ import annotations

import inspect
import re
import types
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.delegation import spawn
from scigent.kernel import ledger_units
from scigent.kernel.agent import ScigentAgent, WorkerContract
from scigent.kernel.budget import IterationBudget
from scigent.kernel.continuation import ContinuationAction, ContinuationContext, ContinuationPolicy
from scigent.runtime import park

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Any:
    state_db = make_sqlite_state_db()
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: state_db)
    yield state_db
    state_db._engine.dispose()  # type: ignore[attr-defined]


@pytest.fixture
def envelopes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []
    monkeypatch.setattr(ledger_units, "apply_reply_envelopes", lambda db, sid, envs, **kw: seen.extend(envs))
    return seen


def _add(db: Any, sid: str, *, parent: str | None = None, status: str = "active") -> None:
    add_session(db, sid)
    with db._engine.begin() as conn:
        conn.execute(
            sa.text("UPDATE sessions SET parent_session_id = :p, spawn_kind = :k, status = :s WHERE id = :id"),
            {"p": parent, "k": "delegate" if parent else None, "s": status, "id": sid},
        )


def _status(db: Any, sid: str) -> str | None:
    return (db.get_session(sid) or {}).get("status")


def _response(*, text: str = "", tool_calls: list[dict[str, Any]] | None = None, envelopes: Any = None) -> Any:
    return SimpleNamespace(
        text=text,
        tool_calls=tool_calls or [],
        thinking=None,
        thinking_duration_s=None,
        tool_events=[],
        reply_envelopes=envelopes or [],
        call_id="c",
        raw={},
    )


def _kernel_agent(db: Any, responses: list[Any], *, sid: str = "S1") -> Any:
    """A shell that runs the REAL ``_kernel`` with a counting worker double."""
    agent = ScigentAgent.__new__(ScigentAgent)
    agent.session_id = sid
    agent.state_db = db
    agent.active_agent_id = "host"
    agent.parent_session_id = None
    agent._session_is_delegate = False
    agent._worker_contract = WorkerContract(owns_tool_loop=True)
    agent._interrupt_requested = False
    agent._turn_id = 0
    agent._turn_user_message_id = None
    agent._turn_unattended = False
    agent._turn_budget_paused = False
    agent._kernel_tool_gate = None
    agent._pending_tool_result_skill_bodies = []
    agent._last_auto_skill_loads = {}
    agent._governor = SimpleNamespace(check=lambda: SimpleNamespace(allow=True))
    agent.messages_log = []
    agent.worker_calls = 0

    def call_llm(**_kw: Any) -> Any:
        agent.worker_calls += 1
        return responses.pop(0)

    agent._call_llm = call_llm
    agent._delegation_stop = lambda: None
    agent._drain_pending_queue = lambda: None
    agent._safe_prefix_barrier = lambda: []
    agent._open_steer_window = lambda enabled=True: None
    agent._close_steer_window = lambda: []
    agent._record_delivered_steers = lambda texts, quiet=False: None
    agent._synthesize_worker_tool_messages = lambda response: None
    agent._append_message = agent.messages_log.append
    agent._dispatch_tools_concurrent = lambda calls: (
        [{"type": "tool_result", "tool_use_id": c["id"], "content": "ok"} for c in calls],
        [{"name": c["name"]} for c in calls],
    )
    agent.checkpoint_completed_iteration = lambda: []
    agent._schedule_contract_check = lambda unit_id: None
    return agent


def _tool_turn(n: int, **kw: Any) -> Any:
    return _response(tool_calls=[{"id": f"t{n}", "name": "probe", "input": {}}], **kw)


# -- the policy ---------------------------------------------------------------------------------------


def test_policy_pauses_on_exhaustion_every_time() -> None:
    policy = ContinuationPolicy()
    for _ in range(3):  # no grace counter: every exhaustion is a pause
        decision = policy.on_exhaustion(ContinuationContext())
        assert decision.action is ContinuationAction.PAUSE
        assert decision.exit_reason == "budget_exhausted" and decision.nudge is None


# -- budget exhaustion -> paused, with checkpoint + update, no extra model call -----------------------


def test_exhaustion_makes_no_extra_model_call_and_posts_the_last_update(db: Any, envelopes: list[Any]) -> None:
    pytest.importorskip("scigent.model.reply_envelope")
    _add(db, "S1")
    last = [{"kind": "result", "msg": "half way: parsed 3 of 5 files", "info": ["src/a.py"]}]
    agent = _kernel_agent(db, [_tool_turn(1), _tool_turn(2, text="working", envelopes=last)])

    text, exit_reason, log = agent._kernel(IterationBudget(2))

    assert agent.worker_calls == 2  # exactly the budget: no wrap-up turn
    assert exit_reason == "budget_exhausted" and text == "working" and len(log) == 2
    assert agent._turn_budget_paused is True
    assert [(e.kind, e.msg, e.info) for e in envelopes] == [("update", "half way: parsed 3 of 5 files", ())]
    # The transcript ends on the last tool_result: nothing synthetic was appended for a closing turn.
    assert agent.messages_log[-1]["role"] == "user"


def test_exhaustion_without_prose_posts_the_deterministic_update(db: Any, envelopes: list[Any]) -> None:
    pytest.importorskip("scigent.model.reply_envelope")
    _add(db, "S1")
    agent = _kernel_agent(db, [_tool_turn(1)])
    text, exit_reason, _ = agent._kernel(IterationBudget(1))
    assert agent.worker_calls == 1 and exit_reason == "budget_exhausted"
    assert text == park.budget_pause_update(1)
    assert [(e.kind, e.msg) for e in envelopes] == [("update", park.budget_pause_update(1))]


def test_a_completed_turn_does_not_pause(db: Any, envelopes: list[Any]) -> None:
    _add(db, "S1")
    agent = _kernel_agent(db, [_tool_turn(1), _response(text="done")])
    _, exit_reason, _ = agent._kernel(IterationBudget(5))
    assert exit_reason == "completion" and agent._turn_budget_paused is False


def test_pause_writes_checkpoint_and_paused_status(db: Any) -> None:
    _add(db, "S1")
    agent = _kernel_agent(db, [])
    agent._pause_for_budget("parsed 3 of 5 files")
    assert _status(db, "S1") == park.PAUSED_BUDGET
    checkpoint = park.latest_checkpoint(db, "S1")
    assert checkpoint is not None
    assert checkpoint["title"] == f"{park.CHECKPOINT_TITLE_PREFIX} ({park.PAUSED_BUDGET})"
    assert "In progress: parsed 3 of 5 files" in checkpoint["detail"]
    assert checkpoint["resume_after"] is None


def test_run_conversation_pauses_after_the_turn_persisted() -> None:
    source = inspect.getsource(ScigentAgent._run_conversation_inner)
    persist = source.index("self._persist()")
    pause = source.index("self._pause_for_budget(final_text)")
    assert persist < pause
    assert "if self._turn_budget_paused:" in source[persist:pause]
    assert "self._turn_budget_paused = False" in source  # reset per turn


def test_pause_for_budget_cases(db: Any) -> None:
    _add(db, "done", status="completed")
    _add(db, "quota", status=park.PAUSED_QUOTA)
    _add(db, "resumed", status="interrupted")
    assert park.pause_for_budget(db, "missing").outcome == "missing"
    assert park.pause_for_budget(db, "done").outcome == "skipped" and _status(db, "done") == "completed"
    assert park.pause_for_budget(db, "quota").outcome == "already_parked"
    assert _status(db, "quota") == park.PAUSED_QUOTA
    # A child resumed from ``interrupted`` keeps that status for its run; it still pauses.
    assert park.pause_for_budget(db, "resumed").outcome == "parked"
    assert _status(db, "resumed") == park.PAUSED_BUDGET


def test_paused_budget_is_a_nonterminal_park_status() -> None:
    from scigent.state.db import SESSION_TERMINAL_STATUSES

    assert park.PAUSED_BUDGET in park.PARK_STATUSES
    assert park.PAUSED_BUDGET not in SESSION_TERMINAL_STATUSES
    assert park.status_for("budget") == park.PAUSED_BUDGET
    assert park.reason_for_status(park.PAUSED_BUDGET) == "budget"


# -- resume: user message, nothing automatic ----------------------------------------------------------


def _gateway(db: Any) -> Any:
    import threading

    from scigent.gateway.runner import ScigentGateway

    gw = ScigentGateway.__new__(ScigentGateway)
    gw._pending_lock = threading.Lock()
    gw._session_locks = {}
    gw._lifecycles = {}
    gw._session_wake_fences = set()
    gw._pending_children = defaultdict(list)
    gw._pending_host_tools = defaultdict(list)
    gw._state_db = db
    gw.turns = []
    gw.run_turn = lambda ctx, **kw: gw.turns.append((ctx.session_id, kw.get("rails"))) or {"text": "ran"}
    gw._begin_wake_stream = lambda sid, rail: None
    return gw


def test_wakes_are_refused_while_paused_and_the_user_resume_continues(db: Any, envelopes: list[Any]) -> None:
    _add(db, "S1")
    agent = _kernel_agent(db, [_tool_turn(1)])
    agent._kernel(IterationBudget(1))
    agent._pause_for_budget("x")
    assert _status(db, "S1") == park.PAUSED_BUDGET

    gw = _gateway(db)
    gw._pending_children["S1"].append(object())
    assert gw.inject_child_turn("S1") is None and gw.turns == []  # nothing auto-resumes

    # The user's next message is the resume door (runner: park.unpark on a typed turn).
    assert park.unpark(db, "S1") and _status(db, "S1") == "active"
    agent._turn_budget_paused = False
    agent._call_llm = lambda **_kw: _response(text="finished the rest")
    text, exit_reason, _ = agent._kernel(IterationBudget(3))
    assert (text, exit_reason) == ("finished the rest", "completion") and not agent._turn_budget_paused


def test_runner_unparks_on_a_typed_user_message() -> None:
    from scigent.gateway.runner import ScigentGateway

    source = inspect.getsource(ScigentGateway)
    assert "park.unpark(self._state_db, ctx.session_id)" in source


# -- delegated child: paused, reported to the parent, resumable by it --------------------------------


class _FakeChild:
    def __init__(self, sid: str) -> None:
        self.session_id = sid
        self.config = types.SimpleNamespace(mute_delegated_children=True)
        self.prompts: list[str] = []

    def run_conversation(self, text: str, **_kw: Any) -> Any:
        self.prompts.append(text)
        return types.SimpleNamespace(
            session_id=self.session_id,
            text="done",
            tool_calls=0,
            iterations_used=1,
            cost_usd=0.0,
            exit_reason="completed",
        )


def _resume_env(monkeypatch: pytest.MonkeyPatch, child: _FakeChild) -> None:
    gateway = types.SimpleNamespace(get_or_create_agent=lambda ctx: child)
    monkeypatch.setattr(spawn, "_resolve_parent_context", lambda: {"parent_session_id": "host", "gateway": gateway})
    monkeypatch.setattr(spawn, "_autonomy_refusal", lambda ctx: None)
    monkeypatch.setattr(spawn, "_bind_child_stream_callbacks", lambda c: None)
    monkeypatch.setattr(spawn, "rearm_delegation_seatbelts", lambda c, **kw: None)
    monkeypatch.setattr(spawn, "_stamp_and_retain_after_run", lambda c, r, g, **kw: False)
    monkeypatch.setattr(spawn, "_artifact_manifest_for_child", lambda *a, **kw: [])


def test_budget_paused_child_keeps_its_park_and_the_parent_resumes_it(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(db, "host")
    _add(db, "child", parent="host")
    assert park.pause_for_budget(db, "child", in_progress="step 4 of 9").outcome == "parked"
    # The run's own outcome stamp loses to the park, so the child stays resumable.
    spawn._stamp_child_outcome("child", status="completed", exit_reason="budget_exhausted")
    assert _status(db, "child") == park.PAUSED_BUDGET
    meta = spawn._paused_result_metadata("child")
    assert meta["paused"] is True and meta["status"] == park.PAUSED_BUDGET and "resume_delegation" in meta["hint"]

    child = _FakeChild("child")
    _resume_env(monkeypatch, child)
    out = spawn._resume_delegation_impl("child")

    assert out["ok"] is True and out["resumed"] is True and out["text"] == "done"
    assert "paused" not in out  # the resumed run finished: no longer parked
    assert _status(db, "child") == "active"
    (prompt,) = child.prompts
    assert prompt.startswith(spawn._RESUME_NUDGE)
    assert "Parked as paused_budget" in prompt and "In progress: step 4 of 9" in prompt


def test_completion_review_never_redrives_a_paused_child(db: Any) -> None:
    _add(db, "host")
    _add(db, "child", parent="host", status=park.PAUSED_BUDGET)
    child = SimpleNamespace(run_conversation=lambda *a, **k: pytest.fail("re-driven a paused child"))
    result = SimpleNamespace(session_id="child", text="partial", exit_reason="budget_exhausted", iterations_used=4)
    out, outcome = spawn._run_completion_review(
        reviewer_enabled=True,
        child=child,
        child_agent_id="any",
        result=result,
        task_brief="t",
        parent_session_id="host",
        gateway=None,
    )
    assert out is result and outcome.status == "skipped"


# -- no wrap-up code remains ---------------------------------------------------------------------------


_WRAPUP_TOKENS = re.compile(
    r"_grace_wrapup|grace_wrapup|GRACE_WRAPUP|WRAPUP_PROMPT|_wrapup_envelope|_WRAPUP_REPLY_KINDS"
    r"|suppress_tools|wrapup=|grace_turns"
)


def test_no_wrap_up_code_remains() -> None:
    hits = []
    for path in sorted((REPO / "scigent").rglob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _WRAPUP_TOKENS.search(line):
                hits.append(f"{path.relative_to(REPO)}:{lineno}: {line.strip()}")
    assert hits == []
