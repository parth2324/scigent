"""Autonomy-mode seams (throttling plan §C): the kernel's per-turn overlay, the delegation refusal at
mode 0 (every spawn entry point, any depth), the fan-out dispatch overlay and the desktop core."""

from __future__ import annotations

import inspect
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.runtime import autonomy


@pytest.fixture
def mode_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> autonomy.ModeStore:
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "home"))
    st = autonomy.ModeStore(tmp_path / "settings" / autonomy.STORE_FILE)
    autonomy.install_store(st)
    yield st
    autonomy.install_store(None)


@pytest.fixture
def lineage(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """child -> parent map served as the state-DB delegation chain."""
    parents: dict[str, str] = {}

    def ancestors(session_id: str) -> Iterable[str]:
        yield session_id
        cur = session_id
        while cur in parents:
            cur = parents[cur]
            yield cur

    monkeypatch.setattr(autonomy, "state_db_ancestors", ancestors)
    return parents


# -- kernel: one provider-neutral per-turn overlay -------------------------------------------------------


def _agent_stub(**over: Any) -> SimpleNamespace:
    msgs = [{"role": "user", "content": "first", "turn_id": 1}, {"role": "user", "content": "do X", "turn_id": 2}]
    base: dict[str, Any] = dict(
        session_id="host",
        _turn_memory_context="",
        _turn_autonomy_context="",
        _turn_resolved_attachment_blocks=None,
        _messages=msgs,
        _wire_messages=[{"role": m["role"], "content": m["content"]} for m in msgs],
        _turn_ask_idx=1,
        _turn_ask_turn_id=2,
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_kernel_overlays_the_mode_unit_on_the_user_ask_only() -> None:
    from scigent.kernel.agent import ScigentAgent

    unit = autonomy.mode_text(1)
    stub = _agent_stub(_turn_memory_context="<memory-context>m</memory-context>", _turn_autonomy_context=unit)
    comp = ScigentAgent._compose_api_messages(stub)
    assert comp.target_index == 1
    assert comp.injected_text_overlays == ("memory-context", "autonomy-mode")
    assert comp.messages[1]["content"] == f"<memory-context>m</memory-context>\n\n{unit}\n\ndo X"
    assert comp.messages[0] == stub._wire_messages[0]
    assert stub._wire_messages[1]["content"] == "do X"  # wire-only: the persisted list stays clean


def test_kernel_unconfigured_turn_is_unchanged() -> None:
    from scigent.kernel.agent import ScigentAgent

    stub = _agent_stub()
    comp = ScigentAgent._compose_api_messages(stub)
    assert comp.messages is stub._wire_messages and comp.injected_text_overlays == ()


def test_kernel_overlay_inherits_down_the_state_db_delegation_chain(mode_store: autonomy.ModeStore) -> None:
    from scigent.kernel.agent import ScigentAgent

    seen: list[tuple[str, dict]] = []

    class DB:
        def session_ancestors(self, session_id: str, **kw: Any) -> Iterable[str]:
            seen.append((session_id, kw))
            return iter([session_id, "mid", "root"])

    stub = SimpleNamespace(session_id="leaf", state_db=DB())
    assert ScigentAgent._autonomy_turn_overlay(stub) == ""  # nothing configured: no DB walk either
    assert seen == []
    mode_store.set_session("root", 2)
    assert ScigentAgent._autonomy_turn_overlay(stub) == autonomy.mode_text(2)
    assert seen == [("leaf", {"max_depth": autonomy.MAX_CHAIN_HOPS, "spawn_kind": "delegate"})]


def test_kernel_overlay_never_breaks_a_turn(mode_store: autonomy.ModeStore, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.kernel.agent import ScigentAgent

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("store exploded")

    monkeypatch.setattr(autonomy, "turn_overlay", boom)
    assert ScigentAgent._autonomy_turn_overlay(SimpleNamespace(session_id="s", state_db=None)) == ""


def test_kernel_reads_the_mode_once_per_turn_and_resets_it() -> None:
    from scigent.kernel import agent

    src = inspect.getsource(agent.ScigentAgent)
    assert src.count("self._turn_autonomy_context = self._autonomy_turn_overlay()") == 1
    assert src.count('self._turn_autonomy_context = ""') == 2  # __init__ + the per-turn reset
    run = inspect.getsource(agent.ScigentAgent._run_conversation_inner)
    assert run.index("self._turn_memory_context = prefetch(") < run.index("self._autonomy_turn_overlay()")
    assert run.index("self._autonomy_turn_overlay()") < run.index("self._turn_ask_idx = len(self._messages) - 1")


# -- delegation: mode 0 allows no children at all, at any depth -------------------------------------------


@pytest.fixture
def parent_ctx() -> Iterable[None]:
    from scigent.delegation import spawn

    spawn.set_parent_context(parent_session_id="leaf", parent_tools=[])
    yield
    spawn.clear_parent_context()


def _spawn_calls() -> dict[str, Any]:
    from scigent.tools import delegation as delegation_tools

    return {
        "delegate_task": lambda: delegation_tools.delegate_task(task_brief="do it", background=False),
        "delegate_parallel": lambda: delegation_tools.delegate_parallel(briefs=[{"task": "a"}]),
        "resume_delegation": lambda: delegation_tools.resume_delegation(child_session_id="some-child"),
    }


@pytest.mark.parametrize("entry", ["delegate_task", "delegate_parallel", "resume_delegation"])
def test_every_spawn_entry_point_refuses_at_inherited_mode_0(
    entry: str, mode_store: autonomy.ModeStore, lineage: dict[str, str], parent_ctx: None
) -> None:
    lineage.update({"leaf": "mid", "mid": "root"})  # the caller is a grandchild of the mode-0 root
    mode_store.set_session("root", 0)
    out = _spawn_calls()[entry]()
    assert out["ok"] is False and out["error"] == "autonomy_mode_forbids_delegation"
    assert out["hint"] == autonomy.unit_section("spawn-refused")


def test_spawn_refusal_helper_allows_other_modes(mode_store: autonomy.ModeStore, lineage: dict[str, str]) -> None:
    from scigent.delegation import spawn

    lineage["leaf"] = "root"
    assert spawn._autonomy_refusal({"parent_session_id": "leaf"}) is None  # unconfigured
    for mode in (1, 2, 3):
        mode_store.set_session("root", mode)
        assert spawn._autonomy_refusal({"parent_session_id": "leaf"}) is None
    mode_store.set_session("root", 0)
    assert spawn._autonomy_refusal({"parent_session_id": "leaf"})["autonomy_mode"] == 0


def test_spawn_entry_points_check_the_mode_right_after_the_parent_context() -> None:
    from scigent.delegation import spawn

    for fn in (spawn.delegate, spawn.delegate_batch, spawn.resume_delegation):
        src = inspect.getsource(inspect.unwrap(fn))
        assert src.count("_autonomy_refusal(parent_ctx)") == 1, fn.__name__
        assert src.index("resolve_parent_context()") < src.index("_autonomy_refusal(parent_ctx)")


# -- fan-out / in-host Agent dispatch: the child brief carries the inherited unit --------------------------


async def test_fanout_dispatch_prefixes_the_childs_effective_mode(
    mode_store: autonomy.ModeStore, lineage: dict[str, str]
) -> None:
    from fanout_gate.gate_support import child_sid, make_rig, pre

    async def dispatch(rig: Any, brief: str, tid: str) -> str:
        out = await rig.gate.pre_tool_use(
            pre("Agent", {"prompt": f"BRIEF:{brief}", "description": "m", "subagent_type": "x"}, tid=tid), tid, None
        )
        return out["hookSpecificOutput"]["updatedInput"]["prompt"]

    rig = make_rig()
    assert await dispatch(rig, "b0", "P0") == "FULL BRIEF for b0"  # unconfigured: byte-identical
    lineage[child_sid("b1")] = "host"
    mode_store.set_session("host", 2)
    assert await dispatch(rig, "b1", "P1") == f"{autonomy.mode_text(2)}\n\nFULL BRIEF for b1"


# -- desktop core: persisted, effective, no host call -------------------------------------------------------


def test_real_core_persists_the_mode_outside_home_and_reads_the_effective_one(mode_store: autonomy.ModeStore) -> None:
    from scigent.platforms.qt import contracts as c
    from scigent.platforms.qt.core.real_core import RealCore

    core = RealCore()  # never started: no host call
    assert core.get_throttle_mode("sess_a") is c.DEFAULT_THROTTLE_MODE
    assert core.set_throttle_mode("sess_a", 0) is c.ThrottleMode.STEP_BY_STEP
    assert mode_store.explicit("sess_a") == 0
    assert RealCore().get_throttle_mode("sess_a") is c.ThrottleMode.STEP_BY_STEP  # survives a relaunch
    assert core.set_throttle_mode("sess_a", c.ThrottleMode.AUTONOMOUS) is c.ThrottleMode.AUTONOMOUS
    assert mode_store.explicit("sess_a") == 3  # stored explicitly: mode 3 text then rides every turn
    for bad in (4, -1, "2", None):
        with pytest.raises(c.CoreError):
            core.set_throttle_mode("sess_a", bad)  # type: ignore[arg-type]
    # a listed child inherits (and cannot widen past) its host's mode
    core._child_parent["child_1"] = "sess_a"
    core.set_throttle_mode("sess_a", c.ThrottleMode.PLAN_FIRST)
    assert core.get_throttle_mode("child_1") is c.ThrottleMode.PLAN_FIRST
    assert core.set_throttle_mode("child_1", 3) is c.ThrottleMode.PLAN_FIRST


def test_real_core_store_failure_is_a_core_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.platforms.qt import contracts as c
    from scigent.platforms.qt.core.real_core import RealCore

    home = tmp_path / "home"
    autonomy.install_store(autonomy.ModeStore(home / autonomy.STORE_FILE, scigent_home=home))  # refused
    try:
        with pytest.raises(c.CoreError, match="autonomy mode"):
            RealCore().set_throttle_mode("sess_a", 1)
    finally:
        autonomy.install_store(None)
