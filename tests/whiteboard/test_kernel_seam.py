"""The kernel overlays the whiteboard view on the turn's ask message, wire-only."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

from scigent.kernel import agent as agent_mod
from scigent.kernel.agent import ScigentAgent

_ATTACHMENT = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QQ=="}}
_BOARD = [
    {"type": "text", "text": "board text"},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "Qg=="}},
]


def _stub(**over: Any) -> SimpleNamespace:
    msgs = [{"role": "user", "content": "first", "turn_id": 1}, {"role": "user", "content": "do X", "turn_id": 2}]
    base: dict[str, Any] = dict(
        session_id="host",
        _turn_memory_context="",
        _turn_autonomy_context="",
        _turn_resolved_attachment_blocks=None,
        _turn_board_blocks=None,
        _messages=msgs,
        _wire_messages=[{"role": m["role"], "content": m["content"]} for m in msgs],
        _turn_ask_idx=1,
        _turn_ask_turn_id=2,
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_whiteboard_is_a_structured_overlay_after_attachments() -> None:
    names = [name for name, _attr in agent_mod._API_STRUCTURED_OVERLAYS]
    assert ("whiteboard", "_turn_board_blocks") in agent_mod._API_STRUCTURED_OVERLAYS
    assert names.index("attachments") < names.index("whiteboard")


def test_board_blocks_trail_attachments_on_the_ask_only() -> None:
    stub = _stub(_turn_resolved_attachment_blocks=[_ATTACHMENT], _turn_board_blocks=_BOARD)
    comp = ScigentAgent._compose_api_messages(stub)
    assert comp.target_index == 1
    assert comp.messages[1]["content"] == [{"type": "text", "text": "do X"}, _ATTACHMENT, *_BOARD]
    assert comp.messages[0] == stub._wire_messages[0]
    assert stub._wire_messages[1]["content"] == "do X" and stub._messages[1]["content"] == "do X"


def test_board_blocks_alone_make_list_content() -> None:
    comp = ScigentAgent._compose_api_messages(_stub(_turn_board_blocks=_BOARD))
    assert comp.messages[1]["content"] == [{"type": "text", "text": "do X"}, *_BOARD]


def test_call_llm_reads_the_feed_before_composing() -> None:
    src = inspect.getsource(ScigentAgent._call_llm)
    first = src.index("board_feed.blocks_for_send(self.session_id, resend=not resuming)")
    assert first < src.index("composition = self._compose_api_messages()")
    retry = src.index("board_feed.blocks_for_send(self.session_id, resend=True)")
    assert retry < src.rindex("composition = self._compose_api_messages()")
