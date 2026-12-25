"""Ledger v2 (B2): the claude_code provider's reply-envelope wiring, with fake SDK messages only.

The CLI implements ``--json-schema`` as a forced ``StructuredOutput`` tool call: its input streams
as ``input_json_delta`` StreamEvents, the full block arrives in an AssistantMessage, a synthetic
tool_result follows, and ``ResultMessage.structured_output`` carries the envelope. No CLI is
started and no model is called.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from scigent.model import inflight  # noqa: E402
from scigent.model.providers import claude_code as cc  # noqa: E402
from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL  # noqa: E402
from scigent.model.reply_envelope import output_format, reply_schema  # noqa: E402

ENVELOPE = {"kind": "result", "msg": 'Done.\nSee "a.py".', "info": ["a.py"]}


# ---- fake SDK messages ---------------------------------------------------------------------------


def _ev(event: dict[str, Any], parent: str | None = None) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event, parent_tool_use_id=parent)


def _reply_stream(tool_id: str, envelope: dict[str, Any], *, index: int = 0, step: int = 4) -> list[StreamEvent]:
    doc = json.dumps(envelope)
    events = [
        _ev({"type": "message_start", "message": {}}),
        _ev(
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {"type": "tool_use", "id": tool_id, "name": STRUCTURED_OUTPUT_TOOL, "input": {}},
            }
        ),
    ]
    events += [
        _ev(
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "input_json_delta", "partial_json": doc[i : i + step]},
            }
        )
        for i in range(0, len(doc), step)
    ]
    events.append(_ev({"type": "content_block_stop", "index": index}))
    return events


def _reply_block(tool_id: str, envelope: dict[str, Any], parent: str | None = None) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id=tool_id, name=STRUCTURED_OUTPUT_TOOL, input=dict(envelope))],
        model="m",
        parent_tool_use_id=parent,
    )


def _reply_ack(tool_id: str) -> UserMessage:
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=tool_id, content="Structured output provided successfully")]
    )


def _result(structured: Any = None, text: str | None = "raw result text") -> ResultMessage:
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


# ---- harness -------------------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.stream: list[str] = []
        self.progress: list[tuple[str, str]] = []
        self.execs: list[dict[str, Any]] = []

    def on_exec(self, **kw: Any) -> None:
        self.execs.append(kw)


def _session(rec: _Recorder, can_use_tool: Any = None) -> cc.WorkerSession:
    return cc.WorkerSession(
        options=SimpleNamespace(resume=None, extra_args={}, model="claude-sonnet-5"),
        tool_specs=[],
        can_use_tool=can_use_tool,
        on_tool_exec=rec.on_exec,
    )


def _drive(messages: list[Any], rec: _Recorder | None = None, can_use_tool: Any = None) -> tuple[Any, _Recorder]:
    rec = rec or _Recorder()
    ws = _session(rec, can_use_tool)
    st = cc._StreamState(
        stream_callback=rec.stream.append,
        tool_progress=lambda name, status: rec.progress.append((name, status)),
    )

    async def _run() -> None:
        for m in messages:
            await ws._handle_stream_message(m, st)

    asyncio.run(_run())
    return ws._finish_stream(st), rec


# ---- streaming and reconcile ---------------------------------------------------------------------


def test_stream_events_stream_msg_live() -> None:
    msgs = [*_reply_stream("t1", ENVELOPE), _reply_block("t1", ENVELOPE), _reply_ack("t1"), _result(ENVELOPE)]
    result, rec = _drive(msgs)
    assert "".join(rec.stream) == ENVELOPE["msg"]
    assert len(rec.stream) > 1  # streamed in pieces, not in one go at the tool block
    assert result.text == ENVELOPE["msg"]
    assert result.reply_envelopes == [ENVELOPE]


def test_tool_block_reconciles_the_unstreamed_remainder() -> None:
    # Only part of the JSON streamed (e.g. the stream was cut off); the block carries the rest.
    doc = json.dumps(ENVELOPE)
    cut = doc.index("See")
    partial = [
        _ev(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "t1", "name": STRUCTURED_OUTPUT_TOOL},
            }
        ),
        _ev(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": doc[:cut]},
            }
        ),
    ]
    _result_obj, rec = _drive([*partial, _reply_block("t1", ENVELOPE), _result(ENVELOPE)])
    assert rec.stream[0] == "Done.\n"
    assert "".join(rec.stream) == ENVELOPE["msg"]


def test_without_stream_events_the_block_emits_msg_whole() -> None:
    _result_obj, rec = _drive([_reply_block("t1", ENVELOPE), _reply_ack("t1"), _result(ENVELOPE)])
    assert rec.stream == [ENVELOPE["msg"]]


def test_mismatched_block_emits_nothing_more() -> None:
    other = {**ENVELOPE, "msg": "Completely different"}
    msgs = [*_reply_stream("t1", ENVELOPE), _reply_block("t1", other), _result(other)]
    result, rec = _drive(msgs)
    assert "".join(rec.stream) == ENVELOPE["msg"]
    assert result.text == "Completely different"  # the final envelope is authoritative


def test_structured_output_is_not_a_tool_call() -> None:
    gate_calls: list[Any] = []

    async def _precheck(calls: list[Any]) -> None:
        gate_calls.extend(calls)

    gate = SimpleNamespace(_scigent_precheck_tool_batch=_precheck)
    text = AssistantMessage(content=[TextBlock(text="Working. ")], model="m")
    msgs = [text, *_reply_stream("t1", ENVELOPE), _reply_block("t1", ENVELOPE), _reply_ack("t1"), _result(ENVELOPE)]
    rec = _Recorder()
    ws = _session(rec, can_use_tool=gate)
    st = cc._StreamState(
        stream_callback=rec.stream.append,
        tool_progress=lambda name, status: rec.progress.append((name, status)),
    )

    async def _run() -> None:
        for m in msgs:
            await ws._handle_stream_message(m, st)

    asyncio.run(_run())
    assert rec.progress == [] and rec.execs == []
    assert st.tool_names == {} and st.tool_starts == {} and st.tool_ordinal == 0
    assert "t1" not in ws._assistant_tool_use_ids
    assert st.reply_tool_ids == {"t1"}
    assert all(name != STRUCTURED_OUTPUT_TOOL for _id, name, _args in gate_calls)
    assert rec.stream[0] == "Working. "


def test_real_tool_calls_still_report_alongside_the_reply() -> None:
    tool = AssistantMessage(content=[ToolUseBlock(id="r1", name="Grep", input={"pattern": "x"})], model="m")
    tool_res = UserMessage(content=[ToolResultBlock(tool_use_id="r1", content="found")])
    msgs = [tool, tool_res, _reply_block("t1", ENVELOPE), _reply_ack("t1"), _result(ENVELOPE)]
    _result_obj, rec = _drive(msgs)
    assert rec.progress == [("Grep", "starting"), ("Grep", "done")]
    assert [e["tool_name"] for e in rec.execs] == ["Grep"]


# ---- result handling and fallback ----------------------------------------------------------------


def test_result_structured_output_becomes_envelopes_and_text() -> None:
    result, _rec = _drive([_result(ENVELOPE, text="ignored raw")])
    assert result.text == ENVELOPE["msg"] and result.reply_envelopes == [ENVELOPE]


@pytest.mark.parametrize("structured", [None, {"kind": "bogus", "msg": "x", "info": []}, "not json", 42])
def test_invalid_or_missing_structured_output_falls_back_to_raw_text(structured: Any) -> None:
    text = AssistantMessage(content=[TextBlock(text="plain reply")], model="m")
    result, _rec = _drive([text, _result(structured, text="raw result text")])
    assert result.reply_envelopes == []
    assert result.text == "raw result text"


def test_fallback_without_result_text_uses_assistant_text() -> None:
    text = AssistantMessage(content=[TextBlock(text="plain reply")], model="m")
    result, _rec = _drive([text, _result(None, text=None)])
    assert result.text == "plain reply" and result.reply_envelopes == []


def test_subagent_stream_events_and_blocks_are_ignored() -> None:
    sub = {"kind": "result", "msg": "child text", "info": []}
    msgs = [*(_ev(e.event, parent="agent-1") for e in _reply_stream("c1", sub)), _result(None, text="raw")]
    _result_obj, rec = _drive(msgs)
    assert rec.stream == []


def test_steer_with_two_results_gives_two_envelopes_and_joined_text() -> None:
    second = {"kind": "update", "msg": "Also handled the steer.", "info": []}
    msgs = [
        *_reply_stream("t1", ENVELOPE),
        _reply_block("t1", ENVELOPE),
        _reply_ack("t1"),
        _result(ENVELOPE),
        *_reply_stream("t2", second),
        _reply_block("t2", second),
        _reply_ack("t2"),
        _result(second),
    ]
    result, rec = _drive(msgs)
    assert result.reply_envelopes == [ENVELOPE, second]
    assert result.text == f"{ENVELOPE['msg']}\n\n{second['msg']}"
    assert "".join(rec.stream) == ENVELOPE["msg"] + second["msg"]  # each result streams afresh


def test_schema_retry_is_not_streamed_twice() -> None:
    retry = {"kind": "result", "msg": "Second attempt text", "info": []}
    msgs = [
        *_reply_stream("t1", ENVELOPE),
        _reply_block("t1", ENVELOPE),
        _reply_ack("t1"),
        *_reply_stream("t2", retry, index=1),
        _reply_block("t2", retry),
        _reply_ack("t2"),
        _result(retry),
    ]
    result, rec = _drive(msgs)
    assert "".join(rec.stream) == ENVELOPE["msg"]  # only the first attempt streamed
    assert result.text == retry["msg"]  # the persisted envelope wins


def test_text_deltas_are_not_streamed_twice() -> None:
    delta = _ev({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "dup"}})
    text = AssistantMessage(content=[TextBlock(text="dup")], model="m")
    _result_obj, rec = _drive([delta, text, _result(None)])
    assert rec.stream == ["dup"]


def test_provider_response_carries_reply_envelopes() -> None:
    result, _rec = _drive([_result(ENVELOPE)])
    resp = cc._provider_response("m", result, False, SimpleNamespace(tool_events=[]))
    assert resp.reply_envelopes == [ENVELOPE] and resp.text == ENVELOPE["msg"]


# ---- options -------------------------------------------------------------------------------------


def _options(tmp_path: Path, **kw: Any) -> Any:
    from scigent.agents.capability_policy import resolve_capability

    return cc._build_worker_options(
        system_text="S",
        workdir=str(tmp_path),
        max_turns=2,
        model="claude-sonnet-5[1m]",
        effort="low",
        capability=resolve_capability(None, policy="inspector"),
        **kw,
    )


def test_options_carry_the_schema_only_when_requested(tmp_path: Path) -> None:
    plain = _options(tmp_path)
    assert plain.output_format is None
    assert not plain.include_partial_messages
    assert STRUCTURED_OUTPUT_TOOL not in plain.tools and STRUCTURED_OUTPUT_TOOL not in plain.allowed_tools

    schema = reply_schema()
    opts = _options(tmp_path, reply_schema=schema)
    assert opts.output_format == output_format(schema)
    assert opts.include_partial_messages is True
    assert STRUCTURED_OUTPUT_TOOL in opts.tools and STRUCTURED_OUTPUT_TOOL in opts.allowed_tools
    assert STRUCTURED_OUTPUT_TOOL not in opts.disallowed_tools
    # The rest of the containment surface is unchanged.
    assert sorted(t for t in opts.tools if t != STRUCTURED_OUTPUT_TOOL) == sorted(plain.tools)
    assert sorted(t for t in opts.allowed_tools if t != STRUCTURED_OUTPUT_TOOL) == sorted(plain.allowed_tools)
    assert opts.disallowed_tools == plain.disallowed_tools


# ---- one-shot send end to end (scripted fake client) ---------------------------------------------


class _ScriptedClient:
    script: list[Any] = []
    seen_options: list[Any] = []

    def __init__(self, options: Any = None) -> None:
        _ScriptedClient.seen_options.append(options)
        self._q: list[Any] = []

    async def __aenter__(self) -> _ScriptedClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def interrupt(self) -> None:
        return None

    async def query(self, prompt: Any) -> None:
        self._q = list(_ScriptedClient.script)

    async def receive_response(self) -> Any:
        for m in self._q:
            yield m
            if isinstance(m, ResultMessage):
                return


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> type[_ScriptedClient]:
    inflight.reset_for_tests()
    _ScriptedClient.seen_options = []
    monkeypatch.setattr(cc, "ClaudeSDKClient", _ScriptedClient)
    yield _ScriptedClient
    inflight.reset_for_tests()


def _send(tmp_path: Path, **extra: Any) -> Any:
    from scigent.agents.capability_policy import resolve_capability

    provider = cc.ClaudeCodeProvider(max_turns=2)
    chunks: list[str] = []
    resp = provider.send(
        model="claude-sonnet-5",
        system="sys",
        messages=[{"role": "user", "content": "go"}],
        extra={
            "cwd": str(tmp_path),
            "capability": resolve_capability(None, policy="inspector"),
            "effort": "low",
            **extra,
        },
        stream_callback=chunks.append,
    )
    return resp, chunks


def test_oneshot_send_with_reply_schema(scripted: type[_ScriptedClient], tmp_path: Path) -> None:
    scripted.script = [
        *_reply_stream("t1", ENVELOPE),
        _reply_block("t1", ENVELOPE),
        _reply_ack("t1"),
        _result(ENVELOPE),
    ]
    resp, chunks = _send(tmp_path, reply_schema=reply_schema())
    assert resp.reply_envelopes == [ENVELOPE] and resp.text == ENVELOPE["msg"]
    assert "".join(chunks) == ENVELOPE["msg"]
    opts = scripted.seen_options[-1]
    assert opts.output_format == output_format() and opts.include_partial_messages is True
    assert resp.tool_events == []


def test_oneshot_send_without_reply_schema(scripted: type[_ScriptedClient], tmp_path: Path) -> None:
    scripted.script = [AssistantMessage(content=[TextBlock(text="hello")], model="m"), _result(None, text="hello")]
    resp, chunks = _send(tmp_path)
    assert resp.reply_envelopes == [] and resp.text == "hello" and chunks == ["hello"]
    opts = scripted.seen_options[-1]
    assert opts.output_format is None and STRUCTURED_OUTPUT_TOOL not in opts.tools


@pytest.mark.parametrize(
    "bad",
    [None, {"kind": "update", "msg": "steer answer", "info": [1]}, "not json"],
    ids=["missing", "invalid-info", "not-json"],
)
def test_mixed_turn_keeps_text_of_results_without_a_valid_envelope(bad: Any) -> None:
    """A steer answered in a second result with a missing/invalid envelope keeps its raw text, in order."""
    third = {"kind": "update", "msg": "Third part.", "info": []}
    msgs = [
        _result(ENVELOPE, text="ignored raw"),
        _result(bad, text="The steer's plain answer."),
        _result(third, text="ignored raw too"),
    ]
    result, _rec = _drive(msgs)
    assert result.reply_envelopes == [ENVELOPE, third]
    assert result.text == f"{ENVELOPE['msg']}\n\nThe steer's plain answer.\n\n{third['msg']}"


def test_mixed_turn_drops_an_empty_raw_result() -> None:
    result, _rec = _drive([_result(ENVELOPE), _result(None, text=None)])
    assert result.text == ENVELOPE["msg"]
