"""TL-1: the secret store is unreadable through every agent read door, for every persona.

Covered here: the shared predicate, the one refusal template, and the Claude Code worker, which has no
native read tool to aim at a secret (the ``contract_*`` read doors are tested with the workspace tools).
Each test uses a tmp ``SCIGENT_HOME`` holding a ``.env`` with a sentinel value.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.kernel import secret_paths

SENTINEL = "sk-ant-SENTINEL-DO-NOT-LEAK-12345"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "scigent_home"
    h.mkdir()
    (h / ".env").write_text(f"ANTHROPIC_API_KEY={SENTINEL}\n", encoding="utf-8")
    (h / "notes.txt").write_text("ANTHROPIC_API_KEY is documented here\n", encoding="utf-8")
    cfg = tmp_path / "claude_cfg"
    cfg.mkdir()
    (cfg / ".credentials.json").write_text(f'{{"token": "{SENTINEL}"}}', encoding="utf-8")
    (h / "quarantine").mkdir()
    (h / "quarantine" / "skill-x.json").write_text(f'{{"finding": "{SENTINEL}"}}', encoding="utf-8")
    monkeypatch.setenv("SCIGENT_HOME", str(h))
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(cfg))
    return h


# ------------------------------------------------------------------ predicate


def test_predicate_covers_every_location(home: Path, tmp_path: Path) -> None:
    sp = secret_paths.SecretPaths.current()
    assert sp.matches(home / ".env")
    assert sp.matches(tmp_path / "claude_cfg" / ".credentials.json")
    assert sp.matches(home / "quarantine" / "skill-x.json")
    assert sp.matches(Path.home() / ".claude" / ".credentials.json")
    assert sp.matches(tmp_path / "some_worktree" / ".env")  # basename rule (worktree-root .env)
    assert sp.matches(tmp_path / ".env.local")
    assert not sp.matches(tmp_path / ".env.example")
    assert not sp.matches(home / "notes.txt")
    assert not sp.matches(tmp_path / ".envrc")
    assert secret_paths.is_secret_path(str(home / ".env"))


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive match is Windows behaviour")
def test_predicate_case_insensitive_on_windows(home: Path) -> None:
    assert secret_paths.is_secret_path(str(home / "QUARANTINE" / "x.json"))


def test_predicate_follows_symlink(home: Path, tmp_path: Path) -> None:
    link = tmp_path / "innocent.txt"
    try:
        link.symlink_to(home / ".env")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert secret_paths.is_secret_path(link)


# ------------------------------------------------------------------ one refusal, one home


def test_the_refusal_is_authored_only_in_secret_paths() -> None:
    import scigent.kernel.gates as gates_mod
    import scigent.model.providers.claude_code as cc_mod
    import scigent.tools.workspace.file_tools as file_tools_mod

    for mod in (gates_mod, cc_mod, file_tools_mod):
        assert "No agent tool may read it" not in Path(mod.__file__).read_text(encoding="utf-8"), mod.__name__


# ------------------------------------------------------------------ Claude Code CLI: no native read door


def test_cli_worker_has_no_native_read_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.agents.capability_policy import resolve_capability
    from scigent.model.providers.claude_code import _build_worker_options

    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path / "claude_cfg"))
    opts = _build_worker_options(
        system_text="S",
        workdir=str(tmp_path / "wd"),
        max_turns=2,
        model="claude-haiku-4-5",
        effort="low",
        capability=resolve_capability(None, policy="analyst"),
    )
    assert opts.tools == [] and opts.allowed_tools == []
    assert {"Read", "Glob", "Grep", "LS", "NotebookRead"} <= set(opts.disallowed_tools)
