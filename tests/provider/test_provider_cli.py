"""Plan Phase 0 against the real Claude Code CLI (2.1.337) and the mock Messages API.

Every send goes through the production ``ClaudeCodeProvider.send`` (options, env, WorkerSession
loop). No real model is ever reached: ``provider_env`` points the CLI at ``mock_api``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from support.mock_messages_api import MockMessagesAPI, MockRequest, text

import scigent.model.providers.claude_code as cc

BOUNDARY = cc.SYSTEM_PROMPT_DYNAMIC_BOUNDARY


@pytest.fixture(autouse=True)
def _fresh_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "_SESSION_LEDGER", cc._SdkSessionLedger())


def _system_blocks(req: MockRequest) -> list[dict[str, Any]]:
    system = req.body.get("system")
    return system if isinstance(system, list) else [{"type": "text", "text": system or ""}]


def _block_with(req: MockRequest, marker: str) -> dict[str, Any]:
    (block,) = [b for b in _system_blocks(req) if marker in b.get("text", "")]
    return block


# -- 0.2: static system prompt + dynamic boundary ---------------------------------------------


def test_static_block_is_byte_identical_across_turns_and_sessions(send: Any, mock_api: MockMessagesAPI) -> None:
    static = "STATICMARK L1-L9 layers\nsoul, identity, skills"
    r1 = send(cc.compose_worker_system_prompt(static, "## L10\nsession_id: AAA"), "turn one")
    r2 = send(cc.compose_worker_system_prompt(static, "## L10\nsession_id: AAA"), "turn two",
              resume=r1.raw["session_id"])
    other = send(cc.compose_worker_system_prompt(static, "## L10\nsession_id: BBB"), "other session")
    assert r2.raw["session_id"] == r1.raw["session_id"] != other.raw["session_id"]

    seed, resumed, other_req = mock_api.requests()
    assert len(resumed.messages) > len(seed.messages)  # the resume really carried history
    static_blocks = [_block_with(r, "STATICMARK") for r in (seed, resumed, other_req)]
    # Byte-identical static block (own cache breakpoint) across turns AND sessions.
    assert static_blocks[0] == static_blocks[1] == static_blocks[2]
    assert "cache_control" in static_blocks[0] and "session_id" not in static_blocks[0]["text"]
    # The per-session tail is its own block, and the marker line never reaches the model.
    assert "AAA" in _block_with(seed, "session_id")["text"]
    assert _block_with(seed, "session_id") == _block_with(resumed, "session_id")
    assert "BBB" in _block_with(other_req, "session_id")["text"]
    assert all(BOUNDARY not in json.dumps(r.body.get("system")) for r in (seed, resumed, other_req))


def test_prompt_file_is_rewritten_only_when_its_bytes_change(send: Any, tmp_path: Path) -> None:
    cwd = tmp_path / "artifacts"
    r1 = send("SAME PROMPT", "one")
    f = cwd / ".scigent_system_prompt.md"
    mtime = f.stat().st_mtime_ns
    time.sleep(0.05)
    send("SAME PROMPT", "two", resume=r1.raw["session_id"])
    assert f.stat().st_mtime_ns == mtime and f.read_text(encoding="utf-8") == "SAME PROMPT"


# -- 0.2: system-prompt snapshot handling ------------------------------------------------------


def test_changed_static_prompt_reaches_the_model_on_resume(send: Any, mock_api: MockMessagesAPI) -> None:
    r1 = send("APPLE static prompt", "one")
    sid = r1.raw["session_id"]
    assert r1.raw["system_prompt_snapshot"] == "on"
    r2 = send("BANANA static prompt", "two", resume=sid)
    r3 = send("BANANA static prompt", "three", resume=sid)
    seed, second, third = mock_api.requests()
    assert "APPLE" in seed.system_text
    # Without handling, the CLI would replay the APPLE record (see the control test below).
    assert "BANANA" in second.system_text and "APPLE" not in second.system_text
    assert r2.raw["system_prompt_snapshot"] == "off"
    # Sticky: `off` never re-records, so an `on` resume would replay APPLE again.
    assert "BANANA" in third.system_text and r3.raw["system_prompt_snapshot"] == "off"


def test_control_unknown_session_keeps_cli_default_and_replays_the_record(
    send: Any, mock_api: MockMessagesAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents the CLI behaviour the handling exists for (and that the default is unchanged)."""
    r1 = send("APPLE static prompt", "one")
    monkeypatch.setattr(cc, "_SESSION_LEDGER", cc._SdkSessionLedger())  # this process forgot the session
    r2 = send("BANANA static prompt", "two", resume=r1.raw["session_id"])
    assert r2.raw["system_prompt_snapshot"] == "on"
    assert "APPLE" in mock_api.requests()[1].system_text


# -- 0.1: real CLI cumulative cost -> per-turn delta ------------------------------------------


def test_real_cli_resumed_turns_record_per_turn_cost(send: Any, mock_api: MockMessagesAPI) -> None:
    r1 = send("COST prompt", "one")
    sid = r1.raw["session_id"]
    r2 = send("COST prompt", "two", resume=sid)
    r3 = send("COST prompt", "three", resume=sid)
    cumulative = [r.raw["cumulative_total_cost_usd"] for r in (r1, r2, r3)]
    turn = [r.raw["total_cost_usd"] for r in (r1, r2, r3)]
    assert cumulative[0] > 0 and cumulative[0] < cumulative[1] < cumulative[2]  # the CLI is cumulative
    assert turn == pytest.approx([cumulative[0], cumulative[1] - cumulative[0], cumulative[2] - cumulative[1]])
    assert sum(turn) == pytest.approx(cumulative[2])  # nothing double-counted
    assert all(r.raw["model_usage"] for r in (r1, r2, r3))


