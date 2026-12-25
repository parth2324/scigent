"""Ledger v2 (B2): the persistent live path never refuses ``StructuredOutput`` on the main thread and
never retains partial-message StreamEvents in a turn's messages. No CLI, no model call."""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, StreamEvent, TextBlock

from scigent.model.providers import worker_process as wp
from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL


def _live(**cfg: Any) -> wp.LiveSession:
    lt = wp.LoopThread("so-unit")
    opts = ClaudeAgentOptions(cwd="C:/w", tools=["Read"], system_prompt="SP", model="claude-haiku-4-5")
    return wp.LiveSession("s1", opts, "fp", lt, wp.WorkerProcessConfig(**cfg))


def test_structured_output_is_whitelisted_on_the_main_thread_only() -> None:
    live = _live()
    try:
        live.host_builtins = frozenset({"Read"})  # Q-11 widened tools: other builtins are refused
        assert live._host_builtin_denied(STRUCTURED_OUTPUT_TOOL, None) is False
        assert live._host_builtin_denied("Write", None) is True
        assert live._host_builtin_denied(STRUCTURED_OUTPUT_TOOL, "agent-1") is True  # subagents: unchanged
        live.host_builtins = None
        assert live._host_builtin_denied(STRUCTURED_OUTPUT_TOOL, None) is False
        live.host_denied_mcp = frozenset({STRUCTURED_OUTPUT_TOOL})  # even a misconfigured deny set
        assert live._host_builtin_denied(STRUCTURED_OUTPUT_TOOL, None) is False
    finally:
        live.lt.stop()


def test_the_pretooluse_trampoline_lets_structured_output_through() -> None:
    live = _live()
    try:
        live.host_builtins = frozenset({"Read"})
        live._install(wp.TurnBinding())

        async def scenario() -> Any:
            return await live._hook_pre_tool_use({"tool_name": STRUCTURED_OUTPUT_TOOL}, "t1", {"signal": None})

        out = live.lt.call(scenario(), 10)
        assert out == {}  # no opinion: allowed_tools admits it (the gate never sees it)
        live._install(wp.TurnBinding(deny_all_tools=True))  # a tools-off CLI-initiated segment
        assert live.lt.call(scenario(), 10) == {}

        async def subagent() -> Any:
            hook_input = {"tool_name": STRUCTURED_OUTPUT_TOOL, "agent_id": "a1"}
            return await live._hook_pre_tool_use(hook_input, "t2", {"signal": None})

        denied = live.lt.call(subagent(), 10)
        assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    finally:
        live.lt.stop()


def _ev(i: int, parent: str | None = None) -> StreamEvent:
    return StreamEvent(
        uuid=f"e{i}",
        session_id="sdk-1",
        event={"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "x"}},
        parent_tool_use_id=parent,
    )


class _FakeClient:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = messages

    async def receive_messages(self) -> Any:
        for m in self._messages:
            yield m

    async def interrupt(self) -> None:
        return None


def test_stream_events_are_dispatched_but_not_retained() -> None:
    live = _live()
    try:
        assistant = AssistantMessage(content=[TextBlock(text="hi")], model="m")
        result = ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="sdk-1",
            result="hi",
        )
        messages = [_ev(1), _ev(2), assistant, _ev(3), result]
        live.client = _FakeClient(messages)
        seen: list[Any] = []

        async def _on_message(m: Any) -> None:
            seen.append(m)

        binding = wp.TurnBinding()
        binding.on_message = _on_message
        live._install(binding)

        out = live.lt.call(live._read(binding), 10)
        assert out["result"] is result
        assert not any(isinstance(m, StreamEvent) for m in out["messages"])
        assert out["messages"] == [assistant, result]
        assert seen == messages  # every StreamEvent still reached the turn's reader
        turn = live._result(binding, out)
        assert not any(isinstance(m, StreamEvent) for m in turn.messages)
    finally:
        live.lt.stop()


def test_subagent_stream_events_are_not_routed() -> None:
    live = _live()
    try:
        routed: list[Any] = []

        class _Router:
            def on_message(self, m: Any) -> None:
                routed.append(m)

        live.agent_router = _Router()  # type: ignore[assignment]
        assert live._feed_router(_ev(1, parent="toolu_agent")) is True
        assert routed == []
        main = AssistantMessage(content=[TextBlock(text="sub")], model="m", parent_tool_use_id="toolu_agent")
        assert live._feed_router(main) is True and routed == [main]
        assert live._feed_router(_ev(2)) is False  # a main-thread event is the turn's
    finally:
        live.lt.stop()
