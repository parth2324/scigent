"""The Claude Code provider carries the last message's image blocks in the worker prompt."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import PermissionResultAllow, ResultMessage  # noqa: E402

from scigent.model import inflight  # noqa: E402
from scigent.model.providers import claude_code as cc  # noqa: E402
from scigent.model.providers.worker_process import user_message_stream  # noqa: E402

_IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QQ=="}}


def test_prompt_content_is_text_without_images() -> None:
    messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    assert cc._prompt_content(messages) == cc._flatten_messages_to_prompt(messages)
    assert isinstance(cc._prompt_content([{"role": "user", "content": "hi"}]), str)


def test_prompt_content_adds_the_last_messages_images() -> None:
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "old"}, _IMAGE]},
        {"role": "user", "content": [{"type": "text", "text": "new"}, _IMAGE, {"type": "text", "text": "x"}, _IMAGE]},
    ]
    out = cc._prompt_content(messages)
    assert out == [{"type": "text", "text": cc._flatten_messages_to_prompt(messages)}, _IMAGE, _IMAGE]


def test_user_message_stream_carries_list_content() -> None:
    async def first() -> Any:
        async for msg in user_message_stream("u-1", [{"type": "text", "text": "t"}, _IMAGE]):
            return msg

    msg = asyncio.run(first())
    assert msg["uuid"] == "u-1" and msg["message"]["content"] == [{"type": "text", "text": "t"}, _IMAGE]


class _FakeCLI:
    """A CLI stand-in that records what each query wrote and answers with one result."""

    queries: list[Any] = []

    def __init__(self, options: Any = None) -> None:
        self.out: asyncio.Queue[Any] | None = None

    async def __aenter__(self) -> _FakeCLI:
        self.out = asyncio.Queue()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def interrupt(self) -> None:
        return None

    async def query(self, prompt: Any) -> None:
        if isinstance(prompt, str):
            _FakeCLI.queries.append(prompt)
        else:
            _FakeCLI.queries.extend([msg async for msg in prompt])
        self.out.put_nowait(
            ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="sdk-wb-1",
                total_cost_usd=0.0,
                usage={"input_tokens": 1, "output_tokens": 1},
                result="seen",
            )
        )

    async def receive_response(self) -> Any:
        while True:
            m = await asyncio.wait_for(self.out.get(), timeout=10)
            yield m
            if isinstance(m, ResultMessage):
                return


async def _gate(tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
    return PermissionResultAllow()


def _send(tmp_path: Path, content: Any) -> Any:
    from scigent.agents.capability_policy import resolve_capability

    extra = {
        "cwd": str(tmp_path),
        "capability": resolve_capability(None, policy="analyst"),
        "effort": "low",
        "authoritative_session_id": "sess-wb",
        "can_use_tool": _gate,
    }
    provider = cc.ClaudeCodeProvider(max_turns=2)
    return provider.send(model="claude-haiku-4-5", system="sys", messages=[{"role": "user", "content": content}],
                         extra=extra)


@pytest.fixture
def fake_cli(monkeypatch: pytest.MonkeyPatch) -> type[_FakeCLI]:
    inflight.reset_for_tests()
    _FakeCLI.queries = []
    monkeypatch.setattr(cc, "ClaudeSDKClient", _FakeCLI)
    yield _FakeCLI
    inflight.reset_for_tests()


def test_one_shot_send_writes_images_through_a_user_message(fake_cli: type[_FakeCLI], tmp_path: Path) -> None:
    response = _send(tmp_path, [{"type": "text", "text": "look"}, _IMAGE])
    assert response.text == "seen"
    (msg,) = fake_cli.queries
    assert msg["type"] == "user" and msg["uuid"]
    assert msg["message"]["content"] == [{"type": "text", "text": "[user]\nlook"}, _IMAGE]


def test_one_shot_send_keeps_a_text_prompt(fake_cli: type[_FakeCLI], tmp_path: Path) -> None:
    _send(tmp_path, "plain")
    assert fake_cli.queries == ["[user]\nplain"]
