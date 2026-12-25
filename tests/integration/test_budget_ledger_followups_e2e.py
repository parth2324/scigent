"""Cross-owner seams of DECISIONS 2026-12-24 ("Context window vs budget", "Ledger v2 follow-ups").

Everything below the SDK is real code (``ModelRouter``, ``ClaudeCodeProvider``, the contract checker,
``ScigentConfig``, the kernel's budget snapshot); the CLI is the scripted client of
``tests/support/ledger_v2_e2e.py``. No model call.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from scigent import config as config_mod  # noqa: E402
from scigent.config import ScigentConfig  # noqa: E402
from scigent.delegation.agent_defs import _definition_model  # noqa: E402
from scigent.kernel import compression, contract_checker  # noqa: E402
from scigent.kernel.agent import ScigentAgent, WorkerContract  # noqa: E402
from scigent.model.providers import claude_code as cc  # noqa: E402
from scigent.model.providers import worker_process as wp  # noqa: E402
from scigent.model.reply_envelope import reply_schema  # noqa: E402
from tests.support.ledger_v2_e2e import ScriptedClient, harness, plain_turn, result_message  # noqa: E402

VERDICTS = {
    "verdicts": [
        {"unit": 0, "criterion": 0, "verdict": "met", "reason": "file exists"},
        {"unit": 0, "criterion": 1, "verdict": "unmet", "reason": "no report"},
    ]
}


# ---- [1m] on the wire: the worker gets it, the contract role (Haiku) never does ------------------


def test_worker_send_reaches_the_cli_with_1m_and_contract_send_stays_plain(tmp_path: Path, monkeypatch: Any) -> None:
    with harness(tmp_path, monkeypatch) as h:
        ScriptedClient.scripts.append(plain_turn("hello"))
        from scigent.agents.capability_policy import resolve_capability

        h.router.send(
            system="s",
            messages=[{"role": "user", "content": "hi"}],
            role="worker",
            capability=resolve_capability(None, policy="inspector"),
            extra={"cwd": str(tmp_path), "effort": "low"},
        )
        worker_model = ScriptedClient.seen[-1]["options"].model
        assert worker_model.endswith("[1m]") and "haiku" not in worker_model.lower()

        ScriptedClient.scripts.append([result_message(VERDICTS, text="")])
        contract_checker._verdict_call(h.router, {"units": []}, [2])  # noqa: SLF001
        contract_model = ScriptedClient.seen[-1]["options"].model
        assert "haiku" in contract_model.lower() and "[" not in contract_model


# ---- contract check: enforced output_format, the validated object reaches the checker -------------


def test_contract_verdicts_come_from_cli_structured_output_without_a_second_call(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with harness(tmp_path, monkeypatch) as h:
        # The CLI validated the verdict object; the result text is empty (schema mode).
        ScriptedClient.scripts.append([result_message(VERDICTS, text="")])
        before = len(ScriptedClient.seen)
        out = contract_checker._verdict_call(h.router, {"units": []}, [2])  # noqa: SLF001
        assert len(ScriptedClient.seen) == before + 1  # no prompt-mode re-ask
        opts = ScriptedClient.seen[-1]["options"]
        assert opts.output_format == {"type": "json_schema", "schema": contract_checker.verdict_schema()}
        assert out == {(0, 0): ("met", "file exists"), (0, 1): ("unmet", "no report")}


def test_provider_response_carries_a_non_envelope_structured_object() -> None:
    ws = cc.WorkerSession(
        options=SimpleNamespace(resume=None, extra_args={}, model="haiku"), tool_specs=[], can_use_tool=None
    )
    st = cc._StreamState()  # noqa: SLF001
    import asyncio

    asyncio.run(ws._handle_stream_message(result_message(VERDICTS, text="raw"), st))  # noqa: SLF001
    resp = cc._provider_response("haiku", ws._finish_stream(st), False, SimpleNamespace(tool_events=[]))  # noqa: SLF001
    assert resp.structured_output == VERDICTS and resp.reply_envelopes == [] and resp.text == "raw"


def test_reply_envelope_is_not_mistaken_for_a_caller_object() -> None:
    env = {"kind": "update", "msg": "working", "info": []}
    ws = cc.WorkerSession(
        options=SimpleNamespace(resume=None, extra_args={}, model="m"), tool_specs=[], can_use_tool=None
    )
    st = cc._StreamState()  # noqa: SLF001
    import asyncio

    asyncio.run(ws._handle_stream_message(result_message(env, text=None), st))  # noqa: SLF001
    result = ws._finish_stream(st)  # noqa: SLF001
    assert result.reply_envelopes == [env] and result.structured_output is None


# ---- in-host child definitions use the CLI's one model rule ----------------------------------------


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("claude-sonnet-5[1m]", "claude-sonnet-5[1m]"),
        ("claude-haiku-4-5[1m]", "claude-haiku-4-5"),
        ("claude-opus-5[foo]", "claude-opus-5"),
        ("claude-opus-5", "claude-opus-5"),
        ("", None),
    ],
)
def test_child_definition_model_follows_the_cli_rule(declared: str, expected: str | None) -> None:
    assert _definition_model(SimpleNamespace(model=declared), None) == expected
    assert cc._cli_model(declared or "x") == (expected or "x")  # noqa: SLF001 - one rule, two sites


# ---- the Settings budget reaches compression -------------------------------------------------------


def _shell(cfg: Any) -> ScigentAgent:
    agent = ScigentAgent.__new__(ScigentAgent)
    agent._worker_contract = WorkerContract()  # noqa: SLF001
    agent.config = cfg
    agent._prefix_est_tokens = 32_000  # noqa: SLF001
    return agent


@pytest.fixture
def clean_overrides(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("SCIGENT_CONTEXT_BUDGET_TOKENS", raising=False)
    monkeypatch.setenv("SCIGENT_ENABLE_1M_CONTEXT", "1")
    saved = config_mod.process_overrides()
    yield
    config_mod.set_process_overrides(saved)


def test_default_budget_compresses_at_400k_not_at_the_1m_window(clean_overrides: Any) -> None:
    config_mod.set_process_overrides({})
    cfg = ScigentConfig.from_env()
    assert cfg.enable_1m_context and cfg.context_budget_tokens == config_mod.DEFAULT_CONTEXT_BUDGET_TOKENS
    agent = _shell(cfg)
    agent._snapshot_worker_runtime(activate=True)  # noqa: SLF001
    assert agent._turn_context_window_tokens == 1_000_000  # noqa: SLF001
    assert agent._compression_threshold_tokens == compression.compression_threshold_tokens(400_000, 32_000)  # noqa: SLF001
    assert compression.compression_threshold_tokens(400_000, 32_000) < 400_000


def test_settings_budget_override_reaches_the_compression_threshold(clean_overrides: Any) -> None:
    # What the Qt Settings run policy hands the core (``policy_config_overrides`` -> ``set_process_overrides``).
    config_mod.set_process_overrides({"context_budget_tokens": 250_000})
    cfg = ScigentConfig.from_env()
    assert cfg.context_budget_tokens == 250_000
    agent = _shell(cfg)
    agent._snapshot_worker_runtime(activate=True)  # noqa: SLF001
    assert agent._active_context_budget_tokens == 250_000  # noqa: SLF001
    assert agent._compression_threshold_tokens == compression.compression_threshold_tokens(250_000, 32_000)  # noqa: SLF001


# ---- every root send keeps the live process: the schema never changes the fingerprint -------------


class _FakeManager:
    def __init__(self) -> None:
        self.fingerprints: list[str] = []
        self.models: list[str] = []

    def get(self, _key: str) -> None:
        return None

    def reseed(self, *_a: Any, **_k: Any) -> None:
        return None

    def run_turn(self, _key: str, options: Any, _prompt: Any, **kw: Any) -> Any:
        self.fingerprints.append(wp.options_fingerprint(options, kw.get("fingerprint_extra") or ()))
        self.models.append(kw.get("model"))
        return SimpleNamespace(text="")


def test_repeated_root_sends_keep_the_live_fingerprint(tmp_path: Path, monkeypatch: Any) -> None:
    from scigent.agents.capability_policy import resolve_capability
    from scigent.model import inflight

    inflight.reset_for_tests()
    mgr = _FakeManager()
    monkeypatch.setattr(wp, "get_manager", lambda: mgr)
    provider = cc.ClaudeCodeProvider(max_turns=2, enable_1m_context=True)
    # Every root send asks for the schema through the kernel's one helper (role-only, no tool mode).
    agent = ScigentAgent.__new__(ScigentAgent)
    agent.parent_session_id = None
    agent._session_is_delegate = False  # noqa: SLF001
    base = {
        "session_key": "k1",
        "authoritative_session_id": "S",
        "cwd": str(tmp_path),
        "capability": resolve_capability(None, policy="inspector"),
        "effort": "low",
    }
    for _ in range(2):  # two root turns (same tool set: none advertised here)
        extra = agent._with_reply_schema(dict(base), "worker")  # noqa: SLF001
        assert extra.get("reply_schema") == reply_schema()
        provider.send(
            model=provider.wire_model("claude-sonnet-5"),
            system="sys",
            messages=[{"role": "user", "content": "go"}],
            extra=extra,
        )
    assert len(set(mgr.fingerprints)) == 1
    assert mgr.models == ["claude-sonnet-5[1m]", "claude-sonnet-5[1m]"]
    inflight.reset_for_tests()


def test_verdict_payload_is_json_serialisable() -> None:
    # Guard for the e2e above: the checker's request body is plain JSON.
    assert json.loads(json.dumps(contract_checker.verdict_schema()))["type"] == "object"
