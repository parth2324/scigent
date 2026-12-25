"""bench.common: output paths, JSONL durability, clocks."""

from __future__ import annotations

import gzip
import os
from datetime import UTC
from pathlib import Path

import pytest

from bench.common import clock, jsonl, paths


def test_bench_home_follows_env(bench_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert paths.bench_home() == bench_home.resolve()
    monkeypatch.setenv(paths.BENCH_HOME_ENV, "   ")
    assert paths.bench_home() == Path("~/.scigent_bench").expanduser().resolve()


def test_layout_under_version_dir(bench_home: Path) -> None:
    root = bench_home.resolve() / "abc123"
    assert paths.version_dir("abc123") == root
    assert paths.snapshot_dir("abc123", "structural-0123abcd-1") == root / "snapshots" / "structural-0123abcd-1"
    assert paths.index_dir("abc123", "C", "t-1") == root / "indexes" / "C" / "t-1"
    assert paths.stream_path("abc123", "0" * 16) == root / "streams" / f"{'0' * 16}.jsonl.gz"
    assert paths.runs_path("abc123").name == "runs.jsonl"
    assert paths.schedule_path("abc123").name == "schedule.jsonl"
    assert paths.checkpoint_path("abc123").name == "checkpoint.json"
    assert paths.tasks_dir("abc123") == root / "tasks"
    assert paths.report_dir("abc123") == root / "report"


@pytest.mark.parametrize("bad", ["..", ".", "a/b", "a\\b", "", ".hidden", "C:x"])
def test_unsafe_components_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        paths.snapshot_dir("v1", bad)


def test_is_inside(tmp_path: Path) -> None:
    assert paths.is_inside(tmp_path / "a" / "b", tmp_path)
    assert not paths.is_inside(tmp_path.parent, tmp_path)


def test_jsonl_append_read_round_trip(tmp_path: Path) -> None:
    f = tmp_path / "sub" / "runs.jsonl"
    records = [{"b": 1, "a": "x"}, {"unicode": "caf\u00e9 \u2192"}, [1, 2]]
    for r in records:
        jsonl.append(f, r)
    assert jsonl.read(f) == records
    raw = f.read_bytes()
    assert b"\r\n" not in raw and raw.endswith(b"\n")
    assert raw.splitlines()[0] == b'{"a":"x","b":1}'  # canonical: sorted keys, compact


def test_jsonl_missing_file_is_empty(tmp_path: Path) -> None:
    assert jsonl.read(tmp_path / "nope.jsonl") == []


def test_jsonl_torn_tail_tolerated_but_mid_corruption_refused(tmp_path: Path) -> None:
    f = tmp_path / "runs.jsonl"
    jsonl.append(f, {"n": 1})
    with open(f, "ab") as fh:
        fh.write(b'{"n": 2, "trunc')
    assert jsonl.read(f) == [{"n": 1}]
    with pytest.raises(jsonl.JsonlCorruptError):
        jsonl.read(f, tolerate_torn_tail=False)
    with open(f, "ab") as fh:
        fh.write(b'\n{"n": 3}\n')
    with pytest.raises(jsonl.JsonlCorruptError):
        jsonl.read(f)


@pytest.mark.parametrize("name", ["schedule.jsonl", "stream.jsonl.gz"])
def test_write_atomic_replaces_and_cleans_up(tmp_path: Path, name: str) -> None:
    f = tmp_path / name
    jsonl.write_atomic(f, [{"i": 1}, {"i": 2}])
    jsonl.write_atomic(f, [{"i": 3}])
    assert jsonl.read(f) == [{"i": 3}]
    assert sorted(os.listdir(tmp_path)) == [name]
    if name.endswith(".gz"):
        with gzip.open(f, "rb") as fh:
            assert fh.read() == b'{"i":3}\n'


def test_write_atomic_failure_keeps_old_file(tmp_path: Path) -> None:
    f = tmp_path / "tasks.jsonl"
    jsonl.write_atomic(f, [{"keep": True}])

    def boom():
        yield {"partial": 1}
        raise RuntimeError("generator failed")

    with pytest.raises(RuntimeError):
        jsonl.write_atomic(f, boom())
    assert jsonl.read(f) == [{"keep": True}]
    assert sorted(os.listdir(tmp_path)) == ["tasks.jsonl"]


def test_clock_helpers() -> None:
    stamp = clock.utc_now_iso()
    assert stamp.endswith("Z")
    parsed = clock.parse_iso(stamp)
    assert parsed.tzinfo is not None
    assert clock.parse_iso("2026-12-24T10:00:00").tzinfo == UTC
    assert clock.from_epoch(0).year == 1970
    sw = clock.Stopwatch()
    first = sw.stop()
    assert first >= 0 and sw.elapsed_ms == first
    assert clock.monotonic_ns() > 0
