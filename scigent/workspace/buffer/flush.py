"""Atomic write-back of buffered files (plan 02 section 3.7 and 3.12, build item BUF7).

The devd writer pool (plan 03) *executes* flushes and the devd ledger assigns sequence numbers and
drives the barrier (plan 3.0 "Who flushes"). This module is the flush function itself:

1. take the file's materialized bytes from its :class:`FlushSource` (the store, BUF6);
2. **CAS**: pre-stat the target and compare it with the recorded :class:`DiskFingerprint`. A stat
   mismatch whose bytes still hash to the recorded digest is a touch, not a change. A real change
   returns ``status="conflict"`` with nothing written; the caller reconciles (``reconcile.py``);
3. write a temp file ``.~sgbuf.<name>.<pid>.<n>.tmp`` in the same directory (same volume), copy the
   POSIX mode, optionally ``fsync``;
4. ``os.replace`` it over the target (atomic on POSIX and on Windows). A symlink is resolved first
   and its target written, so the link survives. A file with ``st_nlink > 1`` is written in place,
   because replacing it would break the hardlink;
5. on Windows a handle opened without ``FILE_SHARE_DELETE`` (an editor, indexer, AV) makes the
   replace fail with ``PermissionError``: retry with backoff (5 attempts over about 500 ms), then
   fall back to a non-atomic **in-place** write (``r+b``, write, truncate) under the same CAS
   check. Fallbacks are counted. If in-place also fails the outcome is ``failed``;
6. post-stat and return the new fingerprint (digest of the bytes written).

A temp file is never left behind by a flush that returns. A process killed mid-flush leaves the
target old or new (never torn) plus an orphan temp, which :func:`sweep_orphan_temps` deletes once
its pid is dead (run the first time a :class:`Flusher` writes into a directory).

No journal (plan 02 section 3.12). ``fsync`` is off by default (``BufferLimits.fsync``).
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import logging
import os
import re
import stat as stat_mod
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from scigent.workspace import events as _events
from scigent.workspace.buffer.types import BufferLimits, DiskFingerprint, FlushOutcome, Unsubscribe

__all__ = [
    "ANY_DISK",
    "DEFAULT_RETRY",
    "TEMP_PREFIX",
    "FlushCounters",
    "FlushPayload",
    "FlushSource",
    "Flusher",
    "RetryPolicy",
    "digest_bytes",
    "disk_fingerprint",
    "flush_counters",
    "parse_temp_name",
    "path_key",
    "read_fingerprinted",
    "stat_matches",
    "sweep_orphan_temps",
    "temp_name",
    "write_atomic",
]

logger = logging.getLogger(__name__)


class _AnyDisk:
    """Sentinel for ``write_atomic(expected=ANY_DISK)``: no CAS (unbufferable write-through)."""

    _inst: _AnyDisk | None = None

    def __new__(cls) -> _AnyDisk:
        if cls._inst is None:
            cls._inst = super().__new__(cls)
        return cls._inst

    def __repr__(self) -> str:
        return "ANY_DISK"


ANY_DISK: Final = _AnyDisk()
Expected = DiskFingerprint | None | _AnyDisk  # None = the target must not exist yet

# --------------------------------------------------------------------------------------------
# Fingerprints
# --------------------------------------------------------------------------------------------


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint(st: os.stat_result, digest: str) -> DiskFingerprint:
    return DiskFingerprint(st.st_mtime_ns, st.st_size, int(st.st_ino or 0), digest)


def stat_matches(stamp: DiskFingerprint, st: os.stat_result) -> bool:
    """Cheap CAS: same mtime and size, and the same file id when both sides know it."""
    if stamp.mtime_ns != st.st_mtime_ns or stamp.size != st.st_size:
        return False
    ino = int(st.st_ino or 0)
    return not (stamp.file_id and ino and stamp.file_id != ino)


def read_fingerprinted(path: str, *, max_bytes: int | None = None) -> tuple[DiskFingerprint, bytes | None] | None:
    """Read ``path`` and fingerprint it from the same handle; ``None`` when it does not exist.

    With ``max_bytes``, a larger file is fingerprinted from its stat only (``digest=""``, data
    ``None``) without being read."""
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            if max_bytes is not None and st.st_size > max_bytes:
                return _fingerprint(st, ""), None
            data = fh.read()
            st = os.fstat(fh.fileno())
    except (FileNotFoundError, NotADirectoryError):
        return None
    return _fingerprint(st, digest_bytes(data)), data


def disk_fingerprint(path: str) -> DiskFingerprint | None:
    """The current on-disk fingerprint of ``path`` (reads and hashes it), or ``None`` if absent."""
    got = read_fingerprinted(path)
    return None if got is None else got[0]


def path_key(path: str) -> str:
    """Identity key for a path: ``normcase(realpath)`` (the ``DirKey`` convention)."""
    return os.path.normcase(os.path.realpath(path))


# --------------------------------------------------------------------------------------------
# Temp names and the orphan sweep
# --------------------------------------------------------------------------------------------

TEMP_PREFIX: Final = ".~sgbuf."
_TEMP_RE = re.compile(r"^\.~sgbuf\.(?P<name>.*)\.(?P<pid>\d+)\.(?P<n>\d+)\.tmp$", re.DOTALL)
_MAX_NAME = 96  # keeps temp names under common 255-byte name limits
_seq = itertools.count(1)


def temp_name(target_name: str, pid: int | None = None, n: int | None = None) -> str:
    name = target_name[:_MAX_NAME]
    return f"{TEMP_PREFIX}{name}.{os.getpid() if pid is None else pid}.{next(_seq) if n is None else n}.tmp"


def parse_temp_name(name: str) -> tuple[str, int, int] | None:
    """``(target name prefix, pid, n)`` for a buffer temp name, else ``None``."""
    m = _TEMP_RE.match(name)
    return None if m is None else (m["name"], int(m["pid"]), int(m["n"]))


def _pid_alive(pid: int) -> bool:
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a declared dependency
        return True  # conservative: never delete what might be in flight
    try:
        return bool(psutil.pid_exists(pid))
    except Exception:  # noqa: BLE001 - a liveness probe never breaks the sweep
        return True


def sweep_orphan_temps(directory: str, *, pid_alive: Callable[[int], bool] = _pid_alive) -> list[str]:
    """Delete buffer temp files in ``directory`` whose writer pid is dead. Returns deleted paths.

    Temps of this process are kept (they may be in flight). Never raises."""
    removed: list[str] = []
    try:
        names = os.listdir(directory)
    except OSError:
        return removed
    me = os.getpid()
    for name in names:
        if not name.startswith(TEMP_PREFIX):
            continue
        parsed = parse_temp_name(name)
        if parsed is None or parsed[1] == me or pid_alive(parsed[1]):
            continue
        full = os.path.join(directory, name)
        try:
            os.remove(full)
        except OSError:
            continue
        removed.append(full)
    return removed


# --------------------------------------------------------------------------------------------
# Counters (telemetry for fallbacks; plan 02 risk 2)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FlushCounters:
    ok: int = 0
    conflicts: int = 0
    failed: int = 0
    retries: int = 0
    in_place: int = 0


class _Counters:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._v = dict.fromkeys(FlushCounters.__slots__, 0)

    def bump(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._v[key] += n

    def snapshot(self) -> FlushCounters:
        with self._lock:
            return FlushCounters(**self._v)

    def reset(self) -> None:
        with self._lock:
            self._v = dict.fromkeys(FlushCounters.__slots__, 0)


_COUNTERS = _Counters()


def flush_counters(*, reset: bool = False) -> FlushCounters:
    """Process-wide flush counters; ``reset=True`` zeroes them after reading (tests)."""
    snap = _COUNTERS.snapshot()
    if reset:
        _COUNTERS.reset()
    return snap


# --------------------------------------------------------------------------------------------
# The atomic write
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Sleeps between ``os.replace`` attempts on a locked target (attempts = len(delays) + 1)."""

    delays: tuple[float, ...] = (0.05, 0.1, 0.15, 0.2)


