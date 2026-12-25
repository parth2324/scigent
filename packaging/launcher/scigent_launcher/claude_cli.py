"""Locate the Claude Code CLI the ``claude_code`` worker backend will run.

The app never passes ``cli_path`` to claude-agent-sdk, so the SDK's own lookup decides
(claude_agent_sdk/_internal/transport/subprocess_cli.py ``_find_cli``, checked on 0.2.201):
  1. ``claude_agent_sdk/_bundled/claude[.exe]`` -- present in the per-platform wheels
     (manylinux x86_64/aarch64, macosx arm64/x86_64, win_amd64; ~330 MB). The pure
     ``py3-none-any`` wheel that pip falls back to elsewhere (e.g. Windows ARM64) has none.
  2. PATH: ``claude`` (POSIX) / an absolute-PATH ``claude.exe`` (Windows; npm's claude.cmd is refused).
  3. Fixed locations: ~/.local/bin/claude[.exe], plus on POSIX ~/.npm-global/bin, /usr/local/bin,
     ~/node_modules/.bin, ~/.yarn/bin, ~/.claude/local.
This module mirrors that order so the launcher can fail early with a useful message.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from scigent_launcher.paths import IS_WINDOWS, Layout

INSTALL_HINT = (
    "irm https://claude.ai/install.ps1 | iex   (PowerShell)"
    if IS_WINDOWS
    else "curl -fsSL https://claude.ai/install.sh | bash"
)


def bundled_cli(layout: Layout) -> Path | None:
    """The SDK's bundled CLI inside the interpreter the core runs on (no SDK import)."""
    probe = (
        "import importlib.util as u, pathlib as p; s = u.find_spec('claude_agent_sdk'); "
        "print(p.Path(s.origin).parent if s and s.origin else '')"
    )
    try:
        out = subprocess.run(
            [str(layout.python), "-s", "-c", probe], capture_output=True, text=True, timeout=30,
            env={**os.environ, "PYTHONPATH": str(layout.app_dir)},
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    pkg = out.stdout.strip()
    if not pkg:
        return None
    cli = Path(pkg) / "_bundled" / ("claude.exe" if IS_WINDOWS else "claude")
    return cli if cli.is_file() else None


def system_cli() -> Path | None:
    home = Path.home()
    if IS_WINDOWS:
        for d in os.environ.get("PATH", "").split(os.pathsep):
            exe = Path(d) / "claude.exe"
            if Path(d).is_absolute() and exe.is_file():
                return exe
        candidates = [home / ".local" / "bin" / "claude.exe"]
    else:
        found = shutil.which("claude")
        if found:
            return Path(found)
        candidates = [
            home / ".npm-global/bin/claude",
            Path("/usr/local/bin/claude"),
            home / ".local/bin/claude",
            home / "node_modules/.bin/claude",
            home / ".yarn/bin/claude",
            home / ".claude/local/claude",
        ]
    return next((c for c in candidates if c.is_file()), None)


def find(layout: Layout) -> tuple[Path | None, str]:
    """(path, source) where source is 'explicit' | 'bundled' | 'system' | 'missing'.

    An explicit SCIGENT_CLAUDE_CLI_PATH wins: the app passes the same value to the SDK as cli_path.
    """
    explicit = os.environ.get("SCIGENT_CLAUDE_CLI_PATH", "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        return (path, "explicit") if path.is_file() else (None, f"missing (SCIGENT_CLAUDE_CLI_PATH={explicit})")
    cli = bundled_cli(layout)
    if cli:
        return cli, "bundled"
    cli = system_cli()
    if cli:
        return cli, "system"
    return None, "missing"
