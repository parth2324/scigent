"""pytest wiring for bench/: the repo-root package imports and the ``bench_live`` gate is registered."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_bench_imports_from_repo_root() -> None:
    import bench
    import bench.scigent_loc.schema as schema

    assert Path(bench.__file__).resolve() == REPO_ROOT / "bench" / "__init__.py"
    assert Path(schema.__file__).resolve().is_relative_to(REPO_ROOT / "bench")


def test_bench_is_outside_the_wheel() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'packages = ["scigent"]' in text
    assert 'pythonpath = ["tests", "."]' in text


def test_bench_live_marker_registered(request: pytest.FixtureRequest) -> None:
    markers = request.config.getini("markers")
    assert any(m.startswith("bench_live:") for m in markers)


def test_bench_home_is_isolated(bench_home: Path) -> None:
    assert os.environ["SCIGENT_BENCH_HOME"] == str(bench_home)
    assert bench_home.resolve() != (Path.home() / ".scigent_bench").resolve()


@pytest.mark.bench_live
def test_bench_live_items_are_also_live(request: pytest.FixtureRequest) -> None:
    # Only runs with SCIGENT_BENCH_LIVE=1 and --run-live; the gate itself is the assertion.
    assert "live" in request.keywords
    assert os.environ.get("SCIGENT_BENCH_LIVE") == "1"
