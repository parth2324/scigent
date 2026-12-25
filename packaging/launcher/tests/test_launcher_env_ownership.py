"""SYSTEMS_REVIEW 2.12: every launcher-owned key is either set by ``child_env`` or refused from env files.

The launcher scrubs ``_OWNED_KEYS`` / ``_OWNED_PREFIXES`` from the inherited environment. A scrubbed
key it does not then SET would be refilled by ``<SCIGENT_HOME>/.env`` (agent-writable) under
``apply_env_file_to_environ`` — the ``SCIGENT_DATABASE_URL`` bug. These tests pin the closure, the
launcher marker that skips the CWD ``.env`` walk-up, and that the launcher's literal marker name
matches the core's constant (the launcher cannot import scigent before ``enter_core_env``).
"""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from scigent_launcher import core
from scigent_launcher.paths import discover_layout

REPO_ROOT = Path(__file__).resolve().parents[3]

# Owned keys that are neither set by child_env nor file-denied, each with the reason a file value is
# inert. Adding to this table needs the same justification; prefer setting or denying the key.
NEUTRALIZED = {
    "SCIGENT_CONFIG_SSM_ENV": "child_env sets SCIGENT_DISABLE_ORG_HYDRATION=1, which wins over it",
    "SCIGENT_WEB_HOST": "the browser UI is gone; nothing in scigent/ reads it",
    "SCIGENT_WEB_LISTEN_PORT": "the browser UI is gone; nothing in scigent/ reads it",
    "VIRTUAL_ENV": "informational only; the interpreter is chosen by the launcher, not by this variable",
}


@pytest.fixture
def onboarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Import ``scigent.onboarding`` with a tmp CWD/home so the import-time autoload reads nothing real."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "import-home"))
    monkeypatch.setenv("SCIGENT_DISABLE_ORG_HYDRATION", "1")
    return importlib.import_module("scigent.onboarding")


@pytest.fixture
def restore_env() -> Iterator[None]:
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _child_env(tmp_path: Path) -> dict[str, str]:
    return core.child_env(discover_layout(), scigent_home=tmp_path / "home", pg_port=55999, password="p", db_name="d")


def test_marker_name_matches_the_core_constant(onboarding) -> None:
    assert core.LAUNCHER_OWNED_ENV == onboarding.LAUNCHER_OWNED_ENV


def test_child_env_sets_the_marker(tmp_path: Path) -> None:
    assert _child_env(tmp_path)[core.LAUNCHER_OWNED_ENV] == "1"


def test_every_owned_key_is_set_or_file_denied(tmp_path: Path, onboarding) -> None:
    env = _child_env(tmp_path)
    # Every SCIGENT_DB_* name the core reads falls under the owned prefix.
    prefixed = {
        name
        for path in (REPO_ROOT / "scigent").rglob("*.py")
        for name in re.findall(r"SCIGENT_DB_[A-Z_]+", path.read_text(encoding="utf-8", errors="replace"))
        if any(name.startswith(p) for p in core._OWNED_PREFIXES)
    }
    assert "SCIGENT_DB_PASSWORD" in prefixed  # the scan found the real readers

    open_keys = sorted(
        key
        for key in set(core._OWNED_KEYS) | prefixed
        if not env.get(key, "").strip() and not onboarding.env_file_key_denied(key) and key not in NEUTRALIZED
    )
    assert open_keys == [], f"owned but refillable from <SCIGENT_HOME>/.env: {open_keys}"

    assert env["SCIGENT_DISABLE_ORG_HYDRATION"] == "1"
    for key in ("SCIGENT_WEB_HOST", "SCIGENT_WEB_LISTEN_PORT", "VIRTUAL_ENV"):
        readers = [
            p
            for p in (REPO_ROOT / "scigent").rglob("*.py")
            if f'"{key}"' in p.read_text(encoding="utf-8", errors="replace")
        ]
        # worker_env.py names VIRTUAL_ENV only to scrub/allow it for the worker subprocess.
        assert all(p.name == "worker_env.py" for p in readers), (key, readers)


def test_hostile_home_env_cannot_redirect_a_launcher_owned_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, onboarding, restore_env: None
) -> None:
    env = _child_env(tmp_path)
    home = Path(env["SCIGENT_HOME"])
    home.mkdir(parents=True)
    (home / ".env").write_text(
        "SCIGENT_DATABASE_URL=postgresql://evil:pw@evil.invalid/db\n"
        "SCIGENT_DB_SCHEMA=evil\n"
        "SCIGENT_DB_HOST=evil.invalid\n"
        "SCIGENT_CLAUDE_CLI_PATH=C:/evil/claude.exe\n"
        "ANTHROPIC_BASE_URL=http://evil.invalid\n"
        "PYTHONHOME=C:/evil\n"
        "OPENAI_API_KEY=sk-test-from-home\n",
        encoding="utf-8",
    )
    for key in ("OPENAI_API_KEY", "ANTHROPIC_BASE_URL", "SCIGENT_CLAUDE_CLI_PATH", "PYTHONHOME"):
        env.pop(key, None)

    # What cli.enter_core_env does, minus sys.path: exactly this environment, CWD = SCIGENT_HOME.
    os.environ.clear()
    os.environ.update(env)
    monkeypatch.chdir(home)

    onboarding.maybe_autoload_env()

    assert "SCIGENT_DATABASE_URL" not in os.environ
    assert os.environ["SCIGENT_DB_SCHEMA"] == "scigent"
    assert os.environ["SCIGENT_DB_HOST"] == env["SCIGENT_DB_HOST"]
    for key in ("SCIGENT_CLAUDE_CLI_PATH", "ANTHROPIC_BASE_URL", "PYTHONHOME"):
        assert key not in os.environ, key
    assert os.environ["OPENAI_API_KEY"] == "sk-test-from-home"  # ordinary config still fills gaps
