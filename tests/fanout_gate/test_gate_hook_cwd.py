"""Child paths are judged where the tool will touch them: the child's base dir, else the hook's ``cwd``.

B (and a Q-11 host) runs the tool in the CLI's cwd, which the PreToolUse input reports. A child with a
base dir gets its relative paths rewritten there; both gate layers see the same absolute path.
"""

from __future__ import annotations

import dataclasses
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


async def test_a_childs_paths_resolve_against_its_base_dir_not_the_hosts_cwd(tmp_path: Path) -> None:
    """A path-less search or a relative path of a delegated child resolves against its active dir (else
    its scratchpad) with a real reach: the host's cwd is outside it, the child's base is inside."""
    from scigent.permissions.access import AccessResolver
    from scigent.permissions.state import PermissionState

    host_cwd, artifacts, pad = (tmp_path / "host").resolve(), (tmp_path / "art").resolve(), (tmp_path / "pad").resolve()
    for p in (host_cwd, artifacts, pad):
        p.mkdir()
    res = AccessResolver(
        PermissionState.memory(),
        ancestors=lambda sid: ["host"] if sid == "child-b0" else [],
        active_dir_of=lambda sid: None,
        scratchpad_of=lambda sid: str(pad) if sid == "child-b0" else str(host_cwd),
    )
    gate = ToolGate(
        consequential=set(),
        write_policy=WritePolicy(roots=(artifacts,), cwd=artifacts),
        reach=lambda path, write: res.check("child-b0", path, write=write),
    )
    rig = make_rig(("b0",), tool_gates={"b0": gate}, builtins=frozenset({"Write", "Read", "Grep", "Glob"}))
    sid = "child-b0"
    unwired = rig.entries[sid]
    await dispatch_and_start(rig, "b0", call_id="P0", agent_id="A0")

    # Before: the host's cwd is judged, and the child is refused.
    out = await rig.gate.pre_tool_use(_hook("Grep", {"pattern": "x"}, cwd=str(host_cwd), tid="T0"), "T0", None)
    assert decision(out) == "deny"

    rig.entries[sid] = dataclasses.replace(unwired, base_dir=lambda: res.base_dir(sid))
    out = await rig.gate.pre_tool_use(_hook("Grep", {"pattern": "x"}, cwd=str(host_cwd), tid="T1"), "T1", None)
    assert decision(out) == "allow" and out["hookSpecificOutput"]["updatedInput"] == {"pattern": "x", "path": str(pad)}
    out = await rig.gate.pre_tool_use(_hook("Read", {"file_path": "a.txt"}, cwd=str(host_cwd), tid="T2"), "T2", None)
    assert out["hookSpecificOutput"]["updatedInput"] == {"file_path": os.path.join(str(pad), "a.txt")}
    absolute = {"file_path": str(pad / "a.txt")}
    assert await rig.gate.pre_tool_use(_hook("Read", absolute, cwd=str(host_cwd), tid="T3"), "T3", None) == {}

    # A non-auto-allowed write gets its path rewritten by the second layer.
    write = _hook("Write", {"file_path": "o.md"}, cwd=str(host_cwd), tid="T4")
    assert await rig.gate.pre_tool_use(write, "T4", None) == {}
    allowed = await rig.gate.can_use_tool("Write", {"file_path": "o.md"}, Ctx("T4", "A0"))
    assert isinstance(allowed, PermissionResultAllow)
    assert allowed.updated_input == {"file_path": os.path.join(str(pad), "o.md")}
