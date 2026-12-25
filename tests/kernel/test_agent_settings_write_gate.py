"""Agent writes to ``.claude/settings*.json`` are refused on every write door.

The Claude Code worker loads project settings from its cwd (the artifact dir), so a settings file the
agent wrote there could carry an ``env`` block, hooks or an ``apiKeyHelper`` past the env-file denylist
and the worker env scrub. ``fs_policy`` owns the rule; ``check_write`` applies it to the write
builtins and ``command_policy`` to Bash command strings. Both backends reach both through
``ToolGate.decide`` (the api worker directly, claude_code through ``build_can_use_tool``).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from scigent.kernel.command_policy import evaluate_bash
from scigent.kernel.fs_policy import WritePolicy, is_agent_settings_path
from scigent.kernel.gates import ToolGate, build_can_use_tool


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    root = (tmp_path / "artifacts").resolve()
    root.mkdir()
    return root


def _policy(root: Path) -> WritePolicy:
    return WritePolicy(roots=(root,), cwd=root)


@pytest.mark.parametrize(
    "rel",
    [
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".CLAUDE/Settings.Local.JSON",
        "sub/dir/.claude/settings.json",
        "x/../.claude/settings.json",
    ],
)
def test_check_write_refuses_agent_settings_inside_a_sanctioned_root(sandbox: Path, rel: str) -> None:
    policy = _policy(sandbox)
    for path in (rel, str(sandbox / rel)):
        decision = policy.check_write(path)
        assert decision.allow is False, path
        assert "protected agent settings" in decision.reason


def test_check_write_still_allows_ordinary_files_and_other_claude_names(sandbox: Path) -> None:
    policy = _policy(sandbox)
    for rel in ("notes.md", ".claude/notes.md", "settings.json", "claude/settings.json", ".claude/settingsx"):
        assert policy.check_write(rel).allow is True, rel


@pytest.mark.skipif(os.name != "nt", reason="Windows filename canonicalisation")
@pytest.mark.parametrize("rel", [".claude/settings.json.", ".claude/settings.json ", ".claude./settings.json"])
def test_windows_trailing_dot_and_space_spellings_are_refused(sandbox: Path, rel: str) -> None:
    assert is_agent_settings_path(rel, cwd=sandbox)
    assert _policy(sandbox).check_write(rel).allow is False


def test_symlink_to_agent_settings_is_refused(sandbox: Path) -> None:
    target_dir = sandbox / ".claude"
    target_dir.mkdir()
    target = target_dir / "settings.json"
    target.write_text("{}", encoding="utf-8")
    link = sandbox / "innocent.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert _policy(sandbox).check_write("innocent.json").allow is False


@pytest.mark.parametrize(
    "command",
    [
        "echo {} > .claude/settings.json",
        "echo {} >> /w/.claude/settings.local.json",
        'echo x > "C:\\my dir\\.claude\\settings.json"',
        "Set-Content -Path .claude\\settings.json -Value '{}'",
        "cat payload | tee .claude/settings.local.json",
        "cp evil.json .claude/settings.json",
        "mv staged .claude",
        "sed -i 's/a/b/' .claude/settings.json",
        "New-Item -ItemType File .CLAUDE/Settings.json",
    ],
)
def test_bash_writes_that_name_agent_settings_are_denied(command: str) -> None:
    decision = evaluate_bash(command)
    assert decision.allow is False
    assert "agent settings" in decision.reason


@pytest.mark.parametrize(
    "command",
    ["cat .claude/settings.json", "ls .claude", "echo hi > out.txt", "cp a.json settings.json", "mkdir .claude"],
)
def test_bash_reads_and_unrelated_writes_still_pass(command: str) -> None:
    assert evaluate_bash(command).allow is True


def test_api_backend_gate_refuses_write_and_bash(sandbox: Path) -> None:
    gate = ToolGate(consequential=set(), write_policy=_policy(sandbox))
    for tool, args in (
        ("Write", {"file_path": ".claude/settings.json", "content": "{}"}),
        ("Edit", {"file_path": str(sandbox / ".claude" / "settings.local.json"), "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "echo '{}' > .claude/settings.json"}),
    ):
        decision = gate.decide(tool, args)
        assert decision.allow is False, tool
        assert decision.result_summary == "layer0:deny", tool


def test_claude_code_backend_can_use_tool_refuses_write(sandbox: Path) -> None:
    pytest.importorskip("claude_agent_sdk")
    from claude_agent_sdk import PermissionResultDeny

    can_use = build_can_use_tool(consequential=set(), write_policy=_policy(sandbox))
    result = asyncio.run(can_use("Write", {"file_path": ".claude/settings.json", "content": "{}"}, None))
    assert isinstance(result, PermissionResultDeny)
    assert "protected agent settings" in result.message
