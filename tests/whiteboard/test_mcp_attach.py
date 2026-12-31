"""A whiteboard picture that arrives mid-turn rides on the next scigent tool result."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from scigent.kernel import gates  # noqa: E402
from scigent.tools import mcp_server as ms  # noqa: E402
from scigent.whiteboard import feed, render  # noqa: E402
from scigent.whiteboard.model import Board  # noqa: E402


@pytest.fixture
def sid() -> Iterator[str]:
    session_id = f"wb-{uuid.uuid4()}"
    gates._reset_worker_advisories_for_tests()
    yield session_id
    feed.forget(session_id)


def _offer(session_id: str) -> None:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (10.0, 10.0)], 4, now=1)
    feed.offer(session_id, render.snapshot(b, since_seq=0))


def _spec(fn: Any) -> SimpleNamespace:
    return SimpleNamespace(
        name="probe",
        description="probe tool",
        input_schema={"type": "object", "properties": {}},
        func=fn,
        max_result_size_chars=None,
        volatile=True,
    )


def test_attach_appends_text_then_image_once(sid: str) -> None:
    result = {"content": [{"type": "text", "text": "tool output"}]}
    assert ms._attach_board_view(result, sid) is result
    _offer(sid)
    out = ms._attach_board_view(result, sid)
    assert [c["type"] for c in out["content"]] == ["text", "text", "image"]
    assert out["content"][0] == {"type": "text", "text": "tool output"}
    assert "<whiteboard>" in out["content"][1]["text"] and out["content"][2]["mimeType"] == "image/png"
    assert result["content"] == [{"type": "text", "text": "tool output"}]
    assert ms._attach_board_view(result, sid) is result


def test_attach_without_a_session_is_a_no_op(sid: str) -> None:
    _offer(sid)
    result = {"content": []}
    assert ms._attach_board_view(result, None) is result
    assert feed.take(sid) is not None


def test_sdk_tool_attaches_for_its_authoritative_session(sid: str) -> None:
    tool = ms._make_sdk_tool(_spec(lambda **kw: {"ok": True, "v": 1}), authoritative_session_id=sid)
    first = asyncio.run(tool.handler({}))
    assert len(first["content"]) == 1
    _offer(sid)
    second = asyncio.run(tool.handler({}))
    assert [c["type"] for c in second["content"]] == ["text", "text", "image"]
    third = asyncio.run(tool.handler({}))
    assert len(third["content"]) == 1
