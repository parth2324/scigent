"""Delegation with a fixed child active directory and a ChildContract (owner decisions Q2, Q4, Q5; X3).

* children inherit the parent's active directory and can only narrow it; beyond it a child reaches only
  as far as the parent's own reach (``workspace.access``); refusals are synchronous;
* a ``contract`` narrows the child's inherited access contracts and never widens them;
* the spawn gate is ``delegation.depth.may_delegate`` fed by ``delegation.depth.session_depth``
  and ``runtime.autonomy.effective_mode``; mode 0 refuses every spawn;
* a code-dev persona child never takes the legacy rail (a ``delegate_task`` is a B fan-out of width 1);
  any other child keeps its rail and carries its directory and contract there;
* the child's directory is stored on its row and bound in its dispatch Context.

Mocks only: no model, no CLI, no fan-out process.
"""

from __future__ import annotations

import contextvars
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.delegation import spawn
from scigent.delegation.child_contract import ChildContract, ChildContractError
from scigent.permissions.state import PermissionState
from scigent.runtime import autonomy
from scigent.tools import delegation as delegation_tools
from scigent.workspace import access
from scigent.workspace import context as ad_context
from scigent.workspace.access import AccessResolver
from scigent.workspace.active_dir import ActiveDir, make_active_dir

PARENT = "parent-session"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for rel in ("root/sub/deep", "root/x", "outside"):
        (tmp_path / rel).mkdir(parents=True)
    return tmp_path


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    _reach(monkeypatch)
    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: 0)
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "fresh")


