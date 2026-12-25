"""DV3: the PreToolUse fence (never raises, denies within 25 s), after_external_op and the slot."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable

import pytest

from scigent.code_dev.buffer.types import FlushOutcome
from scigent.code_dev.devd import ledger as L
from scigent.code_dev.devd.ledger import Barrier, Ledger
from scigent.code_dev.interfaces import (
    BARRIER_TIMEOUT_HOOK_S,
    PRE_TOOL_USE_HOOK_TIMEOUT_S,
    BarrierPort,
)


class ManualDispatch:
    def __init__(self) -> None:
        self.jobs: list[Callable[[], None]] = []

    def __call__(self, fn: Callable[[], None]) -> None:
        self.jobs.append(fn)

    def run_all(self) -> None:
        while self.jobs:
            self.jobs.pop(0)()


def _ok(path: str, fn: object) -> FlushOutcome:
    return FlushOutcome(path, "ok", 1)


def _failed(path: str, fn: object) -> FlushOutcome:
    return FlushOutcome(path, "failed", 1, error="PermissionError: locked")


def _hook(tool: str, **ti: object) -> dict[str, object]:
    return {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": tool, "tool_input": ti}


@pytest.fixture(autouse=True)
def _clean_slot():
    L.reset()
    yield
    L.reset()


def test_budget_stays_below_hook_timeout() -> None:
    assert BARRIER_TIMEOUT_HOOK_S == 25.0
    assert BARRIER_TIMEOUT_HOOK_S <= PRE_TOOL_USE_HOOK_TIMEOUT_S - 5.0
    assert Barrier(Ledger(_ok, dispatch=ManualDispatch())).hook_timeout_s == BARRIER_TIMEOUT_HOOK_S


def test_barrier_satisfies_port() -> None:
    assert isinstance(Barrier(Ledger(_ok, dispatch=ManualDispatch())), BarrierPort)


async def test_idle_returns_quickly() -> None:
    b = Barrier(Ledger(_ok, dispatch=ManualDispatch()))
    t0 = time.perf_counter()
    for _ in range(100):
        assert await b.pre_tool_use_fence(_hook("Read", file_path="/x")) is None
    assert time.perf_counter() - t0 < 0.1


async def test_unfenced_and_code_dev_tools_pass_while_outstanding(tmp_path) -> None:
    d = ManualDispatch()
    led = Ledger(_ok, dispatch=d)
    led.enqueue(str(tmp_path / "a"), lambda: b"x")
    b = Barrier(led, hook_timeout_s=0.1)
    assert await b.pre_tool_use_fence(_hook("WebSearch", query="q")) is None
    assert await b.pre_tool_use_fence(_hook("mcp__scigent_tools__code_edit")) is None
    assert await b.pre_tool_use_fence(_hook("mcp__scigent_tools__bash", command="ls")) is None
    assert led.outstanding() == 1


async def test_waits_then_allows(tmp_path) -> None:
    d = ManualDispatch()
    led = Ledger(_ok, dispatch=d)
    led.enqueue(str(tmp_path / "a"), lambda: b"x")
    b = Barrier(led, hook_timeout_s=5)
    task = asyncio.create_task(b.pre_tool_use_fence(_hook("Read", file_path=str(tmp_path / "a"))))
    await asyncio.sleep(0.02)
    assert not task.done()
    d.run_all()
    assert await asyncio.wait_for(task, 2) is None


async def test_denies_with_pinned_text_within_budget(tmp_path) -> None:
    led = Ledger(_ok, dispatch=ManualDispatch())  # the flush never runs
    p = str(tmp_path / "stuck.py")
    led.enqueue(p, lambda: b"x")
    budget = 0.2
    b = Barrier(led, hook_timeout_s=budget)
    t0 = time.perf_counter()
    res = await b.pre_tool_use_fence(_hook("Bash", command="pytest"))
    elapsed = time.perf_counter() - t0
    assert elapsed < budget + 0.5
    out = res["hookSpecificOutput"]  # type: ignore[index]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"] == (
        f"error: barrier_timeout \u2014 waited 0.2 s for 1 pending flush ({p}); no command was run. "
        "Retry, or check the writer status."
    )


async def test_overrunning_fence_still_denies_within_budget(tmp_path, monkeypatch) -> None:
    led = Ledger(_ok, dispatch=ManualDispatch())
    led.enqueue(str(tmp_path / "a"), lambda: b"x")

    async def hang(target: int, timeout_s: float, **kw: object) -> object:
        await asyncio.sleep(3600)  # ignores its own timeout

    monkeypatch.setattr(led, "wait_resolved", hang)
    b = Barrier(led, hook_timeout_s=0.1)
    t0 = time.perf_counter()
    res = await b.pre_tool_use_fence(_hook("Write", file_path="/x"))
    assert time.perf_counter() - t0 < 0.1 + 0.5 + 0.3
    assert res is not None and "barrier_timeout" in res["hookSpecificOutput"]["permissionDecisionReason"]


async def test_failed_flush_denies_without_allow_stale_hint(tmp_path) -> None:
    d = ManualDispatch()
    led = Ledger(_failed, dispatch=d)
    led.enqueue(str(tmp_path / "a.py"), lambda: b"x")
    d.run_all()
    b = Barrier(led, hook_timeout_s=2)
    task = asyncio.create_task(b.pre_tool_use_fence(_hook("Edit", file_path=str(tmp_path / "a.py"))))
    await asyncio.sleep(0.02)
    d.run_all()  # the fence's retry fails again
    res = await asyncio.wait_for(task, 2)
    reason = res["hookSpecificOutput"]["permissionDecisionReason"]  # type: ignore[index]
    assert reason.startswith("error: flush_failed \u2014 buffered edits to ")
    assert "the Edit call was not run" in reason and "allow_stale" not in reason


async def test_never_raises_on_internal_error(tmp_path, monkeypatch) -> None:
    led = Ledger(_ok, dispatch=ManualDispatch())
    b = Barrier(led)

    def broken() -> bool:
        raise RuntimeError("bug")

    monkeypatch.setattr(led, "idle", broken)
    assert await b.pre_tool_use_fence(_hook("Read", file_path="/x")) is None
    for junk in (None, 42, "Read", {"tool_name": None}, {}):
        assert await b.pre_tool_use_fence(junk) is None  # type: ignore[arg-type]


async def test_degraded_fence_is_a_noop(tmp_path) -> None:
    led = Ledger(_ok, dispatch=ManualDispatch())
    led.enqueue(str(tmp_path / "a"), lambda: b"x")
    b = Barrier(led, hook_timeout_s=5)
    b.degraded = True
    t0 = time.perf_counter()
    assert await b.pre_tool_use_fence(_hook("Bash", command="ls")) is None
    assert time.perf_counter() - t0 < 0.1


async def test_module_delegates_without_install_are_noops() -> None:
    assert L.get_barrier() is None
    out = await L.fence("bash", timeout_s=1)
    assert out.ok and out.waited_ms == 0
    assert await L.pre_tool_use_fence(_hook("Bash")) is None
    L.after_external_op(None)
    L.post_tool_use_reconcile(_hook("Write", file_path="/x"))
    with L.pause_flush("/x"):
        pass


async def test_module_delegates_use_installed_barrier(tmp_path) -> None:
    d = ManualDispatch()
    led = Ledger(_ok, dispatch=d)
    scopes: list[str | None] = []
    b = Barrier(led, reconcile=scopes.append, hook_timeout_s=0.1)
    assert L.install(b) is None and L.get_barrier() is b
    led.enqueue(str(tmp_path / "a"), lambda: b"x")
    res = await L.pre_tool_use_fence(_hook("Grep", pattern="x"))
    assert res is not None
    d.run_all()
    assert await L.pre_tool_use_fence(_hook("Grep", pattern="x")) is None
    L.after_external_op(None)
    assert scopes == [None]


def test_after_external_op_and_post_tool_use_scopes() -> None:
    scopes: list[str | None] = []
    b = Barrier(Ledger(_ok, dispatch=ManualDispatch()), reconcile=scopes.append)
    b.post_tool_use_reconcile(_hook("Write", file_path="/r/a.py"))
    b.post_tool_use_reconcile(_hook("NotebookEdit", notebook_path="/r/n.ipynb"))
    b.post_tool_use_reconcile(_hook("Bash", command="make"))
    b.post_tool_use_reconcile(_hook("Read", file_path="/r/a.py"))  # read-only: no reconcile
    b.post_tool_use_reconcile(None)  # type: ignore[arg-type]
    assert scopes == ["/r/a.py", "/r/n.ipynb", None]

    def boom(scope: str | None) -> None:
        raise RuntimeError("reconcile bug")

    Barrier(Ledger(_ok, dispatch=ManualDispatch()), reconcile=boom).after_external_op("/r")  # never raises


def test_default_reconcile_and_pause_without_buffer_registry() -> None:
    from scigent.code_dev.buffer.types import set_registry

    prev = set_registry(None)
    try:
        b = Barrier(Ledger(_ok, dispatch=ManualDispatch()))
        b.after_external_op(None)
        with b.pause_flush("/r"):
            pass
    finally:
        set_registry(prev)


def test_pause_flush_delegates_and_survives_errors() -> None:
    entered: list[str] = []

    @contextlib.contextmanager
    def pause(scope: str):
        entered.append(scope)
        yield

    b = Barrier(Ledger(_ok, dispatch=ManualDispatch()), pause=pause)
    with b.pause_flush("/r/a"):
        pass
    assert entered == ["/r/a"]

    def broken(scope: str):
        raise RuntimeError("no")

    with Barrier(Ledger(_ok, dispatch=ManualDispatch()), pause=broken).pause_flush("/r"):
        pass
