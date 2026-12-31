"""Session reach: scratchpad, active directory, and user-granted PROJECT / SESSION access contracts (folders or
single files), inherited by children and only narrowed - at any depth."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.artifacts import artifacts_dir, child_sessions_dir, scratchpad_dir
from scigent.permissions.state import PermissionState
from scigent.workspace import access
from scigent.workspace.access import AccessError, AccessResolver, clip, is_system_path, protected_prefixes
from scigent.workspace.errors import ACCESS_CONTRACT_REQUIRED, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH

PARENTS = {"child": "root", "grand": "child", "great": "grand"}


def _ancestors(sid: str):
    yield sid
    while sid in PARENTS:
        sid = PARENTS[sid]
        yield sid


def _n(p: Path) -> str:
    return os.path.normpath(str(p))


def _writable(res: AccessResolver, sid: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(c.logical for c in res.reach(sid) if c.write))


@pytest.fixture
def tree(tmp_path: Path):
    dirs = {name: tmp_path / name for name in ("ws", "ext", "other", "pads")}
    for d in dirs.values():
        (d / "sub" / "deep").mkdir(parents=True)
    active: dict[str, str] = {"root": str(dirs["ws"]), "child": str(dirs["ws"] / "sub")}
    pads = {sid: str(dirs["pads"] / sid) for sid in ("root", "child", "grand", "great")}
    state = PermissionState.memory()
    res = AccessResolver(
        state, ancestors=_ancestors, active_dir_of=active.get, scratchpad_of=pads.get, project_of=lambda _s: "7"
    )
    return res, dirs, active, pads


def test_only_the_user_grants(tree) -> None:
    res, dirs, _, _ = tree
    with pytest.raises(AccessError) as err:
        res.grant("session", "root", str(dirs["ext"]), write=True, granted_by="child")
    assert err.value.code == "NOT_USER"
    with pytest.raises(AccessError):
        res.grant("session", "root", "relative/dir", write=False, granted_by="user")


def test_scratchpad_and_active_dir_are_writable_outside_asks_a_root(tree) -> None:
    res, dirs, active, pads = tree
    assert res.may_write("root", os.path.join(pads["root"], "notes.md"))
    assert res.may_write("root", str(dirs["ws"] / "a.py"))
    v = res.check("root", str(dirs["ext"] / "a.py"), write=False)
    assert v.verdict == "ask" and v.code == ACCESS_CONTRACT_REQUIRED
    active.pop("root")  # no active dir: only the scratchpad remains, and relative paths land there
    access.invalidate("root")
    assert not res.may_write("root", str(dirs["ws"] / "a.py"))
    assert res.may_write("root", "notes.md")
    assert _writable(res, "root") == (_n(Path(pads["root"])),)


def test_project_and_session_contracts_add_up(tree) -> None:
    res, dirs, _, pads = tree
    res.grant("project", "7", str(dirs["ext"]), write=False, granted_by="user")
    single = dirs["other"] / "data.csv"
    res.grant("session", "root", str(single), write=True, granted_by="user")
    assert res.may_read("root", str(dirs["ext"] / "sub" / "deep" / "x.txt"))  # a folder covers every subfolder
    assert res.check("root", str(dirs["ext"] / "x.txt"), write=True).verdict == "ask"  # read-only contract
    assert res.may_write("root", str(single))  # a single-file contract covers that file only
    assert res.check("root", str(dirs["other"] / "next.csv"), write=False).verdict == "ask"
    assert {c.logical for c in res.reach("root")} == {_n(Path(pads["root"])), _n(dirs["ws"]), _n(dirs["ext"]), _n(single)}
    assert set(_writable(res, "root")) == {_n(Path(pads["root"])), _n(dirs["ws"]), _n(single)}
    assert res.revoke("project", "7", str(dirs["ext"]))
    assert res.check("root", str(dirs["ext"] / "x.txt"), write=False).verdict == "ask"


def test_children_inherit_at_any_depth_and_only_narrow(tree) -> None:
    res, dirs, _, pads = tree
    res.grant("project", "7", str(dirs["ext"]), write=True, granted_by="user")
    for sid in ("child", "grand", "great"):
        assert [c.logical for c in res.effective_contracts(sid)] == [_n(dirs["ext"])]
        assert res.may_write(sid, str(dirs["ext"] / "f"))
        assert res.may_write(sid, os.path.join(pads[sid], "f"))  # each child has its own scratchpad
        assert not res.may_read(sid, os.path.join(pads["root"], "f"))  # ...and not its parent's
    res.narrow_child("grand", [(str(dirs["ext"] / "sub"), False)])
    eff = res.effective_contracts("grand")
    assert [(c.logical, c.write) for c in eff] == [(_n(dirs["ext"] / "sub"), False)]
    assert res.effective_contracts("great") == eff  # the narrowing propagates down
    assert res.check("great", str(dirs["ext"] / "f"), write=False).verdict == "deny"
    res.narrow_child("child", [(str(dirs["other"]), True)])  # narrowing never widens
    assert res.effective_contracts("child") == ()


def test_a_child_is_denied_outside_its_reach_never_asked(tree) -> None:
    res, dirs, _, _ = tree
    assert res.may_write("child", str(dirs["ws"] / "sub" / "a.py"))  # its own active dir
    v = res.check("child", str(dirs["ws"] / "top.py"), write=True)  # the parent's, not its own
    assert v.verdict == "deny" and v.code == OUTSIDE_PARENT_SCOPE
    with pytest.raises(AccessError) as err:
        res.grant("session", "child", str(dirs["other"]), write=False, granted_by="user")
    assert err.value.code == OUTSIDE_PARENT_SCOPE
    res.grant("session", "child", str(dirs["ws"]), write=True, granted_by="user")  # inside the parent's reach
    assert res.may_write("child", str(dirs["ws"] / "top.py"))


def test_system_and_secret_paths(tree, tmp_path: Path) -> None:
    res, dirs, _, _ = tree
    system = protected_prefixes()[0]
    assert is_system_path(os.path.join(system, "x"))
    with pytest.raises(AccessError) as err:
        res.grant("session", "root", system, write=True, granted_by="user")
    assert err.value.code == PROTECTED_PATH
    assert res.check("root", os.path.join(system, "x"), write=True).code == PROTECTED_PATH
    assert res.check("root", str(dirs["ws"] / ".env"), write=False).code == PROTECTED_PATH


def test_contracts_persist_outside_scigent_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    refused = PermissionState(home / "cfg" / "permissions.json")
    assert refused.refused
    res = AccessResolver(refused, ancestors=_ancestors, active_dir_of=lambda _s: None)
    with pytest.raises(Exception):
        res.grant("session", "root", str(tmp_path), write=False, granted_by="user")
    ok = PermissionState(tmp_path / "settings" / "permissions.json")
    AccessResolver(ok, ancestors=_ancestors, active_dir_of=lambda _s: None).grant(
        "project", "3", str(tmp_path / "ext"), write=True, granted_by="user"
    )
    again = PermissionState(tmp_path / "settings" / "permissions.json")
    assert [r.logical for r in again.contracts("project", "3")] == [_n(tmp_path / "ext")]
    assert again.contracts("session", "3") == []
    raw = (tmp_path / "settings" / "permissions.json").read_bytes()
    assert b"\r\n" not in raw


def test_forged_non_user_rows_are_ignored_and_unscoped_rows_are_session_rows(tmp_path: Path) -> None:
    path = tmp_path / "permissions.json"
    path.write_text(
        '{"contracts": [{"session_id": "root", "logical": "/x", "write": true, "granted_by": "agent"},'
        ' {"session_id": "root", "logical": "/y", "write": false}]}',
        encoding="utf-8",
    )
    assert [r.logical for r in PermissionState(path).contracts("session", "root")] == ["/y"]


def test_clip_shrinks_and_downgrades(tmp_path: Path) -> None:
    from scigent.workspace.access import _contract

    big = _contract(str(tmp_path), True, 0)
    sub = _contract(str(tmp_path / "a"), False, 0)
    assert clip([big], [sub]) == (sub,)
    assert clip([sub], [big]) == (sub,)
    assert clip([_contract(str(tmp_path / "b"), True, 0)], [sub]) == ()


def test_process_resolver_uses_installed_ports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.permissions.broker import BrokerPorts, PermissionBroker

    monkeypatch.setattr(access, "_ports", access._Ports())  # noqa: SLF001 - restored after
    b = PermissionBroker(PermissionState.memory(), BrokerPorts(ancestors=_ancestors))
    assert access.resolver(b).reach("root") == ()  # unwired ports grant nothing
    access.install_ports(active_dir_of=lambda _s: str(tmp_path), scratchpad_of=lambda _s: str(tmp_path / "pad"))
    assert _writable(access.resolver(b), "root") == (_n(tmp_path / "pad"), _n(tmp_path))


def test_a_failed_lineage_lookup_is_not_cached(tmp_path: Path) -> None:
    calls = {"n": 0}

    def flaky(sid: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("lineage store unavailable")
        return ["child", "root"] if sid == "child" else [sid]

    ws = tmp_path / "ws"
    ws.mkdir()
    res = AccessResolver(PermissionState.memory(), ancestors=flaky, active_dir_of={"root": str(ws)}.get)
    assert not res.is_child("child")
    assert res.is_child("child")


def test_the_artifacts_folder_is_reachable_and_a_child_s_is_clipped(tree, tmp_path: Path) -> None:
    res, dirs, active, pads = tree
    arts = {"root": tmp_path / "art" / "root", "child": tmp_path / "art" / "root" / "child"}
    arts["stray"] = tmp_path / "elsewhere"
    res = AccessResolver(
        PermissionState.memory(),
        ancestors=_ancestors,
        active_dir_of=active.get,
        scratchpad_of=pads.get,
        artifacts_of=lambda sid: str(arts["stray" if sid == "grand" else sid]) if sid in ("root", "child", "grand") else None,
    )
    assert res.may_write("root", str(arts["root"] / "fig.png"))
    assert res.may_write("child", str(arts["child"] / "out.csv"))
    assert not res.may_write("child", str(arts["root"] / "fig.png"))
    assert not res.may_read("grand", str(arts["stray"] / "x"))


def _home_resolver(homes: dict[str, Path], parents: dict[str, str] | None = None) -> AccessResolver:
    def ancestors(sid: str):
        yield sid
        while sid in (parents or {}):
            sid = (parents or {})[sid]
            yield sid

    def port(folder):
        return lambda sid: str(folder(homes[sid])) if sid in homes else None

    return AccessResolver(
        PermissionState.memory(),
        ancestors=ancestors,
        active_dir_of=lambda _sid: None,
        scratchpad_of=port(scratchpad_dir),
        artifacts_of=port(artifacts_dir),
        child_sessions_of=port(child_sessions_dir),
    )


def test_a_session_s_three_folders_are_its_own_read_write_roots(tmp_path: Path) -> None:
    home = tmp_path / "sessions" / "local" / "root"
    res = _home_resolver({"root": home})
    assert _writable(res, "root") == tuple(
        _n(folder(home)) for folder in (scratchpad_dir, artifacts_dir, child_sessions_dir)
    )
    assert res.base_dir("root") == str(scratchpad_dir(home))
    assert res.check("root", str(home / "elsewhere.txt"), write=False).verdict == "ask"


def test_a_parent_reaches_every_descendant_s_folders_but_never_the_reverse(tmp_path: Path) -> None:
    root = tmp_path / "sessions" / "local" / "root"
    child = child_sessions_dir(root) / "child"
    grand = child_sessions_dir(child) / "grand"
    sibling = child_sessions_dir(root) / "sibling"
    res = _home_resolver(
        {"root": root, "child": child, "grand": grand, "sibling": sibling},
        {"child": "root", "grand": "child", "sibling": "root"},
    )
    for home in (child, grand):
        for folder in (scratchpad_dir, artifacts_dir, child_sessions_dir):
            assert res.may_write("root", str(folder(home) / "x.txt"))
    assert res.may_write("child", str(artifacts_dir(grand) / "out.csv"))
    assert not res.may_read("child", str(scratchpad_dir(root) / "notes.md"))
    assert not res.may_read("child", str(artifacts_dir(sibling) / "out.csv"))
    assert not res.may_read("grand", str(artifacts_dir(child) / "out.csv"))
    assert not res.may_read("sibling", str(scratchpad_dir(child) / "x.txt"))