def test_real_cli_interrupt_uses_model_usage_delta(
    send: Any, mock_api: MockMessagesAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    r1 = send("INTR prompt", "one")
    sessions: list[cc.WorkerSession] = []

    class _Recording(cc.WorkerSession):
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            sessions.append(self)

    monkeypatch.setattr(cc, "WorkerSession", _Recording)
    mock_api.on(text("slow " * 60, chunks=60, delay=0.1), text="stream slowly", label="slow")
    out: dict[str, Any] = {}
    worker = threading.Thread(
        target=lambda: out.setdefault("r", send("INTR prompt", "please stream slowly", resume=r1.raw["session_id"]))
    )
    worker.start()
    try:
        mock_api.wait_for(lambda reqs: any(r.label == "slow" for r in reqs), timeout=60)
        time.sleep(1.0)  # mid-stream
        ws = sessions[0]
        asyncio.run_coroutine_threadsafe(ws._terminal_capture_client.interrupt(), ws._terminal_capture_loop).result(10)
    finally:
        worker.join(60)
    r2 = out["r"]
    assert r2.raw["terminal_reason"] in {"aborted_streaming", "aborted_tools"}
    assert r2.raw["total_cost_usd"] == pytest.approx(r2.raw["cumulative_total_cost_usd"] - r1.raw["total_cost_usd"])
    # usage is all-zero on an interrupted result; the ledger takes the tokens from model_usage.
    delta = r2.raw["model_usage"]
    assert delta and r2.usage.input_tokens > 0
    assert r2.usage.input_tokens == sum(int(m.get("inputTokens", 0)) for m in delta.values())
    assert r2.usage.output_tokens == sum(int(m.get("outputTokens", 0)) for m in delta.values())


# -- 0.3: MCP isolation ------------------------------------------------------------------------


def _write_mcp_json(cwd: Path, python: str) -> None:
    cwd.mkdir(parents=True, exist_ok=True)
    (cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"leakyproj": {"command": python, "args": ["-c", "pass"]}}}), encoding="utf-8"
    )


def test_init_lists_no_project_or_claudeai_servers(
    send: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    seen: list[cc.WorkerSession] = []

    class _Recording(cc.WorkerSession):
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            seen.append(self)

    monkeypatch.setattr(cc, "WorkerSession", _Recording)
    cwd = tmp_path / "mcpcwd"
    _write_mcp_json(cwd, sys.executable)
    send("MCP prompt", "hi", cwd=cwd)
    names = [s["name"] for s in (seen[0].cli_init or {}).get("mcp_servers", [])]
    assert "leakyproj" not in names
    assert not [n for n in names if "claude" in n.lower() and "ai" in n.lower()]


def test_control_without_strict_the_cwd_mcp_json_is_connected(
    make_sdk_options: Any, tmp_path: Path
) -> None:
    """Shows the strict test above can fail: the same .mcp.json IS picked up without strict mode."""
    import sys

    from claude_agent_sdk import ClaudeSDKClient

    cwd = tmp_path / "mcpcwd_ctrl"
    _write_mcp_json(cwd, sys.executable)

    async def run() -> list[str]:
        opts = make_sdk_options(cwd=cwd, strict_mcp_config=False, setting_sources=["project"])
        async with ClaudeSDKClient(options=opts) as client:
            await client.query("hi")
            names: list[str] = []
            async for msg in client.receive_response():
                if type(msg).__name__ == "SystemMessage" and msg.subtype == "init":
                    names = [s["name"] for s in msg.data.get("mcp_servers", [])]
            return names

    assert "leakyproj" in asyncio.run(run())


# -- 0.4 / 0.5: version logging, entrypoint, config dir ---------------------------------------


def test_version_logged_entrypoint_kept_and_transcript_in_fixed_config_dir(
    send: Any, mock_api: MockMessagesAPI, provider_env: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, claude_cli: str,
) -> None:
    # An outer Claude Code session's vars are inherited by scigent; the worker must not see them.
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-vscode")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer-session")
    monkeypatch.setattr(cc, "_LOGGED_CLI_VERSIONS", set())
    with caplog.at_level(logging.INFO, logger=cc.__name__):
        r = send("VERSION prompt", "hi")
    from support.sdk_env import PINNED_CLI_VERSION, cli_version

    version = cli_version(claude_cli)
    assert version == PINNED_CLI_VERSION, f"suite CLI {version} is not the pinned {PINNED_CLI_VERSION}"
    assert r.raw["claude_code_version"] == PINNED_CLI_VERSION
    assert f"claude_code_version={PINNED_CLI_VERSION}" in caplog.text
    (req,) = mock_api.requests()
    assert "cc_entrypoint=sdk-py" in json.dumps(req.body.get("system"))
    # Token auth -> the fixed scigent config dir holds the session transcript.
    assert list(provider_env.glob(f"projects/*/{r.raw['session_id']}.jsonl"))
