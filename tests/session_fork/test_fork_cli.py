"""Fork primitive against the real Claude Code CLI (2.1.337) and the mock Messages API.

Session A: a text turn, then a turn whose assistant message calls the scigent ``delegate_parallel``
tool (unknown to this CLI, so A itself records an error result — irrelevant: every fork below is
cut AT the tool_use, which makes it dangling in the fork exactly as a mid-turn delegation is).

Checks: a clean-point fork resumes with the exact prefix; a fork at the dangling delegate call with
our stub resumes with the stub VERBATIM and no synthetic "[Tool call interrupted…]" result (and,
as a control, the same cut WITHOUT a stub does get that synthetic result; the CLI's placeholder
assistant turn "No response requested." before the next prompt is still inserted and is pinned); the caller-authored
delegation-mode stub is used verbatim; A's transcript is byte-identical throughout; the fork never
re-dispatches (the delegate tool is never called again after resume).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Any

import pytest
from support.mock_messages_api import MockMessagesAPI, MockRequest, text, tool_result_text, tool_use
from support.sdk_env import sdk_env, sdk_options

from scigent.sessions import fork as F

DELEGATE = "mcp__scigent_tools__delegate_parallel"
INTERRUPTED = "Tool call interrupted"


async def _turn(client: Any, prompt: str) -> Any:
    from claude_agent_sdk import ResultMessage

    await client.query(prompt)
    result = None
    async for msg in client.receive_response():
        if isinstance(msg, ResultMessage):
            result = msg
    assert result is not None
    return result


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tool_results_of(message: dict[str, Any]) -> dict[str, str]:
    content = message.get("content")
    if not isinstance(content, list):
        return {}
    return {
        str(b.get("tool_use_id")): tool_result_text(b)
        for b in content
        if isinstance(b, dict) and b.get("type") == "tool_result"
    }


def _tool_results(req: MockRequest) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in req.messages:
        out.update(_tool_results_of(m))
    return out


async def test_fork_points_against_real_cli(
    mock_api: MockMessagesAPI, claude_cli: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_agent_sdk import ClaudeSDKClient

    # An explicit config dir that is NOT in os.environ: the fork must find it by argument only.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    cfg = tmp_path / "cfg_explicit"
    cfg.mkdir()
    work = tmp_path / "work"
    env = sdk_env(mock_api.base_url, cfg)

    def opts(**kw: Any) -> Any:
        return sdk_options(claude_cli, work, env, **kw)

    mock_api.on(
        tool_use((DELEGATE, {"briefs": [{"id": "b1", "task": "x"}]})),
        system="HOSTMARK",
        text="DELEGATE_NOW",
        tool_result=False,
        label="delegate_call",
    )
    mock_api.on(text("AFTER_TOOL"), system="HOSTMARK", tool_result=True, label="after_tool")
    mock_api.on(text("HELLO_BACK"), system="HOSTMARK", label="host_text")
    env_before = dict(os.environ)

    async with asyncio.timeout(240):
        async with ClaudeSDKClient(opts()) as client:
            r1 = await _turn(client, "turn one")
            r2 = await _turn(client, "DELEGATE_NOW please")
        a_sid = r2.session_id
        assert r1.session_id == a_sid and not r2.is_error
        assert len(mock_api.requests(label="delegate_call")) == 1

        a_path = F.locate_session_file(a_sid, directory=work, config_dir=cfg)
        a_hash = _sha(a_path)
        entries = F.read_chain_entries(a_path)
        a1 = next(e for e in entries if e["type"] == "assistant")["uuid"]
        cut_entry = next(
            e
            for e in entries
            if e["type"] == "assistant" and any(b.get("type") == "tool_use" for b in e["message"]["content"])
        )
        tool_use_id = next(b["id"] for b in cut_entry["message"]["content"] if b.get("type") == "tool_use")

        # 1) clean point: exact prefix, no stub
        clean = F.fork_cli_session("branch", a_sid, directory=work, up_to_message_id=a1, config_dir=cfg)
        assert clean.stubbed_calls == ()
        async with ClaudeSDKClient(opts(resume=clean.session_id)) as client:
            r = await _turn(client, "after clean fork")
        assert r.session_id == clean.session_id and not r.is_error
        last = mock_api.log[-1]
        assert "turn one" in last.all_text and "after clean fork" in last.all_text
        assert "DELEGATE_NOW" not in last.all_text

        # 2) control: the same dangling cut WITHOUT a stub -> the CLI synthesizes an interruption
        bare = F.offline_fork(a_sid, directory=work, up_to_message_id=cut_entry["uuid"], config_dir=cfg)
        async with ClaudeSDKClient(opts(resume=bare.session_id)) as client:
            await _turn(client, "after bare fork")
        assert INTERRUPTED in _tool_results(mock_api.log[-1]).get(tool_use_id, "")

        # 3) branch fork at the dangling delegate call, with our stub
        n_delegate = len(mock_api.requests(label="delegate_call"))
        stubbed = F.fork_cli_session(
            "branch", a_sid, directory=work, up_to_message_id=cut_entry["uuid"], config_dir=cfg, parent_label="S-A"
        )
        assert [c.tool_use_id for c in stubbed.stubbed_calls] == [tool_use_id]
        expected = F.default_stub_text("branch", stubbed.stubbed_calls[0], parent_label="S-A")
        async with ClaudeSDKClient(opts(resume=stubbed.session_id)) as client:
            r = await _turn(client, "after stubbed fork")
        assert r.session_id == stubbed.session_id and not r.is_error
        req = mock_api.log[-1]
        assert _tool_results(req)[tool_use_id] == expected  # verbatim
        assert INTERRUPTED not in req.all_text and all(INTERRUPTED not in v for v in _tool_results(req).values())
        # The CLI still closes a transcript whose leaf is a user entry with its placeholder assistant
        # turn ("No response requested.") before the new prompt. That is not the interruption
        # self-heal (whose synthetic tool_result is asserted absent above); pinned here so a CLI
        # change in either direction is noticed.
        roles = [m["role"] for m in req.messages]
        stub_at = next(i for i, m in enumerate(req.messages) if tool_use_id in _tool_results_of(m))
        assert roles[stub_at:] == ["user", "assistant", "user"]
        assert "after stubbed fork" in req.all_text
        assert len(mock_api.requests(label="delegate_call")) == n_delegate  # nothing re-dispatched

        # 4) delegation mode: the caller-authored coordinator stub is used verbatim
        coord = "COORDINATOR STUB: you coordinate briefs b1"
        deleg = F.fork_cli_session(
            "delegation",
            a_sid,
            directory=work,
            up_to_message_id=cut_entry["uuid"],
            config_dir=cfg,
            stub_overrides={tool_use_id: coord},
        )
        async with ClaudeSDKClient(opts(resume=deleg.session_id)) as client:
            await _turn(client, "coordinate now")
        assert _tool_results(mock_api.log[-1])[tool_use_id] == coord
        assert len(mock_api.requests(label="delegate_call")) == n_delegate

    # Parent untouched; environment never mutated.
    assert _sha(a_path) == a_hash
    assert dict(os.environ) == env_before
