"""I5 integration: the flush fence on the host and fan-out PreToolUse paths, the fan-out gate's
``delegate_*`` rule, the code-dev ``bash`` FUSE scope, the ``bash_shell`` cost kind and the devd
pressure listener, the ``devd_*`` / ``code_dev_step_*`` config fields, and the broker categories of
the code-dev tools. Fakes only: no CLI, no model."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.code_dev import interfaces as cdi
from scigent.code_dev.buffer.types import FlushOutcome
from scigent.code_dev.devd import ledger as L
from scigent.code_dev.devd.ledger import Barrier, Ledger
from scigent.delegation import fanout_gate as fg
from scigent.model.providers import worker_process as wp

GB = 1024.0


def _hook(tool: str, tid: str = "t1", **ti: object) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "s1",
        "tool_name": tool,
        "tool_use_id": tid,
        "tool_input": ti,
    }


def _failed(path: str, _fn: object) -> FlushOutcome:
    return FlushOutcome(path, "failed", 1, error="PermissionError: locked")


class _Manual:
    def __init__(self) -> None:
        self.jobs: list[Any] = []

    def __call__(self, fn: Any) -> None:
        self.jobs.append(fn)

    def run_all(self) -> None:
        while self.jobs:
            self.jobs.pop(0)()


@pytest.fixture(autouse=True)
def _clean_barrier():
    L.reset()
    yield
    L.reset()


@pytest.fixture
def failing_barrier(tmp_path: Path):
    """A barrier whose only file keeps failing to flush (sticky failure; the fence's retry fails too)."""
    led = Ledger(_failed)
    led.enqueue(str(tmp_path / "a.py"), lambda: b"x")
    deadline = time.monotonic() + 5
    while not led.idle() and time.monotonic() < deadline:
        time.sleep(0.01)
    b = Barrier(led, hook_timeout_s=5.0)
    L.install(b)
    yield b
    led.close()


# --------------------------------------------------------------------------------------------
# fanout_gate.flush_fence / flush_reconcile
# --------------------------------------------------------------------------------------------


def test_hook_timeouts_agree() -> None:
    assert fg.PRE_TOOL_USE_HOOK_TIMEOUT_S == cdi.PRE_TOOL_USE_HOOK_TIMEOUT_S
    assert cdi.BARRIER_TIMEOUT_HOOK_S + fg._HOOK_MARGIN_S < fg.PRE_TOOL_USE_HOOK_TIMEOUT_S


async def test_fence_free_when_code_dev_never_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, fg._LEDGER_MODULE)
    assert await fg.flush_fence(_hook("Read", file_path="/x")) is None
    await fg.flush_reconcile(_hook("Write", file_path="/x"))  # no-op, no raise


async def test_fence_no_barrier_installed() -> None:
    assert await fg.flush_fence(_hook("Read", file_path="/x")) is None


async def test_fence_denies_builtin_on_failed_flush_but_not_code_dev_tools(
    tmp_path: Path, failing_barrier: Barrier
) -> None:
    out = await fg.flush_fence(_hook("Read", file_path=str(tmp_path / "a.py")))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "flush_failed" in reason and "Read call was not run" in reason
    assert await fg.flush_fence(_hook("mcp__scigent_tools__code_read", path="a.py")) is None
    assert await fg.flush_fence(_hook("WebSearch", query="q")) is None


async def test_fence_fails_open_on_internal_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failing_barrier: Barrier
) -> None:

    async def boom(_hi: Any) -> Any:
        raise RuntimeError("ledger bug")

    monkeypatch.setattr(L, "pre_tool_use_fence", boom)
    assert await fg.flush_fence(_hook("Read", file_path="/x")) is None


async def test_reconcile_only_after_mutating_builtins(tmp_path: Path) -> None:
    scopes: list[str | None] = []
    b = Barrier(Ledger(_failed, dispatch=_Manual()), reconcile=scopes.append)
    L.install(b)
    await fg.flush_reconcile(_hook("Read", file_path="/r"))
    await fg.flush_reconcile(_hook("Write", file_path="/w"))
    await fg.flush_reconcile(_hook("Bash", command="make"))
    assert scopes == ["/w", None]


# --------------------------------------------------------------------------------------------
# FanoutGate: fence first, then a clipped decision budget; delegate_* -> may_delegate
# --------------------------------------------------------------------------------------------


def _gate(**kw: Any) -> fg.FanoutGate:
    return fg.FanoutGate(
        bridge=SimpleNamespace(),
        briefs=SimpleNamespace(),
        child_entry=lambda _sid: None,
        main_thread_policy="host",
        host_only_tools=frozenset(),
        max_depth=3,
        nested_admission=lambda: None,
        **kw,
    )


