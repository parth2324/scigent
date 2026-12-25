"""TL-1 on the default claude_code backend, through the REAL CLI against the mock Messages API.

Read/Glob/Grep are in ``allowed_tools``, so the CLI never asks ``can_use_tool`` about them; the
worker's PreToolUse hook (``claude_code._secret_read_hook`` → ``secret_paths.secret_read_denial``)
is what refuses a secret read. No real model is called: the mock scripts the tool calls.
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


def test_cli_read_of_install_env_is_denied_by_hook(send: Any, mock_api: MockMessagesAPI, secret_home: Path) -> None:
    seen = _script(mock_api, ("Read", {"file_path": str(secret_home / ".env")}))
    send("SYS", "read it")
    joined = " ".join(seen)
    assert seen, "the CLI never returned a tool result"
    assert "PERMISSION DENIED" in joined
    assert SENTINEL not in joined


def test_cli_relative_grep_into_home_is_denied_by_hook(send: Any, mock_api: MockMessagesAPI, secret_home: Path) -> None:
    session = secret_home / "TARASessions" / "s1"
    session.mkdir(parents=True)
    seen = _script(mock_api, ("Grep", {"pattern": "ANTHROPIC", "path": "../..", "output_mode": "content"}))
    send("SYS", "grep it", cwd=session)
    joined = " ".join(seen)
    assert "PERMISSION DENIED" in joined
    assert SENTINEL not in joined


def test_cli_ordinary_read_still_works(send: Any, mock_api: MockMessagesAPI, secret_home: Path) -> None:
    seen = _script(mock_api, ("Read", {"file_path": str(secret_home / "notes.txt")}))
    send("SYS", "read notes")
    assert "PLAIN_NOTES_OK" in " ".join(seen)
