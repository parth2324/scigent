"""ST-2: ``scigent worktree init`` only keeps its secrets ``.env`` when git reports it ignored.

Builds a throwaway main checkout + linked worktree under ``tmp_path`` (no Postgres:
``create_state_db=False``), inherits from a tmp source file (never the real home), and checks the
written file is git-ignored, refused (and removed) when it is not, and owner-restricted.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scigent import worktree

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

_GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *_GIT_ID, "-C", str(cwd), *args], capture_output=True, text=True, check=True)


def _repo_with_worktree(tmp_path: Path, gitignore: str) -> Path:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    (main / ".gitignore").write_text(gitignore, encoding="utf-8")
    (main / "README").write_text("x\n", encoding="utf-8")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "init")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", str(wt))
    return wt


def _source(tmp_path: Path) -> Path:
    src = tmp_path / "src.env"
    src.write_text("ANTHROPIC_API_KEY=sk-ant-test-not-real\nSCIGENT_DB_PASSWORD=pw-test\n", encoding="utf-8")
    return src


def _provision(tmp_path: Path, wt: Path) -> worktree.ProvisionResult:
    return worktree.provision(
        wt, source_env_files=[_source(tmp_path)], homes_root=tmp_path / "homes", create_state_db=False
    )


def test_repo_gitignore_ignores_env_files() -> None:
    root = Path(__file__).resolve().parents[2]
    lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in lines and ".env.*" in lines


def test_provision_writes_an_ignored_env(tmp_path: Path) -> None:
    wt = _repo_with_worktree(tmp_path, ".env\n.env.*\n")

    result = _provision(tmp_path, wt)

    env_file = wt / ".env"
    assert result.env_written and env_file.exists()
    assert "sk-ant-test-not-real" in env_file.read_text(encoding="utf-8")
    assert subprocess.run(["git", "-C", str(wt), "check-ignore", "-q", ".env"]).returncode == 0
    if os.name != "nt":
        assert env_file.stat().st_mode & 0o777 == 0o600


def test_provision_refuses_and_removes_env_when_not_ignored(tmp_path: Path) -> None:
    wt = _repo_with_worktree(tmp_path, "*.pyc\n")

    with pytest.raises(RuntimeError, match="not report it as ignored"):
        _provision(tmp_path, wt)

    assert not (wt / ".env").exists()


def test_provision_fails_closed_when_git_check_ignore_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _repo_with_worktree(tmp_path, ".env\n")
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if "check-ignore" in argv:
            raise FileNotFoundError("git")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(worktree.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="could not run"):
        _provision(tmp_path, wt)
    assert not (wt / ".env").exists()


def test_restrict_to_owner_uses_icacls_on_windows_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "secret.env"
    target.write_text("K=v\n", encoding="utf-8")
    calls: list[list[str]] = []

    def failing_icacls(argv, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 5, "", "denied")

    monkeypatch.setattr(worktree.os, "name", "nt")
    monkeypatch.setattr(worktree.subprocess, "run", failing_icacls)
    monkeypatch.setattr("getpass.getuser", lambda: "tester")

    worktree.restrict_to_owner(target)  # must not raise

    assert calls == [["icacls", str(target), "/inheritance:r", "/grant:r", "tester:F"]]
    assert "could not restrict" in caplog.text


def test_git_check_runs_before_any_database_or_file_is_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = _repo_with_worktree(tmp_path, "*.pyc\n")
    created: list[str] = []
    monkeypatch.setattr(worktree, "create_database", lambda name, **kw: created.append(name) or True)

    with pytest.raises(RuntimeError, match="not report it as ignored"):
        worktree.provision(wt, source_env_files=[_source(tmp_path)], homes_root=tmp_path / "homes")

    assert created == []
    assert not (wt / ".env").exists()
    assert not (tmp_path / "homes").exists()


def test_inherited_env_drops_keys_no_env_file_may_set(tmp_path: Path) -> None:
    src = tmp_path / "src.env"
    src.write_text(
        "ANTHROPIC_API_KEY=sk-ant-test-not-real\nANTHROPIC_BASE_URL=http://gw.invalid\n"
        "scigent_claude_cli_path=C:/x/claude.exe\nHTTPS_PROXY=http://p.invalid:1\nscigent_home=/x\n",
        encoding="utf-8",
    )

    assert worktree.inherited_env(src) == {"ANTHROPIC_API_KEY": "sk-ant-test-not-real"}


def test_db_routing_keys_go_to_the_private_home_not_the_repo_env(tmp_path: Path) -> None:
    wt = _repo_with_worktree(tmp_path, ".env\n")
    src = tmp_path / "src.env"
    src.write_text(
        "ANTHROPIC_API_KEY=sk-ant-test-not-real\nSCIGENT_DB_PASSWORD=pw-test\n"
        "SCIGENT_DB_HOST=db.example.invalid\nSCIGENT_DB_PORT=5433\nSCIGENT_DB_USER=scigent\n",
        encoding="utf-8",
    )

    result = worktree.provision(wt, source_env_files=[src], homes_root=tmp_path / "homes", create_state_db=False)

    root = worktree.read_env_file(wt / ".env")
    home = worktree.read_env_file(result.isolation.scigent_home / ".env")
    assert root["SCIGENT_DB_PASSWORD"] == "pw-test" and root["ANTHROPIC_API_KEY"] == "sk-ant-test-not-real"
    assert not {"SCIGENT_DB_HOST", "SCIGENT_DB_PORT", "SCIGENT_DB_USER"} & root.keys()
    assert home == {"SCIGENT_DB_HOST": "db.example.invalid", "SCIGENT_DB_PORT": "5433", "SCIGENT_DB_USER": "scigent"}
    assert b"\r\n" not in (wt / ".env").read_bytes()
    if os.name != "nt":
        assert (result.isolation.scigent_home / ".env").stat().st_mode & 0o777 == 0o600