async def test_gate_denies_fenced_call_and_records_the_verdict(tmp_path: Path, failing_barrier: Barrier) -> None:
    gate = _gate()
    out = await gate.pre_tool_use(_hook("Read", tid="t9", file_path=str(tmp_path / "a.py")), "t9", None)
    assert "flush_failed" in out["hookSpecificOutput"]["permissionDecisionReason"]
    ctx = SimpleNamespace(tool_use_id="t9", agent_id=None)
    denied = await gate.can_use_tool("Read", {}, ctx)
    assert "flush_failed" in denied.message


async def test_gate_without_outstanding_flushes_is_unchanged() -> None:
    gate = _gate()
    assert await gate.pre_tool_use(_hook("Read", tid="t2", file_path="/x"), "t2", None) == {}


async def test_gate_decision_budget_shrinks_after_a_slow_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_fence(_hi: Any) -> None:
        await asyncio.sleep(0.05)

    monkeypatch.setattr(fg, "flush_fence", slow_fence)
    monkeypatch.setattr(fg, "PRE_TOOL_USE_HOOK_TIMEOUT_S", 0.1)
    monkeypatch.setattr(fg, "_HOOK_MARGIN_S", 0.05)
    monkeypatch.setattr(fg, "_MIN_DECIDE_S", 0.05)
    gate = _gate(decide_budget_s=10.0)

    async def slow_decide(*_a: Any) -> dict[str, Any]:
        await asyncio.sleep(5)
        return {}

    monkeypatch.setattr(gate, "_pre_tool_use", slow_decide)
    t0 = time.perf_counter()
    out = await gate.pre_tool_use(_hook("Read", tid="t3"), "t3", None)
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == fg.DENY_GATE_ERROR
    assert time.perf_counter() - t0 < 2.0


@pytest.fixture
def modes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from scigent.runtime import autonomy

    store = autonomy.ModeStore(tmp_path / "settings" / "autonomy.json", scigent_home=tmp_path / "home")
    autonomy.install_store(store)
    monkeypatch.setattr(autonomy, "state_db_ancestors", lambda sid: [sid])
    yield store
    autonomy.install_store(None)


def _entry(depth: int = 1) -> fg.ChildGateEntry:
    return fg.ChildGateEntry(
        child_session_id="c1",
        brief_id="b1",
        tool_gate=None,
        allowed_builtin_tools=frozenset(),
        allowed_mcp_tools=frozenset({"delegate_task"}),
        dispatch=None,  # type: ignore[arg-type]
        depth=depth,
    )


def test_delegate_mode_0_child_refused_with_the_autonomy_wording(modes: Any) -> None:
    from scigent.runtime import autonomy

    modes.set_session("c1", 0)
    assert _gate()._delegation_reason(_entry(), "delegate_task") == autonomy.unit_section("spawn-refused")


def test_delegate_unconfigured_or_permissive_mode_admitted(modes: Any) -> None:
    assert _gate()._delegation_reason(_entry(), "delegate_task") is None
    modes.set_session("c1", 3)
    assert _gate()._delegation_reason(_entry(depth=2), "delegate_task") is None
    assert _gate()._delegation_reason(_entry(depth=3), "delegate_task") == fg.DENY_DEPTH_LIMIT


def test_delegate_policy_failure_admits(monkeypatch: pytest.MonkeyPatch, modes: Any) -> None:
    from scigent.code_dev.workspace import depth as wsdepth

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(wsdepth, "may_delegate", boom)
    assert _gate()._delegation_reason(_entry(), "delegate_task") is None


# --------------------------------------------------------------------------------------------
# worker_process: fence on the host (non-Q-11) path; reconcile after a mutating builtin
# --------------------------------------------------------------------------------------------


@pytest.fixture
def live() -> Any:
    lt = wp.LoopThread("i5-unit")
    session = wp.LiveSession(
        "k",
        SimpleNamespace(model=None, resume=None, session_id=None, hooks=None),
        "fp",
        lt,
        wp.WorkerProcessConfig(tool_id_wait_s=0.05),
    )
    yield session
    lt.stop()


def _bind(live: Any, tid: str, **hooks: Any) -> Any:
    binding = wp.TurnBinding(hooks=dict(hooks))
    live._install(binding)
    live._tool_gen[tid] = binding.gen
    return binding


def test_host_path_fence_denies_before_the_turn_hook(live: Any, tmp_path: Path, failing_barrier: Barrier) -> None:
    called: list[str] = []

    async def turn_hook(hi: Any, tid: Any, ctx: Any) -> dict[str, Any]:
        called.append(tid)
        return {}

    _bind(live, "t1", PreToolUse=turn_hook)
    out = live.lt.call(live._hook_pre_tool_use(_hook("Read", file_path=str(tmp_path / "a.py")), "t1", None), 5)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "flush_failed" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert called == []


