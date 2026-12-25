"""`scigent init`'s local PostgreSQL bootstrap without Docker, on every OS (HARNESS_AUDIT CF-3).

Binary discovery order (``SCIGENT_PG_BIN``, the installer's ``.pgsql``, ``PATH``), the skip
message when none is found, the cluster shape (password at initdb, scram, loopback TCP only), and
a server start that never waits on pipes the server inherits. No real PostgreSQL is run: commands
are recorded. Every path is under ``tmp_path``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scigent import onboarding

EXE = ".exe" if sys.platform == "win32" else ""


def _bindir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in ("initdb", "pg_ctl", "psql"):
        p = root / f"{name}{EXE}"
        p.write_text("")
        p.chmod(0o755)
    return root


@pytest.fixture
def no_pg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SCIGENT_PG_BIN", raising=False)
    monkeypatch.setattr(onboarding, "_INSTALLED_PG_BINS", (tmp_path / "none",))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))


def test_pg_bin_env_wins_over_the_installer_prefix(no_pg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mine = _bindir(tmp_path / "mine")
    monkeypatch.setattr(onboarding, "_INSTALLED_PG_BINS", (_bindir(tmp_path / ".pgsql" / "bin"),))
    monkeypatch.setenv("SCIGENT_PG_BIN", str(mine))
    found = onboarding._find_pg_binaries()
    assert found is not None
    assert {Path(v).parent for v in found.values()} == {mine}


def test_installer_prefix_is_used_without_env(no_pg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    installed = _bindir(tmp_path / ".pgsql" / "bin")
    monkeypatch.setattr(onboarding, "_INSTALLED_PG_BINS", (installed,))
    found = onboarding._find_pg_binaries()
    assert found is not None
    assert {Path(v).parent for v in found.values()} == {installed}


def test_incomplete_dir_is_not_used(no_pg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    partial = _bindir(tmp_path / "partial")
    (partial / f"psql{EXE}").unlink()
    monkeypatch.setenv("SCIGENT_PG_BIN", str(partial))
    assert onboarding._find_pg_binaries() is None


def test_bootstrap_skips_with_the_installer_hint(no_pg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(onboarding, "_resolve_local_pg_password", lambda cfg: "pw")
    r = onboarding.bootstrap_local_postgres(object(), home=tmp_path)  # type: ignore[arg-type]
    assert r.skipped and not r.ok
    assert ("install.ps1" if sys.platform == "win32" else "install.sh") in r.detail
    assert "docker" not in r.detail.lower()


def test_initdb_sets_the_password_and_scram(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[list[str]] = []
    pw_text: list[str] = []

    def fake_run(argv, **kw):
        seen.append(argv)
        pwfile = next(a.split("=", 1)[1] for a in argv if a.startswith("--pwfile="))
        pw_text.append(Path(pwfile).read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(onboarding, "_run", fake_run)
    data = tmp_path / "pgdata"
    assert onboarding._initdb_if_needed({"initdb": "initdb"}, data, "s3cr'et") is True
    argv = seen[0]
    assert "--auth=scram-sha-256" in argv and "--encoding=UTF8" in argv and "--no-locale" in argv
    assert not any("s3cr'et" in a for a in argv)  # the password never appears on a command line
    assert pw_text == ["s3cr'et\n"]
    pwfile = next(a.split("=", 1)[1] for a in argv if a.startswith("--pwfile="))
    assert not Path(pwfile).exists()  # removed afterwards
    (data / "PG_VERSION").write_text("17")
    assert onboarding._initdb_if_needed({"initdb": "initdb"}, data, "x") is False


def test_start_does_not_capture_the_servers_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(onboarding, "_pg_running", lambda pg_ctl, data_dir: False)
    monkeypatch.setattr(onboarding, "_port_open", lambda host, port: False)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(kw) or subprocess.CompletedProcess(argv, 0))
    assert onboarding._start_if_needed({"pg_ctl": "pg_ctl"}, tmp_path) is True
    kw = calls[0]
    assert kw.get("check") is True
    assert "capture_output" not in kw
    assert kw.get("stdout") is subprocess.DEVNULL and kw.get("stderr") is subprocess.DEVNULL


def test_psql_goes_over_loopback_tcp_with_the_password_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    got: dict = {}

    def fake_run(argv, *, env=None):
        got.update(argv=argv, env=env)
        return subprocess.CompletedProcess(argv, 0, " 1 \n", "")

    monkeypatch.setattr(onboarding, "_run", fake_run)
    assert onboarding._psql_postgres({"psql": "psql"}, "SELECT 1", "pw") == "1"
    argv = got["argv"]
    assert argv[argv.index("-h") + 1] == "127.0.0.1"
    assert got["env"]["PGPASSWORD"] == "pw"
    assert "pw" not in argv
