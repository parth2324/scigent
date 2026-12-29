"""Wave 5 item I7: code-dev delegation (owner decisions Q2, Q4, Q5; X3).

* children inherit the parent's current directory and can only narrow it; ``..`` reaches only as far
  as the parent's own privileges (write root + access contracts); refusals are synchronous;
* the spawn gate is ``code_dev.workspace.depth.may_delegate`` fed by ``delegation.depth.session_depth``
  and ``runtime.autonomy.effective_mode``; mode 0 refuses every spawn;
* a code-dev child never takes the legacy rail (a ``delegate_task`` is a B fan-out of width 1);
* the child's directory is stored on its row, bound in its dispatch Context and shown in its brief.

Mocks only: no model, no CLI, no fan-out process.
"""

from __future__ import annotations

import contextvars
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.code_dev import session_dir
from scigent.code_dev.interfaces import ActiveDir
from scigent.code_dev.workspace import context as ad_context
from scigent.code_dev.workspace.active_dir import make_active_dir
from scigent.delegation import spawn
from scigent.runtime import autonomy

PARENT = "parent-session"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for rel in ("root/sub/deep", "root/x", "outside"):
        (tmp_path / rel).mkdir(parents=True)
    return tmp_path


def _install_rows(rows: dict[str, dict[str, Any]]) -> None:
    session_dir.install(session_dir.SessionDirectory(rows.get, ttl_s=0.0))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Any:
    prev = session_dir.install(session_dir.SessionDirectory(lambda _sid: None, ttl_s=0.0))
    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: 0)
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "fresh")
    yield
    session_dir.install(prev)


@pytest.fixture
def code_parent(tree: Path) -> Path:
    root = tree / "root"
    _install_rows({PARENT: {"active_dir": str(root), "write_root": str(root)}})
    return root


def _ctx() -> dict[str, Any]:
    return {"parent_session_id": PARENT, "parent_tools": [], "parent_declared_tool_scope": None}


def _no_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a code-dev child reached the legacy rail")

    for name in ("_run_one_brief", "_spawn_background_child", "_launch_background_child", "_launch_in_host_child"):
        monkeypatch.setattr(spawn, name, boom)


def _fake_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        spawn,
        "_resolve_child_scope",
        lambda **kw: {"child_tools": [], "child_agent_id": "delegated_worker", "child_manifest": None},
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


def test_non_code_parent_is_unchanged_and_refuses_an_active_dir() -> None:
    assert spawn._child_active_dir(_ctx(), "") == (None, None, None)
    child, parent, refused = spawn._child_active_dir(_ctx(), "sub")
    assert child is None and parent is None
    assert refused is not None and refused["error"] == "active_dir_unsupported" and refused["hint"]


def test_default_inherits_the_parent_directory(code_parent: Path) -> None:
    child, parent, refused = spawn._child_active_dir(_ctx(), "")
    assert refused is None
    assert isinstance(child, ActiveDir) and child.key == make_active_dir(str(code_parent)).key
    assert parent.key == child.key


def test_a_subdirectory_narrows(code_parent: Path) -> None:
    child, _parent, refused = spawn._child_active_dir(_ctx(), "sub/deep")
    assert refused is None
    assert child.key == make_active_dir(str(code_parent / "sub" / "deep")).key


@pytest.mark.parametrize("requested", ["../x", "..", "../outside", "../../outside"])
def test_dotdot_beyond_the_parent_privileges_is_refused(code_parent: Path, requested: str) -> None:
    child, _parent, refused = spawn._child_active_dir(_ctx(), requested)
    assert child is None
    assert refused is not None and refused["error"] == "OUTSIDE_PARENT_SCOPE" and refused["hint"]


def test_dotdot_within_the_parent_write_root_is_allowed(tree: Path) -> None:
    # The parent moved into ./sub; its write root (its privileges) is still ./root.
    _install_rows({PARENT: {"active_dir": str(tree / "root" / "sub"), "write_root": str(tree / "root")}})
    child, _parent, refused = spawn._child_active_dir(_ctx(), "../x")
    assert refused is None
    assert child.key == make_active_dir(str(tree / "root" / "x")).key


