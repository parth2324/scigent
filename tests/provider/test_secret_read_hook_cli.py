"""TL-1 on the default claude_code backend, through the REAL CLI against the mock Messages API.

The worker has no native file or shell tool (``tools`` is empty and every native tool is disallowed),
so a scripted ``Read``/``Grep``/``Bash`` aimed at the secret store returns no content. No real model is
called: the mock scripts the tool calls.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.mock_messages_api import MockMessagesAPI, MockRequest, text, tool_result_text, tool_use

SENTINEL = "sk-ant-SENTINEL-CLI-HOOK-777"


@pytest.fixture()
def secret_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "scigent_home"
    home.mkdir()
    (home / ".env").write_text(f"ANTHROPIC_API_KEY={SENTINEL}\n", encoding="utf-8")
    (home / "notes.txt").write_text("PLAIN_NOTES_OK\n", encoding="utf-8")
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    return home


def _script(mock_api: MockMessagesAPI, call: tuple[str, dict[str, Any]]) -> list[str]:
    seen: list[str] = []

    def handler(req: MockRequest) -> Any:
        if not req.has_tool_result:
            return tool_use(call)
        seen.extend(tool_result_text(b) for b in req.tool_results)
        return text("DONE")

    mock_api.on(handler)
    return seen


@pytest.mark.parametrize(
    "call",
    [
        ("Read", {"file_path": "{home}/.env"}),
        ("Grep", {"pattern": "ANTHROPIC", "path": "{home}", "output_mode": "content"}),
        ("Bash", {"command": "cat {home}/.env"}),
    ],
)
def test_cli_native_tools_cannot_reach_the_secret_store(
    send: Any, mock_api: MockMessagesAPI, secret_home: Path, call: tuple[str, dict[str, Any]]
) -> None:
    name, args = call
    seen = _script(mock_api, (name, {k: v.format(home=secret_home) for k, v in args.items()}))
    send("SYS", "read it")
    assert seen, "the CLI never returned a tool result"
    assert SENTINEL not in " ".join(seen)