@pytest.fixture
def code_parent(tree: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tree / "root"
    _reach(monkeypatch, {PARENT: str(root)})
    return root


def _ctx() -> dict[str, Any]:
    return {"parent_session_id": PARENT, "parent_tools": [], "parent_declared_tool_scope": None}


def _reach(monkeypatch: pytest.MonkeyPatch, active: dict[str, str] | None = None) -> AccessResolver:
    """A process resolver over an in-memory store; ``active`` maps session ids to active directories."""
    parents = {"child": PARENT}

    def ancestors(sid: str) -> Any:
        yield sid
        while sid in parents:
            sid = parents[sid]
            yield sid

    res = AccessResolver(PermissionState.memory(), ancestors=ancestors, active_dir_of=(active or {}).get)
    monkeypatch.setattr(access, "resolver", lambda b=None: res)
    return res


def _no_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a code-dev child reached the legacy rail")

    for name in ("_run_one_brief", "_spawn_background_child", "_launch_background_child", "_launch_in_host_child"):
        monkeypatch.setattr(spawn, name, boom)


def _fake_scope(monkeypatch: pytest.MonkeyPatch, *, code_dev: bool = True) -> None:
    manifest = SimpleNamespace(capability_profile="code_dev") if code_dev else None
    monkeypatch.setattr(
        spawn,
        "_resolve_child_scope",
        lambda **kw: {"child_tools": [], "child_agent_id": "delegated_worker", "child_manifest": manifest},
    )


def _capture_submit(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def submit(*, routed: list[Any], **kw: Any) -> Any:
        seen.append({"routed": routed, **kw})
        tasks = [
            {"brief_index": idx, "background_task_id": f"bt{idx}", "child_session_id": f"c{idx}", "status": "launching"}
            for idx, *_ in routed
        ]
        return tasks, [], []

    monkeypatch.setattr(spawn, "_submit_fanout", submit)
    return seen


# -- the child's starting directory -----------------------------------------------------------


def _for(requested: Any, contract: Any = None) -> tuple[ActiveDir | None, dict[str, Any] | None]:
    """``(child_dir, refusal)`` of one brief's ``active_dir`` (and ``contract``)."""
    try:
        got = ChildContract.for_child(PARENT, active_dir=requested, contract=contract)
    except ChildContractError as exc:
        return None, exc.refusal()
    return (got.active_dir if got is not None else None), None


def test_without_a_parent_dir_a_child_takes_only_a_folder_in_the_parent_reach(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = _reach(monkeypatch)
    assert _for("") == (None, None)
    assert ChildContract.for_child(PARENT) is None  # nothing to fix
    assert _for("sub")[1]["error"] == "INVALID_PATH"
    _child, refused = _for(str(tree / "outside"))
    assert refused is not None and refused["error"] == "OUTSIDE_PARENT_SCOPE" and refused["hint"]
    res.grant("session", PARENT, str(tree / "outside"), write=False, granted_by="user")
    child, refused = _for(str(tree / "outside"))
    assert refused is None and child.key == make_active_dir(str(tree / "outside")).key


def test_default_inherits_the_parent_directory(code_parent: Path) -> None:
    child, refused = _for("")
    assert refused is None
    assert isinstance(child, ActiveDir) and child.key == make_active_dir(str(code_parent)).key


def test_a_subdirectory_narrows(code_parent: Path) -> None:
    child, refused = _for("sub/deep")
    assert refused is None
    assert child.key == make_active_dir(str(code_parent / "sub" / "deep")).key


@pytest.mark.parametrize("requested", ["../x", "..", "../outside", "../../outside"])
def test_dotdot_beyond_the_parent_privileges_is_refused(code_parent: Path, requested: str) -> None:
    child, refused = _for(requested)
    assert child is None
    assert refused is not None and refused["error"] == "OUTSIDE_PARENT_SCOPE" and refused["hint"]


def test_dotdot_into_a_parent_contract_folder_is_allowed(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = make_active_dir(str(tree / "outside"))
    _reach(monkeypatch, {PARENT: str(tree / "root")}).grant(
        "session", PARENT, outside.logical, write=False, granted_by="user"
    )
    child, refused = _for("../outside")
    assert refused is None and child.key == outside.key


def test_a_missing_directory_is_refused(code_parent: Path) -> None:
    _child, refused = _for("nope")
    assert refused is not None and refused["error"] == "INVALID_PATH"


def test_relative_contract_paths_join_the_child_directory(code_parent: Path) -> None:
    got = ChildContract.for_child(PARENT, active_dir="sub", contract={"access": [{"path": "data", "access": "read"}]})
    assert got is not None and got.access == ((os.path.join(str(code_parent / "sub"), "data"), "read"),)
    assert _for("", {"access": "x"})[1]["error"] == "invalid_contract"


# -- the spawn gate -------------------------------------------------------------------------------


def test_spawn_gate_calls_may_delegate_with_session_depth_and_effective_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import depth as d

    seen: dict[str, Any] = {}

    def may_delegate(depth: Any, config: Any, mode: Any) -> Any:
        seen.update(depth=depth, mode=mode)
        return None

    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: 2)
    monkeypatch.setattr(autonomy, "effective_mode", lambda sid, **kw: 1)
    monkeypatch.setattr(d, "may_delegate", may_delegate)
    assert spawn._spawn_gate(_ctx(), SimpleNamespace(max_delegation_depth=3)) == (2, None)
    assert seen == {"depth": 2, "mode": 1}


def test_mode_zero_refuses_every_spawn(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    monkeypatch.setattr(autonomy, "resolve", lambda sid, **kw: autonomy.ModeResolution(0, True, sid))
    _no_legacy(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("mode 0 minted a child"))
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    for result in (_call_task("t"), _call_task("t", background=False), _call_parallel([{"task": "t"}])):
        assert result["ok"] is False and result["error"] == "autonomy_mode_forbids_delegation"


def test_depth_cap_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig

    cap = ScigentConfig.from_env().max_delegation_depth
    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: cap)
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t", background=False)
    assert result["ok"] is False and result["error"] == "recursion_cap_exceeded"


# -- routing: never the legacy rail ---------------------------------------------------------------


def _call_task(task: str, **kw: Any) -> dict[str, Any]:
    # Run in a fresh Context so no ContextVar a test sets leaks into the next.
    return contextvars.copy_context().run(lambda: delegation_tools.delegate_task(task_brief=task, **kw))


def _call_parallel(briefs: list[Any]) -> dict[str, Any]:
    return contextvars.copy_context().run(lambda: delegation_tools.delegate_parallel(briefs=briefs))


def test_active_dir_dotdot_is_refused_synchronously(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("a refused brief was minted"))
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t", active_dir="../x")
    assert result["ok"] is False and result["error"] == "OUTSIDE_PARENT_SCOPE"


def test_background_task_is_a_width_one_fanout_inheriting_the_dir(
    monkeypatch: pytest.MonkeyPatch, code_parent: Path
) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    seen = _capture_submit(monkeypatch)
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t")
    assert result == {
        "ok": True,
        "background": True,
        "background_task_id": "bt0",
        "child_session_id": "c0",
        "status": "launching",
    }
    (call,) = seen
    ((idx, _brief, scope, route),) = call["routed"]
    assert idx == 0 and route.route == "fanout" and call.get("nested", False) is False
    assert scope["child_contract"].active_dir.key == make_active_dir(str(code_parent)).key


def test_foreground_task_runs_as_a_synchronous_fanout(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    from scigent.delegation import depth as d

    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    seen = _capture_submit(monkeypatch)
    monkeypatch.setattr(d, "capacity_refusal", lambda capacity=None: None)
    monkeypatch.setattr(spawn, "_await_nested_children", lambda ids, **kw: None)
    monkeypatch.setattr(delegation_tools, "get_delegation_result", lambda csid: {"ok": True, "child_session_id": csid})
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t", background=False, active_dir="sub")
    assert result == {"ok": True, "child_session_id": "c0"}
    ((_idx, _brief, scope, _route),) = seen[0]["routed"]
    assert scope["child_contract"].active_dir.key == make_active_dir(str(code_parent / "sub")).key


def test_legacy_fanout_mode_refuses_code_dev_delegation(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "legacy")
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("legacy mode reached the fan-out"))
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t")
    assert result["ok"] is False and result["error"] == "code_dev_requires_fanout" and result["rule"] == "R0"
    envelope = _call_parallel([{"task": "a"}])
    assert envelope["n_launched"] == 0
    assert envelope["refusals"][0]["error"] == "code_dev_requires_fanout"


def test_a_legacy_routed_persona_is_refused_not_run_inline(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("refused brief reached the fan-out"))
    monkeypatch.setattr(
        spawn, "route_brief", lambda brief, **kw: spawn.BriefRoute(kw.get("brief_index", 0), "legacy", "R2", "fresh")
    )
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t", background=False)
    assert result["ok"] is False and result["error"] == "code_dev_requires_fanout" and result["rule"] == "R2"


def test_parallel_refuses_bad_dirs_per_brief_and_routes_the_rest(
    monkeypatch: pytest.MonkeyPatch, code_parent: Path
) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    seen = _capture_submit(monkeypatch)
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    envelope = _call_parallel([{"task": "a", "active_dir": "../x"}, {"task": "b", "active_dir": "sub"}, {"task": "c"}])
    assert envelope["ok"] is True and envelope["n_launched"] == 2
    assert [r["brief_index"] for r in envelope["refusals"]] == [0]
    assert envelope["refusals"][0]["error"] == "OUTSIDE_PARENT_SCOPE"
    dirs = {idx: scope["child_contract"].active_dir.key for idx, _b, scope, _r in seen[0]["routed"]}
    assert dirs == {1: make_active_dir(str(code_parent / "sub")).key, 2: make_active_dir(str(code_parent)).key}


def test_non_code_parallel_still_uses_the_legacy_rail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "legacy")
    _fake_scope(monkeypatch, code_dev=False)
    launched: list[str] = []
    monkeypatch.setattr(
        spawn, "_launch_background_child", lambda **kw: launched.append(kw["task_brief"]) or {"ok": True}
    )
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    envelope = _call_parallel([{"task": "a"}])
    assert envelope["n_launched"] == 1 and launched == ["a"]


def test_a_non_code_child_carries_its_dir_and_contract_on_the_legacy_rail(
    monkeypatch: pytest.MonkeyPatch, code_parent: Path
) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "legacy")
    _fake_scope(monkeypatch, code_dev=False)
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(spawn, "_run_one_brief", lambda **kw: seen.append(kw) or {"ok": True, "pending": True})
    monkeypatch.setattr(spawn, "_launch_background_child", lambda **kw: seen.append(kw) or {"ok": True})
    contract = {"access": [{"path": "data", "access": "read"}]}
    assert _call_task("t", background=False, active_dir="sub", contract=contract)["ok"] is True
    assert _call_parallel([{"task": "a", "contract": contract}])["n_launched"] == 1
    inline, parallel = seen
    assert inline["contract"].active_dir.key == make_active_dir(str(code_parent / "sub")).key
    assert inline["contract"].access == ((os.path.join(str(code_parent / "sub"), "data"), "read"),)
    assert parallel["contract"].active_dir.key == make_active_dir(str(code_parent)).key
    assert parallel["contract"].access == ((os.path.join(str(code_parent), "data"), "read"),)


def test_a_malformed_contract_is_refused_before_a_child_exists(
    monkeypatch: pytest.MonkeyPatch, code_parent: Path
) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch, code_dev=False)
    monkeypatch.setattr(spawn, "resolve_parent_context", _ctx)
    result = _call_task("t", contract={"access": [{"path": "x", "access": "write"}]})
    assert result["ok"] is False and result["error"] == "invalid_contract" and result["hint"]
    envelope = _call_parallel([{"task": "a", "contract": {"access": "x"}}])
    assert envelope["n_launched"] == 0 and envelope["refusals"][0]["error"] == "invalid_contract"


