"""Shared fixtures for the scigent test suite. See tests/README.md.

Rule: tests NEVER make real model calls. Every test runs with model credentials stripped from the
process env (``_no_real_model_calls``); CLI/SDK tests talk only to the ``mock_api`` fixture.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from support.mock_messages_api import MockMessagesAPI
from support.sdk_env import (
    CREDENTIAL_VARS,
    cli_version,
    resolve_cli_path,
    sdk_env,
    sdk_options,
)

#: Last-resort CLI location (an editor-extension install: it auto-updates, so the default is the
#: SDK-bundled binary, see ``support.sdk_env.resolve_cli_path``).
DEFAULT_CLAUDE_CLI = (
    "C:/Users/parth/.vscode/extensions/anthropic.claude-code-2.1.337-win32-arm64/resources/native-binary/claude.exe"
)

#: ``SCIGENT_REQUIRE_CLI=1`` (wave-2 acceptance / flag-matrix runs): a missing CLI FAILS the CLI-tier
#: tests instead of skipping them, so a green run cannot silently have exercised no CLI path.
REQUIRE_CLI_ENV = "SCIGENT_REQUIRE_CLI"

#: Points stray clients at the discard port so an accidental un-mocked call fails fast and local.
_DEAD_BASE_URL = "http://127.0.0.1:9"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--run-live", action="store_true", default=False, help="run tests marked `live`")


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Session start: which CLI the CLI-tier tests run, and its version."""
    path = resolve_cli_path(DEFAULT_CLAUDE_CLI)
    if path is None or not path.is_file():
        return [f"claude CLI: NOT FOUND (CLI-tier tests {'fail' if _cli_required() else 'skip'})"]
    return [f"claude CLI: {path} version={cli_version(path)}"]


def _cli_required() -> bool:
    return os.environ.get(REQUIRE_CLI_ENV, "").strip() == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-live") or os.environ.get("SCIGENT_LIVE_SMOKE") == "1":
        return
    skip = pytest.mark.skip(reason="live test: enable with --run-live or SCIGENT_LIVE_SMOKE=1")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_real_model_calls(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip real model credentials/routing from the test process env (skipped for `live` tests)."""
    if "live" in request.keywords:
        return
    for name in CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", _DEAD_BASE_URL)


@pytest.fixture(autouse=True)
def _roomy_capacity_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the capacity probe to a roomy machine so no test depends on the test box's free RAM."""
    from scigent.runtime import capacity

    def probe(disk_paths: Any = ()) -> capacity.SystemSample:
        return capacity.SystemSample(total_mb=16384.0, avail_mb=8192.0, cores_logical=8, platform="test")

    monkeypatch.setattr(capacity, "probe_system", probe)
    capacity.reset_capacity_manager()
    yield
    capacity.reset_capacity_manager()


@pytest.fixture(autouse=True)
def _empty_model_catalog() -> Iterator[None]:
    """Start and end every test with no provider-reported model list."""
    from scigent.model.providers import model_catalog

    model_catalog.reset()
    yield
    model_catalog.reset()


@pytest.fixture
def claude_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh CLAUDE_CONFIG_DIR, also exported to ``os.environ`` (in-process SDK session helpers
    such as ``fork_session``/``get_session_messages`` read it from there)."""
    cfg = tmp_path / "claude_cfg"
    cfg.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    return cfg


@pytest.fixture
def claude_cli() -> Iterator[str]:
    """Path to a real Claude Code CLI binary (``SCIGENT_CLAUDE_CLI_PATH``, else the SDK-bundled
    binary, else the legacy default; ``support.sdk_env.resolve_cli_path``).

    Skips when absent, or FAILS under ``SCIGENT_REQUIRE_CLI=1``. On teardown kills any ``claude``
    process this test process left behind.
    """
    resolved = resolve_cli_path(DEFAULT_CLAUDE_CLI)
    path = str(resolved) if resolved is not None else ""
    if not path or not Path(path).is_file():
        message = f"Claude Code CLI not found at {path!r} (set SCIGENT_CLAUDE_CLI_PATH)"
        if _cli_required():
            pytest.fail(message)
        pytest.skip(message)
    yield path
    _kill_leftover_claude_children()


def _kill_leftover_claude_children() -> None:
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a dev-env requirement
        return
    me = psutil.Process()
    leftovers = []
    for child in me.children(recursive=True):
        try:
            if "claude" in (child.name() or "").lower():
                leftovers.append(child)
        except psutil.Error:
            continue
    for proc in leftovers:
        try:
            proc.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(leftovers, timeout=5)


@pytest.fixture
def mock_api() -> Iterator[MockMessagesAPI]:
    """A running mock Messages API: ``.base_url``, ``.log``, ``.on(...)`` to script replies."""
    with MockMessagesAPI() as api:
        yield api


@pytest.fixture
def cli_env(mock_api: MockMessagesAPI, claude_config_dir: Path) -> dict[str, str]:
    """Hermetic env dict for ``ClaudeAgentOptions(env=...)`` pointing the CLI at ``mock_api``."""
    return sdk_env(mock_api.base_url, claude_config_dir)


@pytest.fixture
def work_dir(tmp_path: Path) -> Path:
    """A scratch cwd for the CLI."""
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture
def make_sdk_options(claude_cli: str, work_dir: Path, cli_env: dict[str, str]) -> Callable[..., Any]:
    """Factory: ``make_sdk_options(**overrides) -> ClaudeAgentOptions`` wired to the mock."""

    def make(**overrides: Any) -> Any:
        return sdk_options(claude_cli, overrides.pop("cwd", work_dir), cli_env, **overrides)

    return make
