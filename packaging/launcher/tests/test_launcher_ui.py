"""Stdlib-only launcher behaviour around the run modes (no Qt needed).

The desktop window is the only UI; ``--ui none`` / ``--smoke-test`` is a headless boot-and-exit
check. The browser UI, its flags and its saved settings are gone (docs/WEB_REMOVAL.md section 4).
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from pathlib import Path

import pytest
from scigent_launcher import cli, core
from scigent_launcher.paths import discover_layout, user_dirs
from scigent_launcher.postgres import StageError
from scigent_launcher.state import DEFAULT_UI, Settings

REPO = Path(__file__).resolve().parents[3]


def test_qt_is_the_default_and_only_ui():
    assert DEFAULT_UI == "qt"
    assert cli.UI_CHOICES == ("qt", "none")
    assert not (Path(cli.__file__).parent / "ui.py").exists(), "the shell registry (ui.py) was removed"


@pytest.mark.parametrize(
    "raw",
    [
        {"ui": "browser", "core_port": 8765, "pg_port": 55433},  # implicit: written before the qt shell
        {"ui": "browser", "ui_explicit": True, "core_port": 8766, "pg_port": 55433},  # chosen with --ui browser
    ],
)
def test_legacy_browser_settings_load_as_qt_and_are_dropped_on_save(tmp_path, caplog, raw):
    path = tmp_path / "launcher.json"
    path.write_text(json.dumps({**raw, "db_password": "pw", "setup_done": True}), encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="scigent_launcher"):
        s = Settings.load(path)
    notes = [r for r in caplog.records if "browser UI was removed" in r.getMessage()]
    assert len(notes) == 1 and notes[0].levelno == logging.INFO
    assert (s.pg_port, s.db_password, s.setup_done) == (55433, "pw", True)  # real settings survive
    args = cli.build_parser().parse_args([])
    assert cli.requested_ui(args) == "qt"
    s.save(path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert not {"ui", "ui_explicit", "core_port"} & set(saved)
    assert saved["pg_port"] == 55433 and saved["db_password"] == "pw"


def test_qt_or_missing_ui_key_loads_silently(tmp_path, caplog):
    path = tmp_path / "launcher.json"
    for raw in ({"ui": "qt"}, {}):
        path.write_text(json.dumps(raw), encoding="utf-8")
        with caplog.at_level(logging.INFO, logger="scigent_launcher"):
            Settings.load(path)
    assert not [r for r in caplog.records if "browser UI was removed" in r.getMessage()]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], "qt"),
        (["--ui", "qt"], "qt"),
        (["--ui", "none"], "none"),
        (["--smoke-test"], "none"),
        (["--ui-smoke"], "qt"),
    ],
)
def test_requested_ui(argv, expected):
    assert cli.requested_ui(cli.build_parser().parse_args(argv)) == expected


@pytest.mark.parametrize(
    "argv",
    [["--ui", "browser"], ["--no-browser"], ["--with-web"], ["--port", "8765"]],
)
def test_removed_browser_flags_are_argparse_errors(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(argv)
    assert exc.value.code == 2


def test_second_launch_focuses_running_qt_window(tmp_path):
    dirs = user_dirs(tmp_path)
    args = cli.build_parser().parse_args([])
    assert cli.forward_to_running({"pid": 1, "url": "", "ui": "qt"}, "qt", dirs, args) == 0
    assert (dirs.run / cli.FOCUS_REQUEST).read_text(encoding="utf-8").strip() == "focus"


def test_legacy_browser_pidfile_is_never_opened(tmp_path, monkeypatch, caplog):
    import webbrowser

    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url) or True)
    dirs = user_dirs(tmp_path)
    args = cli.build_parser().parse_args([])
    info = {"pid": 1, "url": "http://127.0.0.1:8765/", "ui": "browser"}
    with caplog.at_level(logging.INFO, logger="scigent_launcher"):
        assert cli.forward_to_running(info, "qt", dirs, args) == 0
    assert opened == []
    assert not (dirs.run / cli.FOCUS_REQUEST).exists()
    assert any(
        "already running (pid 1, url http://127.0.0.1:8765/); stop it with --stop" in r.getMessage()
        for r in caplog.records
    )


def test_status_is_pid_only(tmp_path, monkeypatch, capsys):
    dirs = user_dirs(tmp_path)
    dirs.run.mkdir(parents=True)
    (dirs.run / "launcher.pid.json").write_text(json.dumps({"pid": 4242, "url": "", "ui": "qt"}), encoding="utf-8")
    monkeypatch.setattr(cli.procs, "pid_alive", lambda pid: pid == 4242)
    assert cli.status(dirs) == 0
    out = capsys.readouterr().out
    assert "pid 4242" in out and "desktop window" in out
    # A legacy browser pidfile is reported by pid; nothing probes its URL.
    (dirs.run / "launcher.pid.json").write_text(
        json.dumps({"pid": 4242, "url": "http://127.0.0.1:1/", "ui": "browser"}), encoding="utf-8"
    )
    assert cli.status(dirs) == 0
    assert "pid 4242" in capsys.readouterr().out


def test_dry_run_prints_a_plan_for_each_mode(tmp_path, capsys):
    for ui in ("qt", "none"):
        assert cli.main(["--dry-run", "--ui", ui, "--data-dir", str(tmp_path / ui)]) == 0
        out = capsys.readouterr().out
        assert "Stage 1 -- DB server" in out
        assert "scigent.cli web" not in out and "frontend dist" not in out
        assert "SCIGENT_WEB_" not in out and "browser" not in out.lower()
        if ui == "none":
            assert "Stage 2 -- headless check" in out and "scigent.session_host.smoke" in out
        else:  # qt when PySide6 is importable, else the error this run would stop with
            assert ("core, in this process" in out) or ("desktop window unavailable" in out)
    assert not (tmp_path / "qt" / "config" / "launcher.json").exists(), "dry run must not write settings"


def test_qt_preflight_failure_is_a_hard_stage_error(tmp_path, monkeypatch):
    from scigent_launcher import qt_shell

    monkeypatch.setattr(qt_shell, "preflight", lambda layout, **kw: "PySide6 is not installed")
    monkeypatch.setattr(cli, "_run_qt", lambda *a, **k: pytest.fail("must not boot the window"))
    monkeypatch.setattr(cli, "_run_headless", lambda *a, **k: pytest.fail("must not fall back"))
    dirs = user_dirs(tmp_path / "data")
    for d in dirs.all():
        d.mkdir(parents=True, exist_ok=True)
    args = cli.build_parser().parse_args([])
    settings_path = dirs.config / "launcher.json"
    with pytest.raises(StageError, match="PySide6 is not installed"):
        cli._run_locked(args, discover_layout(), dirs, threading.Event(), Settings(), settings_path, "qt")


def test_child_env_sets_no_web_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("SCIGENT_WEB_HOST", "0.0.0.0")  # a stray dev export is scrubbed
    monkeypatch.setenv("SCIGENT_WEB_LISTEN_PORT", "8000")
    env = core.child_env(discover_layout(), scigent_home=tmp_path, pg_port=55999, password="p", db_name="d")
    assert not [k for k in env if k.startswith("SCIGENT_WEB_")]
    assert env["SCIGENT_DB_PORT"] == "55999"
    with pytest.raises(TypeError):
        core.child_env(discover_layout(), scigent_home=tmp_path, pg_port=1, password="p", db_name="d", core_port=2)


def test_smoke_argv_runs_the_session_host_check(tmp_path):
    assert core.smoke_argv(tmp_path / "python") == [str(tmp_path / "python"), "-m", "scigent.session_host.smoke"]
    for gone in ("CoreServer", "core_argv", "HEALTH_PATH", "http_get"):
        assert not hasattr(core, gone)


def _stub_headless_boot(monkeypatch, tmp_path, script: str) -> list[str]:
    """Stub PostgreSQL + migrations; the smoke child is a real process running ``script``."""
    stopped: list[str] = []

    class FakePg:
        port = 55999
        log_path = tmp_path / "postgres.log"

    def fake_claim(self):
        self.pg = FakePg()
        self.settings.save(self.settings_path)
        cli._write_pidfile(self.dirs, cli._pid_info(self.ui))
        self.stack.push("pidfile", lambda: cli._remove_own_pidfile(self.dirs))

    def fake_database(self):
        self.stack.push("postgres", lambda: stopped.append("postgres"))
        return self.pg

    monkeypatch.setattr(cli._Boot, "claim", fake_claim)
    monkeypatch.setattr(cli._Boot, "database", fake_database)
    monkeypatch.setattr(cli, "migrate", lambda *a, **k: stopped.append("migrated"))
    monkeypatch.setattr(cli, "_preflight_claude_cli", lambda *a: None)
    monkeypatch.setattr(cli, "install_signal_handlers", lambda ev: None)
    monkeypatch.setattr(cli, "smoke_argv", lambda python: [sys.executable, "-c", script])
    return stopped


@pytest.mark.parametrize("argv", [["--smoke-test"], ["--ui", "none"]])
def test_headless_check_propagates_the_child_exit_code(tmp_path, monkeypatch, argv):
    stopped = _stub_headless_boot(monkeypatch, tmp_path, "import sys; sys.exit(3)")
    data = tmp_path / "data"
    assert cli.main([*argv, "--data-dir", str(data)]) == 3
    assert stopped == ["migrated", "postgres"]  # migrate before the check; postgres stopped after it
    assert not (data / "run" / "launcher.pid.json").exists()
    saved = json.loads((data / "config" / "launcher.json").read_text(encoding="utf-8"))
    assert "ui" not in saved  # --ui none is never saved


def test_headless_check_is_bounded_by_core_timeout(tmp_path, monkeypatch):
    stopped = _stub_headless_boot(monkeypatch, tmp_path, "import time; time.sleep(60)")
    argv = ["--smoke-test", "--core-timeout", "1", "--data-dir", str(tmp_path / "data")]
    assert cli.main(argv) == 1
    assert stopped == ["migrated", "postgres"]


def test_enter_core_env_replaces_environment(tmp_path, monkeypatch):
    dirs = user_dirs(tmp_path)
    dirs.scigent_home.mkdir(parents=True)
    layout = cli.discover_layout()
    monkeypatch.setenv("SCIGENT_DATABASE_URL", "postgresql://elsewhere/db")
    monkeypatch.chdir(tmp_path)
    env = {k: v for k, v in __import__("os").environ.items() if k != "SCIGENT_DATABASE_URL"}
    env["SCIGENT_DB_PORT"] = "55999"
    import os
    import sys

    saved_env, saved_path = dict(os.environ), list(sys.path)
    try:
        cli.enter_core_env(layout, dirs, env)
        assert "SCIGENT_DATABASE_URL" not in os.environ
        assert os.environ["SCIGENT_DB_PORT"] == "55999"
        assert Path.cwd() == dirs.scigent_home
        assert str(layout.app_dir) in sys.path
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path


def test_app_user_model_id_matches_everywhere():
    from scigent_launcher import qt_shell

    iss = (REPO / "packaging" / "windows" / "scigent.iss").read_text(encoding="utf-8")
    assert re.search(r'AppUserModelID:\s*"' + re.escape(qt_shell.WINDOWS_APP_USER_MODEL_ID) + '"', iss)
    stub = (REPO / "packaging" / "windows" / "scigent_stub.c").read_text(encoding="utf-8")
    assert f'L"{qt_shell.WINDOWS_APP_USER_MODEL_ID}"' in stub
    app_py = (REPO / "scigent" / "platforms" / "qt" / "app.py").read_text(encoding="utf-8")
    assert f'WINDOWS_APP_USER_MODEL_ID = "{qt_shell.WINDOWS_APP_USER_MODEL_ID}"' in app_py
