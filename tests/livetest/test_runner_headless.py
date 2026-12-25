"""The live-test runner drives SCIGENT in-process for every mode — no pty, no ``scigent chat``/``ask``
subprocess (the terminal UI was removed). ``chat``/``gateway`` share one session; ``ask`` gets a fresh
session per case, per :data:`scigent.livetest.suite.MODE_SHARES_SESSION`. No model is called."""

from __future__ import annotations

import contextlib
import sys
from types import SimpleNamespace

import pytest

from scigent.livetest import runner
from scigent.livetest.suite import MODE_SHARES_SESSION, SUITE_MODES, suite_from_prompts


class _FakeGateway:
    def __init__(self, *, fail_on: set[str] | None = None) -> None:
        self.sessions: list[str | None] = []
        self.turns: list[tuple[str, str]] = []
        self.fail_on = fail_on or set()

    def new_session(self, *, ctx) -> str:  # noqa: ANN001
        self.sessions.append(ctx.active_agent_id)
        return f"s{len(self.sessions):07d}"

    def run_turn(self, ctx):  # noqa: ANN001, ANN201
        self.turns.append((ctx.session_id, ctx.text))
        if ctx.text in self.fail_on:
            raise RuntimeError(f"boom on {ctx.text}")
        return SimpleNamespace(text=f"answer to {ctx.text}", session_id=ctx.session_id)

    def interrupt(self, _sid: str) -> None:
        pass


def _run(mode: str, gw: _FakeGateway, prompts=("one", "two", "three"), persona: str | None = "p1"):  # noqa: ANN001, ANN202
    suite = suite_from_prompts(list(prompts), mode=mode, persona=persona)
    return runner.run_suite(suite, gateway_factory=lambda: contextlib.nullcontext(gw))


def test_runner_needs_no_terminal_modules() -> None:
    for name in ("pty", "termios", "fcntl"):
        assert name not in vars(runner)
    assert not hasattr(runner, "PROMPT_MARKER")


@pytest.mark.parametrize("mode", [m for m in SUITE_MODES if MODE_SHARES_SESSION[m]])
def test_shared_session_modes_run_every_case_on_one_session(mode: str) -> None:
    gw = _FakeGateway()
    results = _run(mode, gw)
    assert gw.sessions == ["p1"]
    assert {sid for sid, _ in gw.turns} == {"s0000001"}
    assert [r.raw_output for r in results] == ["answer to one", "answer to two", "answer to three"]
    assert all(r.result is not None and r.session_id == "s0000001" for r in results)


def test_ask_mode_runs_each_case_on_a_fresh_session() -> None:
    gw = _FakeGateway()
    results = _run("ask", gw)
    assert gw.sessions == ["p1", "p1", "p1"]
    assert [sid for sid, _ in gw.turns] == ["s0000001", "s0000002", "s0000003"]
    assert [r.session_id for r in results] == ["s0000001", "s0000002", "s0000003"]


def test_a_failed_case_stops_a_shared_session_but_not_fresh_sessions() -> None:
    shared = _FakeGateway(fail_on={"two"})
    results = _run("chat", shared)
    assert [r.case_id for r in results] == ["q1", "q2"]
    assert results[1].error and "boom on two" in results[1].raw_output

    fresh = _FakeGateway(fail_on={"two"})
    results = _run("ask", fresh)
    assert [r.case_id for r in results] == ["q1", "q2", "q3"]
    assert results[1].error and results[2].error is None


def test_suite_persona_is_the_default_and_an_override_wins() -> None:
    gw = _FakeGateway()
    suite = suite_from_prompts(["x"], mode="ask", persona="suite_p")
    runner.run_suite(suite, gateway_factory=lambda: contextlib.nullcontext(gw))
    runner.run_suite(suite, persona="override", gateway_factory=lambda: contextlib.nullcontext(gw))
    assert gw.sessions == ["suite_p", "override"]


def test_unknown_mode_fails_loud() -> None:
    suite = suite_from_prompts(["x"], mode="chat").model_copy(update={"mode": "telepathy"})
    with pytest.raises(ValueError, match="no driver for mode 'telepathy'"):
        runner.run_suite(suite, gateway_factory=lambda: pytest.fail("must not build a gateway"))


def test_a_foreign_workdir_is_refused(tmp_path) -> None:  # noqa: ANN001
    suite = suite_from_prompts(["x"], mode="ask")
    with pytest.raises(ValueError, match="cannot honour workdir"):
        runner.run_suite(suite, workdir=tmp_path / "elsewhere", gateway_factory=lambda: pytest.fail("built"))


@pytest.mark.skipif(sys.platform != "win32", reason="the old pty driver could not even import on Windows")
def test_runner_imports_on_windows() -> None:
    assert callable(runner.run_suite)
