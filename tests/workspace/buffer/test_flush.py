"""BUF7: atomic write-back (plan 02 sections 3.7, 3.12): CAS, temp + replace, Windows locked-handle
retry and in-place fallback, symlink / hardlink / mode, orphan temp sweep, kill mid-flush, and the
Flusher (one flush per file, pause, results, conflict hand-off)."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from scigent.workspace.buffer import flush as fl
from scigent.workspace.buffer.flush import (
    ANY_DISK,
    Flusher,
    FlushPayload,
    FlushSource,
    RetryPolicy,
    disk_fingerprint,
    parse_temp_name,
    sweep_orphan_temps,
    temp_name,
    write_atomic,
)
from scigent.workspace.buffer.types import BufferFlushSide, DiskFingerprint, FlushOutcome

FAST = RetryPolicy((0.001, 0.001, 0.001, 0.001))
REPO = Path(__file__).resolve().parents[3]
WIN = sys.platform == "win32"


@pytest.fixture(autouse=True)
def _reset_counters():
    fl.flush_counters(reset=True)
    yield


def _temps(d: Path) -> list[str]:
    return [n for n in os.listdir(d) if n.startswith(fl.TEMP_PREFIX)]


def _settled_read(p: Path, attempts: int = 40) -> bytes:
    """Read ``p``, waiting out transient Windows sharing violations after a process kill.

    The killed writer's handles, or an on-access scanner looking at the just-replaced file,
    can briefly hold the target open; that is a share lock, not a torn write.
    """
    for _ in range(attempts - 1):
        try:
            return p.read_bytes()
        except PermissionError:
            time.sleep(0.05)
    return p.read_bytes()


# --------------------------------------------------------------------------------------------
# write_atomic
# --------------------------------------------------------------------------------------------


def test_create_and_replace_leave_no_temp(tmp_path: Path) -> None:
    p = tmp_path / "a.py"
    out = write_atomic(str(p), b"one\n", expected=None, file_version=1)
    assert out.status == "ok" and not out.in_place and out.file_version == 1
    assert p.read_bytes() == b"one\n"
    assert out.fingerprint == disk_fingerprint(str(p))
    out2 = write_atomic(str(p), b"two\r\n", expected=out.fingerprint, file_version=2)
    assert out2.status == "ok" and p.read_bytes() == b"two\r\n"
    assert _temps(tmp_path) == []
    assert fl.flush_counters() == fl.FlushCounters(ok=2)


def test_cas_conflicts_write_nothing(tmp_path: Path) -> None:
    p = tmp_path / "a.txt"
    p.write_bytes(b"base")
    stamp = disk_fingerprint(str(p))
    assert stamp is not None
    p.write_bytes(b"external edit")
    out = write_atomic(str(p), b"ours", expected=stamp)
    assert (out.status, out.error) == ("conflict", "changed")
    assert p.read_bytes() == b"external edit"
    # expected=None: the target must not exist
    assert write_atomic(str(p), b"x", expected=None).error == "exists"
    # gone
    p.unlink()
    assert write_atomic(str(p), b"x", expected=stamp).error == "gone"
    assert not p.exists() and _temps(tmp_path) == []
    assert fl.flush_counters().conflicts == 3


def test_touch_is_not_a_conflict(tmp_path: Path) -> None:
    p = tmp_path / "a.txt"
    p.write_bytes(b"same")
    stamp = disk_fingerprint(str(p))
    assert stamp is not None
    os.utime(p, ns=(stamp.mtime_ns + 5_000_000_000, stamp.mtime_ns + 5_000_000_000))
    out = write_atomic(str(p), b"new", expected=stamp)
    assert out.status == "ok" and p.read_bytes() == b"new"


def test_any_disk_skips_cas(tmp_path: Path) -> None:
    p = tmp_path / "nb.ipynb"
    p.write_bytes(b"{}")
    assert write_atomic(str(p), b'{"a": 1}', expected=ANY_DISK).status == "ok"
    assert p.read_bytes() == b'{"a": 1}'


def test_missing_directory_fails_cleanly(tmp_path: Path) -> None:
    out = write_atomic(str(tmp_path / "nope" / "a.py"), b"x", expected=None)
    assert out.status == "failed" and out.error
    assert fl.flush_counters().failed == 1


def _locked_replace(monkeypatch: pytest.MonkeyPatch, calls: list[int], mutate: Path | None = None):
    def fake(src, dst):  # a Windows editor holding the target without FILE_SHARE_DELETE
        calls.append(1)
        if mutate is not None:
            mutate.write_bytes(b"raced in")
        raise PermissionError(errno.EACCES, "locked")

    monkeypatch.setattr(os, "replace", fake)


def test_replace_retry_then_in_place_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "a.py"
    p.write_bytes(b"old content that is longer\n")
    stamp = disk_fingerprint(str(p))
    calls: list[int] = []
    _locked_replace(monkeypatch, calls)
    sleeps: list[float] = []
    out = write_atomic(str(p), b"new\n", expected=stamp, retry=RetryPolicy((0.05, 0.1, 0.15, 0.2)), sleep=sleeps.append)
    assert out.status == "ok" and out.in_place
    assert p.read_bytes() == b"new\n"  # truncated, not torn
    assert len(calls) == 5 and sleeps == [0.05, 0.1, 0.15, 0.2] and sum(sleeps) == pytest.approx(0.5)
    assert _temps(tmp_path) == []
    c = fl.flush_counters()
    assert (c.retries, c.in_place, c.ok) == (4, 1, 1)
    assert out.fingerprint == disk_fingerprint(str(p))


def test_in_place_fallback_rechecks_cas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "a.py"
    p.write_bytes(b"old\n")
    stamp = disk_fingerprint(str(p))
    _locked_replace(monkeypatch, [], mutate=p)
    out = write_atomic(str(p), b"ours\n", expected=stamp, retry=FAST, sleep=lambda s: None)
    assert out.status == "conflict" and p.read_bytes() == b"raced in"
    assert _temps(tmp_path) == []


def test_non_lock_error_fails_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "a.py"
    p.write_bytes(b"old\n")

    def boom(src, dst):
        raise OSError(errno.EIO, "disk on fire")

    monkeypatch.setattr(os, "replace", boom)
    out = write_atomic(str(p), b"new\n", expected=disk_fingerprint(str(p)), retry=FAST)
    assert out.status == "failed" and "disk on fire" in (out.error or "")
    assert p.read_bytes() == b"old\n" and _temps(tmp_path) == []
    assert fl.flush_counters().retries == 0


@pytest.mark.skipif(not WIN, reason="Windows share-mode semantics")
def test_windows_real_open_handle_falls_back_in_place(tmp_path: Path) -> None:
    p = tmp_path / "held.py"
    p.write_bytes(b"old old old\n")
    stamp = disk_fingerprint(str(p))
    with open(p, "rb"):  # CRT open shares read|write but not delete: replace is refused
        out = write_atomic(str(p), b"new\n", expected=stamp, retry=FAST)
    assert out.status == "ok" and out.in_place
    assert p.read_bytes() == b"new\n" and _temps(tmp_path) == []


@pytest.mark.skipif(not WIN, reason="Windows share-mode semantics")
def test_windows_exclusive_handle_fails_and_keeps_old(tmp_path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]  # fmt: skip
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    p = tmp_path / "excl.py"
    p.write_bytes(b"old\n")
    stamp = disk_fingerprint(str(p))
    h = k32.CreateFileW(str(p), 0x80000000, 0, None, 3, 0x80, None)  # GENERIC_READ, no sharing
    assert h not in (None, wintypes.HANDLE(-1).value)
    try:
        out = write_atomic(str(p), b"new\n", expected=stamp, retry=FAST)
    finally:
        k32.CloseHandle(h)
    assert out.status == "failed" and out.error
    assert p.read_bytes() == b"old\n" and _temps(tmp_path) == []


def test_symlink_is_preserved(tmp_path: Path) -> None:
    target = tmp_path / "real.py"
    target.write_bytes(b"old\n")
    link = tmp_path / "link.py"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    out = write_atomic(str(link), b"new\n", expected=disk_fingerprint(str(link)))
    assert out.status == "ok" and out.path == str(link)
    assert link.is_symlink() and target.read_bytes() == b"new\n"


def test_hardlink_written_in_place(tmp_path: Path) -> None:
    a = tmp_path / "a.py"
    a.write_bytes(b"old\n")
    b = tmp_path / "b.py"
    try:
        os.link(a, b)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks not supported here")
    out = write_atomic(str(a), b"new\n", expected=disk_fingerprint(str(a)))
    assert out.status == "ok" and out.in_place
    assert b.read_bytes() == b"new\n" and os.stat(a).st_nlink == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_mode_preserved(tmp_path: Path) -> None:
    p = tmp_path / "run.sh"
    p.write_bytes(b"#!/bin/sh\n")
    os.chmod(p, 0o751)
    assert write_atomic(str(p), b"#!/bin/sh\necho hi\n", expected=disk_fingerprint(str(p))).status == "ok"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o751


# --------------------------------------------------------------------------------------------
# Temp names and orphan sweep
# --------------------------------------------------------------------------------------------


def test_temp_name_round_trip_and_cap() -> None:
    n = temp_name("my.file.py", pid=123, n=7)
    assert n == ".~sgbuf.my.file.py.123.7.tmp"
    assert parse_temp_name(n) == ("my.file.py", 123, 7)
    long = temp_name("x" * 400)
    assert len(long) < 140 and parse_temp_name(long) is not None
    assert parse_temp_name("my.file.py") is None
    assert parse_temp_name(".~sgbuf.a.notpid.1.tmp") is None


def test_sweep_removes_only_dead_pid_temps(tmp_path: Path) -> None:
    dead = tmp_path / temp_name("a.py", pid=999_001, n=1)
    alive = tmp_path / temp_name("b.py", pid=999_002, n=1)
    mine = tmp_path / temp_name("c.py", pid=os.getpid(), n=1)
    other = tmp_path / ".~sgbuf.not-ours"
    for f in (dead, alive, mine, other):
        f.write_bytes(b"x")
    removed = sweep_orphan_temps(str(tmp_path), pid_alive=lambda pid: pid == 999_002)
    assert removed == [str(dead)]
    assert not dead.exists() and alive.exists() and mine.exists() and other.exists()
    assert sweep_orphan_temps(str(tmp_path / "missing")) == []


_KILL_SCRIPT = """
import sys
from scigent.workspace.buffer.flush import write_atomic, ANY_DISK
path, a, b = sys.argv[1], sys.argv[2].encode() * 400_000, sys.argv[3].encode() * 400_000
print("ready", flush=True)
i = 0
while True:
    write_atomic(path, a if i % 2 else b, expected=ANY_DISK)
    i += 1
