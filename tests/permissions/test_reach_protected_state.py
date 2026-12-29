"""One reach everywhere: Scigent's own state is never writable, and a child's active directory is clipped
like its contracts (to the parent's reach, then its spawn-time narrowing). No model, no CLI."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.bio_tools.code.sandbox import _make_safe_open
from scigent.code_dev import authority
from scigent.code_dev.interfaces import OUTSIDE_PARENT_SCOPE, PROTECTED_PATH
from scigent.kernel.fs_policy import WritePolicy, is_scigent_state_path
from scigent.kernel.gates import ToolGate
from scigent.permissions.access import AccessError, AccessResolver
from scigent.permissions.state import PermissionState


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home, launcher = tmp_path / "home", tmp_path / "launcher"
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    monkeypatch.setenv("SCIGENT_LAUNCHER_DATA_DIR", str(launcher))
    d = {
        "top": tmp_path,
        "settings": launcher / "config",
        "agents": home / "agents",
        "user_tools": home / "users" / "u" / "tools",
        "project_agents": home / "users" / "u" / "projects" / "p" / "agents",
        "skills": home / "users" / "u" / "skills",
        "data": tmp_path / "data",
        "pad": tmp_path / "pad",
    }
    for p in d.values():
        p.mkdir(parents=True, exist_ok=True)
    return d


def _resolver(active: dict[str, str], parents: dict[str, str] | None = None) -> AccessResolver:
    parents = parents or {}

    def ancestors(sid: str) -> list[str]:
        out = []
        while sid in parents:
            sid = parents[sid]
            out.append(sid)
        return out

    return AccessResolver(PermissionState.memory(), ancestors=ancestors, active_dir_of=active.get)


def _state_targets(world: dict[str, Path]) -> list[str]:
    return [
        str(world["settings"] / "permissions.json"),
        str(world["agents"] / "me.yaml"),
        str(world["user_tools"] / "t.yaml"),
        str(world["project_agents"] / "p.yaml"),
    ]


def test_state_paths_are_never_writable_through_reach(world) -> None:
    res = _resolver({"root": str(world["top"])})  # the active dir CONTAINS every state root
    for target in _state_targets(world):
        assert is_scigent_state_path(target)
        v = res.check("root", target, write=True)
        assert (v.verdict, v.code) == ("deny", PROTECTED_PATH), target
        assert res.may_read("root", target)
    assert res.may_write("root", str(world["skills"] / "s.md"))  # the skill curator's roots stay writable
    with pytest.raises(AccessError) as err:
        res.grant("project", "7", str(world["agents"]), write=True, granted_by="user")
    assert err.value.code == PROTECTED_PATH
    res.grant("project", "7", str(world["top"]), write=True, granted_by="user")  # containing is fine


def test_gate_code_dev_and_sandbox_refuse_state_writes(world) -> None:
    res = _resolver({"root": str(world["top"])})
    gate = ToolGate(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["pad"],), cwd=world["pad"]),
        reach=lambda path, write: res.check("root", path, write=write),
    )
    scope = authority.Scope(contracts=res.reach("root"))
    view = authority.AccessView("root", str(world["top"]), scope)
    safe_open = _make_safe_open([world["pad"]], [], lambda: (res.writable_roots("root"), res.readable_roots("root")))
    for target in _state_targets(world):
        assert not gate.decide("Write", {"file_path": target, "content": "{}"}).allow, target
        assert authority.check("write", target, view, 3).code == PROTECTED_PATH, target
        with pytest.raises(PermissionError):
            safe_open(target, "w")
    assert gate.decide("Write", {"file_path": str(world["data"] / "ok.txt"), "content": "x"}).allow


def test_child_active_dir_under_a_read_only_parent_contract_is_read_only(world) -> None:
    res = _resolver({"root": str(world["pad"]), "kid": str(world["data"])}, {"kid": "root"})
    res.grant("session", "root", str(world["data"]), write=False, granted_by="user")
    target = str(world["data"] / "x.csv")
    assert res.may_read("kid", target) and not res.may_write("kid", target)
    view = authority.AccessView("kid", str(world["data"]), authority.Scope(res.reach("kid"), is_child=True))
    assert authority.check("read", target, view, 3).allowed
    assert authority.check("write", target, view, 3).code == OUTSIDE_PARENT_SCOPE


def test_child_contract_narrowing_clips_the_child_active_dir(world) -> None:
    res = _resolver({"root": str(world["data"]), "kid": str(world["data"])}, {"kid": "root"})
    inside = str(world["data"] / "x.csv")
    assert res.may_write("kid", inside)
    res.narrow_child("kid", [(str(world["data"]), False)])
    assert res.may_read("kid", inside) and not res.may_write("kid", inside)
    res.narrow_child("kid", [(str(world["data"] / "run1"), True)])
    assert res.may_write("kid", os.path.join(str(world["data"]), "run1", "a.txt"))
    assert not res.may_read("kid", inside)
