"""I5 integration: the fan-out gate's ``delegate_*`` rule, the ``bash_shell`` cost kind and the devd
pressure listener, the ``workspace_*`` / ``step_*`` config fields, and the broker categories of the
workspace and code-graph tools. Fakes only: no CLI, no model."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.code_dev import interfaces as cdi
from scigent.delegation import fanout_gate as fg
from scigent.workspace import interfaces as wsi

GB = 1024.0


# --------------------------------------------------------------------------------------------
# FanoutGate: delegate_* -> may_delegate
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
    from scigent.delegation import depth as wsdepth

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(wsdepth, "may_delegate", boom)
    assert _gate()._delegation_reason(_entry(), "delegate_task") is None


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
    mgr.add_daemon_pressure_listener(lambda: shed.append(1))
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
# config: workspace_* / step_* fields
# --------------------------------------------------------------------------------------------


def test_config_defaults_defer_to_their_owners() -> None:
    from scigent.config import ScigentConfig
    from scigent.workspace.daemons.settings import DaemonSettings
    from scigent.workspace.step_mode import STEP_LIMITS, step_limits

    cfg = ScigentConfig()
    assert DaemonSettings.from_config(cfg) == DaemonSettings()
    assert step_limits(0, cfg) == STEP_LIMITS
    assert cfg.workspace_ram_policy is None


def test_config_values_reach_devd_and_step_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig
    from scigent.workspace.daemons.settings import DaemonSettings
    from scigent.workspace.step_mode import step_limits

    monkeypatch.setenv("SCIGENT_WORKSPACE_TICK_S", "0.5")
    monkeypatch.setenv("SCIGENT_WORKSPACE_FLUSH_FSYNC", "1")
    monkeypatch.setenv("SCIGENT_WORKSPACE_BASH_MAX", "2")
    monkeypatch.setenv("SCIGENT_STEP_FILES", "5")
    cfg = ScigentConfig(fanout_policy="none")
    s = DaemonSettings.from_config(cfg)
    assert s.tick_s == 0.5 and s.flush_fsync is True and s.max_overrides == {"bash": 2}
    assert s.ram_policy == "NO_FANOUT" and cfg.workspace_ram_policy == "NO_FANOUT"
    assert step_limits(0, cfg).files == 5


@pytest.mark.parametrize(
    "kw",
    [
        {"workspace_io_max_workers": 0},
        {"workspace_tick_s": 0.0},
        {"workspace_shutdown_drain_s": -1.0},
        {"workspace_writer_max": -1},
        {"step_files": 0},
        {"step_bash_pool": 0},
    ],
)
def test_config_rejects_bad_workspace_knobs(kw: dict[str, Any]) -> None:
    from scigent.config import ScigentConfig

    with pytest.raises(ValueError):
        ScigentConfig(**kw)


def test_config_rejects_malformed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig

    monkeypatch.setenv("SCIGENT_WORKSPACE_TICK_S", "fast")
    with pytest.raises(ValueError):
        ScigentConfig()


# --------------------------------------------------------------------------------------------
# permissions/policy: broker categories of the workspace and code-graph tools
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(wsi.READ_TOOLS | cdi.GRAPH_READ_TOOLS))
def test_workspace_reads_allowed_in_every_mode(name: str) -> None:
    from scigent.permissions import policy

    tool = policy.MCP_PREFIX + name
    assert policy.classify(tool) == "workspace_read"
    assert [policy.mode_verdict(tool, {}, m) for m in (None, 0, 1, 2, 3)] == ["allow"] * 5


@pytest.mark.parametrize("name", sorted(wsi.WRITE_TOOLS | {cdi.CODE_REFACTOR}))
def test_code_writes_are_pre_approved_inside_the_active_dir(name: str) -> None:
    from scigent.permissions import policy

    tool = policy.MCP_PREFIX + name
    assert policy.classify(tool) == "code_write"
    assert [policy.mode_verdict(tool, {}, m) for m in (0, 1, 2, 3)] == ["allow"] * 4


def test_outside_categories_always_ask() -> None:
    from scigent.permissions import policy

    assert [policy.verdict_for("access_outside", m) for m in (0, 1, 2, 3)] == ["ask"] * 4


@pytest.mark.parametrize("name", sorted(wsi.SHELL_TOOLS))
def test_workspace_bash_is_shell_unless_read_only(name: str) -> None:
    from scigent.permissions import policy

    bash = policy.MCP_PREFIX + name
    assert policy.classify(bash, {"command": "rm -rf build"}) == "shell"
    assert policy.classify(bash, {"command": "git status"}) == "read"
    assert policy.classify(bash, {}) == "shell"
    assert policy.mode_verdict(bash, {"command": "make"}, 0) == "ask"
    assert policy.mode_verdict(bash, {"command": "ls"}, 0) == "allow"
