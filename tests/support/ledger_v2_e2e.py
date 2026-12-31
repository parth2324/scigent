"""Ledger v2 end-to-end driver (mocked): fake SDK stream -> real router + claude_code provider ->
kernel seam -> unit state machine on a real (sqlite) ``StateDB`` -> async contract check through the
router's ``contract`` role.

Everything below the SDK is real code: ``ModelRouter`` (the reply-schema capability seam and the
``contract`` role's ``text_only`` send), ``ClaudeCodeProvider`` (options, the ``msg`` stream
extractor, the reconcile step, ``structured_output`` parsing), ``ScigentAgent``'s ledger-v2 methods
on an attribute shell (``_apply_reply_envelopes`` -> ``ledger_units`` -> ``apply_ledger_unit_plan``;
``_schedule_contract_check`` -> ``contract_checker``), and a real ``UsageGovernor`` fed a fake
sample. Only ``ClaudeSDKClient`` is replaced by a scripted client: no CLI starts, no model is called.

Shared by ``tests/kernel/test_ledger_v2_e2e.py`` (store + checker) and
``tests/qt/test_ledger_v2_e2e_qt.py`` (the same flow into the Qt chat and ledger widgets).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from state.ledger_support import add_message, add_session, make_sqlite_state_db

from scigent.artifacts import scratchpad_dir
from scigent.config import ScigentConfig
from scigent.kernel import contract_checker
from scigent.kernel.agent import ScigentAgent
from scigent.model import inflight
from scigent.model.providers import claude_code as cc
from scigent.model.providers import registry
from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL
from scigent.model.reply_envelope import reply_schema
from scigent.model.router import ModelRouter
from scigent.runtime import usage_governor

PROVIDER_NAME = "cc_ledger_v2_e2e"


class E2EProvider(cc.ClaudeCodeProvider):
    """The real claude_code provider under a test registry name, with 1M context on (so the Haiku
    ``[1m]`` exemption is observable on the contract call)."""

    name = PROVIDER_NAME


# ---- fake SDK messages ---------------------------------------------------------------------------


def _ev(event: dict[str, Any]) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event, parent_tool_use_id=None)


def reply_turn(envelope: dict[str, Any], *, tool_id: str, step: int = 5) -> list[Any]:
    """One schema turn as the CLI emits it: ``input_json_delta`` partials of the ``StructuredOutput``
    tool input (split every ``step`` chars, so escapes and the ``"msg"`` key straddle chunks), the
    full tool block, the synthetic ack and the result carrying ``structured_output``."""
    doc = json.dumps(envelope)
    events: list[Any] = [
        _ev({"type": "message_start", "message": {}}),
        _ev(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": tool_id, "name": STRUCTURED_OUTPUT_TOOL, "input": {}},
            }
        ),
    ]
    events += [
        _ev(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": doc[i : i + step]},
            }
        )
        for i in range(0, len(doc), step)
    ]
    events.append(_ev({"type": "content_block_stop", "index": 0}))
    events.append(
        AssistantMessage(
            content=[ToolUseBlock(id=tool_id, name=STRUCTURED_OUTPUT_TOOL, input=dict(envelope))], model="m"
        )
    )
    events.append(
        UserMessage(content=[ToolResultBlock(tool_use_id=tool_id, content="Structured output provided successfully")])
    )
    events.append(result_message(envelope, text=None))
    return events


def plain_turn(text: str, *, structured: Any = None) -> list[Any]:
    """A turn whose structured output is missing or malformed: plain text plus a bad/absent envelope."""
    return [AssistantMessage(content=[TextBlock(text=text)], model="m"), result_message(structured, text=text)]


def result_message(structured: Any, *, text: str | None) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="",  # no session id: the cost ledger records nothing
        usage={"input_tokens": 1, "output_tokens": 1},
        result=text,
        structured_output=structured,
    )


class ScriptedClient:
    """Stands in for ``ClaudeSDKClient``: replays the next queued script for each query, recording the
    options and the prompt it was given."""

    scripts: list[list[Any]] = []
    seen: list[dict[str, Any]] = []

    def __init__(self, options: Any = None) -> None:
        self._options = options
        self._q: list[Any] = []

    async def __aenter__(self) -> ScriptedClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def interrupt(self) -> None:
        return None

    async def query(self, prompt: Any) -> None:
        ScriptedClient.seen.append({"options": self._options, "prompt": prompt})
        self._q = ScriptedClient.scripts.pop(0) if ScriptedClient.scripts else []

    async def receive_response(self) -> Any:
        for m in self._q:
            yield m
            if isinstance(m, ResultMessage):
                return


# ---- the harness ---------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def usage_sample(util: float) -> dict[str, Any]:
    return {"observed_at": time.time(), "windows": {"five_hour": {"utilization": util}}}


class Harness:
    """One root session ``S`` (plus spare sessions), a router over the scripted provider, an agent
    shell carrying the kernel's ledger-v2 methods, a non-threaded contract checker on a hand clock and
    a real governor reading ``self.usage``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.db = make_sqlite_state_db()
        self.turn = 0
        self.router = ModelRouter(
            ScigentConfig(telemetry_enabled=False).model_copy(update={"worker_provider": PROVIDER_NAME})
        )
        self.clock = Clock()
        self.checker = contract_checker._install_for_tests(  # noqa: SLF001 - the module's test seam
            contract_checker._Checker(clock=self.clock, threaded=False)  # noqa: SLF001
        )
        self.usage: dict[str, Any] = {"sample": usage_sample(0.10)}
        self.governor = usage_governor.UsageGovernor(
            sample_source=lambda: self.usage["sample"], error_source=lambda: None
        )
        self.agents: dict[str, Any] = {}

    def session(self, session_id: str) -> Any:
        """The agent shell of ``session_id`` (a root: no parent, not a delegate), created on first use."""
        agent = self.agents.get(session_id)
        if agent is None:
            add_session(self.db, session_id)
            agent = ScigentAgent.__new__(ScigentAgent)
            agent.session_id = session_id
            agent.parent_session_id = None
            agent._session_is_delegate = False  # noqa: SLF001
            agent._turn_unattended = False  # noqa: SLF001
            agent.state_db = self.db
            agent.router = self.router
            agent.session_home = self.root
            self.agents[session_id] = agent
        return agent

    def turn_once(
        self, session_id: str, script: list[Any], *, on_chunk: Callable[[str], None] | None = None
    ) -> tuple[Any, list[str]]:
        """One completed root turn: the user message row, the router worker send (``reply_schema``
        asked for exactly as ``_call_llm`` does), then the kernel's end-of-turn envelope apply."""
        from scigent.agents.capability_policy import resolve_capability

        agent = self.session(session_id)
        self.turn += 1
        agent._turn_id = self.turn  # noqa: SLF001
        agent._turn_user_message_id = add_message(  # noqa: SLF001
            self.db, session_id, role="user", turn_id=self.turn, text=f"ask {self.turn}"
        )
        extra = agent._with_reply_schema(  # noqa: SLF001 - the kernel's own build-site helper
            {"cwd": str(self.root), "effort": "low"}, "worker"
        )
        chunks: list[str] = []

        def _chunk(text: str) -> None:
            chunks.append(text)
            if on_chunk is not None:
                on_chunk(text)

        ScriptedClient.scripts.append(script)
        response = self.router.send(
            system="sys",
            messages=[{"role": "user", "content": f"ask {self.turn}"}],
            role="worker",
            capability=resolve_capability(None, policy="analyst"),
            extra=extra,
            stream_callback=_chunk,
        )
        agent._apply_reply_envelopes(response)  # noqa: SLF001 - the ACCEPT_COMPLETION call
        return response, chunks

    def view(self, session_id: str) -> Any:
        return self.db.get_ledger_view(session_id)

    def state(self, session_id: str) -> Any:
        return self.db.get_ledger_unit_state(session_id)


