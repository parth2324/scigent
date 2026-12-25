"""Fixtures for the fan-out process core tests (workstream B)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from scigent.model.providers.worker_process import WorkerProcessConfig, WorkerProcessManager


@pytest.fixture
def session_tools_impl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Until workstream C lands ``fanout_gate.session_tools_for_children``, stand in for it with the
    S1c rule (``{Agent}`` ∪ child builtin scopes, never SendMessage/TaskStop)."""
    from scigent.delegation import fanout_gate

    try:
        fanout_gate.session_tools_for_children({"x": frozenset({"Read"})})
    except NotImplementedError:

        def impl(scopes):  # noqa: ANN001, ANN202
            tools = {"Agent"}.union(*scopes.values()) if scopes else {"Agent"}
            return sorted(tools - fanout_gate.MAIN_THREAD_DENIED_TOOLS)

        monkeypatch.setattr(fanout_gate, "session_tools_for_children", impl)


@pytest.fixture
def wp_manager() -> Iterator[WorkerProcessManager]:
    mgr = WorkerProcessManager(WorkerProcessConfig(sweep_interval_s=None))
    try:
        yield mgr
    finally:
        mgr.close()