def test_contract_parse_joins_relative_paths_and_rejects_bad_entries(tree: Path) -> None:
    assert ChildContract.parse(None) == ChildContract() == ChildContract.parse({})
    got = ChildContract.parse({"access": [{"path": "a", "access": "read_write"}]}, base=str(tree))
    assert got.access == ((os.path.join(str(tree), "a"), "read_write"),)
    for bad in ({"access": [{"path": "a", "access": "read"}]}, {"other": []}, {"access": [{"path": ""}]}, "x"):
        with pytest.raises(ValueError):
            ChildContract.parse(bad)


def test_a_contract_only_narrows_the_child_reach(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = _reach(monkeypatch)
    for name in ("root", "outside"):
        res.grant("session", PARENT, str(tree / name), write=True, granted_by="user")
    narrow = {"access": [{"path": str(tree / "root" / "sub"), "access": "read"}, {"path": str(tree), "access": "read"}]}
    ChildContract.parse(narrow).bind(object(), "child")
    keys = {(c.logical, c.write) for c in res.effective_contracts("child")}
    assert keys == {(str(tree / "root" / "sub"), False), (str(tree / "root"), False), (str(tree / "outside"), False)}
    ChildContract().bind(object(), "child2")  # empty: nothing recorded, the child inherits everything
    assert res._state.narrowing("child2") is None  # noqa: SLF001


# -- the minted child -------------------------------------------------------------------------------


def test_child_dispatch_context_binds_the_child_directory(tree: Path) -> None:
    host_dir = make_active_dir(str(tree / "root"))
    child_dir = make_active_dir(str(tree / "root" / "sub"))

    def under_host() -> tuple[Any, Any]:
        ad_context.set_active_dir(host_dir)
        code_ctx = spawn._child_dispatch_ctx("c1", None, depth=1, active_dir=child_dir)
        plain_ctx = spawn._child_dispatch_ctx("c2", None, depth=1)
        return code_ctx.run(ad_context.active_dir_or_none), plain_ctx.run(ad_context.active_dir_or_none)

    code_seen, plain_seen = contextvars.copy_context().run(under_host)
    assert code_seen == child_dir
    assert plain_seen is None  # a non-code child never inherits the delegating host's directory


def test_bind_writes_the_row_column(tree: Path) -> None:
    calls: list[tuple[str, str, str]] = []

    class DB:
        def set_session_active_dir(self, sid: str, logical: str) -> None:
            calls.append(("active_dir", sid, logical))

    child_dir = make_active_dir(str(tree / "root" / "sub"))
    ChildContract(active_dir=child_dir).bind(DB(), "c1")
    assert calls == [("active_dir", "c1", child_dir.logical)]
    ChildContract(active_dir=child_dir).bind(object(), "c2")  # no column yet: in-process binding only


def test_bind_stores_the_dir_and_the_narrowing(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = _reach(monkeypatch)
    stored: list[tuple[str, str]] = []

    class DB:
        def set_session_active_dir(self, sid: str, logical: str) -> None:
            stored.append((sid, logical))

    child_dir = make_active_dir(str(tree / "root"))
    ChildContract(active_dir=child_dir, access=((str(tree / "root"), "read"),)).bind(DB(), "child")
    assert stored == [("child", child_dir.logical)]
    assert [n.logical for n in res._state.narrowing("child")] == [str(tree / "root")]  # noqa: SLF001


def test_bind_raises_when_the_row_refuses(tree: Path) -> None:
    class DB:
        def set_session_active_dir(self, sid: str, logical: str) -> None:
            raise ValueError("outside parent")

    with pytest.raises(ValueError):
        ChildContract(active_dir=make_active_dir(str(tree / "root"))).bind(DB(), "c1")