def test_builtin_read_after_code_dev_edit_sees_new_bytes(live: Any, tmp_path: Path) -> None:
    """Acceptance (plan I5): a non-code-dev builtin ``Read`` waits for the outstanding flush."""
    target = tmp_path / "mod.py"
    target.write_bytes(b"old\n")
    gate = threading.Event()

    def slow_flush(path: str, _fn: object) -> FlushOutcome:
        gate.wait(5)
        Path(path).write_bytes(b"new\n")
        return FlushOutcome(path, "ok", 2)

    led = Ledger(slow_flush)
    L.install(Barrier(led))
    led.enqueue(str(target), lambda: b"new\n")
    _bind(live, "t1")
    threading.Timer(0.2, gate.set).start()
    out = live.lt.call(live._hook_pre_tool_use(_hook("Read", file_path=str(target)), "t1", None), 10)
    assert out == {}
    assert target.read_bytes() == b"new\n"
    led.close()


def test_host_post_tool_use_reconciles_mutating_builtins(live: Any) -> None:
    scopes: list[str | None] = []
    L.install(Barrier(Ledger(_failed, dispatch=_Manual()), reconcile=scopes.append))
    _bind(live, "t1")
    live.lt.call(live._hook_post_tool_use(_hook("Edit", file_path="/p/x.py"), "t1", None), 5)
    assert scopes == ["/p/x.py"]


# --------------------------------------------------------------------------------------------
# kernel/gates: the code-dev bash is FUSE-scoped like Bash
# --------------------------------------------------------------------------------------------


def test_code_dev_bash_is_fuse_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.kernel import fuse_scope, gates

    assert gates._FUSE_SCOPED_TOOLS["bash"] == gates._FUSE_SCOPED_TOOLS["Bash"] == "command"
    seen: list[str] = []

    def deny(command: str) -> Any:
        seen.append(command)
        return SimpleNamespace(allow=False, reason="outside the FUSE scope")

    monkeypatch.setattr(fuse_scope, "evaluate_bash_scope", deny)
    gate = gates.ToolGate(consequential=set())
    decision = gate.cheap_decide("mcp__scigent_tools__bash", {"command": "cat /mnt/x"})
    assert not decision.allow and seen == ["cat /mnt/x"]


# --------------------------------------------------------------------------------------------
# runtime/capacity: bash_shell cost kind, devd pressure listener
# --------------------------------------------------------------------------------------------


class _Probe:
    def __init__(self, avail_gb: float = 8) -> None:
        self.avail = avail_gb * GB

    def __call__(self) -> Any:
        from scigent.runtime.capacity import SystemSample

        return SystemSample(total_mb=16 * GB, avail_mb=self.avail, cores_logical=8, platform="test")


@pytest.fixture
def cap_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from scigent.config import ScigentConfig

    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))
    return ScigentConfig(capacity_manager=True)


def test_bash_shell_weight_and_admission(cap_cfg: Any) -> None:
    from scigent.runtime.capacity import KIND_BASH_SHELL, CapacityManager

    mgr = CapacityManager(cap_cfg, probe=_Probe(), clock=lambda: 1000.0)
    assert mgr.weight_for(KIND_BASH_SHELL) == pytest.approx(mgr.cost.bash_shell * mgr.cost.peak)
    assert mgr.weight_for(KIND_BASH_SHELL) < mgr.ephemeral_weight_mb()
    permit = mgr.admit_bash_shell("shell-1")
    assert permit is not None and permit.kind == KIND_BASH_SHELL
    permit.release()
    mgr.semaphore.set_paused(True)  # red: no new shells, and admission never blocks
    assert mgr.admit_bash_shell("shell-2") is None


def test_bash_shell_weight_under_a_fanout_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from scigent.config import ScigentConfig
    from scigent.runtime.capacity import KIND_BASH_SHELL, CapacityManager

    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))
    mgr = CapacityManager(ScigentConfig(fanout_policy="high"), probe=_Probe(), clock=lambda: 1000.0)
    assert mgr.policy == "high"
    safety = mgr.costs.snapshot().safety
    assert mgr.weight_for(KIND_BASH_SHELL) == pytest.approx(mgr.cost.bash_shell * safety)


def test_devd_pressure_listener_sheds_on_red_only(cap_cfg: Any) -> None:
    from scigent.runtime.capacity import CapacityManager

    probe = _Probe()
    mgr = CapacityManager(cap_cfg, probe=probe, clock=lambda: 1000.0)
    shed: list[int] = []
    mgr.add_devd_pressure_listener(lambda: shed.append(1))
    mgr.sample_pressure()
    mgr.sample_pressure()
    assert shed == []  # green: nothing to shed
    probe.avail = 100  # red band
    mgr.sample_pressure()
    assert mgr.sample_pressure() == "red"
    assert shed == [1]
    probe.avail = 8 * GB  # back to green: no further shedding
    mgr.sample_pressure()
    assert mgr.sample_pressure() == "green"
    assert shed == [1]