@contextmanager
def harness(root: Path, monkeypatch: Any) -> Iterator[Harness]:
    """Install the scripted SDK client, the test provider and the governor; tear all of it down."""
    inflight.reset_for_tests()
    ScriptedClient.scripts = []
    ScriptedClient.seen = []
    monkeypatch.setattr(cc, "ClaudeSDKClient", ScriptedClient)
    registry.register_provider(PROVIDER_NAME, lambda _cfg: E2EProvider(max_turns=2, enable_1m_context=True))
    usage_governor.reset_for_tests()
    h = Harness(root)
    monkeypatch.setattr(usage_governor, "get_governor", lambda: h.governor)
    try:
        yield h
    finally:
        contract_checker.shutdown_for_tests()
        registry.unregister_provider(PROVIDER_NAME)
        registry.set_active_worker_provider(registry.DEFAULT_PROVIDER)
        usage_governor.reset_for_tests()
        inflight.reset_for_tests()


def contract_reply(text: str) -> list[Any]:
    """The contract model's reply (a text completion; the router asks for the verdict schema)."""
    return [AssistantMessage(content=[TextBlock(text=text)], model="haiku"), result_message(None, text=text)]


# ---- the scenario's envelopes (test data, not model-facing text) ----------------------------------

FIT_CRITERION = "analysis/fit_model.py fits the curve"
REPORT_CRITERION = "analysis/report.md summarises the fit"
CRIT_V1 = {"kind": "criteria", "msg": "Plan: fit the model.", "info": [FIT_CRITERION]}
CRIT_V2 = {
    "kind": "criteria",
    "msg": 'Refined: also a "report".\nTwo checks now.',
    "info": [FIT_CRITERION, REPORT_CRITERION],
}
RESULT_1 = {"kind": "result", "msg": "Fit done \u2713 (k=1.1).", "info": ["analysis/fit_model.py"]}
RESULT_2 = {"kind": "result", "msg": "Report drafted.", "info": ["analysis/report.md"]}
CRIT_NEXT = {"kind": "criteria", "msg": "Next: plot the residuals.", "info": ["figures/residuals.png exists"]}
UNIT_ONE = (CRIT_V1, CRIT_V2, RESULT_1, RESULT_2)


def make_tree(root: Path) -> Path:
    """The session home: its scratchpad's ``analysis/fit_model.py`` exists, ``analysis/report.md`` does not."""
    analysis = scratchpad_dir(root) / "analysis"
    analysis.mkdir(parents=True, exist_ok=True)
    (analysis / "fit_model.py").write_text("def fit():\n    return 1.1\n", encoding="utf-8")
    return root


def verdict_reply() -> list[Any]:
    """The contract model's verdicts for unit 1: the fit criterion met, the report criterion unmet."""
    return contract_reply(
        json.dumps(
            {
                "verdicts": [
                    {"unit": 0, "criterion": 0, "verdict": "met", "reason": "fit_model.py fits."},
                    {"unit": 0, "criterion": 1, "verdict": "unmet", "reason": "No report file."},
                ]
            }
        )
    )


__all__ = [
    "CRIT_NEXT",
    "CRIT_V1",
    "CRIT_V2",
    "FIT_CRITERION",
    "REPORT_CRITERION",
    "RESULT_1",
    "RESULT_2",
    "UNIT_ONE",
    "Harness",
    "ScriptedClient",
    "contract_reply",
    "harness",
    "make_tree",
    "plain_turn",
    "reply_schema",
    "reply_turn",
    "usage_sample",
    "verdict_reply",
]
