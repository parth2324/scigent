"""TL-1: the secret store is unreadable through every agent read door, for every persona.

Doors covered: the shared predicate, the gate's Layer 0s for provider-owned builtins, and the
Claude Code CLI PreToolUse hook. (The api-backend ``read_tools`` door was removed with X1.) Each test uses a
tmp ``SCIGENT_HOME`` holding a ``.env`` with a sentinel value, and asserts denial with NO content
leak while an ordinary file beside it stays readable.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.kernel import secret_paths
from scigent.kernel.gates import ToolGate, secret_read_denial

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


# ------------------------------------------------------------------ gate Layer 0s (CLI builtins)


@pytest.mark.parametrize(
    "tool,args_fn",
    [
        ("Read", lambda h: {"file_path": str(h / ".env")}),
        ("Read", lambda h: {"file_path": str(h / "quarantine" / "skill-x.json")}),
        ("Grep", lambda h: {"pattern": "KEY", "path": str(h / ".env")}),
        ("Grep", lambda h: {"pattern": "KEY", "path": str(h)}),  # root contains the install .env
        ("Grep", lambda h: {"pattern": "KEY", "path": str(h.parent / "elsewhere"), "glob": ".env"}),
        ("Glob", lambda h: {"pattern": "**/.env", "path": str(h.parent)}),
        ("Glob", lambda h: {"pattern": "*", "path": str(h / "quarantine")}),
    ],
)
def test_gate_denies_secret_reads(home: Path, tool: str, args_fn) -> None:
    audits: list[dict] = []
    gate = ToolGate(consequential=set(), audit=lambda **kw: audits.append(kw))
    d = gate.decide(tool, args_fn(home))
    assert not d.allow
    assert d.result_summary == "layer0:secret-read"
    assert SENTINEL not in d.message
    assert audits and audits[-1]["result_summary"] == "layer0:secret-read"


def test_gate_allows_normal_reads(home: Path, tmp_path: Path) -> None:
    gate = ToolGate(consequential=set())
    assert gate.decide("Read", {"file_path": str(home / "notes.txt")}).allow
    work = tmp_path / "work"
    work.mkdir()
    assert gate.decide("Grep", {"pattern": "x", "path": str(work)}).allow
    assert gate.decide("Glob", {"pattern": "**/*.py", "path": str(work)}).allow
    assert secret_read_denial("Bash", {"command": "cat .env"}) is None  # Bash is command_policy's job


# ------------------------------------------------------------------ worker-cwd resolution + glob filters


def test_grep_relative_and_omitted_root_resolve_against_worker_cwd(home: Path) -> None:
    session = home / "TARASessions" / "s1"
    session.mkdir(parents=True)
    # ``../..`` from the worker cwd is SCIGENT_HOME, which holds the install .env.
    assert secret_read_denial("Grep", {"pattern": "KEY", "path": "../.."}, cwd=session) is not None
    # Omitted path = the worker cwd itself.
    assert secret_read_denial("Grep", {"pattern": "KEY"}, cwd=home) is not None
    assert secret_read_denial("Grep", {"pattern": "KEY"}, cwd=session) is None
    assert secret_read_denial("Read", {"file_path": "../../.env"}, cwd=session) is not None
    assert secret_read_denial("Read", {"file_path": "../../notes.txt"}, cwd=session) is None


@pytest.mark.parametrize("glob_filter", [".env*", ".e*", "{.env,x}", "[.]env", "*.env", ".credentials.*", ".*"])
def test_grep_glob_filter_aimed_at_secret_is_denied(home: Path, tmp_path: Path, glob_filter: str) -> None:
    work = tmp_path / "work"
    work.mkdir()
    assert secret_read_denial("Grep", {"pattern": "K", "path": str(work), "glob": glob_filter}) is not None


@pytest.mark.parametrize("glob_filter", ["*", "**", "*.py", "*.*", "{*.py,*.md}", "src/**/*.ts"])
def test_grep_ordinary_glob_filter_allowed(home: Path, tmp_path: Path, glob_filter: str) -> None:
    work = tmp_path / "work"
    work.mkdir()
    assert secret_read_denial("Grep", {"pattern": "K", "path": str(work), "glob": glob_filter}) is None


def test_glob_patterns_aimed_at_secret(home: Path, tmp_path: Path) -> None:
    assert secret_read_denial("Glob", {"pattern": "**/.env*", "path": str(tmp_path)}) is not None
    assert secret_read_denial("Glob", {"pattern": "quarantine/*", "path": str(home)}) is not None
    assert secret_read_denial("Glob", {"pattern": "**/*.py", "path": str(tmp_path)}) is None


def test_gate_resolves_relative_root_against_write_policy_cwd(home: Path) -> None:
    from scigent.kernel.fs_policy import WritePolicy

    session = home / "TARASessions" / "s1"
    session.mkdir(parents=True)
    gate = ToolGate(consequential=set(), write_policy=WritePolicy(roots=(session,), cwd=session))
    d = gate.decide("Grep", {"pattern": "KEY", "path": "../.."})
    assert not d.allow and d.result_summary == "layer0:secret-read"


# ------------------------------------------------------------------ one refusal, one home


def test_every_door_uses_the_one_refusal_template(home: Path) -> None:
    head, tail = secret_paths.SECRET_DENIED.split("{what}")
    gate_out = ToolGate(consequential=set()).decide("Read", {"file_path": str(home / ".env")}).message
    assert head in gate_out and tail in gate_out
    # Structural: the rule's wording is authored only in secret_paths.
    import scigent.kernel.gates as gates_mod
    import scigent.model.providers.claude_code as cc_mod

    for mod in (gates_mod, cc_mod):
        assert "No agent tool may read it" not in Path(mod.__file__).read_text(encoding="utf-8"), mod.__name__


# ------------------------------------------------------------------ Claude Code CLI: PreToolUse hook


def _cli_options(tmp_path: Path):
    from scigent.agents.capability_policy import resolve_capability
    from scigent.model.providers.claude_code import _build_worker_options

    return _build_worker_options(
        system_text="S",
        workdir=str(tmp_path / "wd"),
        max_turns=2,
        model="claude-haiku-4-5",
        effort="low",
        capability=resolve_capability(None, policy="inspector"),
    )


def _run_hook(hook, tool_name: str, tool_input: dict, cwd: Path) -> dict:
    import asyncio

    payload = {"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input, "cwd": str(cwd)}
    return asyncio.run(hook(payload, "toolu_1", {"signal": None}))


def test_cli_options_wire_secret_read_hook_for_auto_allowed_reads(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path / "claude_cfg"))
    opts = _cli_options(tmp_path)
    assert {"Read", "Glob", "Grep"} <= set(opts.allowed_tools)  # why the hook is needed at all
    matchers = opts.hooks["PreToolUse"]
    # The universal PreToolUse (matcher None: every tool, review G3) carries the secret-read check.
    m = next(x for x in matchers if x.matcher is None or set(x.matcher.split("|")) >= {"Read", "Glob", "Grep"})
    assert m.on_failure == "block"
    hook = m.hooks[0]

    denied = _run_hook(hook, "Read", {"file_path": str(home / ".env")}, tmp_path)
    out = denied["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    assert "PERMISSION DENIED" in out["permissionDecisionReason"]
    assert SENTINEL not in str(denied)

    session = home / "TARASessions" / "s1"
    session.mkdir(parents=True)
    assert _run_hook(hook, "Grep", {"pattern": "KEY", "path": "../.."}, session)["hookSpecificOutput"]
    assert _run_hook(hook, "Read", {"file_path": str(home / "notes.txt")}, tmp_path) == {}
    assert _run_hook(hook, "Grep", {"pattern": "x"}, session) == {}
