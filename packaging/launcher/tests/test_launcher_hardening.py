"""Launcher hardening: single-instance lock, pidfile ownership, crash/exit paths, Qt preflight."""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from pathlib import Path

import pytest
from scigent_launcher import cli
from scigent_launcher.paths import user_dirs


def _dirs(tmp_path: Path):
    dirs = user_dirs(tmp_path / "data")
    for d in dirs.all():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


# ------------------------------------------------------------------------------ lock + pidfile
def test_instance_lock_is_exclusive_and_released(tmp_path):
    dirs = _dirs(tmp_path)
    first, second = cli._instance_lock(dirs), cli._instance_lock(dirs)
    assert first.acquire()
    try:
        assert not second.acquire()
    finally:
        first.release()
    assert second.acquire()
    second.release()


def test_two_concurrent_runs_boot_once_and_the_second_forwards(tmp_path, monkeypatch):
    dirs = _dirs(tmp_path)
    layout = argparse.Namespace()
    entered = threading.Event()
    release = threading.Event()
    booted: list[int] = []

    def fake_run_locked(args, layout, dirs, stop_event, settings, settings_path, ui):
        booted.append(threading.get_ident())
        entered.set()
        release.wait(10)
        return 0

    monkeypatch.setattr(cli, "_run_locked", fake_run_locked)
    args = cli.build_parser().parse_args(["--ui", "qt"])
    results: list[int] = []
    t = threading.Thread(target=lambda: results.append(cli.run(args, layout, dirs)))
    t.start()
    try:
        assert entered.wait(10)
        pid_info = json.loads(cli._pidfile(dirs).read_text(encoding="utf-8"))
        assert pid_info["pid"] == os.getpid() and pid_info["ui"] == "qt"  # written right after the lock
        started = time.monotonic()
        code = cli.run(args, layout, dirs)  # the second launch, same instant
        assert code == 0 and time.monotonic() - started < 5
        assert (dirs.run / cli.FOCUS_REQUEST).exists()  # it asked the running window to come forward
    finally:
        release.set()
        t.join(10)
    assert len(booted) == 1 and results == [0]
    assert not cli._pidfile(dirs).exists()  # the owner removed its own pidfile


def test_pidfile_is_only_removed_by_its_owner(tmp_path):
    dirs = _dirs(tmp_path)
    cli._write_pidfile(dirs, {"pid": os.getpid() + 1, "url": "", "ui": "qt"})
    cli._remove_own_pidfile(dirs)
    assert cli._pidfile(dirs).exists()  # another instance's pidfile survives
    cli._write_pidfile(dirs, {"pid": os.getpid(), "url": "", "ui": "qt"})
    cli._remove_own_pidfile(dirs)
    assert not cli._pidfile(dirs).exists()


def test_main_reports_unexpected_errors(tmp_path, monkeypatch):
    notified: list[str] = []
    monkeypatch.setattr(cli, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("kaboom")))
    monkeypatch.setattr(cli, "_notify_failure", lambda msg, dirs: notified.append(msg))
    monkeypatch.setattr(cli, "install_signal_handlers", lambda ev: None)
    code = cli.main(["--data-dir", str(tmp_path / "data"), "--ui", "none"])
    assert code == 1 and notified and "kaboom" in notified[0]


def test_fake_core_flag_is_smoke_only(tmp_path, capsys):
    assert cli.main(["--fake-core", "--data-dir", str(tmp_path / "data")]) == 2


# ------------------------------------------------------------------------------ preflight
def test_qt_import_probe_failure_becomes_a_reason(monkeypatch):
    from scigent_launcher import qt_shell

    monkeypatch.setattr(qt_shell, "QT_IMPORT_PROBE", "import scigent_no_such_module_xyz")
    reason = qt_shell.qt_import_problem(in_process=True)
    assert reason and "Qt cannot load" in reason
    reason = qt_shell.qt_import_problem(in_process=False)
    assert reason and "Qt cannot load" in reason


def test_qt_import_probe_passes_here():
    pytest.importorskip("PySide6.QtWidgets")
    from scigent_launcher import qt_shell

    assert qt_shell.qt_import_problem(in_process=True) is None


@pytest.mark.parametrize(
    ("platform", "wayland", "display", "expect_xcb_check"),
    [
        ("wayland;xcb", "wayland-0", ":0", False),  # Wayland session: xcb is only a fallback
        ("wayland;xcb", "", ":0", True),  # no Wayland session: Qt falls back to xcb
        ("xcb", "wayland-0", ":0", True),
        ("", "", ":0", True),
        ("", "wayland-0", "", False),
    ],
)
def test_xcb_libraries_only_matter_when_xcb_is_used(monkeypatch, platform, wayland, display, expect_xcb_check):
    from scigent_launcher import qt_shell

    monkeypatch.setenv("QT_QPA_PLATFORM", platform)
    monkeypatch.setenv("WAYLAND_DISPLAY", wayland)
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.setattr(qt_shell, "missing_xcb_libraries", lambda: ["libxcb-cursor.so.0"])
    reason = qt_shell._linux_display_preflight()
    assert (reason is not None) == expect_xcb_check
