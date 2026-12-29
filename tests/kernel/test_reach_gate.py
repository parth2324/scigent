"""Layer 0r: every path-bearing builtin is judged by the session's reach (``permissions/access.py``).

A delegated child is denied outside its reach; a root keeps reading there and its writes ask the user.
The same reach feeds the worker's PreToolUse hook and the ``run_python`` sandbox. No model, no CLI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from scigent.bio_tools.code.sandbox import _make_safe_open
from scigent.kernel.command_policy import path_arguments
from scigent.kernel.fs_policy import WritePolicy
from scigent.kernel.gates import ToolGate, build_can_use_tool
from scigent.permissions import pre_tool_use
from scigent.permissions.access import AccessResolver
from scigent.permissions.broker import PermissionOutcome
from scigent.permissions.state import PermissionState


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    d = {name: (tmp_path / name).resolve() for name in ("artifacts", "active", "ext", "outside")}
    for p in d.values():
        p.mkdir()
    (d["artifacts"] / "scratchpad").mkdir()
    return d


def _resolver(world: dict[str, Path], *, child: bool) -> AccessResolver:
    state = PermissionState.memory()
    res = AccessResolver(
        state,
        ancestors=lambda sid: ["root"] if child and sid == "kid" else [],
        active_dir_of=lambda sid: str(world["active"]),
        scratchpad_of=lambda sid: str(world["artifacts"] / "scratchpad"),
    )
    res.grant("session", "root", str(world["ext"]), write=False, granted_by="user")
    return res


def _gate(world: dict[str, Path], *, child: bool) -> ToolGate:
    res, sid = _resolver(world, child=child), ("kid" if child else "root")
    return ToolGate(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["artifacts"],), cwd=world["artifacts"]),
        reach=lambda path, write: res.check(sid, path, write=write),
    )


def test_child_is_denied_outside_its_reach_for_every_path_tool(world) -> None:
    gate = _gate(world, child=True)
    out = str(world["outside"] / "f.txt")
    for tool, args in (
        ("Read", {"file_path": out}),
        ("Glob", {"pattern": "*.py", "path": str(world["outside"])}),
        ("Glob", {"pattern": str(world["outside"] / "**" / "*.py")}),
        ("Grep", {"pattern": "x", "path": out}),
        ("Write", {"file_path": out, "content": "x"}),
        ("Edit", {"file_path": out, "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": f'cat "{out}"'}),
    ):
        d = gate.decide(tool, args)
        assert (d.allow, d.result_summary) == (False, "layer0:reach-deny"), tool


def test_child_inside_its_reach_is_allowed(world) -> None:
    gate = _gate(world, child=True)
    assert gate.decide("Read", {"file_path": str(world["ext"] / "a.txt")}).allow
    assert gate.decide("Write", {"file_path": str(world["active"] / "a.txt"), "content": "x"}).allow
    assert gate.decide("Write", {"file_path": "notes.md", "content": "x"}).allow  # artifact dir (write policy)
    assert gate.decide("Grep", {"pattern": "x"}).allow  # default search root: the worker's cwd
    assert gate.decide("Bash", {"command": f"ls {world['ext']} 2>/dev/null"}).allow
    assert not gate.decide("Write", {"file_path": str(world["ext"] / "a.txt"), "content": "x"}).allow  # read-only


def test_root_reads_anywhere_and_writes_outside_its_reach_ask(world) -> None:
    gate = _gate(world, child=False)
    out = str(world["outside"] / "f.txt")
    assert gate.decide("Read", {"file_path": out}).allow
    assert gate.decide("Bash", {"command": f"cat {out}"}).allow
    d = gate.decide("Write", {"file_path": out, "content": "x"})
    assert d.allow and d.ask and d.result_summary == "layer0:reach-ask"
    inside = gate.decide("Write", {"file_path": str(world["active"] / "a.txt"), "content": "x"})
    assert inside.allow and not inside.ask


def test_protected_writes_stay_denied_whatever_the_reach(world) -> None:
    gate = _gate(world, child=False)
    d = gate.decide("Write", {"file_path": str(world["active"] / ".claude" / "settings.json"), "content": "{}"})
    assert not d.allow and "protected agent settings" in d.message


class _Binding:
    def __init__(self, allow: bool) -> None:
        self.allow = allow
        self.asked: list[str] = []

    def verdict(self, tool_name: str, args: dict[str, Any]) -> str:
        return "allow"

    async def resolve(self, tool_name: str, args: dict[str, Any], ctx: Any = None) -> PermissionOutcome:
        self.asked.append(tool_name)
        return PermissionOutcome(self.allow, "" if self.allow else "user said no")

    async def resolve_outside(
        self, tool_name: str, args: dict[str, Any], path: str, ctx: Any = None
    ) -> PermissionOutcome:
        self.asked.append(f"outside:{path}")
        return PermissionOutcome(self.allow, "" if self.allow else "user said no")


@pytest.mark.parametrize("allow", [True, False])
def test_root_write_outside_reach_goes_to_the_user(world, allow: bool) -> None:
    res = _resolver(world, child=False)
    binding = _Binding(allow)
    cb = build_can_use_tool(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["artifacts"],), cwd=world["artifacts"]),
        permission_broker=binding,
        reach=lambda path, write: res.check("root", path, write=write),
    )
    out = asyncio.run(cb("Write", {"file_path": str(world["outside"] / "f.txt"), "content": "x"}, None))
    assert binding.asked == [f"outside:{world['outside'] / 'f.txt'}"]  # the path ask, never the tool ask
    assert isinstance(out, PermissionResultAllow if allow else PermissionResultDeny)


async def _request(frames: list[Any], n: int) -> dict[str, Any]:
    """The ``n``-th permission request published (1-based)."""
    for _ in range(400):
        asked = [data for _sid, event, data in frames if event == "session.permission.requested"]
        if len(asked) >= n:
            return asked[n - 1]
        await asyncio.sleep(0.005)
    raise AssertionError("no permission request was raised")


async def test_a_tool_grant_never_approves_a_write_outside_reach(world) -> None:
    from scigent.permissions import access
    from scigent.permissions.broker import BrokerPorts, GateBinding, PermissionBroker

    frames: list[Any] = []
    b = PermissionBroker(
        PermissionState.memory(),
        BrokerPorts(ancestors=lambda s: [s], mode_of=lambda _s: 2, publish=lambda *f: frames.append(f)),
    )
    b.grant("root", "Write", scope="subtree", granted_by="user")  # "always allow Write"
    cb = build_can_use_tool(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["artifacts"],), cwd=world["artifacts"]),
        permission_broker=GateBinding(b, "root"),
        reach=lambda path, write: access.resolver(b).check("root", path, write=write),
    )
    first, other = world["outside"] / "f.txt", world["outside"] / "g.txt"
    task = asyncio.create_task(cb("Write", {"file_path": str(first), "content": "x"}, None))
    row = await _request(frames, 1)
    assert row["user_only"] and row["category"] == "access_outside" and row["scopes"] == ["once"]
    assert b.answer_user(row["request_id"], allow=True, scope="subtree", edited_input={"file_path": str(other)})
    out = await task
    assert isinstance(out, PermissionResultAllow) and out.updated_input is None  # the approved path only
    assert access.resolver(b).may_write("root", str(first))
    assert not access.resolver(b).may_write("root", str(other))
    assert [g.tool for g in b.state.grants_for(["root"])] == ["Write"]  # no new tool grant

    # The approval is tied to its path: a write elsewhere asks again.
    task = asyncio.create_task(cb("Write", {"file_path": str(other), "content": "x"}, None))
    row = await _request(frames, 2)
    assert row["user_only"] and row["tool_input"]["file_path"] == str(other)
    assert b.answer_user(row["request_id"], allow=False)
    assert isinstance(await task, PermissionResultDeny)


def test_an_ask_without_a_broker_is_refused(world) -> None:
    res = _resolver(world, child=False)
    cb = build_can_use_tool(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["artifacts"],), cwd=world["artifacts"]),
        reach=lambda path, write: res.check("root", path, write=write),
    )
    out = asyncio.run(cb("Write", {"file_path": str(world["outside"] / "f.txt"), "content": "x"}, None))
    assert isinstance(out, PermissionResultDeny)


def test_pre_tool_use_refuses_a_childs_auto_allowed_read(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.permissions import access

    res = _resolver(world, child=True)
    monkeypatch.setattr(access, "reach_check", lambda sid: lambda path, write: res.check(sid, path, write=write))
    hook_input = {"tool_name": "Read", "tool_input": {"file_path": str(world["outside"] / "f.txt")}}
    out = asyncio.run(pre_tool_use.universal_pre_tool_use(hook_input, "t1", None, session_id="kid"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert asyncio.run(pre_tool_use.universal_pre_tool_use(hook_input, "t1", None)) == {}


def test_bash_path_arguments_are_best_effort() -> None:
    args = path_arguments('grep -r foo "/data/a b.txt" ./rel ../up --out=/x/y 2>/dev/null https://h/p plain')
    assert args == ("/data/a b.txt", "./rel", "../up", "/x/y")


def test_run_python_sandbox_opens_follow_the_reach(world) -> None:
    writable: list[str] = []
    safe_open = _make_safe_open([world["artifacts"]], [], lambda: (writable, (str(world["ext"]),)))
    (world["ext"] / "in.txt").write_text("data", encoding="utf-8")
    with safe_open(world["ext"] / "in.txt") as fh:
        assert fh.read() == "data"
    target = world["active"] / "out.txt"
    with pytest.raises(PermissionError):
        safe_open(target, "w")
    writable.append(str(world["active"]))
    with safe_open(target, "w") as fh:
        fh.write("x")
    assert target.read_text(encoding="utf-8") == "x"
