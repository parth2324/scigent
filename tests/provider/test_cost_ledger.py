"""Plan 0.1: cumulative ``total_cost_usd`` / ``model_usage`` -> per-turn delta per SDK session id.

These drive the real ``ClaudeCodeProvider.send`` -> ``WorkerSession`` loop with a scripted
``ClaudeSDKClient`` double (no CLI, no model) that emits the CLI's cumulative figures.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from claude_agent_sdk import ResultMessage, SystemMessage

import scigent.model.providers.claude_code as cc
from scigent.agents.capability_policy import resolve_capability
from scigent.model.cost import model_usage_delta, model_usage_to_provider_usage


def _mu(inp: int, out: int, cost: float, model: str = "claude-haiku-4-5") -> dict[str, Any]:
    return {model: {"inputTokens": inp, "outputTokens": out, "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 0, "webSearchRequests": 0, "costUSD": cost}}


def _result(sid: str, cum: float, mu: dict[str, Any], *, usage: dict[str, int] | None = None,
            terminal_reason: str = "completed") -> ResultMessage:
    return ResultMessage(
        subtype="success" if terminal_reason == "completed" else "error_during_execution",
        duration_ms=1, duration_api_ms=1, is_error=terminal_reason != "completed", num_turns=1,
        session_id=sid, total_cost_usd=cum, model_usage=mu, terminal_reason=terminal_reason,
        usage=usage if usage is not None else {"input_tokens": 7, "output_tokens": 3},
        result="ok",
    )


class _ScriptedClient:
    """Stands in for ClaudeSDKClient: each instance replays the next scripted result."""

    script: list[ResultMessage] = []
    seen_options: list[Any] = []

    def __init__(self, options: Any) -> None:
        type(self).seen_options.append(options)
        self._msg = type(self).script.pop(0)

    async def __aenter__(self) -> _ScriptedClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def query(self, prompt: str) -> None:
        return None

    async def receive_response(self) -> Iterator[Any]:
        yield SystemMessage(subtype="init", data={"claude_code_version": "9.9.9-test", "model": "m",
                                                  "apiKeySource": "ANTHROPIC_API_KEY", "mcp_servers": []})
        yield self._msg

    async def interrupt(self) -> None:
        return None


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> type[_ScriptedClient]:
    monkeypatch.setattr(cc, "ClaudeSDKClient", _ScriptedClient)
    monkeypatch.setattr(cc, "_SESSION_LEDGER", cc._SdkSessionLedger())
    # A metered key in the host env must NOT flip billing: the worker env shadows it (subscription only).
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-mock")
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    _ScriptedClient.script = []
    _ScriptedClient.seen_options = []
    return _ScriptedClient


def _send(tmp_path: Any, resume: str | None = None, fork: bool = False, system: str = "SYS",
          model: str = "claude-haiku-4-5") -> Any:
    extra: dict[str, Any] = {"cwd": str(tmp_path / "wd"), "capability": resolve_capability(None, policy="inspector")}
    if resume:
        extra["resume_session_id"] = resume
    if fork:
        extra["fork_session"] = True
    return cc.ClaudeCodeProvider().send(model=model, system=system,
                                        messages=[{"role": "user", "content": "q"}], extra=extra)


def test_three_resumed_turns_record_deltas(scripted: type[_ScriptedClient], tmp_path: Any) -> None:
    sid = "11111111-1111-1111-1111-111111111111"
    scripted.script = [
        _result(sid, 0.1, _mu(100, 10, 0.1)),
        _result(sid, 0.25, _mu(250, 30, 0.25)),
        _result(sid, 0.3, _mu(300, 35, 0.3)),
    ]
    costs, deltas = [], []
    for k in range(3):
        r = _send(tmp_path, resume=sid if k else None)
        costs.append(r.raw["total_cost_usd"])
        deltas.append(r.raw["model_usage"]["claude-haiku-4-5"])
        assert r.billing == "subscription"
        assert r.raw["claude_code_version"] == "9.9.9-test"
    assert costs == pytest.approx([0.1, 0.15, 0.05])
    assert [d["inputTokens"] for d in deltas] == [100, 150, 50]
    assert [d["outputTokens"] for d in deltas] == [10, 20, 5]
    assert r.raw["cumulative_total_cost_usd"] == pytest.approx(0.3)


def test_router_bills_the_delta_not_the_cumulative(
    scripted: type[_ScriptedClient], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Subscription calls bill $0; the per-turn delta (not the cumulative) rides ``raw``."""
    from scigent.config import ScigentConfig
    from scigent.model.router import ModelRouter

    router = ModelRouter(ScigentConfig())
    sid = "22222222-2222-2222-2222-222222222222"
    scripted.script = [_result(sid, 0.1, _mu(1, 1, 0.1)), _result(sid, 0.25, _mu(2, 2, 0.25)),
                       _result(sid, 0.3, _mu(3, 3, 0.3))]
    usd = []
    for k in range(3):
        extra: dict[str, Any] = {"cwd": str(tmp_path / "wd")}
        if k:
            extra["resume_session_id"] = sid
        resp = router.send(
            role="worker", system="SYS", messages=[{"role": "user", "content": "q"}], extra=extra,
            capability=resolve_capability(None, policy="inspector"), session_id="scigent-session",
        )
        assert resp.provider == "claude_code" and resp.billing == "subscription"
        assert resp.usd == 0.0
        usd.append(resp.raw["total_cost_usd"])
    assert usd == pytest.approx([0.1, 0.15, 0.05])


