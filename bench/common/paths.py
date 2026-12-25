"""Where benchmark outputs live: ``$SCIGENT_BENCH_HOME`` (default ``~/.scigent_bench``).

Outputs are kept outside the repository so task snapshots never sit under this checkout (the CLI's
upward CLAUDE.md walk would find this repo's file) and runs never dirty the checkout.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

BENCH_HOME_ENV = "SCIGENT_BENCH_HOME"
DEFAULT_BENCH_HOME = Path("~/.scigent_bench")

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def bench_home() -> Path:
    """The benchmark root: ``$SCIGENT_BENCH_HOME`` if set and non-blank, else ``~/.scigent_bench``."""
    raw = os.environ.get(BENCH_HOME_ENV, "").strip()
    base = Path(raw) if raw else DEFAULT_BENCH_HOME
    return base.expanduser().resolve()


def _component(value: str, what: str) -> str:
    """A single safe path component (no separators, no ``..``, no leading dot)."""
    if not _SAFE_COMPONENT.match(value) or value in {".", ".."}:
        raise ValueError(f"unsafe {what} path component: {value!r}")
    return value


def version_dir(bench_version: str) -> Path:
    """``<bench_home>/<bench_version>/``: one directory per frozen task set."""
    return bench_home() / _component(bench_version, "bench_version")


def tasks_dir(bench_version: str) -> Path:
    return version_dir(bench_version) / "tasks"


def snapshot_dir(bench_version: str, task_id: str) -> Path:
    return version_dir(bench_version) / "snapshots" / _component(task_id, "task_id")


def index_dir(bench_version: str, arm: str, task_id: str) -> Path:
    return version_dir(bench_version) / "indexes" / _component(arm, "arm") / _component(task_id, "task_id")


def stream_path(bench_version: str, run_id: str) -> Path:
    return version_dir(bench_version) / "streams" / f"{_component(run_id, 'run_id')}.jsonl.gz"


def runs_path(bench_version: str) -> Path:
    return version_dir(bench_version) / "runs.jsonl"


def schedule_path(bench_version: str) -> Path:
    return version_dir(bench_version) / "schedule.jsonl"


def checkpoint_path(bench_version: str) -> Path:
    return version_dir(bench_version) / "checkpoint.json"


def report_dir(bench_version: str) -> Path:
    return version_dir(bench_version) / "report"


def is_inside(path: Path, root: Path) -> bool:
    """True if ``path`` resolves inside ``root`` (used to refuse snapshots under the repo)."""
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True