# --------------------------------------------------------------------------------------------
# config: devd_* / code_dev_step_* fields
# --------------------------------------------------------------------------------------------


def test_config_defaults_defer_to_their_owners() -> None:
    from scigent.code_dev.devd.settings import DevdSettings
    from scigent.code_dev.workspace.step_policy import STEP_LIMITS, step_limits
    from scigent.config import ScigentConfig

    cfg = ScigentConfig()
    assert DevdSettings.from_config(cfg) == DevdSettings()
    assert step_limits(0, cfg) == STEP_LIMITS[0]
    assert cfg.devd_ram_policy is None


def test_config_values_reach_devd_and_step_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.code_dev.devd.settings import DevdSettings
    from scigent.code_dev.workspace.step_policy import step_limits
    from scigent.config import ScigentConfig

    monkeypatch.setenv("SCIGENT_DEVD_TICK_S", "0.5")
    monkeypatch.setenv("SCIGENT_DEVD_FLUSH_FSYNC", "1")
    monkeypatch.setenv("SCIGENT_DEVD_BASH_MAX", "2")
    monkeypatch.setenv("SCIGENT_CODE_DEV_STEP_FILES", "5")
    cfg = ScigentConfig(fanout_policy="none")
    s = DevdSettings.from_config(cfg)
    assert s.tick_s == 0.5 and s.flush_fsync is True and s.max_overrides == {"bash": 2}
    assert s.ram_policy == "NO_FANOUT" and cfg.devd_ram_policy == "NO_FANOUT"
    assert step_limits(0, cfg).files == 5


@pytest.mark.parametrize(
    "kw",
    [
        {"devd_io_max_workers": 0},
        {"devd_tick_s": 0.0},
        {"devd_shutdown_drain_s": -1.0},
        {"devd_writer_max": -1},
        {"code_dev_step_files": 0},
        {"code_dev_step_bash_pool": 0},
    ],
)
def test_config_rejects_bad_code_dev_knobs(kw: dict[str, Any]) -> None:
    from scigent.config import ScigentConfig

    with pytest.raises(ValueError):
        ScigentConfig(**kw)


def test_config_rejects_malformed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig

    monkeypatch.setenv("SCIGENT_DEVD_TICK_S", "fast")
    with pytest.raises(ValueError):
        ScigentConfig()


# --------------------------------------------------------------------------------------------
# permissions/policy: broker categories of the code-dev tools
# --------------------------------------------------------------------------------------------


def test_code_refactor_name_matches_its_implementation() -> None:
    from scigent.code_dev.graph.tools_edit import CODE_REFACTOR
    from scigent.permissions import policy

    assert policy._CODE_REFACTOR == CODE_REFACTOR


@pytest.mark.parametrize("name", sorted(cdi.READ_TOOLS | cdi.WORKSPACE_TOOLS))
def test_code_read_allowed_in_every_mode(name: str) -> None:
    from scigent.permissions import policy

    tool = policy.MCP_PREFIX + name
    assert policy.classify(tool) == "code_read"
    assert [policy.mode_verdict(tool, {}, m) for m in (None, 0, 1, 2, 3)] == ["allow"] * 5


@pytest.mark.parametrize("name", sorted(cdi.WRITE_TOOLS | {"code_refactor"}))
def test_code_writes_are_pre_approved_inside_the_active_dir(name: str) -> None:
    from scigent.permissions import policy

    tool = policy.MCP_PREFIX + name
    assert policy.classify(tool) == "code_write"
    assert [policy.mode_verdict(tool, {}, m) for m in (0, 1, 2, 3)] == ["allow"] * 4


def test_outside_categories_always_ask() -> None:
    from scigent.permissions import policy

    for cat in ("write_outside", "access_outside"):
        assert [policy.verdict_for(cat, m) for m in (0, 1, 2, 3)] == ["ask"] * 4


def test_code_dev_bash_is_shell_like_builtin_bash() -> None:
    from scigent.permissions import policy

    bash = policy.MCP_PREFIX + "bash"
    assert policy.classify(bash, {"command": "rm -rf build"}) == "shell"
    assert policy.classify(bash, {"command": "git status"}) == "read"
    assert policy.classify(bash, {}) == "shell"
    assert policy.mode_verdict(bash, {"command": "make"}, 0) == "ask"
    assert policy.mode_verdict(bash, {"command": "ls"}, 0) == "allow"
    for cmd in ("make", "ls"):
        assert policy.classify(bash, {"command": cmd}) == policy.classify("Bash", {"command": cmd})