DEFAULT_RETRY: Final = RetryPolicy()
_LOCK_WINERRORS = frozenset({5, 32, 33})  # access denied, sharing violation, lock violation


def _is_lock_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _LOCK_WINERRORS


def _cas(real: str, expected: Expected) -> tuple[str | None, os.stat_result | None]:
    """``(conflict reason or None, current stat or None)``."""
    try:
        st: os.stat_result | None = os.stat(real)
    except (FileNotFoundError, NotADirectoryError):
        st = None
    if isinstance(expected, _AnyDisk):
        return None, st
    if expected is None:
        return ("exists" if st is not None else None), st
    if st is None:
        return "gone", None
    if stat_matches(expected, st):
        return None, st
    got = read_fingerprinted(real)  # stat moved: a touch, or a real change?
    if got is None:
        return "gone", None
    return (None if got[0].digest == expected.digest else "changed"), st


def _write_temp(tmp: str, data: bytes, st: os.stat_result | None, fsync: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o666)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        if fsync:
            os.fsync(fd)
    finally:
        os.close(fd)
    if st is not None and os.name != "nt":
        os.chmod(tmp, stat_mod.S_IMODE(st.st_mode))


def _write_in_place(real: str, data: bytes, fsync: bool) -> None:
    with open(real, "r+b") as fh:
        fh.write(data)
        fh.truncate()
        fh.flush()
        if fsync:
            os.fsync(fh.fileno())


