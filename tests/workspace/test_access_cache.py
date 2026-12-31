"""The cached reach never outlives what it was built from: grants, revokes, moves and narrowing take effect at once."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.permissions.state import PermissionState
from scigent.workspace import access
from scigent.workspace.access import AccessResolver
from scigent.workspace.active_dir import make_active_dir, move_session

PARENTS = {"child": "root", "grand": "child"}


def _ancestors(sid: str):
    while sid in PARENTS:
        sid = PARENTS[sid]
        yield sid


@pytest.fixture
def world(tmp_path: Path):
    dirs = {name: tmp_path / name for name in ("ws", "ext", "other")}
    for d in dirs.values():
        (d / "sub").mkdir(parents=True)
    active: dict[str, str] = {"root": str(dirs["ws"])}
    state = PermissionState(tmp_path / "settings" / "permissions.json", scigent_home=tmp_path / "home")
    res = AccessResolver(state, ancestors=_ancestors, active_dir_of=active.get, project_of=lambda _s: "7")
    return res, dirs, active, state


def test_grant_then_check(world) -> None:
    res, dirs, _, _ = world
    target = str(dirs["ext"] / "a.csv")
    assert res.check("root", target, write=False).verdict == "ask"
    res.grant("session", "root", str(dirs["ext"]), write=False, granted_by="user")
    assert res.may_read("root", target)
    assert res.may_read("child", target)  # a cached descendant sees it too


def test_revoke_then_check(world, tmp_path: Path) -> None:
    res, dirs, _, _ = world
    target = str(dirs["ext"] / "a.csv")
    res.grant("project", "7", str(dirs["ext"]), write=True, granted_by="user")
    assert res.may_write("root", target) and res.may_write("grand", target)
    res.revoke("project", "7", str(dirs["ext"]))
    assert res.check("root", target, write=False).verdict == "ask"
    assert res.check("grand", target, write=False).verdict == "deny"


def test_a_revoke_through_another_store_on_the_same_file_is_seen(world, tmp_path: Path) -> None:
    res, dirs, _, state = world
    target = str(dirs["ext"] / "a.csv")
    res.grant("session", "root", str(dirs["ext"]), write=True, granted_by="user")
    assert res.may_write("root", target)
    other = PermissionState(state.path, scigent_home=tmp_path / "home")
    assert other.remove_contract("session", "root", os.path.normpath(str(dirs["ext"])))
    assert not res.may_write("root", target)


def test_active_dir_move_then_check(world) -> None:
    res, dirs, active, _ = world
    active["child"] = str(dirs["ws"] / "sub")
    assert res.may_write("root", str(dirs["ws"] / "a.py"))
    assert res.may_write("child", str(dirs["ws"] / "sub" / "a.py"))  # clipped to the root's reach

    class _Rows:
        def set_session_active_dir(self, session_id: str, logical: str) -> None:
            active[session_id] = logical

    move_session(_Rows(), "root", make_active_dir(dirs["other"]))
    assert res.check("root", str(dirs["ws"] / "a.py"), write=True).verdict == "ask"
    assert res.may_write("root", str(dirs["other"] / "a.py"))
    assert not res.may_write("child", str(dirs["ws"] / "sub" / "a.py"))
    assert res.base_dir("root") == os.path.normpath(str(dirs["other"]))


def test_child_narrowing_then_check(world) -> None:
    res, dirs, active, _ = world
    active["child"] = str(dirs["ws"] / "sub")
    access.invalidate("child")
    res.grant("session", "root", str(dirs["ext"]), write=True, granted_by="user")
    assert res.may_write("child", str(dirs["ext"] / "x.txt"))
    assert res.may_write("child", str(dirs["ws"] / "sub" / "y.txt"))
    res.narrow_child("child", [(str(dirs["ext"] / "sub"), False)])
    assert not res.may_write("child", str(dirs["ext"] / "x.txt"))
    assert not res.may_read("child", str(dirs["ext"] / "x.txt"))
    assert res.may_read("child", str(dirs["ext"] / "sub" / "x.txt"))
    assert not res.may_write("child", str(dirs["ws"] / "sub" / "y.txt"))  # its active dir is narrowed too


def test_invalidate_drops_descendants_and_only_them(world) -> None:
    res, dirs, active, _ = world
    active["child"] = str(dirs["ws"] / "sub")
    access.invalidate()
    assert res.may_write("child", str(dirs["ws"] / "sub" / "a.py"))
    assert res.may_write("root", str(dirs["ws"] / "a.py"))
    active["root"] = str(dirs["other"])  # the child's directory now lies outside its parent's reach
    res.invalidate("root")
    assert not res.may_write("child", str(dirs["ws"] / "sub" / "a.py"))


def test_state_db_directory_writes_invalidate(world) -> None:
    from scigent.state import db

    res, dirs, active, _ = world
    assert res.may_write("root", str(dirs["ws"] / "a.py"))
    active["root"] = str(dirs["other"])
    db._reach_changed("root")  # noqa: SLF001 - the hook every State DB directory / project write calls
    assert not res.may_write("root", str(dirs["ws"] / "a.py"))
