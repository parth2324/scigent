"""The mock Messages API: direct protocol checks (anthropic SDK) + a real CLI round-trip through it."""

from __future__ import annotations

import asyncio
from pathlib import Path

import anthropic
import pytest

from support.mock_messages_api import MockMessagesAPI, MockRequest, agent_calls, error, text, tool_result_text, tool_use
from support.sdk_env import MOCK_API_KEY


def _client(api: MockMessagesAPI) -> anthropic.Anthropic:
    return anthropic.Anthropic(base_url=api.base_url, api_key=MOCK_API_KEY, max_retries=0)


def _ask(api: MockMessagesAPI, prompt: str, **kw: object) -> anthropic.types.Message:
    return _client(api).messages.create(
        model="claude-mock", max_tokens=64, system="HOSTMARK", messages=[{"role": "user", "content": prompt}], **kw
    )


# -- protocol (no CLI) ------------------------------------------------------------------------


def test_default_reply_non_streaming(mock_api: MockMessagesAPI) -> None:
    msg = _ask(mock_api, "hi")
    assert msg.content[0].text == "MOCK_OK"
    assert msg.stop_reason == "end_turn"
    (req,) = mock_api.requests()
    assert req.label == "default" and req.system_text == "HOSTMARK" and req.last_text == "hi"
    assert req.body["max_tokens"] == 64


def test_streaming_text_in_chunks(mock_api: MockMessagesAPI) -> None:
    mock_api.on(text("abcdefghij", chunks=5, delay=0.01), text="stream me", label="slow")
    with _client(mock_api).messages.stream(
        model="claude-mock", max_tokens=64, messages=[{"role": "user", "content": "please stream me"}]
    ) as stream:
        deltas = list(stream.text_stream)
        final = stream.get_final_message()
    assert "".join(deltas) == "abcdefghij" and len([d for d in deltas if d]) == 5
    assert final.content[0].text == "abcdefghij"
    assert mock_api.requests(label="slow")[0].stream


def test_parallel_agent_tool_uses_streaming(mock_api: MockMessagesAPI) -> None:
    mock_api.on(agent_calls(["job A", "job B", "job C"], subagent_type="worker"), system="HOSTMARK")
    with _client(mock_api).messages.stream(
        model="claude-mock", max_tokens=64, system="HOSTMARK", messages=[{"role": "user", "content": "fan out"}]
    ) as stream:
        final = stream.get_final_message()
    uses = [b for b in final.content if b.type == "tool_use"]
    assert [u.name for u in uses] == ["Agent"] * 3
    assert [u.input["prompt"] for u in uses] == ["job A", "job B", "job C"]
    assert len({u.id for u in uses}) == 3
    assert final.stop_reason == "tool_use"


def test_responder_filters_times_and_callables(mock_api: MockMessagesAPI) -> None:
    mock_api.on(text("once"), text="x", times=1, label="first")
    mock_api.on(lambda req: text(f"echo:{req.last_text}"), match=lambda r: "x" in r.last_text, label="echo")
    assert _ask(mock_api, "x1").content[0].text == "once"
    assert _ask(mock_api, "x2").content[0].text == "echo:x2"
    assert _ask(mock_api, "nope").content[0].text == "MOCK_OK"
    assert [r.label for r in mock_api.requests()] == ["first", "echo", "default"]


def test_tool_result_filter(mock_api: MockMessagesAPI) -> None:
    mock_api.on(text("got it"), tool_result=True)
    msg = _client(mock_api).messages.create(
        model="claude-mock",
        max_tokens=64,
        messages=[
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "DATA"}]},
        ],
    )
    assert msg.content[0].text == "got it"
    req = mock_api.requests()[0]
    assert req.has_tool_result and tool_result_text(req.tool_results[0]) == "DATA"


def test_count_tokens_and_error(mock_api: MockMessagesAPI) -> None:
    mock_api.count_tokens_value = 42
    n = _client(mock_api).messages.count_tokens(model="claude-mock", messages=[{"role": "user", "content": "hi"}])
    assert n.input_tokens == 42
    mock_api.on(error(529, "overloaded_error", "busy"))
    with pytest.raises(anthropic.APIStatusError) as exc:
        _ask(mock_api, "hi")
    assert exc.value.status_code == 529
    assert len(mock_api.requests(messages_only=False)) == 2


# -- real CLI round-trip ----------------------------------------------------------------------


async def _turn(client: object, prompt: str) -> tuple[str, object]:
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    await client.query(prompt)  # type: ignore[attr-defined]
    texts: list[str] = []
    result = None
    async for m in client.receive_response():  # type: ignore[attr-defined]
        if isinstance(m, AssistantMessage):
            texts += [b.text for b in m.content if isinstance(b, TextBlock)]
        elif isinstance(m, ResultMessage):
            result = m
    assert result is not None, "no ResultMessage"
    return " ".join(texts), result


async def test_cli_round_trip_tool_use_and_fork(
    mock_api: MockMessagesAPI, make_sdk_options, work_dir: Path, claude_config_dir: Path
) -> None:
    from claude_agent_sdk import ClaudeSDKClient, fork_session

    data = work_dir / "data.txt"
    data.write_text("SENTINEL-4711\n", encoding="utf-8")

    def after_tool(req: MockRequest) -> object:
        return text("READ_DONE " + tool_result_text(req.tool_results[0]).strip()[:200])

    mock_api.on(tool_use(("Read", {"file_path": str(data)})), system="HOSTMARK", text="USE_TOOL", tool_result=False,
                label="host_tool")
    mock_api.on(after_tool, system="HOSTMARK", tool_result=True, label="host_after_tool")
    mock_api.on(text("HELLO_BACK"), system="HOSTMARK", label="host_text")

    async with asyncio.timeout(180):
        async with ClaudeSDKClient(make_sdk_options()) as client:
            reply, res1 = await _turn(client, "hello there")
            assert "HELLO_BACK" in reply and not res1.is_error
            reply, res2 = await _turn(client, "USE_TOOL now")
            assert "READ_DONE" in reply and not res2.is_error
        sid = res2.session_id

        (after,) = mock_api.requests(label="host_after_tool")
        assert "SENTINEL-4711" in tool_result_text(after.tool_results[0])
        assert mock_api.requests(label="host_tool")[0].tool_names.count("Read") == 1

        fork_id = fork_session(sid, directory=str(work_dir)).session_id
        assert fork_id != sid
        assert list(claude_config_dir.glob(f"projects/*/{fork_id}.jsonl")), "fork transcript not written"

        async with ClaudeSDKClient(make_sdk_options(resume=fork_id)) as client:
            reply, res3 = await _turn(client, "after the fork")
            assert "HELLO_BACK" in reply and not res3.is_error
        assert res3.session_id == fork_id

    last = mock_api.requests(label="host_text")[-1]
    history = last.all_text
    assert "hello there" in history and "USE_TOOL now" in history and "after the fork" in history
