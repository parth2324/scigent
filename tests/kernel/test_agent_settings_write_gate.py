"""Agent writes to ``.claude/settings*.json`` are refused on every write door.

The Claude Code worker loads project settings from its cwd (the artifact dir), so a settings file the
agent wrote there could carry an ``env`` block, hooks or an ``apiKeyHelper`` past the env-file denylist
and the worker env scrub. ``fs_policy`` owns the rule; the session reach applies it to every write
(``is_protected_write_path``) and ``command_policy`` to shell command strings.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.kernel.command_policy import evaluate_bash
from scigent.kernel.fs_policy import is_agent_settings_path, is_protected_write_path


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    root = (tmp_path / "artifacts").resolve()
    root.mkdir()
    return root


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
def test_agent_settings_are_protected_wherever_they_sit(sandbox: Path, rel: str) -> None:
    assert is_protected_write_path(str(sandbox / rel)), rel


def test_ordinary_files_and_other_claude_names_are_not_protected(sandbox: Path) -> None:
    for rel in ("notes.md", ".claude/notes.md", "settings.json", "claude/settings.json", ".claude/settingsx"):
        assert not is_protected_write_path(str(sandbox / rel)), rel


@pytest.mark.skipif(os.name != "nt", reason="Windows filename canonicalisation")
@pytest.mark.parametrize("rel", [".claude/settings.json.", ".claude/settings.json ", ".claude./settings.json"])
def test_windows_trailing_dot_and_space_spellings_are_refused(sandbox: Path, rel: str) -> None:
    assert is_agent_settings_path(rel, cwd=sandbox)
    assert is_protected_write_path(str(sandbox / rel))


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
    assert is_protected_write_path(str(link))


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
