"""Plan 0.6: the core's kill-on-close server job and targeted CLI-tree kills.

The launcher-side job (``scigent_launcher.procs.KillOnCloseJob``) went with the browser core-server
process (WEB_REMOVAL.md s4); the desktop core installs its own job in-process."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from scigent.model.providers import proc_tree

HERE = Path(__file__).resolve().parent
NODE = HERE / "tree_node.py"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")


# -- helpers ---------------------------------------------------------------------------------


def _wait_file(path: Path, timeout_s: float = 30.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            return path.read_text(encoding="utf-8")
        except OSError:  # not there yet, or (Windows) briefly locked by the writer's os.replace
            time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {path}")


def _pids(out: Path, names: list[str]) -> dict[str, int]:
    return {n: int(_wait_file(out / f"{n}.pid")) for n in names}


def _all_dead(pids, timeout_s: float = 10.0) -> list[int]:
    deadline = time.monotonic() + timeout_s
    alive = list(pids)
    while alive and time.monotonic() < deadline:
        alive = [p for p in alive if proc_tree._pid_alive(p)]
        if alive:
            time.sleep(0.1)
    return alive


def _start(out: Path, name: str, depth: int, *extra: str, new_session: bool = False) -> subprocess.Popen:
    kwargs = {"start_new_session": True} if new_session else {}
    return subprocess.Popen(
        [sys.executable, str(NODE), str(out), name, str(depth), *extra], stdin=subprocess.DEVNULL, **kwargs
    )


@pytest.fixture
def reaper(tmp_path):
    """Hard-kills, at teardown, every pid a test recorded plus any process whose command line
    names this test's ``tmp_path`` (every helper node does), so a failing test leaks nothing."""
    seen: list[int] = []
    yield seen
    marker = str(tmp_path)
    for p in psutil.process_iter(["cmdline"]):
        try:
            if p.pid in seen or any(marker in arg for arg in (p.info["cmdline"] or [])):
                p.kill()
        except psutil.Error:
            pass


def _hard_kill(pid: int) -> None:
    """TerminateProcess / SIGKILL ``pid``: no Python cleanup runs in it.

    Tests kill the pid a node reports rather than the Popen pid, because a venv's python.exe
    is a redirector whose real interpreter is its child.
    """
    p = psutil.Process(pid)
    p.kill()
    p.wait(timeout=10)


# -- targeted kills --------------------------------------------------------------------------


def test_targeted_kill_reaps_grandchildren_spawned_before_track(tmp_path, reaper):
    """Descendants that predate the nested job are caught by the psutil sweep."""
    root = _start(tmp_path, "r", 2)
    pids = _pids(tmp_path, ["r", "r.1", "r.1.1"])
    reaper.extend(pids.values())

    tree = proc_tree.track(root.pid)
    if sys.platform == "win32":
        assert tree.job is not None, "nested job assignment failed"
    result = tree.kill(timeout_s=10)

    assert set(pids.values()) <= set(result.killed)
    assert result.ok, result.survivors
    assert _all_dead(pids.values()) == []
    root.wait(timeout=10)


@windows_only
def test_nested_job_alone_reaps_descendants_spawned_after_track(tmp_path, reaper, monkeypatch):
    """Without psutil, TerminateJobObject on the nested job still reaps later descendants."""
    trigger = tmp_path / "go"
    root = _start(tmp_path, "r", 2, "--trigger", str(trigger))
    reaper.append(root.pid)
    # Track the pid the node reports: a venv's python.exe is a redirector whose real interpreter
    # is its child, and that child predates the nested job.
    node_pid = int(_wait_file(tmp_path / "r.pid"))

    tree = proc_tree.track(node_pid)
    assert tree.job is not None
    assert proc_tree.process_in_job(node_pid, tree.job)
    trigger.write_text("1")  # r.1 and r.1.1 are spawned only now, after tracking
    pids = _pids(tmp_path, ["r", "r.1", "r.1.1"])
    reaper.extend(pids.values())
    assert proc_tree.process_in_job(pids["r.1.1"], tree.job)

    monkeypatch.setattr(proc_tree, "_psutil", lambda: None)
    result = tree.kill(timeout_s=10)
    assert result.used_job
    assert _all_dead(pids.values()) == []


