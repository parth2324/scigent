"""Child paths are judged where the CLI will resolve them: against the hook's ``cwd``.

The child's ``ToolGate`` resolves a relative path against its own artifact dir, but B (and a Q-11
host) runs the tool in the CLI's cwd, which the PreToolUse input reports. Both gate layers must see
the same absolute path the tool will touch.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from fanout_gate.gate_support import Ctx, decision, dispatch_and_start, make_rig, pre

from scigent.kernel.fs_policy import WritePolicy
from scigent.kernel.gates import GateDecision, ToolGate


def _hook(tool: str, tool_input: dict[str, Any], *, cwd: str, tid: str) -> dict[str, Any]:
    inp = pre(tool, tool_input, agent_id="A0", tid=tid)
    inp["cwd"] = cwd
    return inp


class _Recorder:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str, dict[str, Any]]] = []

    def cheap_decide(self, tool: str, args: dict[str, Any]) -> GateDecision:
        self.seen.append(("cheap", tool, args))
        return GateDecision(True)

    def decide(self, tool: str, args: dict[str, Any], **_k: Any) -> GateDecision:
        self.seen.append(("full", tool, args))
        return GateDecision(True)

    def new_skill_batch(self) -> None:
        return None


async def test_relative_paths_reach_both_layers_resolved_against_the_hook_cwd(tmp_path: Path) -> None:
    probe = _Recorder()
    rig = make_rig(("b0",), tool_gates={"b0": probe}, builtins=frozenset({"Write", "Read", "Glob"}))
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")
    cwd = str(tmp_path.resolve())

    assert await rig.gate.pre_tool_use(_hook("Write", {"file_path": "out/a.txt"}, cwd=cwd, tid="T0"), "T0", None) == {}
    assert isinstance(
        await rig.gate.can_use_tool("Write", {"file_path": "out/a.txt"}, Ctx("T0", "A0")), PermissionResultAllow
    )
    assert await rig.gate.pre_tool_use(_hook("Glob", {"pattern": "*.py"}, cwd=cwd, tid="T1"), "T1", None) == {}

    want = os.path.join(cwd, "out/a.txt")
    assert [(layer, args.get("file_path")) for layer, tool, args in probe.seen if tool == "Write"] == [
        ("cheap", want),
        ("full", want),
    ]
    assert [args.get("path") for _l, tool, args in probe.seen if tool == "Glob"] == [cwd]


async def test_a_write_the_artifact_dir_would_allow_is_denied_in_the_real_cwd(tmp_path: Path) -> None:
    artifacts = (tmp_path / "artifacts").resolve()
    artifacts.mkdir()
    cli_cwd = (tmp_path / "host_cwd").resolve()
    cli_cwd.mkdir()
    gate = ToolGate(consequential=set(), write_policy=WritePolicy(roots=(artifacts,), cwd=artifacts))
    rig = make_rig(("b0",), tool_gates={"b0": gate})
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")

    out = await rig.gate.pre_tool_use(_hook("Write", {"file_path": "notes.md"}, cwd=str(cli_cwd), tid="T0"), "T0", None)
    assert decision(out) == "deny"
    assert isinstance(
        await rig.gate.can_use_tool("Write", {"file_path": "notes.md"}, Ctx("T0", "A0")), PermissionResultDeny
    )

    inside = await rig.gate.pre_tool_use(
        _hook("Write", {"file_path": "notes.md"}, cwd=str(artifacts), tid="T1"), "T1", None
    )
    assert inside == {}
