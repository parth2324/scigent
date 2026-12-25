"""Exclusive access contract (owner decisions Q1/Q2): user-only folder grants, narrowing inheritance,
and the ``..`` reach bound - at any depth."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.code_dev.interfaces import ACCESS_CONTRACT_REQUIRED, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH
from scigent.permissions.access import AccessError, AccessResolver, clip, is_system_path, protected_prefixes
from scigent.permissions.state import PermissionState

PARENTS = {"child": "root", "grand": "child", "great": "grand"}


def _ancestors(sid: str):
    yield sid
    while sid in PARENTS:
        sid = PARENTS[sid]
        yield sid


@pytest.fixture
def tree(tmp_path: Path):
    dirs = {name: tmp_path / name for name in ("root_ws", "ext", "other")}
    for d in dirs.values():
        (d / "sub" / "deep").mkdir(parents=True)
    active = {
        "root": str(dirs["root_ws"]),
        "child": str(dirs["root_ws"] / "sub"),
        "grand": str(dirs["root_ws"] / "sub" / "deep"),
        "great": str(dirs["root_ws"] / "sub" / "deep"),
    }
    state = PermissionState.memory()
    roots = dict(active)  # each session's write root starts where its active dir does; cd moves only `active`
    res = AccessResolver(state, ancestors=_ancestors, active_dir_of=active.get, write_root_of=roots.get)
    return res, dirs, state


def test_only_the_user_grants(tree) -> None:
    res, dirs, _ = tree
    with pytest.raises(AccessError) as err:
        res.grant("root", str(dirs["ext"]), write=True, granted_by="child")
    assert err.value.code == "NOT_USER"
    with pytest.raises(AccessError):
        res.grant("root", "relative/dir", write=False, granted_by="user")


def test_inside_active_dir_is_preapproved_outside_needs_a_contract(tree) -> None:
    res, dirs, _ = tree
    assert res.check("root", str(dirs["root_ws"] / "a.py"), write=True).allowed
    v = res.check("root", str(dirs["ext"] / "a.py"), write=False)
    assert v.verdict == "ask" and v.code == ACCESS_CONTRACT_REQUIRED
    res.grant("root", str(dirs["ext"]), write=False, granted_by="user")
    # the contract covers the folder and every subfolder
    assert res.check("root", str(dirs["ext"] / "sub" / "deep" / "x.txt"), write=False).allowed
    # read-only contract: a write still needs a write contract from the user
    assert res.check("root", str(dirs["ext"] / "x.txt"), write=True).verdict == "ask"


def test_children_inherit_at_any_depth_and_only_narrow(tree) -> None:
    res, dirs, _ = tree
    res.grant("root", str(dirs["ext"]), write=True, granted_by="user")
    for sid in ("child", "grand", "great"):
        assert [c.logical for c in res.effective_contracts(sid)] == [os.path.normpath(str(dirs["ext"]))]
        assert res.check(sid, str(dirs["ext"] / "f"), write=True).allowed
    # the parent narrows the grandchild to ext/sub, read-only
    res.narrow_child("grand", [(str(dirs["ext"] / "sub"), False)])
    eff = res.effective_contracts("grand")
    assert [(c.logical, c.write) for c in eff] == [(os.path.normpath(str(dirs["ext"] / "sub")), False)]
    # ... and the narrowing propagates to ITS children
    assert res.effective_contracts("great") == eff
    assert res.check("great", str(dirs["ext"] / "f"), write=False).verdict == "deny"
    # narrowing can never widen beyond the parent's reach
    res.narrow_child("child", [(str(dirs["other"]), True)])
    assert res.effective_contracts("child") == ()


def test_child_grant_is_bounded_by_the_parent_reach(tree) -> None:
    res, dirs, _ = tree
    with pytest.raises(AccessError) as err:
        res.grant("child", str(dirs["other"]), write=False, granted_by="user")
    assert err.value.code == OUTSIDE_PARENT_SCOPE
    v = res.check("child", str(dirs["other"] / "x"), write=False)
    assert v.verdict == "deny" and v.code == OUTSIDE_PARENT_SCOPE
    # inside the parent's active dir but outside the child's own: the user may grant it
    v = res.check("child", str(dirs["root_ws"] / "top.py"), write=True)
    assert v.verdict == "ask"
    res.grant("child", str(dirs["root_ws"]), write=True, granted_by="user")
    assert res.check("child", str(dirs["root_ws"] / "top.py"), write=True).allowed


def test_dotdot_reach_bound(tree) -> None:
    res, dirs, _ = tree
    # the grandchild spawned in root_ws/sub/deep may go up to root_ws/sub (its parent's dir), not above
    assert res.may_reach("grand", str(dirs["root_ws"] / "sub"))
    assert not res.may_reach("grand", str(dirs["root_ws"]))
    res.grant("root", str(dirs["ext"]), write=False, granted_by="user")
    # the parent inherited ext, so the grandchild may reach it too
    assert res.may_reach("grand", str(dirs["ext"] / "sub"))
    assert not res.may_reach("grand", str(dirs["other"]))
    assert res.may_reach("root", str(dirs["other"]))  # a root's own cd policy lives with code-dev


def test_system_paths_are_never_writable(tree) -> None:
    res, _, _ = tree
    system = protected_prefixes()[0]
    assert is_system_path(os.path.join(system, "x"))
    with pytest.raises(AccessError) as err:
        res.grant("root", system, write=True, granted_by="user")
    assert err.value.code == PROTECTED_PATH
    assert res.check("root", os.path.join(system, "x"), write=True).code == PROTECTED_PATH


def test_contracts_persist_outside_scigent_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    refused = PermissionState(home / "cfg" / "permissions.json")
    assert refused.refused
    res = AccessResolver(refused, ancestors=_ancestors, active_dir_of=lambda _s: None)
    with pytest.raises(Exception):
        res.grant("root", str(tmp_path), write=False, granted_by="user")
    ok = PermissionState(tmp_path / "settings" / "permissions.json")
    AccessResolver(ok, ancestors=_ancestors, active_dir_of=lambda _s: None).grant(
        "root", str(tmp_path / "ext"), write=True, granted_by="user"
    )
    again = PermissionState(tmp_path / "settings" / "permissions.json")
    assert [r.logical for r in again.contracts("root")] == [os.path.normpath(str(tmp_path / "ext"))]
    raw = (tmp_path / "settings" / "permissions.json").read_bytes()
    assert b"\r\n" not in raw


def test_forged_non_user_contract_rows_are_ignored(tmp_path: Path) -> None:
    path = tmp_path / "permissions.json"
    path.write_text(
        '{"contracts": [{"session_id": "root", "logical": "/x", "write": true, "granted_by": "agent"}]}',
        encoding="utf-8",
    )
    assert PermissionState(path).contracts("root") == []


def test_clip_shrinks_and_downgrades(tmp_path: Path) -> None:
    from scigent.permissions.access import _contract

    big = _contract(str(tmp_path), True, 0)
    sub = _contract(str(tmp_path / "a"), False, 0)
    assert clip([big], [sub]) == (sub,)
    assert clip([sub], [big]) == (sub,)
    assert clip([_contract(str(tmp_path / "b"), True, 0)], [sub]) == ()


def test_cd_moves_read_reach_never_write_authority(tmp_path: Path) -> None:
    """Review finding 2: the active dir (moved by ``cd``) is read reach only; only the write root, user
    write contracts and inherited parent write reach authorize a write."""
    ws, ext = tmp_path / "ws", tmp_path / "ext"
    ws.mkdir()
    ext.mkdir()
    active = {"root": str(ws)}
    state = PermissionState.memory()
    res = AccessResolver(state, ancestors=_ancestors, active_dir_of=active.get, write_root_of={"root": str(ws)}.get)
    res.grant("root", str(ext), write=False, granted_by="user")
    assert res.check("root", str(ws / "a.py"), write=True).allowed
    active["root"] = str(ext)  # the model cd's into a folder it may only read
    assert res.check("root", str(ext / "y.py"), write=False).allowed
    v = res.check("root", str(ext / "y.py"), write=True)
    assert v.verdict == "ask" and v.code == ACCESS_CONTRACT_REQUIRED
    assert res.check("root", str(ws / "a.py"), write=True).allowed  # the write root did not move
    # no write root at all (unwired): even the active dir is read-only
    bare = AccessResolver(state, ancestors=_ancestors, active_dir_of=active.get)
    assert bare.check("root", str(ext / "y.py"), write=True).verdict == "ask"
    assert bare.check("root", str(ext / "y.py"), write=False).allowed
