"""RT2: ``session_dir.resolve`` (plan 06 3.3) and its ``change_directory`` backend role.

Rows are plain dicts standing in for ``StateDB.get_session`` (I3 wires the real source in Wave 5).
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from scigent.code_dev import authority, session_dir, x4_adapters
from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    OUTSIDE_PARENT_SCOPE,
    AccessContract,
    ActiveDir,
    dir_key,
)
from scigent.code_dev.session_dir import ActiveDirView, SessionDirectory
from scigent.code_dev.workspace import cd_tool
from scigent.code_dev.workspace.active_dir import make_active_dir


class Rows:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: Counter[str] = Counter()

    def __call__(self, sid: str) -> dict[str, Any] | None:
        self.calls[sid] += 1
        return self.rows.get(sid)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def _clean_adapters() -> Iterator[None]:
    x4_adapters.reset()
    yield
    x4_adapters.reset()


@pytest.fixture
def tree(tmp_path: Any) -> dict[str, str]:
    paths = {"root": tmp_path / "repo", "a": tmp_path / "repo" / "a", "deep": tmp_path / "repo" / "a" / "deep"}
    for p in paths.values():
        p.mkdir(parents=True, exist_ok=True)
    (tmp_path / "elsewhere").mkdir()
    out = {k: os.path.normpath(str(v)) for k, v in paths.items()}
    out["elsewhere"] = os.path.normpath(str(tmp_path / "elsewhere"))
    out["tmp"] = os.path.normpath(str(tmp_path))
    return out


def host_row(tree: dict[str, str], **kw: Any) -> dict[str, Any]:
    row = {"active_dir": tree["root"], "write_root": tree["root"], "active_agent_id": "code_dev"}
    row.update(kw)
    return row


def child_row(tree: dict[str, str], **kw: Any) -> dict[str, Any]:
    row = {
        "active_dir": tree["a"],
        "write_root": tree["a"],
        "parent_session_id": "host",
        "active_agent_id": "code_dev",
    }
    row.update(kw)
    return row


# --------------------------------------------------------------------------------------------
# resolve
# --------------------------------------------------------------------------------------------


def test_non_code_unknown_and_failing_sources_resolve_to_none(tree: dict[str, str]) -> None:
    rows = Rows({"science": {"active_dir": None, "active_agent_id": "scigent_host"}})
    d = SessionDirectory(rows)
    assert d.resolve("science") is None
    assert d.resolve("missing") is None
    assert d.resolve("") is None

    def boom(sid: str) -> Any:
        raise RuntimeError("db down")

    assert SessionDirectory(boom).resolve("x") is None


def test_root_view_fields(tree: dict[str, str]) -> None:
    d = SessionDirectory(Rows({"host": host_row(tree)}))
    view = d.resolve("host")
    assert isinstance(view, ActiveDirView)
    assert view.active_dir == make_active_dir(tree["root"])
    assert view.write_root == make_active_dir(tree["root"])
    assert view.root == dir_key(tree["root"])  # default root_of: the dir itself
    assert view.session_id == "host" and view.parent_session_id is None
    assert view.access.active_dir == tree["root"]
    assert view.access.scope.root == tree["root"] and view.access.scope.parent is None


def test_write_root_never_falls_back_to_the_movable_active_dir(tree: dict[str, str]) -> None:
    rows = Rows(
        {
            "floor": host_row(tree, active_dir=tree["a"], write_root=None, active_dir_floor=tree["root"]),
            "none": host_row(tree, write_root=None),
        }
    )
    d = SessionDirectory(rows)
    floor = d.resolve("floor")
    assert floor is not None and floor.write_root == make_active_dir(tree["root"])
    none = d.resolve("none")
    assert none is not None and none.write_root is None and none.access.scope.root is None
    # with no own root, a write in the active dir is not pre-approved
    decision = authority.check("write", os.path.join(tree["root"], "x.py"), none.access, 1)
    assert decision.verdict == "ask" and decision.code == ACCESS_CONTRACT_REQUIRED


def test_root_of_is_used_and_its_failure_falls_back(tree: dict[str, str]) -> None:
    d = SessionDirectory(Rows({"host": host_row(tree)}), root_of=lambda sid, ad: "OWNING")
    assert d.resolve("host").root == "OWNING"  # type: ignore[union-attr]

    def broken(sid: str, ad: ActiveDir) -> str:
        raise RuntimeError

    d2 = SessionDirectory(Rows({"host": host_row(tree)}), root_of=broken)
    assert d2.resolve("host").root == dir_key(tree["root"])  # type: ignore[union-attr]


def test_contracts_come_from_the_x4_adapter(tree: dict[str, str]) -> None:
    grant = AccessContract(logical=tree["elsewhere"], key=dir_key(tree["elsewhere"]), write=False, granted_at=1.0)
    x4_adapters.install(contracts=lambda sid: (grant,) if sid == "host" else ())
    view = SessionDirectory(Rows({"host": host_row(tree)})).resolve("host")
    assert view is not None and view.access.scope.contracts == (grant,)
    target = os.path.join(tree["elsewhere"], "f.py")
    assert authority.check("read", target, view.access, 1).allowed
    assert authority.check("write", target, view.access, 1).verdict == "ask"  # read-only contract


# --------------------------------------------------------------------------------------------
# Children (Q2): bounded by the parent's privileges
# --------------------------------------------------------------------------------------------


def test_child_scope_links_parent_and_bounds_reach(tree: dict[str, str]) -> None:
    rows = Rows({"host": host_row(tree), "child": child_row(tree)})
    view = SessionDirectory(rows).resolve("child")
    assert view is not None and view.parent_session_id == "host"
    scope = view.access.scope
    assert scope.parent is not None and scope.parent.root == tree["root"]
    # reading / cd above its own dir, inside the parent's: allowed
    assert authority.check("cd", tree["root"], view.access, 1).allowed
    # beyond the parent's privileges: hard deny
    out = authority.check("cd", tree["elsewhere"], view.access, 1)
    assert out.verdict == "deny" and out.code == OUTSIDE_PARENT_SCOPE
    # writes in its own dir are pre-approved; in the parent's dir they go to the ancestor walk
    assert authority.check("write", os.path.join(tree["a"], "x.py"), view.access, 1).allowed
    up = authority.check("write", os.path.join(tree["root"], "x.py"), view.access, 1)
    assert up.verdict == "ask" and up.category == "write_outside"


def test_grandchild_chain_and_cycle_bound(tree: dict[str, str]) -> None:
    rows = Rows(
        {
            "host": host_row(tree),
            "child": child_row(tree),
            "grand": child_row(tree, active_dir=tree["deep"], write_root=tree["deep"], parent_session_id="child"),
            "loop1": host_row(tree, parent_session_id="loop2"),
            "loop2": host_row(tree, parent_session_id="loop1"),
        }
    )
    d = SessionDirectory(rows)
    grand = d.resolve("grand")
    assert grand is not None
    assert grand.access.scope.parent.parent.root == tree["root"]  # type: ignore[union-attr]
    assert authority.check("read", tree["root"], grand.access, 1).allowed
    looped = d.resolve("loop1")  # terminates despite the cycle
    assert looped is not None and looped.access.scope.parent is not None


# --------------------------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------------------------


def test_ttl_cache_and_descendant_invalidation(tree: dict[str, str]) -> None:
    rows = Rows({"host": host_row(tree), "child": child_row(tree)})
    clock = Clock()
    d = SessionDirectory(rows, ttl_s=2.0, clock=clock)
    first = d.resolve("child")
    assert d.resolve("child") is first
    assert rows.calls["child"] == 1
    clock.t += 2.5
    assert d.resolve("child") is not first
    assert rows.calls["child"] == 2
    d.resolve("host")
    rows.rows["host"]["write_root"] = tree["tmp"]  # the user widened the host's root
    d.invalidate("host")  # drops host AND the cached child (its scope embeds the host's)
    assert d.resolve("child").access.scope.parent.root == tree["tmp"]  # type: ignore[union-attr]
    d.invalidate()
    calls = rows.calls["child"]
    d.resolve("child")
    assert rows.calls["child"] == calls + 1


# --------------------------------------------------------------------------------------------
# CdBackend role
# --------------------------------------------------------------------------------------------


class FakeRuntime:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def move(self, session_id: str, new_dir: ActiveDir) -> str:
        self.log.append(f"move:{session_id}:{new_dir.logical}")
        return new_dir.key


def test_commit_persists_then_moves(tree: dict[str, str]) -> None:
    log: list[str] = []
    rows = Rows({"host": host_row(tree)})

    def persist(sid: str, logical: str) -> None:
        log.append(f"persist:{sid}:{logical}")
        rows.rows[sid]["active_dir"] = logical

    d = SessionDirectory(rows, persist=persist, runtime=FakeRuntime(log))
    assert d.resolve("host").active_dir.logical == tree["root"]  # type: ignore[union-attr]
    d.commit("host", make_active_dir(tree["root"]), make_active_dir(tree["a"]))
    assert log == [f"persist:host:{tree['a']}", f"move:host:{tree['a']}"]
    assert d.resolve("host").active_dir.logical == tree["a"]  # type: ignore[union-attr] - cache invalidated


def test_commit_refuses_without_moving_when_persist_fails(tree: dict[str, str]) -> None:
    log: list[str] = []
    d = SessionDirectory(Rows({"host": host_row(tree)}), runtime=FakeRuntime(log))  # unwired persist
    with pytest.raises(RuntimeError):
        d.commit("host", make_active_dir(tree["root"]), make_active_dir(tree["a"]))
    assert log == []


def test_change_directory_through_the_backend(tree: dict[str, str]) -> None:
    log: list[str] = []
    rows = Rows({"host": host_row(tree), "child": child_row(tree)})

    def persist(sid: str, logical: str) -> None:
        rows.rows[sid]["active_dir"] = logical

    d = SessionDirectory(rows, persist=persist, runtime=FakeRuntime(log))
    assert isinstance(d, cd_tool.CdBackend)
    ok = asyncio.run(cd_tool.change_directory_async("deep", session_id="child", backend=d))
    assert ok == {"ok": True, "active_dir": tree["deep"], "previous": tree["a"]}
    assert log == [f"move:child:{tree['deep']}"]
    up = asyncio.run(cd_tool.change_directory_async("../..", session_id="child", backend=d))
    assert up["ok"] is True and up["active_dir"] == tree["root"]  # inside the parent's reach (Q2)
    out = asyncio.run(cd_tool.change_directory_async(tree["elsewhere"], session_id="child", backend=d))
    assert out["ok"] is False and out["error"] == OUTSIDE_PARENT_SCOPE
    assert asyncio.run(cd_tool.change_directory_async(".", session_id="nobody", backend=d))["ok"] is False


# --------------------------------------------------------------------------------------------
# Module default
# --------------------------------------------------------------------------------------------


def test_module_resolve_is_unwired_by_default_and_installable(tree: dict[str, str]) -> None:
    prev = session_dir.install(None)
    try:
        assert session_dir.resolve("host") is None  # no row source until Wave 5
        session_dir.install(SessionDirectory(Rows({"host": host_row(tree)})))
        assert session_dir.resolve("host").active_dir.logical == tree["root"]  # type: ignore[union-attr]
    finally:
        session_dir.install(prev)


def test_default_directory_reads_the_owning_root_from_the_runtime(tree: dict[str, str]) -> None:
    from scigent.code_dev import runtime as runtime_mod

    class Daemons:
        def attach(self, active_dir: ActiveDir, holder: Any) -> str:
            return active_dir.key

        def detach(self, active_dir: ActiveDir, holder: Any) -> None:
            return None

        def group_for(self, active_dir: ActiveDir) -> Any:
            return type("G", (), {"root": "SHARED"})()

        def close(self, *, timeout_s: float | None = None) -> None:
            return None

    prev_rt = runtime_mod.set_runtime(runtime_mod.Runtime(daemons=Daemons(), ledger=None, buffer=None))
    prev = session_dir.install(None)
    try:
        d = session_dir.default_session_directory()
        d._rows = Rows({"host": host_row(tree)})  # noqa: SLF001 - Wave 5 passes the real source
        assert d.resolve("host").root == "SHARED"  # type: ignore[union-attr]
    finally:
        session_dir.install(prev)
        runtime_mod.reset_runtime()
        runtime_mod.set_runtime(prev_rt)
