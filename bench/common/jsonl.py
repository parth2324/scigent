"""JSON Lines files for benchmark records.

``append`` is the durable path for ``runs.jsonl``: one line per call, flushed and fsynced, so a
crash loses at most the in-flight record. ``read`` tolerates a torn final line (the crash case)
but refuses corruption anywhere else. ``write_atomic`` replaces a whole file (schedules, tasks).
Lines are compact, key-sorted UTF-8 JSON with LF endings.
"""

from __future__ import annotations

import gzip
import json
import os
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any


class JsonlCorruptError(ValueError):
    """A line other than the last one does not parse."""


def dumps(record: Any) -> str:
    """One canonical line (no trailing newline)."""
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _open_read(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", newline="\n")
    return open(path, encoding="utf-8", newline="\n")


def append(path: Path, record: Any, *, fsync: bool = True) -> None:
    """Append one record as a line; creates parent directories and the file as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = dumps(record) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        if fsync:
            os.fsync(fh.fileno())


def iter_records(path: Path, *, tolerate_torn_tail: bool = True) -> Iterator[Any]:
    """Yield records in file order. A missing file yields nothing.

    A final line that fails to parse is skipped when ``tolerate_torn_tail`` (a crash mid-write);
    a bad line followed by further content raises :class:`JsonlCorruptError`.
    """
    if not path.exists():
        return
    pending_error: tuple[int, str] | None = None
    with _open_read(path) as fh:
        for lineno, raw in enumerate(fh, start=1):
            if pending_error is not None:
                raise JsonlCorruptError(f"{path}:{pending_error[0]}: {pending_error[1]}")
            text = raw.strip()
            if not text:
                continue
            try:
                yield json.loads(text)
            except json.JSONDecodeError as exc:
                pending_error = (lineno, str(exc))
    if pending_error is not None and not tolerate_torn_tail:
        raise JsonlCorruptError(f"{path}:{pending_error[0]}: {pending_error[1]}")


def read(path: Path, *, tolerate_torn_tail: bool = True) -> list[Any]:
    return list(iter_records(path, tolerate_torn_tail=tolerate_torn_tail))


def write_atomic(path: Path, records: Iterable[Any]) -> None:
    """Replace ``path`` with ``records`` (temp file in the same directory, fsync, ``os.replace``).

    A ``.gz`` suffix writes gzip.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw:
            if path.suffix == ".gz":
                with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                    for record in records:
                        gz.write((dumps(record) + "\n").encode("utf-8"))
            else:
                for record in records:
                    raw.write((dumps(record) + "\n").encode("utf-8"))
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
