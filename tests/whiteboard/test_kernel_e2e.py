"""End to end through ``ScigentAgent._call_llm``: a pushed board reaches the next model call once and never starts a turn."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.kernel.agent import ScigentAgent, WorkerContract
from scigent.model.router import ModelResponse
from scigent.whiteboard import feed, render
from scigent.whiteboard.model import Board

SDK_SESSION = str(uuid.uuid4())


class _Router:
    """Records each send's messages and answers with a fixed worker session id."""

    def __init__(self, *, fail_first: bool = False) -> None:
        self.sends: list[list[dict[str, Any]]] = []
        self.fail_first = fail_first

    def send(self, *, messages: list[dict[str, Any]], extra: dict[str, Any], **_kw: Any) -> ModelResponse:
        self.sends.append(messages)
        if self.fail_first and len(self.sends) == 1:
            raise RuntimeError("resume failed")
        return ModelResponse(
            text="ok",
            thinking=None,
            tool_calls=[],
            stop_reason="end_turn",
            usd=0.0,
            provider="fake",
            model="fake",
            role="worker",
            usage={"input": 1, "output": 1, "cache_read": 0, "cache_create": 0},
            raw={"session_id": SDK_SESSION},
        )


class _DB:
    def log_cost(self, **_kw: Any) -> None:
        return None

    def set_worker_sdk_session_id(self, *_a: Any) -> None:
        return None


@pytest.fixture
def sid() -> Iterator[str]:
    session_id = f"wb-{uuid.uuid4()}"
    yield session_id
    feed.forget(session_id)


def _agent(sid: str, router: _Router, *, resume: bool) -> Any:
    agent = ScigentAgent.__new__(ScigentAgent)
    msgs = [{"role": "user", "content": "first", "turn_id": 1}, {"role": "user", "content": "look", "turn_id": 2}]
    agent.__dict__.update(
        session_id=sid,
        router=router,
        state_db=_DB(),
        tools=[],
        callbacks=SimpleNamespace(on_thinking=None, on_status=None, stream_delta=None),
        _system_prompt_for_send=lambda: "system",
        _get_tool_cache=lambda: None,
        publish_worker_dispatch_context=lambda: None,
        _worker_extra=lambda: {},
        _with_reply_schema=lambda extra, _role: extra,
        _worker_max_tokens=lambda _role: 1000,
        _log_failed_llm_cost=lambda *_a, **_k: None,
        _cache_obs=SimpleNamespace(drain_worker_events=lambda _r: None),
        _worker_contract=WorkerContract(owns_tool_loop=True, supports_session_resume=resume),
        _worker_session_live=resume,
        _force_worker_reseed=False,
        _worker_sdk_session_id=SDK_SESSION if resume else None,
        _turn_memory_context="",
        _turn_autonomy_context="",
        _turn_resolved_attachment_blocks=None,
        _turn_board_blocks=None,
        _messages=msgs,
        _wire_messages=[{"role": m["role"], "content": m["content"]} for m in msgs],
        _turn_ask_idx=1,
        _turn_ask_turn_id=2,
        _turn_id=2,
        _trace_buffer=None,
        _trace_id="",
        _delegation_parent_span_id=None,
        _worker_model_override=None,
        _turn_effort=None,
        _turn_worker_runtime=None,
        _turn_runtime_active=False,
        active_agent_id="scigent_host",
    )
    return agent


def _push(sid: str, board: Board) -> None:
    """What ``RealCore.push_whiteboard`` does with the pane's copy."""
    snap = board.copy()
    board.pushed_seq = board.seq
    feed.offer(sid, render.snapshot(snap, since_seq=snap.pushed_seq))


def _drawn() -> Board:
    board = Board.new(now=0.0)
    board.add_stroke([(10, 10), (60, 10), (60, 50)], 1.0, now=3.0)
    board.move(["s1"], 0, -60, now=12.0)
    return board


def _board_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    content = messages[-1]["content"]
    if isinstance(content, str):
        return []
    return list(content[1:])


def test_a_push_starts_no_call(sid: str) -> None:
    router = _Router()
    _agent(sid, router, resume=True)
    _push(sid, _drawn())
    assert router.sends == []


def test_resumed_call_sees_a_pushed_picture_once(sid: str) -> None:
    router = _Router()
    agent = _agent(sid, router, resume=True)
    board = _drawn()
    _push(sid, board)
    agent._call_llm(stream=False)
    agent._call_llm(stream=False)
    first, second = router.sends
    assert len(first) == 1 and first[0]["content"][0] == {"type": "text", "text": "look"}
    text, image = _board_blocks(first)
    assert "t=3.0 add s1 black medium" in text["text"] and "t=12.0 move s1 dx=0 dy=-60" in text["text"]
    assert image["type"] == "image" and image["source"]["media_type"] == "image/png" and image["source"]["data"]
    assert second == [{"role": "user", "content": "look"}]
    assert agent._messages[1]["content"] == "look"
    board.delete(["s1"], now=20.0)
    _push(sid, board)
    agent._call_llm(stream=False)
    [text] = _board_blocks(router.sends[2])
    assert "t=20.0 delete s1" in text["text"] and "add s1" not in text["text"] and "strokes=0" in text["text"]


def test_kernel_loop_provider_gets_the_current_board_every_call(sid: str) -> None:
    router = _Router()
    agent = _agent(sid, router, resume=False)
    _push(sid, _drawn())
    agent._call_llm(stream=False)
    agent._call_llm(stream=False)
    for sent in router.sends:
        assert len(sent) == 2 and sent[0]["content"] == "first"
        text, image = _board_blocks(sent)
        assert "move s1" in text["text"] and image["type"] == "image"
    assert feed.take(sid) is None


def test_reseed_after_a_failed_resume_sends_the_current_board(sid: str) -> None:
    router = _Router(fail_first=True)
    agent = _agent(sid, router, resume=True)
    _push(sid, _drawn())
    agent._call_llm(stream=False)
    failed, reseed = router.sends
    assert len(failed) == 1 and len(reseed) == 2
    assert [b["type"] for b in _board_blocks(reseed)] == ["text", "image"]


def test_no_board_leaves_the_ask_untouched(sid: str) -> None:
    router = _Router()
    _agent(sid, router, resume=True)._call_llm(stream=False)
    assert router.sends == [[{"role": "user", "content": "look"}]]