def test_kill_tree_on_dead_pid_is_harmless(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    result = proc_tree.kill_tree(proc.pid, timeout_s=1)
    assert result.ok


def test_targeted_kill_leaves_caller_alive(tmp_path, reaper):
    root = _start(tmp_path, "r", 1)
    pids = _pids(tmp_path, ["r", "r.1"])
    reaper.extend(pids.values())
    proc_tree.kill_tree(root.pid, timeout_s=10)
    assert proc_tree._pid_alive(os.getpid())
    assert _all_dead(pids.values()) == []


# -- server job ------------------------------------------------------------------------------


@windows_only
def test_server_job_reaps_tree_when_server_is_hard_killed(tmp_path, reaper):
    """Acceptance: killing scigent while a child (e.g. a CLI's Bash) runs reaps the child."""
    server = _start(tmp_path, "s", 2, "--server")
    pids = _pids(tmp_path, ["s", "s.1", "s.1.1"])
    reaper.extend(pids.values())
    assert _wait_file(tmp_path / "s.job") == "1"
    assert proc_tree.process_in_job(pids["s.1.1"])

    _hard_kill(pids["s"])  # no Python cleanup runs; only the kernel closes the job handle
    server.wait(timeout=10)
    assert _all_dead([pids["s.1"], pids["s.1.1"]]) == []


_GIT_BASH = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git" / "bin" / "bash.exe"


@windows_only
@pytest.mark.skipif(not _GIT_BASH.exists(), reason="Git Bash not installed")
def test_server_job_reaps_running_bash_when_server_is_hard_killed(tmp_path, reaper):
    """Plan 0.6 acceptance with a real shell: a Bash mid-`sleep` dies with the server."""
    pid_file = tmp_path / "bash.pid"
    script = (
        "import sys, subprocess, time\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "from tree_node import load_proc_tree\n"
        "assert load_proc_tree().install_server_job()\n"
        f"bash = subprocess.Popen([{str(_GIT_BASH)!r}, '-c', 'sleep 600'], stdin=subprocess.DEVNULL)\n"
        f"open({str(pid_file)!r} + '.tmp', 'w').write(str(bash.pid))\n"
        f"__import__('os').replace({str(pid_file)!r} + '.tmp', {str(pid_file)!r})\n"
        "time.sleep(600)\n"
    )
    server = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.DEVNULL)
    reaper.append(server.pid)
    bash_pid = int(_wait_file(pid_file))
    reaper.append(bash_pid)
    deadline = time.monotonic() + 15
    tree: list[int] = []
    while time.monotonic() < deadline:  # wait for bash to fork its `sleep`
        try:
            tree = [bash_pid, *(c.pid for c in psutil.Process(bash_pid).children(recursive=True))]
        except psutil.NoSuchProcess:
            break
        if len(tree) > 1:
            break
        time.sleep(0.1)
    reaper.extend(tree)
    assert len(tree) > 1, "bash never spawned sleep"

    _hard_kill(psutil.Process(bash_pid).ppid())  # the real server interpreter
    server.wait(timeout=10)
    assert _all_dead(tree) == []


@windows_only
def test_nested_track_inside_server_job(tmp_path, reaper):
    """A CLI already in the server job can still get its own nested job (Windows 8+)."""
    script = (
        "import sys, subprocess, json, time\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "from tree_node import load_proc_tree\n"
        "proc_tree = load_proc_tree()\n"
        "ok = proc_tree.install_server_job()\n"
        f"child = subprocess.Popen([sys.executable, {str(NODE)!r}, {str(tmp_path)!r}, 'c', '1'])\n"
        f"while not __import__('pathlib').Path({str(tmp_path / 'c.1.pid')!r}).exists(): time.sleep(0.05)\n"
        "tree = proc_tree.track(child.pid)\n"
        "nested = tree.job is not None\n"
        "res = tree.kill(timeout_s=10)\n"
        "print(json.dumps({'ok': ok, 'nested': nested, 'killed_ok': res.ok, 'n': len(res.killed)}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    import json

    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ok"] and data["nested"] and data["killed_ok"]
    assert data["n"] >= 2  # node + its child (a venv python.exe redirector adds one process each)


def test_install_server_job_opt_out(monkeypatch):
    monkeypatch.setenv("SCIGENT_PROC_JOB", "0")
    monkeypatch.setattr(proc_tree, "_server_job", None)
    assert proc_tree.install_server_job() is False
    assert proc_tree._server_job is None


@posix_only
def test_install_server_job_is_noop_on_posix(monkeypatch):
    monkeypatch.delenv("SCIGENT_PROC_JOB", raising=False)
    assert proc_tree.install_server_job() is False


# -- POSIX ------------------------------------------------------------------------------------


@posix_only
def test_posix_track_uses_process_group_for_session_leader(tmp_path, reaper):
    root = _start(tmp_path, "r", 2, new_session=True)
    pids = _pids(tmp_path, ["r", "r.1", "r.1.1"])
    reaper.extend(pids.values())
    tree = proc_tree.track(root.pid)
    assert tree.pgid == root.pid
    result = tree.kill(timeout_s=10)
    assert result.used_group
    assert _all_dead(pids.values()) == []


@posix_only
def test_posix_track_never_targets_own_group(tmp_path, reaper):
    root = _start(tmp_path, "r", 1)  # same process group as pytest
    pids = _pids(tmp_path, ["r", "r.1"])
    reaper.extend(pids.values())
    tree = proc_tree.track(root.pid)
    assert tree.pgid is None
    result = tree.kill(timeout_s=10)
    assert not result.used_group and result.ok
    assert _all_dead(pids.values()) == []


def test_posix_logic_never_killpg_own_group(monkeypatch):
    """Platform-independent check of the POSIX branch: our own group is never signalled."""
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(proc_tree, "IS_WINDOWS", False)
    monkeypatch.setattr(proc_tree, "_psutil", lambda: None)
    monkeypatch.setattr(proc_tree, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(os, "getpgrp", lambda: 4242, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: calls.append((pgid, sig)), raising=False)
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls.append((-pid, sig)))
    monkeypatch.setattr(proc_tree.signal, "SIGKILL", 9, raising=False)

    monkeypatch.setattr(os, "getpgid", lambda pid: 4242, raising=False)  # child shares our group
    tree = proc_tree.track(5000)
    assert tree.pgid is None
    tree.kill(timeout_s=0.1)
    assert calls == [(-5000, 9)]  # root only, by pid

    calls.clear()
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)  # child leads its own group
    tree = proc_tree.track(5001)
    assert tree.pgid == 5001
    result = tree.kill(timeout_s=0.1)
    assert result.used_group and calls == [(5001, 9)]
    assert not proc_tree._tracked_objs
