"""``qt_shell.run_app`` end to end with FakeCore (offscreen): boot thread, supervision, shutdown order."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="the qt shell needs PySide6 (the `qt` extra)")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from scigent_launcher import qt_shell  # noqa: E402
from scigent_launcher.postgres import StageError  # noqa: E402

from scigent.platforms.qt.fake_core import FakeCore  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_instance_key(monkeypatch, tmp_path):
    monkeypatch.setenv("SCIGENT_QT_INSTANCE_KEY", f"scigent-launcher-test-{id(tmp_path)}")


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.stop_event = threading.Event()
        self.stop_file = tmp_path / "stop.request"
        self.focus_file = tmp_path / "focus.request"
        self.calls: list[str] = []
        self.boot_thread: str | None = None
        self.problem: str | None = None
        self.core: FakeCore | None = None

    def boot(self, handle: qt_shell.BootHandle) -> None:
        self.boot_thread = threading.current_thread().name
        handle.status("Starting the database…")
        self.calls.append("boot")

    def shutdown(self) -> None:
        self.calls.append("shutdown")

    def alive(self) -> str | None:
        return self.problem

    def core_factory(self) -> FakeCore:
        self.core = FakeCore(delay_scale=0.0, start_delay_s=0.0)
        return self.core

    def run(self, **opts) -> tuple[int, qt_shell.SmokeReport]:
        report = qt_shell.SmokeReport()
        options = qt_shell.QtOptions(dialogs=False, **opts)
        code = qt_shell.run_app(
            boot=self.boot,
            shutdown=self.shutdown,
            alive=self.alive,
            stop_event=self.stop_event,
            stop_file=self.stop_file,
            focus_file=self.focus_file,
            options=options,
            core_factory=self.core_factory,
            report=report,
        )
        return code, report


def _after(ms: int, fn) -> None:
    QTimer.singleShot(ms, fn)


def test_smoke_boots_main_window_then_shuts_down_in_order(qapp, tmp_path):
    h = Harness(tmp_path)
    code, report = h.run(smoke=True, smoke_linger_ms=100)
    assert code == 0
    assert report.booted and report.window_class == "MainWindow"
    assert h.boot_thread == "scigent-boot"  # never the GUI thread
    assert h.calls == ["boot", "shutdown"]
    assert h.core is not None and h.core._shutdown.is_set()  # core.shutdown ran before the stack stopped


def test_stop_request_file_quits_cleanly(qapp, tmp_path):
    h = Harness(tmp_path)
    _after(1500, lambda: h.stop_file.write_text("stop\n"))
    started = time.monotonic()
    code, report = h.run()
    assert code == 0 and report.booted
    assert h.calls == ["boot", "shutdown"]
    assert time.monotonic() - started < 15


def test_signal_sets_stop_event_and_quits(qapp, tmp_path):
    h = Harness(tmp_path)
    _after(1500, h.stop_event.set)  # what cli.install_signal_handlers does on SIGINT/SIGTERM
    code, _ = h.run()
    assert code == 0 and h.calls == ["boot", "shutdown"]


def test_focus_request_is_consumed(qapp, tmp_path):
    h = Harness(tmp_path)

    def request_focus():
        h.focus_file.write_text("focus\n")
        _after(1200, lambda: h.stop_file.write_text("stop\n"))

    _after(1200, request_focus)
    code, _ = h.run()
    assert code == 0
    assert not h.focus_file.exists()


def test_dead_component_fails_the_run(qapp, tmp_path):
    h = Harness(tmp_path)
    _after(1500, lambda: setattr(h, "problem", "The database (PostgreSQL) stopped unexpectedly."))
    code, _ = h.run()
    assert code == 1
    assert h.calls == ["boot", "shutdown"]


def test_boot_failure_exits_1_and_still_stops_the_stack(qapp, tmp_path):
    h = Harness(tmp_path)

    def failing_boot(handle):
        handle.status("Starting the database…")
        raise StageError("postgres not ready after 60s")

    h.boot = failing_boot  # type: ignore[method-assign]
    code, report = h.run()
    assert code == 1 and not report.booted
    assert h.calls == ["shutdown"]
    assert h.core is None  # never created


def test_stop_during_boot_cancels_the_worker(qapp, tmp_path):
    h = Harness(tmp_path)
    reached = threading.Event()

    def slow_boot(handle):
        reached.set()
        for _ in range(100):
            time.sleep(0.05)
            handle.check_cancelled()
        h.calls.append("boot-finished")

    h.boot = slow_boot  # type: ignore[method-assign]
    _after(600, h.stop_event.set)
    code, report = h.run()
    assert reached.is_set()
    assert code == 0 and not report.booted
    assert h.calls == ["shutdown"]


def test_setup_dialog_round_trip(qapp, tmp_path, monkeypatch):
    """The worker blocks on ask_setup while the GUI thread runs the dialog; the result comes back."""
    from scigent_launcher import qt_setup

    def fake_exec(self):
        self.token.setText("sk-ant-oat-test")
        self._save()
        return 1

    monkeypatch.setattr(qt_setup.CredentialsDialog, "exec", fake_exec)
    h = Harness(tmp_path)
    got = {}

    def boot(handle):
        got["result"] = handle.ask_setup({}, backend="file", setup_cmd="scigent --claude-setup-token",
                                         cli_status="bundled", prefer="")  # fmt: skip
        h.calls.append("boot")

    h.boot = boot  # type: ignore[method-assign]
    code, _ = h.run(smoke=True, smoke_linger_ms=50)
    assert code == 0
    result = got["result"]
    assert result.values == {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-test"}
    assert result.worker_backend == "claude_code"


def test_credentials_dialog_validation(qtbot):
    from scigent_launcher.qt_setup import CredentialsDialog

    req = qt_shell._SetupRequest(existing={}, backend="file", setup_cmd="x", cli_status="y", prefer="")
    dlg = CredentialsDialog(req)
    qtbot.addWidget(dlg)
    dlg._save()  # nothing entered
    assert "Enter a Claude subscription token" in dlg.error.text() and dlg.result_value is None
    dlg.anthropic.setText("not-a-key")
    dlg._save()
    assert "Anthropic API key" in dlg.error.text()
    dlg.anthropic.setText("sk-ant-api-1")
    dlg.token.setText("sk-ant-oat-1")
    dlg.use_api.setChecked(True)
    dlg._save()
    assert dlg.result_value is not None and dlg.result_value.worker_backend == "api"
    dlg2 = CredentialsDialog(req)
    qtbot.addWidget(dlg2)
    dlg2._skip()
    assert dlg2.result_value is not None and dlg2.result_value.skipped


def test_run_pumping_keeps_events_flowing(qapp):
    ticks = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    qt_shell.run_pumping(lambda: time.sleep(0.5), name="t")
    timer.stop()
    assert len(ticks) >= 5
    assert QApplication.instance() is qapp


def test_launcher_ui_smoke_wiring(qapp, tmp_path, monkeypatch):
    """cli.main --ui-smoke end to end with the database stages stubbed and FakeCore as the core:
    pidfile claimed and released, the core env applied before the UI imports, stack stopped."""
    import json
    import os
    import sys

    from scigent_launcher import cli

    class FakePg:
        port = 55999
        log_path = tmp_path / "postgres.log"

        def alive(self):
            return True

    stopped: list[str] = []
    seen: dict = {}

    def fake_database(self):
        self.stack.push("postgres", lambda: stopped.append("postgres"))
        self.pg = FakePg()
        return self.pg

    def fake_claim(self):
        self.pg = FakePg()
        cli._pidfile(self.dirs).write_text(json.dumps({"pid": os.getpid(), "url": "", "ui": self.ui}))
        seen["pidfile"] = json.loads(cli._pidfile(self.dirs).read_text())
        self.stack.push("pidfile", lambda: cli._pidfile(self.dirs).unlink(missing_ok=True))

    real_run_app = qt_shell.run_app

    def run_app_with_fake_core(**kw):
        return real_run_app(core_factory=lambda: FakeCore(delay_scale=0.0, start_delay_s=0.0), **kw)

    monkeypatch.setattr(cli._Boot, "claim", fake_claim)
    monkeypatch.setattr(cli._Boot, "database", fake_database)
    monkeypatch.setattr(cli, "migrate", lambda *a, **k: seen.setdefault("migrated", True))
    monkeypatch.setattr(cli, "preimport_qt_app", lambda: seen.setdefault("db_port", os.environ.get("SCIGENT_DB_PORT")))
    monkeypatch.setattr(cli, "_preflight_claude_cli", lambda *a: None)
    monkeypatch.setattr(cli, "install_signal_handlers", lambda ev: None)
    monkeypatch.setattr(qt_shell, "run_app", run_app_with_fake_core)
    monkeypatch.setattr(qt_shell, "_setup_core_logging", lambda logs: None)

    saved_env, saved_path, saved_cwd = dict(os.environ), list(sys.path), os.getcwd()
    try:
        code = cli.main(["--ui-smoke", "--data-dir", str(tmp_path / "data")])
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        os.chdir(saved_cwd)
    assert code == 0
    assert seen["pidfile"]["ui"] == "qt" and seen["pidfile"]["url"] == ""
    assert seen["migrated"] and seen["db_port"] == "55999"  # env applied before the Qt package import
    assert stopped == ["postgres"]
    assert not (tmp_path / "data" / "run" / "launcher.pid.json").exists()


class _RecordingCore(FakeCore):
    """FakeCore + the RealCore hook the supervisor calls when PostgreSQL died."""

    db_lost = False

    def mark_database_lost(self) -> None:
        self.db_lost = True


def test_runtime_death_shows_one_non_modal_box_and_keeps_supervising(qapp, tmp_path):
    """Wait-for, not a fixed schedule: MainWindow construction blocks the GUI thread for seconds on a
    loaded machine, and fixed-time samples then fire in a burst before the supervise tick has run."""
    from PySide6.QtWidgets import QMessageBox

    h = Harness(tmp_path)
    report = qt_shell.SmokeReport()

    def recording_core() -> _RecordingCore:
        h.core = _RecordingCore(delay_scale=0.0, start_delay_s=0.0)
        return h.core

    h.core_factory = recording_core  # type: ignore[method-assign]
    boxes: list[int] = []
    deadline_s = 30.0
    tick_s = qt_shell.SUPERVISE_MS / 1000.0
    probe: dict[str, float | None] = {"start": time.monotonic(), "died": None, "box_seen": None, "next_sample": None}

    def visible_boxes() -> int:
        return sum(1 for w in QApplication.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible())

    def drive() -> None:
        now = time.monotonic()
        if h.stop_file.exists():
            return
        if now - float(probe["start"]) > deadline_s:
            h.stop_file.write_text("stop\n")  # give up: the asserts below report what was seen
            return
        if not report.booted:
            return  # the window is still being built; the death is reported once it is up
        if h.problem is None:
            h.problem = "The database (PostgreSQL) stopped unexpectedly."
            probe["died"] = now
            return
        if probe["box_seen"] is None:
            if visible_boxes():
                probe["box_seen"] = now
                probe["next_sample"] = now
            return
        if now >= float(probe["next_sample"]):
            boxes.append(visible_boxes())  # several supervise ticks later: still exactly one box
            probe["next_sample"] = now + tick_s * 1.5
            if len(boxes) == 3:
                h.stop_file.write_text("stop\n")  # supervision (--stop) still works under the box

    driver = QTimer()
    driver.setInterval(50)
    driver.timeout.connect(drive)
    driver.start()
    try:
        code = qt_shell.run_app(
            boot=h.boot,
            shutdown=h.shutdown,
            alive=h.alive,
            stop_event=h.stop_event,
            stop_file=h.stop_file,
            focus_file=h.focus_file,
            options=qt_shell.QtOptions(dialogs=True),
            core_factory=h.core_factory,
            report=report,
        )
    finally:
        driver.stop()
    assert probe["box_seen"] is not None, f"no error box within {deadline_s:.0f}s of start"
    # With the window up, the next supervise tick reports the death: a few ticks of slack, not seconds.
    assert float(probe["box_seen"]) - float(probe["died"]) < 10 * tick_s
    assert boxes == [1, 1, 1]
    assert code == 1
    assert h.core is not None and h.core.db_lost  # shutdown skips the memory sweep
    assert h.calls == ["boot", "shutdown"]


def test_another_running_window_means_no_second_core(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(qt_shell, "_acquire_single_instance", lambda on_activate: None)
    h = Harness(tmp_path)
    code, report = h.run()
    assert code == 0 and not report.booted
    assert h.core is None  # never created: no second gateway on the same database
    assert h.calls == ["boot", "shutdown"]


def test_boot_can_run_work_on_the_gui_thread(qapp, tmp_path):
    h = Harness(tmp_path)
    seen: dict[str, str] = {}

    def boot(handle):
        handle.run_on_gui(lambda: seen.setdefault("thread", threading.current_thread().name))
        h.calls.append("boot")

    h.boot = boot  # type: ignore[method-assign]
    code, _ = h.run(smoke=True, smoke_linger_ms=50)
    assert code == 0 and seen["thread"] == threading.main_thread().name


def test_ui_smoke_with_fake_core_skips_the_database(qapp, tmp_path, monkeypatch):
    """`--ui-smoke --fake-core`: the CI entry-point smoke boots the real window path, nothing else."""
    from scigent_launcher import cli

    called: list[str] = []
    monkeypatch.setattr(cli._Boot, "claim", lambda self: called.append("claim"))
    monkeypatch.setattr(cli._Boot, "database", lambda self: called.append("database"))
    monkeypatch.setattr(cli, "migrate", lambda *a, **k: called.append("migrate"))
    monkeypatch.setattr(cli, "install_signal_handlers", lambda ev: None)
    monkeypatch.setattr(qt_shell, "_setup_core_logging", lambda logs: None)
    code = cli.main(["--ui-smoke", "--fake-core", "--data-dir", str(tmp_path / "data")])
    assert code == 0 and called == []