def _remove_quiet(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def write_atomic(
    path: str,
    data: bytes,
    *,
    expected: Expected = ANY_DISK,
    file_version: int = 0,
    fsync: bool = False,
    retry: RetryPolicy = DEFAULT_RETRY,
    sleep: Callable[[float], None] = time.sleep,
) -> FlushOutcome:
    """Write ``data`` to ``path`` atomically under a CAS check. Never raises for I/O errors.

    ``expected``: the recorded fingerprint (CAS), ``None`` (the file must not exist) or
    :data:`ANY_DISK` (no check). The returned ``path`` is the one given (a symlink stays the
    caller's name; its target is what gets written)."""
    real = os.path.realpath(path)
    reason, st = _cas(real, expected)
    if reason is not None:
        _COUNTERS.bump("conflicts")
        return FlushOutcome(path, "conflict", file_version, error=reason)
    in_place = False
    try:
        if st is not None and st.st_nlink > 1:
            _write_in_place(real, data, fsync)
            in_place = True
        else:
            in_place = _replace_with_retry(real, data, st, expected, fsync, retry, sleep)
        post = os.stat(real)
    except _CasLost as lost:
        _COUNTERS.bump("conflicts")
        return FlushOutcome(path, "conflict", file_version, error=str(lost))
    except OSError as exc:
        _COUNTERS.bump("failed")
        return FlushOutcome(path, "failed", file_version, error=f"{type(exc).__name__}: {exc}")
    _COUNTERS.bump("ok")
    if in_place:
        _COUNTERS.bump("in_place")
        logger.info("workspace.buffer: non-atomic in-place flush of %s", path)
    return FlushOutcome(path, "ok", file_version, fingerprint=_fingerprint(post, digest_bytes(data)), in_place=in_place)


class _CasLost(Exception):
    """The target changed between the first CAS and the in-place fallback."""


def _replace_with_retry(
    real: str,
    data: bytes,
    st: os.stat_result | None,
    expected: Expected,
    fsync: bool,
    retry: RetryPolicy,
    sleep: Callable[[float], None],
) -> bool:
    """Temp + replace, retrying on lock errors; returns True when the in-place fallback was used."""
    directory, name = os.path.split(real)
    tmp = os.path.join(directory, temp_name(name))
    try:
        _write_temp(tmp, data, st, fsync)
        last: OSError | None = None
        for attempt in range(len(retry.delays) + 1):
            if attempt:
                _COUNTERS.bump("retries")
                sleep(retry.delays[attempt - 1])
            try:
                os.replace(tmp, real)
                return False
            except OSError as exc:
                if not _is_lock_error(exc):
                    raise
                last = exc
        if st is None:  # nothing to write in place into
            assert last is not None
            raise last
        reason, _ = _cas(real, expected)  # the fallback runs under the same pre-stat check
        if reason is not None:
            raise _CasLost(reason)
        _write_in_place(real, data, fsync)
        return True
    finally:
        _remove_quiet(tmp)


# --------------------------------------------------------------------------------------------
# Flusher: the BufferFlushSide flush half over store-provided sources
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FlushPayload:
    """What a :class:`FlushSource` hands the flusher: materialized bytes at ``file_version``.

    ``stamp`` is the CAS baseline (``None`` with ``is_new`` for a created file); ``text`` becomes
    the new merge base (``last_flushed_text``) on success."""

    file_version: int
    flushed_version: int
    data: bytes
    text: str
    stamp: DiskFingerprint | None
    is_new: bool = False
    regions: int = 0  # regions changed since the last flush (telemetry only)


@runtime_checkable
class FlushSource(Protocol):
    """The store's (BUF6) per-file flush seam. All methods are thread-safe and take the file
    mutex briefly; ``flush_payload`` is called on a writer thread."""

    @property
    def path(self) -> str: ...

    @property
    def disk_stamp(self) -> DiskFingerprint | None:
        """The current CAS baseline (cheap; no rendering)."""
        ...

    def flush_payload(self) -> FlushPayload: ...

    def mark_flushed(self, file_version: int, fingerprint: DiskFingerprint, text: str) -> None:
        """Record ``flushed_version``/``disk_stamp``/``last_flushed_text`` (monotonic)."""
        ...

    def mark_flush_failed(self, file_version: int, error: str) -> None: ...


ResultListener = Callable[[str, int, FlushOutcome], None]


class Flusher:
    """Implements ``flush_file`` / ``disk_fingerprint`` / ``on_flush_result`` of
    :class:`~scigent.workspace.buffer.types.BufferFlushSide` plus ``pause`` (bash ``exclusive``).

    At most one flush per file is in flight (per-path lock). ``conflict_handler(path)`` is called
    from :meth:`on_flush_result` for a ``conflict`` outcome (wired to reconciliation)."""

    def __init__(
        self,
        sources: Callable[[str], FlushSource | None],
        *,
        limits: BufferLimits | None = None,
        retry: RetryPolicy = DEFAULT_RETRY,
        conflict_handler: Callable[[str], object] | None = None,
        root_of: Callable[[str], str] | None = None,
        pause_max_s: float = 300.0,
        pid_alive: Callable[[int], bool] = _pid_alive,
    ) -> None:
        self._sources = sources
        self._limits = limits or BufferLimits()
        self._retry = retry
        self.conflict_handler = conflict_handler
        self._root_of = root_of or os.path.dirname
        self._pause_max_s = pause_max_s
        self._pid_alive = pid_alive
        self._lock = threading.Lock()
        self._paused_cv = threading.Condition(self._lock)
        self._path_locks: dict[str, threading.Lock] = {}
        self._paused: dict[str, int] = {}  # scope key -> nesting depth
        self._swept_dirs: set[str] = set()
        self._results: dict[str, tuple[int, FlushOutcome]] = {}
        self._listeners: list[ResultListener] = []

    # -- flushing ------------------------------------------------------------------------------

    def flush_file(self, path: str) -> FlushOutcome:
        key = path_key(path)
        with self._lock:
            plock = self._path_locks.setdefault(key, threading.Lock())
        with plock:
            self._wait_unpaused(key)
            self._sweep_dir_once(os.path.dirname(key))
            src = self._sources(path)
            if src is None:
                return FlushOutcome(path, "skipped", 0)
            payload = src.flush_payload()
            if payload.file_version <= payload.flushed_version:
                return FlushOutcome(path, "skipped", payload.file_version)
            expected: Expected = None if payload.is_new else (payload.stamp or ANY_DISK)
            t0 = time.perf_counter()
            out = write_atomic(
                path, payload.data, expected=expected, file_version=payload.file_version,
                fsync=self._limits.fsync, retry=self._retry,
            )  # fmt: skip
            ms = (time.perf_counter() - t0) * 1000.0
            root = self._root_of(path)
            if out.status == "ok":
                assert out.fingerprint is not None
                src.mark_flushed(payload.file_version, out.fingerprint, payload.text)
                _events.emit_flush(root=root, regions=payload.regions, bytes_=len(payload.data), ms=ms)
            elif out.status == "failed":
                src.mark_flush_failed(payload.file_version, out.error or "failed")
                _events.emit_flush_failed(root=root, path=path, reason="io")
            else:
                _events.emit_flush_failed(root=root, path=path, reason="conflict")
            return out

    def disk_fingerprint(self, path: str) -> DiskFingerprint | None:
        """The resident file's CAS baseline, else the live on-disk fingerprint."""
        src = self._sources(path)
        if src is not None:
            stamp = src.disk_stamp
            if stamp is not None:
                return stamp
        return disk_fingerprint(path)

    def on_flush_result(self, path: str, seq: int, outcome: FlushOutcome) -> None:
        """Record the ledger's resolution of ``seq``; notify listeners; reconcile on conflict."""
        key = path_key(path)
        with self._lock:
            prev = self._results.get(key)
            if prev is not None and prev[0] > seq:
                return  # an older seq resolved late; the newer outcome stands
            self._results[key] = (seq, outcome)
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(path, seq, outcome)
            except Exception:  # noqa: BLE001 - a listener never breaks the writer pool
                logger.exception("workspace.buffer: flush result listener failed")
        if outcome.status == "conflict" and self.conflict_handler is not None:
            try:
                self.conflict_handler(path)
            except Exception:  # noqa: BLE001
                logger.exception("workspace.buffer: conflict reconciliation failed for %s", path)

    def last_result(self, path: str) -> tuple[int, FlushOutcome] | None:
        with self._lock:
            return self._results.get(path_key(path))

    def add_result_listener(self, cb: ResultListener) -> Unsubscribe:
        with self._lock:
            self._listeners.append(cb)

        def _unsub() -> None:
            with self._lock, contextlib.suppress(ValueError):
                self._listeners.remove(cb)

        return _unsub

    # -- pause (bash exclusive=True) -------------------------------------------------------------

    @contextlib.contextmanager
    def pause(self, scope: str) -> Iterator[None]:
        """Hold flushes of files under ``scope`` (commits still proceed in memory). A flush that
        arrives meanwhile waits, at most ``pause_max_s``, then proceeds."""
        key = path_key(scope)
        with self._lock:
            self._paused[key] = self._paused.get(key, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                n = self._paused[key] - 1
                if n:
                    self._paused[key] = n
                else:
                    del self._paused[key]
                self._paused_cv.notify_all()

    def _is_paused(self, key: str) -> bool:
        return any(key == s or key.startswith(s.rstrip(os.sep) + os.sep) for s in self._paused)

    def _wait_unpaused(self, key: str) -> None:
        deadline = time.monotonic() + self._pause_max_s
        with self._lock:
            while self._is_paused(key):
                left = deadline - time.monotonic()
                if left <= 0:
                    logger.warning("workspace.buffer: flush pause exceeded %.0fs for %s", self._pause_max_s, key)
                    return
                self._paused_cv.wait(left)

    def _sweep_dir_once(self, directory: str) -> None:
        with self._lock:
            if directory in self._swept_dirs:
                return
            self._swept_dirs.add(directory)
        for p in sweep_orphan_temps(directory, pid_alive=self._pid_alive):
            logger.info("workspace.buffer: removed orphan temp %s", p)