def test_dotdot_into_a_parent_contract_folder_is_allowed(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.code_dev import x4_adapters
    from scigent.code_dev.interfaces import AccessContract

    outside = make_active_dir(str(tree / "outside"))
    grant = AccessContract(logical=outside.logical, key=outside.key, write=False, granted_at=0.0)
    monkeypatch.setattr(x4_adapters, "get_access_contracts", lambda sid: (grant,) if sid == PARENT else ())
    _install_rows({PARENT: {"active_dir": str(tree / "root"), "write_root": str(tree / "root")}})
    child, _parent, refused = spawn._child_active_dir(_ctx(), "../outside")
    assert refused is None and child.key == outside.key


def test_a_missing_directory_is_refused(code_parent: Path) -> None:
    _child, _parent, refused = spawn._child_active_dir(_ctx(), "nope")
    assert refused is not None and refused["error"] == "INVALID_PATH"


def test_child_brief_line_is_the_turn_context_line(code_parent: Path) -> None:
    child, parent, _ = spawn._child_active_dir(_ctx(), "sub")
    line = spawn._child_dir_brief_line({"child_active_dir": child, "parent_active_dir": parent}, "delegated_worker")
    assert line == f"Active directory: {child.logical} (inside parent's ./sub)"
    assert spawn._child_dir_brief_line({}, "delegated_worker") is None


# -- the spawn gate -------------------------------------------------------------------------------


def test_spawn_gate_calls_may_delegate_with_session_depth_and_effective_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.code_dev.workspace import depth as cd_depth

    seen: dict[str, Any] = {}

    def may_delegate(row: Any, config: Any, mode: Any, *, observed_depth: Any = None) -> Any:
        seen.update(row=row, mode=mode, observed_depth=observed_depth)
        return None

    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: 2)
    monkeypatch.setattr(autonomy, "effective_mode", lambda sid, **kw: 1)
    monkeypatch.setattr(cd_depth, "may_delegate", may_delegate)
    assert spawn._spawn_gate(_ctx(), SimpleNamespace(max_delegation_depth=3)) == (2, None)
    assert seen == {"row": {"session_id": PARENT}, "mode": 1, "observed_depth": 2}


def test_mode_zero_refuses_every_spawn(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    monkeypatch.setattr(autonomy, "resolve", lambda sid, **kw: autonomy.ModeResolution(0, True, sid))
    _no_legacy(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("mode 0 minted a child"))
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    for result in (_call_task("t"), _call_task("t", background=False), _call_parallel([{"task": "t"}])):
        assert result["ok"] is False and result["error"] == "autonomy_mode_forbids_delegation"


def test_depth_cap_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig

    cap = ScigentConfig.from_env().max_delegation_depth
    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: cap)
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    result = _call_task("t", background=False)
    assert result["ok"] is False and result["error"] == "recursion_cap_exceeded"


# -- routing: never the legacy rail ---------------------------------------------------------------


def _call_task(task: str, **kw: Any) -> dict[str, Any]:
    # Run in a fresh Context so no ContextVar a test sets leaks into the next.
    return contextvars.copy_context().run(lambda: spawn.delegate_task(task_brief=task, **kw))


def _call_parallel(briefs: list[Any]) -> dict[str, Any]:
    return contextvars.copy_context().run(lambda: spawn.delegate_parallel(briefs=briefs))


def test_active_dir_dotdot_is_refused_synchronously(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("a refused brief was minted"))
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    result = _call_task("t", active_dir="../x")
    assert result["ok"] is False and result["error"] == "OUTSIDE_PARENT_SCOPE"


def test_background_task_is_a_width_one_fanout_inheriting_the_dir(
    monkeypatch: pytest.MonkeyPatch, code_parent: Path
) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    seen = _capture_submit(monkeypatch)
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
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
    assert scope["child_active_dir"].key == make_active_dir(str(code_parent)).key


