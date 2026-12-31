"""Disk-backed ``TextSource`` for the standalone graph server (plan 04 sections 3.9-3.10; GR9).

Outside scigent there is no region buffer, so the stdio server reads files from disk. To keep the
region partition identical to the one the buffer hands the graph inside scigent, snapshots are cut
by a private, read-only :class:`~scigent.workspace.buffer.store.BufferStore` (same decoder, same
segmenters, same limits). Nothing is ever written: each file is loaded, snapshotted and dropped
again, so memory stays flat on large repositories.

``version(path)`` is a per-path counter that moves whenever the file's ``(mtime_ns, size)`` stamp
moves (one ``stat``, no read), and every snapshot carries that counter as its ``file_version``, so
the graph's generation self-heal and sweep see disk edits. Never raises on content: missing,
binary, undecodable and oversized files come back as
:class:`~scigent.workspace.buffer.types.Unbufferable`.
"""

from __future__ import annotations

import dataclasses
import os
import threading

from scigent.workspace.buffer.store import BufferStore
from scigent.workspace.buffer.types import BufferLimits, FileSnapshot, Unbufferable

__all__ = ["DiskTextSource"]

Stamp = tuple[int, int]


def _norm(path: str | os.PathLike[str]) -> str:
    return os.fspath(path).replace("\\", "/")


def _stamp(path: str) -> Stamp | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not os.path.isfile(path):
        return None
    return (st.st_mtime_ns, st.st_size)


class DiskTextSource:
    """A :class:`~scigent.code_dev.graph.model.TextSource` that reads the disk. Thread-safe."""

    def __init__(self, limits: BufferLimits | None = None) -> None:
        self._store = BufferStore(limits or BufferLimits())
        self._lock = threading.Lock()
        self._seen: dict[str, tuple[Stamp, int]] = {}

    def _version(self, path: str) -> int | None:
        stamp = _stamp(path)
        with self._lock:
            if stamp is None:
                self._seen.pop(path, None)
                return None
            prev = self._seen.get(path)
            if prev is None or prev[0] != stamp:
                prev = self._seen[path] = (stamp, (prev[1] + 1) if prev else 1)
            return prev[1]

    def version(self, path: str) -> int | None:
        return self._version(_norm(path))

    def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
        path = _norm(path)
        version = self._version(path)
        if version is None:
            return Unbufferable(path, "missing")
        try:
            got = self._store.open(path)
            if isinstance(got, Unbufferable):
                return dataclasses.replace(got, path=path)
            snap = got.snapshot()
        except OSError:
            return Unbufferable(path, "missing")
        finally:
            self._store.discard_if_idle(path)
        return dataclasses.replace(snap, path=path, file_version=version, flushed_version=version)
