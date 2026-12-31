"""Fixtures for the fan-out process core tests (workstream B)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from scigent.model.providers.worker_process import WorkerProcessConfig, WorkerProcessManager


@pytest.fixture
def wp_manager() -> Iterator[WorkerProcessManager]:
    mgr = WorkerProcessManager(WorkerProcessConfig(sweep_interval_s=None))
    try:
        yield mgr
    finally:
        mgr.close()