def test_foreground_task_runs_as_a_synchronous_fanout(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    from scigent.delegation import depth as d

    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    seen = _capture_submit(monkeypatch)
    monkeypatch.setattr(d, "capacity_refusal", lambda capacity=None: None)
    monkeypatch.setattr(spawn, "_await_nested_children", lambda ids, **kw: None)
    monkeypatch.setattr(spawn, "get_delegation_result", lambda csid: {"ok": True, "child_session_id": csid})
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    result = _call_task("t", background=False, active_dir="sub")
    assert result == {"ok": True, "child_session_id": "c0"}
    ((_idx, _brief, scope, _route),) = seen[0]["routed"]
    assert scope["child_active_dir"].key == make_active_dir(str(code_parent / "sub")).key


def test_legacy_fanout_mode_refuses_code_dev_delegation(monkeypatch: pytest.MonkeyPatch, code_parent: Path) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "legacy")
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    monkeypatch.setattr(spawn, "_submit_fanout", lambda **kw: pytest.fail("legacy mode reached the fan-out"))
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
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
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    result = _call_task("t", background=False)
    assert result["ok"] is False and result["error"] == "code_dev_requires_fanout" and result["rule"] == "R2"


def test_parallel_refuses_bad_dirs_per_brief_and_routes_the_rest(
    monkeypatch: pytest.MonkeyPatch, code_parent: Path
) -> None:
    _no_legacy(monkeypatch)
    _fake_scope(monkeypatch)
    seen = _capture_submit(monkeypatch)
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    envelope = _call_parallel([{"task": "a", "active_dir": "../x"}, {"task": "b", "active_dir": "sub"}, {"task": "c"}])
    assert envelope["ok"] is True and envelope["n_launched"] == 2
    assert [r["brief_index"] for r in envelope["refusals"]] == [0]
    assert envelope["refusals"][0]["error"] == "OUTSIDE_PARENT_SCOPE"
    dirs = {idx: scope["child_active_dir"].key for idx, _b, scope, _r in seen[0]["routed"]}
    assert dirs == {1: make_active_dir(str(code_parent / "sub")).key, 2: make_active_dir(str(code_parent)).key}


def test_non_code_parallel_still_uses_the_legacy_rail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_FANOUT_MODE", "legacy")
    _fake_scope(monkeypatch)
    launched: list[str] = []
    monkeypatch.setattr(
        spawn, "_launch_background_child", lambda **kw: launched.append(kw["task_brief"]) or {"ok": True}
    )
    monkeypatch.setattr(spawn, "_resolve_parent_context", _ctx)
    envelope = _call_parallel([{"task": "a"}])
    assert envelope["n_launched"] == 1 and launched == ["a"]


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


def test_persist_child_active_dir_writes_the_row_columns(tree: Path) -> None:
    calls: list[tuple[str, str, str]] = []

    class DB:
        def set_session_active_dir(self, sid: str, logical: str) -> None:
            calls.append(("active_dir", sid, logical))

        def set_session_write_root(self, sid: str, logical: str) -> None:
            calls.append(("write_root", sid, logical))
            raise ValueError("write root must narrow")  # tolerated: narrower authority, never wider

    child_dir = make_active_dir(str(tree / "root" / "sub"))
    spawn._persist_child_active_dir(DB(), "c1", child_dir)
    assert calls == [("active_dir", "c1", child_dir.logical), ("write_root", "c1", child_dir.logical)]
    spawn._persist_child_active_dir(object(), "c2", child_dir)  # no column yet: in-process binding only


def test_persist_child_active_dir_raises_when_the_row_refuses(tree: Path) -> None:
    class DB:
        def set_session_active_dir(self, sid: str, logical: str) -> None:
            raise ValueError("outside parent")

    with pytest.raises(ValueError):
        spawn._persist_child_active_dir(DB(), "c1", make_active_dir(str(tree / "root")))
