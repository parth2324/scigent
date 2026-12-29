"""WS3: the ``change_directory`` tool (result shape, Q1 bounds, a child never moves, seams, manifest)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from scigent.code_dev import x4_adapters
from scigent.code_dev.authority import AccessView, Scope
from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    BROKER_DENIED,
    CHANGE_DIRECTORY,
    INVALID_PATH,
    AccessContract,
    ActiveDir,
    dir_key,
)
from scigent.code_dev.workspace import cd_tool
from scigent.code_dev.workspace.active_dir import make_active_dir
from scigent.code_dev.workspace.cd_tool import (
    CD_NOT_SAVED,
    CHILD_DIR_FIXED,
    CODE_DEV_UNAVAILABLE,
    change_directory,
    change_directory_async,
)
from scigent.code_dev.workspace.context import bind_active_dir

SID = "sess_code1"


class FakeBackend:
    def __init__(self, view: AccessView | None, *, fail: bool = False) -> None:
        self.view = view
        self.fail = fail
        self.commits: list[tuple[str, ActiveDir, ActiveDir]] = []

    def access_view(self, session_id: str) -> AccessView | None:
        return self.view if session_id == SID else None

    def commit(self, session_id: str, previous: ActiveDir, new: ActiveDir) -> None:
        if self.fail:
            raise OSError("db locked")
        self.commits.append((session_id, previous, new))
        if self.view is not None:  # the real backend persists; the next call sees the new dir
            self.view = AccessView(session_id, new.logical, self.view.scope)


@pytest.fixture(autouse=True)
def _clean_seams():
    x4_adapters.reset()
    cd_tool.reset()
    yield
    x4_adapters.reset()
    cd_tool.reset()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for sub in ("repo/src/pkg", "repo/docs", "other/lib"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "repo" / "file.txt").write_text("x", encoding="utf-8")
    return tmp_path


def _L(p: Path) -> str:
    return make_active_dir(str(p)).logical


def _root_view(root: Path, cur: Path | None = None, contracts: tuple[AccessContract, ...] = ()) -> AccessView:
    return AccessView(SID, _L(cur or root), Scope.over(_L(root), contracts=contracts))


def _run(path: str, backend: FakeBackend) -> dict:
    return asyncio.run(change_directory_async(path, session_id=SID, backend=backend))


# --- result shape -----------------------------------------------------------------------------


def test_success_shape_and_commit(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    out = _run("src/pkg", be)
    assert out == {"ok": True, "active_dir": _L(tree / "repo/src/pkg"), "previous": _L(tree / "repo")}
    assert set(out) == {"ok", "active_dir", "previous"}
    ((sid, prev, new),) = be.commits
    assert sid == SID and prev.logical == _L(tree / "repo") and new.key == dir_key(tree / "repo/src/pkg")


def test_dotdot_and_chained_moves(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo", tree / "repo/src/pkg"))
    assert _run("..", be)["active_dir"] == _L(tree / "repo/src")
    assert _run("../docs", be) == {"ok": True, "active_dir": _L(tree / "repo/docs"), "previous": _L(tree / "repo/src")}
    assert len(be.commits) == 2


def test_absolute_path(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    assert _run(str(tree / "repo" / "docs"), be)["active_dir"] == _L(tree / "repo/docs")


def test_same_directory_is_ok_without_commit(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    assert _run(".", be) == {"ok": True, "active_dir": _L(tree / "repo"), "previous": _L(tree / "repo")}
    assert be.commits == []


def _assert_refusal(out: dict, code: str) -> None:
    assert out["ok"] is False and out["error"] == code
    assert set(out) == {"ok", "error", "hint", "path"}
    assert isinstance(out["hint"], str) and out["hint"]


# --- refusals ---------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "a\x00b"])
def test_unusable_spelling(tree: Path, bad: str) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    _assert_refusal(_run(bad, be), INVALID_PATH)
    assert be.commits == []


@pytest.mark.parametrize("target", ["nope", "file.txt"])
def test_not_a_directory(tree: Path, target: str) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    out = _run(target, be)
    _assert_refusal(out, INVALID_PATH)
    assert "list_dir" in out["hint"] and out["path"] == _L(tree / "repo" / target)
    assert be.commits == []


def test_unwired_or_non_code_session() -> None:
    _assert_refusal(asyncio.run(change_directory_async("x")), CODE_DEV_UNAVAILABLE)  # stub backend, no session
    be = FakeBackend(None)
    _assert_refusal(asyncio.run(change_directory_async("x", session_id=SID, backend=be)), CODE_DEV_UNAVAILABLE)
    _assert_refusal(asyncio.run(change_directory_async("x", session_id="", backend=be)), CODE_DEV_UNAVAILABLE)


def test_commit_failure_leaves_session_in_place(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"), fail=True)
    out = _run("docs", be)
    _assert_refusal(out, CD_NOT_SAVED)
    assert out["path"] == _L(tree / "repo/docs")


# --- Q1: root outside its scope needs a user contract ------------------------------------------


def test_root_outside_scope_asks_and_stub_broker_denies(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    out = _run("../other", be)
    _assert_refusal(out, ACCESS_CONTRACT_REQUIRED)
    assert be.commits == []


def test_root_outside_scope_allowed_when_user_approves(tree: Path) -> None:
    asked: list[x4_adapters.BrokerRequest] = []

    async def broker(req: x4_adapters.BrokerRequest) -> x4_adapters.BrokerAnswer:
        asked.append(req)
        return x4_adapters.BrokerAnswer(allowed=True)

    x4_adapters.install(broker=broker)
    be = FakeBackend(_root_view(tree / "repo"))
    assert _run("../other", be)["ok"] is True
    (req,) = asked
    assert req.category == "access_outside" and req.tool_name == CHANGE_DIRECTORY and req.session_id == SID


def test_root_inside_contract_needs_no_ask(tree: Path) -> None:
    async def broker(req):  # pragma: no cover - must not be called
        raise AssertionError("no ask expected")

    x4_adapters.install(broker=broker)
    other = tree / "other"
    contract = AccessContract(_L(other), dir_key(other), write=True, granted_at=time.time())
    be = FakeBackend(_root_view(tree / "repo", contracts=(contract,)))
    assert _run("../other/lib", be)["active_dir"] == _L(tree / "other/lib")


def test_root_cd_into_a_read_only_contract_asks_for_write(tree: Path) -> None:
    asked: list[x4_adapters.BrokerRequest] = []

    async def broker(req: x4_adapters.BrokerRequest) -> x4_adapters.BrokerAnswer:
        asked.append(req)
        return x4_adapters.BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="no")

    x4_adapters.install(broker=broker)
    other = tree / "other"
    contract = AccessContract(_L(other), dir_key(other), write=False, granted_at=time.time())
    be = FakeBackend(_root_view(tree / "repo", contracts=(contract,)))
    _assert_refusal(_run("../other/lib", be), ACCESS_CONTRACT_REQUIRED)
    (req,) = asked
    assert req.detail["write"] is True and be.commits == []


def test_broker_refusal_reason_does_not_change_the_code(tree: Path) -> None:
    async def broker(req):
        return x4_adapters.BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="user said no")

    x4_adapters.install(broker=broker)
    _assert_refusal(_run("../other", FakeBackend(_root_view(tree / "repo"))), ACCESS_CONTRACT_REQUIRED)


# --- a child's directory is fixed at spawn ---------------------------------------------------------


def _child_view(reach_root: Path, child_root: Path, cur: Path | None = None) -> AccessView:
    inherited = AccessContract(_L(reach_root), dir_key(reach_root), write=False, granted_at=time.time())
    scope = Scope.over(_L(child_root), contracts=(inherited,), is_child=True)
    return AccessView(SID, _L(cur or child_root), scope, agent_id="child")


@pytest.mark.parametrize("target", ["pkg", "..", "../../other"])
def test_a_child_never_moves(tree: Path, target: str) -> None:
    async def broker(req):  # pragma: no cover - must not be called
        raise AssertionError("a child's cd is refused, never asked")

    x4_adapters.install(broker=broker)
    be = FakeBackend(_child_view(tree / "repo", tree / "repo/src"))
    _assert_refusal(_run(target, be), CHILD_DIR_FIXED)
    assert be.commits == []


def test_symlink_escape_is_judged_by_real_path(tree: Path) -> None:
    link = tree / "repo" / "src" / "escape"
    try:
        link.symlink_to(tree / "other", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    async def broker(req):
        return x4_adapters.BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="no")

    x4_adapters.install(broker=broker)
    _assert_refusal(_run("escape", FakeBackend(_root_view(tree / "repo" / "src"))), ACCESS_CONTRACT_REQUIRED)


# --- Q5: cd changes nothing on disk, so mode 0 allows it -----------------------------------------


@pytest.mark.parametrize("mode", [0, 1, 2, 3, None])
def test_every_mode_allows_cd(tree: Path, mode: int | None) -> None:
    x4_adapters.install(mode=lambda _sid: mode)
    assert _run("src", FakeBackend(_root_view(tree / "repo")))["ok"] is True


# --- current directory source --------------------------------------------------------------------


def test_bound_context_var_wins_over_view(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    with bind_active_dir(make_active_dir(str(tree / "repo/src"))):
        out = _run("pkg", be)
    assert out == {"ok": True, "active_dir": _L(tree / "repo/src/pkg"), "previous": _L(tree / "repo/src")}


def test_cd_out_of_a_deleted_directory(tree: Path) -> None:
    gone = tree / "repo" / "gone"
    gone.mkdir()
    be = FakeBackend(_root_view(tree / "repo", gone))
    gone.rmdir()
    assert _run("..", be) == {"ok": True, "active_dir": _L(tree / "repo"), "previous": _L(gone)}


# --- the registered tool -------------------------------------------------------------------------


def test_sync_tool_entry_uses_installed_seams(tree: Path) -> None:
    be = FakeBackend(_root_view(tree / "repo"))
    cd_tool.install(backend=be, session_id=lambda: SID)
    assert not cd_tool.is_stubbed()
    assert change_directory({"path": "src"})["active_dir"] == _L(tree / "repo/src")
    assert change_directory(path="..")["active_dir"] == _L(tree / "repo")


def test_sync_tool_entry_inside_a_running_loop(tree: Path) -> None:
    cd_tool.install(backend=FakeBackend(_root_view(tree / "repo")), session_id=lambda: SID)

    async def main() -> dict:
        return change_directory({"path": "docs"})

    assert asyncio.run(main())["active_dir"] == _L(tree / "repo/docs")


def test_sync_tool_never_raises_on_bad_args() -> None:
    out = change_directory({"path": "x", "bogus": 1})
    assert out["ok"] is False


def test_input_schema_requires_path() -> None:
    schema = change_directory.input_schema
    assert schema["required"] == ["path"]
    assert set(schema["properties"]) == {"path"}


def test_manifest_loads_and_points_at_the_tool() -> None:
    from scigent.tools.format import ToolManifest
    from scigent.tools.inventory import family_for

    path = Path(cd_tool.__file__).resolve().parents[2] / "tools" / "_bundled" / "code_dev" / "change_directory.yaml"
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    m = ToolManifest.from_yaml_file(path)
    assert m.name == CHANGE_DIRECTORY
    assert m.impl == "scigent.code_dev.workspace.cd_tool:change_directory"
    assert m.volatile is True and m.compute_class == "local"
    family_for(m.category)  # category is in the closed taxonomy
    module, _, attr = m.impl.partition(":")
    import importlib

    assert getattr(importlib.import_module(module), attr) is change_directory