def test_interrupted_turn_takes_tokens_from_model_usage_delta(scripted: type[_ScriptedClient], tmp_path: Any) -> None:
    sid = "33333333-3333-3333-3333-333333333333"
    scripted.script = [
        _result(sid, 0.1, _mu(100, 10, 0.1)),
        # Interrupt: usage is ALL ZEROS, model_usage / total_cost still cumulative (internals §4).
        _result(sid, 0.13, _mu(160, 25, 0.13), usage={"input_tokens": 0, "output_tokens": 0},
                terminal_reason="aborted_streaming"),
    ]
    _send(tmp_path)
    r = _send(tmp_path, resume=sid)
    assert r.raw["terminal_reason"] == "aborted_streaming"
    assert r.raw["total_cost_usd"] == pytest.approx(0.03)
    assert (r.usage.input_tokens, r.usage.output_tokens) == (60, 15)


def test_new_session_and_live_fork_start_from_zero(scripted: type[_ScriptedClient], tmp_path: Any) -> None:
    a, b, f = ("aaaaaaaa-0000-0000-0000-000000000000", "bbbbbbbb-0000-0000-0000-000000000000",
               "ffffffff-0000-0000-0000-000000000000")
    scripted.script = [_result(a, 0.2, _mu(1, 1, 0.2)), _result(b, 0.05, _mu(1, 1, 0.05)),
                       _result(f, 0.04, _mu(1, 1, 0.04))]
    assert _send(tmp_path).raw["total_cost_usd"] == pytest.approx(0.2)
    assert _send(tmp_path).raw["total_cost_usd"] == pytest.approx(0.05)  # other session: own baseline
    # resume=A + fork_session -> NEW id whose cumulative restarts at 0 (verified against the CLI).
    assert _send(tmp_path, resume=a, fork=True).raw["total_cost_usd"] == pytest.approx(0.04)


def test_unknown_resumed_session_does_not_bill_the_whole_cumulative(
    scripted: type[_ScriptedClient], tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    sid = "44444444-4444-4444-4444-444444444444"
    scripted.script = [_result(sid, 5.0, _mu(9000, 900, 5.0), usage={"input_tokens": 1000, "output_tokens": 100})]
    r = _send(tmp_path, resume=sid, model="claude-sonnet-4-6")  # never seen by this process's ledger
    # Priced from the turn's own usage (1000 in / 100 out), not the $5 session cumulative.
    assert 0 < r.raw["total_cost_usd"] < 0.1
    assert "no cost baseline" in caplog.text


def test_offline_fork_registration_gives_zero_baseline(scripted: type[_ScriptedClient], tmp_path: Any) -> None:
    parent, fork = "55555555-0000-0000-0000-000000000000", "66666666-0000-0000-0000-000000000000"
    scripted.script = [_result(parent, 0.3, _mu(1, 1, 0.3)), _result(fork, 0.02, _mu(1, 1, 0.02))]
    _send(tmp_path)
    cc.register_forked_sdk_session(fork, parent)
    assert _send(tmp_path, resume=fork).raw["total_cost_usd"] == pytest.approx(0.02)


def test_model_usage_helpers() -> None:
    cur = {"a": {"inputTokens": 10, "outputTokens": 4, "costUSD": 0.5}, "b": {"inputTokens": 3, "costUSD": 0.1}}
    prev = {"a": {"inputTokens": 6, "outputTokens": 4, "costUSD": 0.2}}
    delta = model_usage_delta(cur, prev)
    assert delta == {"a": {"inputTokens": 4, "costUSD": pytest.approx(0.3)}, "b": {"inputTokens": 3, "costUSD": 0.1}}
    # A counter that went down (CLI reset) counts in full, never negative.
    assert model_usage_delta({"a": {"inputTokens": 2}}, {"a": {"inputTokens": 9}}) == {"a": {"inputTokens": 2}}
    u = model_usage_to_provider_usage(delta)
    assert (u.input_tokens, u.output_tokens) == (7, 0)


def test_snapshot_ledger_decisions() -> None:
    led = cc._SdkSessionLedger()
    led.record_turn(sdk_session_id="s", resumed_from=None, prompt_digest="d1", snapshot_off=False,
                    cumulative_cost_usd=0.0, cumulative_model_usage=None)
    assert led.snapshot_off_for("s", "d1") is False
    assert led.snapshot_off_for("s", "d2") is True  # changed static layer
    assert led.snapshot_off_for("unknown", "d2") is False  # unknown session: CLI default
    led.record_turn(sdk_session_id="s", resumed_from="s", prompt_digest="d2", snapshot_off=True,
                    cumulative_cost_usd=0.0, cumulative_model_usage=None)
    assert led.snapshot_off_for("s", "d1") is True  # sticky: `off` never re-records
    led.register_fork("f", "s")
    assert led.snapshot_off_for("f", "d1") is True  # a fork inherits the parent's record/flag
