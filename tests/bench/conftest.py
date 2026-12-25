"""Fixtures and gating for the benchmark tests (``bench/``).

``bench_live`` tests run real ``claude -p`` benchmark runs on the user's subscription and spend
plan budget. They are always treated as ``live`` too (so the root conftest's credential stripping
and ``--run-live`` / ``SCIGENT_LIVE_SMOKE=1`` gate apply) and additionally need
``SCIGENT_BENCH_LIVE=1``. Every other bench test is hermetic: no model calls, outputs under a
temporary ``SCIGENT_BENCH_HOME``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

BENCH_LIVE_ENV = "SCIGENT_BENCH_LIVE"


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    enabled = os.environ.get(BENCH_LIVE_ENV, "").strip() == "1"
    skip = pytest.mark.skip(
        reason=f"bench_live: spends subscription budget; enable with {BENCH_LIVE_ENV}=1 and --run-live"
    )
    for item in items:
        if "bench_live" not in item.keywords:
            continue
        item.add_marker(pytest.mark.live)
        if not enabled:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def bench_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every bench test writes under a fresh ``SCIGENT_BENCH_HOME`` (never ``~/.scigent_bench``)."""
    home = tmp_path / "bench_home"
    monkeypatch.setenv("SCIGENT_BENCH_HOME", str(home))
    return home


@pytest.fixture
def make_task() -> Callable[..., Any]:
    """Factory for a valid structural :class:`bench.scigent_loc.schema.Task`; override any field."""
    from bench.scigent_loc.schema import Gold, Task

    def _make(**overrides: Any) -> Task:
        fields: dict[str, Any] = {
            "task_id": "structural-0123abcd-1",
            "kind": "structural",
            "qtype": "callers",
            "hops": 1,
            "repo_sha": "0123abcd" * 5,
            "prompt": "List every function or method in the repo that calls `run_turn`.",
            "answer_kind": "set",
            "gold": Gold(files={"pkg/a.py", "pkg/b.py"}, symbols={"pkg/a.py::A.go", "pkg/b.py::helper"}),
            "cluster": "pkg",
            "difficulty_tags": ("hop1",),
        }
        fields.update(overrides)
        return Task(**fields)

    return _make
