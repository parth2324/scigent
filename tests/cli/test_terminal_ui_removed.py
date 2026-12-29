"""The terminal chat UI is gone: no ``chat``/``ask`` commands, no ``scigent.platforms.cli`` package, no
platform registry it was the only entry of. The admin commands that stay must not reach for any of it."""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

from scigent import cli

_PKG = Path(cli.__file__).resolve().parent


def _command_names() -> set[str]:
    return {cmd.name or cmd.callback.__name__ for cmd in cli.app.registered_commands}


def test_chat_and_ask_are_gone_and_admin_commands_stay() -> None:
    names = _command_names()
    assert "chat" not in names and "ask" not in names
    assert {"doctor", "info", "init", "sessions"} <= names
    groups = {g.name for g in cli.app.registered_groups}
    assert {"tools", "skills", "findings", "delegation", "vault", "worktree", "livetest", "projects"} <= groups


@pytest.mark.parametrize("args", [["chat"], ["ask", "hello"]])
def test_removed_commands_are_rejected(args: list[str]) -> None:
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code != 0
    assert "No such command" in result.output


@pytest.mark.parametrize("module", ["scigent.platforms.cli", "scigent.platforms.registry"])
def test_terminal_platform_modules_do_not_exist(module: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_no_source_imports_the_removed_terminal_platform() -> None:
    pattern = re.compile(r"(from|import)\s+scigent\.platforms(\.cli\b|\.registry\b| import (cli|registry)\b)")
    hits = [
        str(p.relative_to(_PKG))
        for p in _PKG.rglob("*.py")
        if "__pycache__" not in p.parts and pattern.search(p.read_text(encoding="utf-8", errors="replace"))
    ]
    assert hits == []


def _node(persona: str, sid: str, depth: int, status: str, children=()) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(
        persona=persona,
        session_id=sid,
        depth=depth,
        status=status,
        cost_usd=0.25 * depth,
        tool_count=2 * depth,
        duration_s=None if depth == 0 else 1.5,
        children=list(children),
    )


def test_delegation_tree_renders_on_a_plain_console() -> None:
    """The renderer moved out of the deleted terminal package; it must print on the module's plain
    (unthemed) console — theme style names there would raise ``MissingStyle``."""
    leaf = _node("librarian", "cccccccc", 2, "timeout")
    root = _node("scigent_host", "aaaaaaaa", 0, "active", [_node("analyst", "bbbbbbbb", 1, "completed", [leaf])])
    console = Console(record=True, width=120, color_system=None)
    console.print(cli._render_delegation_tree(root))
    out = console.export_text()
    assert "scigent_host" in out and "└─" in out and "analyst" in out and "librarian" in out
    assert "Σ 2 children · $0.75 · 6 tools · 1 timeouts · max depth 2" in out


def test_sessions_builds_an_in_process_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """``scigent sessions`` used the terminal adapter's gateway helper; it now builds the gateway itself."""
    import scigent.gateway.runner as runner

    made: list[object] = []

    class _FakeGateway:
        def __init__(self, *, config) -> None:  # noqa: ANN001
            made.append(config)

        def live_activity(self) -> list:
            return []

        def shutdown(self, _sid) -> None:  # noqa: ANN001
            made.append("shutdown")

    monkeypatch.setattr(runner, "ScigentGateway", _FakeGateway)
    result = CliRunner().invoke(cli.app, ["sessions"])
    assert result.exit_code == 0, result.output
    assert "no live sessions" in result.output
    assert made[-1] == "shutdown" and len(made) == 2