"""


def test_kill_mid_flush_never_torn_and_orphans_swept(tmp_path: Path) -> None:
    """A writer killed at random points leaves the old or the new bytes, never a mix."""
    p = tmp_path / "big.py"
    a, b = b"A" * 400_000, b"B" * 400_000
    p.write_bytes(a)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO), *[x for x in sys.path if x]])
    for delay in (0.15, 0.27, 0.41):
        proc = subprocess.Popen(
            [sys.executable, "-c", _KILL_SCRIPT, str(p), "A", "B"],
            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env, cwd=str(REPO),
        )  # fmt: skip
        try:
            assert proc.stdout is not None and proc.stdout.readline().strip() == b"ready"
            time.sleep(delay)
        finally:
            proc.kill()
            proc.wait(timeout=30)
            if proc.stdout is not None:
                proc.stdout.close()
        assert _settled_read(p) in (a, b)
        for _ in range(40):
            sweep_orphan_temps(str(tmp_path))
            if not _temps(tmp_path):
                break
            time.sleep(0.05)
        assert _temps(tmp_path) == []


# --------------------------------------------------------------------------------------------
# Flusher
# --------------------------------------------------------------------------------------------


class Src:
    """Minimal FlushSource: a buffer whose text is bumped by ``edit``."""

    def __init__(self, path: Path, text: str | None = None) -> None:
        self.path = str(path)
        self.text = path.read_text("utf-8") if text is None else text
        self.file_version = 0
        self.flushed_version = 0
        self.disk_stamp: DiskFingerprint | None = disk_fingerprint(self.path)
        self.failed: tuple[int, str] | None = None
        self.payload_hook = None

    def edit(self, text: str) -> None:
        self.text = text
        self.file_version += 1

    def flush_payload(self) -> FlushPayload:
        if self.payload_hook:
            self.payload_hook()
        return FlushPayload(
            self.file_version, self.flushed_version, self.text.encode(), self.text, self.disk_stamp,
            is_new=self.disk_stamp is None, regions=1,
        )  # fmt: skip

    def mark_flushed(self, file_version: int, fingerprint: DiskFingerprint, text: str) -> None:
        self.flushed_version = max(self.flushed_version, file_version)
        self.disk_stamp = fingerprint

    def mark_flush_failed(self, file_version: int, error: str) -> None:
        self.failed = (file_version, error)


def _flusher(*srcs: Src, **kw) -> Flusher:
    by = {fl.path_key(s.path): s for s in srcs}
    return Flusher(lambda p: by.get(fl.path_key(p)), retry=FAST, **kw)


def test_source_satisfies_protocol(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    assert isinstance(Src(tmp_path / "a.py"), FlushSource)
    assert isinstance(_flusher(), Flusher)
    assert not isinstance(_flusher(), BufferFlushSide)  # reconcile_external comes from FlushSide


def test_flusher_ok_skipped_conflict_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "a.py"
    p.write_text("x = 1\n")
    s = Src(p)
    f = _flusher(s)
    assert f.flush_file(str(p)).status == "skipped"
    s.edit("x = 2\n")
    out = f.flush_file(str(p))
    assert out.status == "ok" and s.flushed_version == 1 and p.read_text() == "x = 2\n"
    assert f.disk_fingerprint(str(p)) == s.disk_stamp == disk_fingerprint(str(p))
    s.edit("x = 3\n")
    p.write_text("external = True\n")
    out = f.flush_file(str(p))
    assert out.status == "conflict" and s.flushed_version == 1 and p.read_text() == "external = True\n"
    s.disk_stamp = disk_fingerprint(str(p))

    def boom(src, dst):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(os, "replace", boom)
    out = f.flush_file(str(p))
    assert out.status == "failed" and s.failed is not None and s.failed[0] == 2
    assert f.flush_file(str(tmp_path / "unknown.py")).status == "skipped"


def test_flusher_creates_new_file(tmp_path: Path) -> None:
    p = tmp_path / "new.py"
    s = Src(p, text="")
    s.edit("print('hi')\n")
    assert f_status(_flusher(s), p) == "ok" and p.read_text() == "print('hi')\n"


def f_status(f: Flusher, p: Path) -> str:
    return f.flush_file(str(p)).status


def test_one_flush_in_flight_per_file(tmp_path: Path) -> None:
    p = tmp_path / "a.py"
    p.write_text("v = 0\n")
    s = Src(p)
    live = [0, 0]  # current, max
    lock = threading.Lock()

    def hook() -> None:
        with lock:
            live[0] += 1
            live[1] = max(live[1], live[0])
        time.sleep(0.01)
        with lock:
            live[0] -= 1

    s.payload_hook = hook
    f = _flusher(s)
    s.edit("v = 1\n")
    threads = [threading.Thread(target=f.flush_file, args=(str(p),)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert live[1] == 1 and s.flushed_version == 1 and p.read_text() == "v = 1\n"


def test_on_flush_result_orders_listeners_and_conflict(tmp_path: Path) -> None:
    p = str(tmp_path / "a.py")
    seen: list[tuple[int, str]] = []
    conflicts: list[str] = []
    f = _flusher(conflict_handler=conflicts.append)
    unsub = f.add_result_listener(lambda path, seq, out: seen.append((seq, out.status)))
    f.add_result_listener(lambda *a: 1 / 0)  # a failing listener is isolated
    f.on_flush_result(p, 5, FlushOutcome(p, "ok", 3))
    f.on_flush_result(p, 4, FlushOutcome(p, "failed", 2, error="late"))  # older seq ignored
    f.on_flush_result(p, 6, FlushOutcome(p, "conflict", 4, error="changed"))
    assert seen == [(5, "ok"), (6, "conflict")]
    assert conflicts == [p]
    last = f.last_result(p)
    assert last is not None and last[0] == 6
    unsub()
    f.on_flush_result(p, 7, FlushOutcome(p, "ok", 5))
    assert len(seen) == 2


def test_pause_holds_flushes_under_scope(tmp_path: Path) -> None:
    sub = tmp_path / "pkg"
    sub.mkdir()
    inside, outside = sub / "a.py", tmp_path / "b.py"
    inside.write_text("a = 0\n")
    outside.write_text("b = 0\n")
    si, so = Src(inside), Src(outside)
    f = _flusher(si, so)
    si.edit("a = 1\n")
    so.edit("b = 1\n")
    done = threading.Event()
    with f.pause(str(sub)):
        t = threading.Thread(target=lambda: (f.flush_file(str(inside)), done.set()))
        t.start()
        assert f.flush_file(str(outside)).status == "ok"  # other scopes are not held
        assert not done.wait(0.15) and inside.read_text() == "a = 0\n"
    assert done.wait(5) and inside.read_text() == "a = 1\n"
    t.join(5)


def test_pause_cap_releases(tmp_path: Path) -> None:
    p = tmp_path / "a.py"
    p.write_text("a = 0\n")
    s = Src(p)
    f = _flusher(s, pause_max_s=0.05)
    s.edit("a = 1\n")
    with f.pause(str(tmp_path)):
        assert f.flush_file(str(p)).status == "ok"


def test_first_flush_in_dir_sweeps_orphans(tmp_path: Path) -> None:
    p = tmp_path / "a.py"
    p.write_text("a = 0\n")
    orphan = tmp_path / temp_name("a.py", pid=999_003, n=1)
    orphan.write_bytes(b"half")
    s = Src(p)
    f = _flusher(s, pid_alive=lambda pid: False)
    s.edit("a = 1\n")
    assert f.flush_file(str(p)).status == "ok"
    assert not orphan.exists()
