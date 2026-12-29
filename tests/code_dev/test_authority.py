"""RT1: code-dev authority matrix (op x inside/outside root x protected prefix x mode; Q1/Q2/Q5)."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

import scigent
from scigent.code_dev import authority as A
from scigent.code_dev import x4_adapters as X
from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    BROKER_DENIED,
    ERROR_CODES,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
    PROTECTED_PATH,
    AccessContract,
    dir_key,
)

MODES = (None, 0, 1, 2, 3)
PKG = os.path.realpath(Path(scigent.__file__).parent)


@pytest.fixture(autouse=True)
def _reset_adapters():
    X.reset()
    yield
    X.reset()


def contract(path: Path | str, *, write: bool) -> AccessContract:
    p = os.path.normpath(os.fspath(path))
    return AccessContract(logical=p, key=dir_key(p), write=write, granted_at=time.time())


def view(scope: A.Scope, active: Path | str | None = None) -> A.AccessView:
    first = scope.contracts[0].logical if scope.contracts else None
    return A.AccessView(session_id="s1", active_dir=os.fspath(active or first or os.getcwd()), scope=scope)


@pytest.fixture()
def tree(tmp_path: Path) -> dict[str, Path]:
    d = {
        "root": tmp_path / "proj",
        "sub": tmp_path / "proj" / "pkg",
        "deep": tmp_path / "proj" / "pkg" / "deep",
        "sib": tmp_path / "proj" / "other",
        "outside": tmp_path / "elsewhere",
        "ro": tmp_path / "readonly_lib",
        "rw": tmp_path / "shared_rw",
    }
    for p in d.values():
        p.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------------------------
# Root session matrix
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", ["read", "cd", "write"])
def test_root_inside_root_is_allowed_in_every_mode(tree, op, mode) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    for target in (tree["root"], tree["sub"], tree["deep"] / "f.py"):
        assert A.check(op, str(target), v, mode).verdict == "allow"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", ["read", "cd", "write"])
def test_root_outside_needs_a_user_contract_even_at_mode_3(tree, op, mode) -> None:
    d = A.check(op, str(tree["outside"] / "x.py"), view(A.Scope.over(str(tree["root"]))), mode)
    assert d.verdict == "ask"
    assert d.category == "access_outside"
    assert d.code == ACCESS_CONTRACT_REQUIRED


def test_sibling_prefix_is_not_inside(tmp_path: Path) -> None:
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj2").mkdir()
    d = A.check("write", str(tmp_path / "proj2" / "a.py"), view(A.Scope.over(str(tmp_path / "proj"))), 3)
    assert d.verdict == "ask"


@pytest.mark.parametrize("mode", MODES)
def test_contracts_cover_folder_and_subfolders(tree, mode) -> None:
    s = A.Scope.over(str(tree["root"]), contracts=(contract(tree["ro"], write=False), contract(tree["rw"], write=True)))
    v = view(s)
    nested_ro = tree["ro"] / "a" / "b" / "m.py"
    nested_rw = tree["rw"] / "a" / "b" / "m.py"
    assert A.check("read", str(nested_ro), v, mode).allowed
    cd_ro = A.check("cd", str(tree["ro"] / "a"), v, mode)
    assert (cd_ro.verdict, cd_ro.category) == ("ask", "access_outside")  # the active dir is read-write
    assert A.check("cd", str(tree["rw"] / "a"), v, mode).allowed
    w = A.check("write", str(nested_ro), v, mode)
    assert (w.verdict, w.category) == ("ask", "access_outside")  # read contract does not grant write
    assert A.check("write", str(nested_rw), v, mode).allowed


@pytest.mark.parametrize("mode", MODES)
def test_protected_prefix_write_is_denied_inside_root_and_under_a_write_contract(mode) -> None:
    repo = os.path.dirname(PKG)
    target = os.path.join(PKG, "kernel", "new_mod.py")
    for s in (A.Scope.over(repo), A.Scope(contracts=(contract(PKG, write=True),))):
        d = A.check("write", target, view(s, repo), mode)
        assert (d.verdict, d.code) == ("deny", PROTECTED_PATH)
    # reads of the same file inside the active dir stay allowed (the prefix guards writes)
    assert A.check("read", target, view(A.Scope.over(repo)), mode).allowed


def test_protected_prefixes_come_from_fs_policy() -> None:
    from scigent.kernel import fs_policy

    assert A.protected_prefixes() == tuple(os.fspath(p) for p in fs_policy._DENY_PREFIXES)


@pytest.mark.skipif(os.name != "nt", reason="Windows system tree")
def test_windows_system_tree_write_denied_even_under_contract() -> None:
    windir = os.environ.get("SystemRoot") or r"C:\Windows"
    s = A.Scope(contracts=(contract(windir, write=True),))
    d = A.check("write", os.path.join(windir, "x.txt"), view(s, windir), 3)
    assert d.code == PROTECTED_PATH


@pytest.mark.skipif(os.name == "nt", reason="POSIX system tree")
def test_posix_system_tree_write_denied_even_under_contract() -> None:
    s = A.Scope(contracts=(contract("/etc", write=True),))
    assert A.check("write", "/etc/passwd", view(s, "/etc"), 3).code == PROTECTED_PATH


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_agent_settings_file_write_denied_inside_root(tree, name) -> None:
    target = tree["root"] / ".claude" / name
    d = A.check("write", str(target), view(A.Scope.over(str(tree["root"]))), 3)
    assert d.code == PROTECTED_PATH


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive paths")
def test_windows_case_is_ignored(tree) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    assert A.check("write", str(tree["sub"]).upper() + "\\a.py", v, 1).allowed


def test_dotdot_escape_is_judged_after_normalization(tree) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    escaped = os.path.join(str(tree["sub"]), "..", "..", "elsewhere", "x.py")
    assert A.check("write", escaped, v, 3).verdict == "ask"
    inside = os.path.join(str(tree["sub"]), "..", "other", "x.py")
    assert A.check("write", inside, v, 3).allowed


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_symlink_out_of_root_is_outside(tree) -> None:
    link = tree["root"] / "link_out"
    try:
        os.symlink(tree["outside"], link, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted")
    d = A.check("write", str(link / "x.py"), view(A.Scope.over(str(tree["root"]))), 3)
    assert d.verdict == "ask"


@pytest.mark.parametrize("bad", ["", "relative/x.py", "a\x00b", None, 42])
@pytest.mark.parametrize("op", ["read", "write", "cd"])
def test_unusable_paths_deny_invalid_path(tree, op, bad) -> None:
    d = A.check(op, bad, view(A.Scope.over(str(tree["root"]))), 1)
    assert (d.verdict, d.code) == ("deny", INVALID_PATH)


def test_unknown_op_denies(tree) -> None:
    assert A.check("delete", str(tree["root"]), view(A.Scope.over(str(tree["root"]))), 1).verdict == "deny"  # type: ignore[arg-type]


def test_cd_never_widens_authority(tree) -> None:
    """The active dir is only the cwd: a session whose cwd is elsewhere still owns only its root."""
    s = A.Scope.over(str(tree["root"]), contracts=(contract(tree["ro"], write=False),))
    v = view(s, active=tree["ro"])
    assert A.check("write", str(tree["ro"] / "x.py"), v, 3).verdict == "ask"


def test_scope_without_root_owns_nothing(tree) -> None:
    d = A.check("read", str(tree["root"]), view(A.Scope(), tree["root"]), 1)
    assert d.code == ACCESS_CONTRACT_REQUIRED


# --------------------------------------------------------------------------------------------
# Children: their reach arrives inherited and narrowed; outside it is denied, never asked
# --------------------------------------------------------------------------------------------


@pytest.fixture()
def child(tree):
    return A.Scope.over(
        str(tree["sub"]),
        contracts=(contract(tree["ro"], write=False), contract(tree["rw"], write=True)),
        is_child=True,
    )


@pytest.mark.parametrize("mode", MODES)
def test_child_inside_its_reach(child, tree, mode) -> None:
    v = view(child)
    for op in ("read", "cd", "write"):
        assert A.check(op, str(tree["deep"] / "x.py"), v, mode).allowed
        assert A.check(op, str(tree["rw"] / "x.py"), v, mode).allowed
    assert A.check("read", str(tree["ro"] / "a.py"), v, mode).allowed


@pytest.mark.parametrize("mode", MODES)
def test_child_outside_its_reach_is_denied_not_asked(child, tree, mode) -> None:
    v = view(child)
    for target in (tree["root"], tree["sib"] / "x.py", tree["outside"] / "x.py"):
        for op in ("read", "cd", "write"):
            d = A.check(op, str(target), v, mode)
            assert (d.verdict, d.code) == ("deny", OUTSIDE_PARENT_SCOPE)
    d = A.check("write", str(tree["ro"] / "x.py"), v, mode)
    assert (d.verdict, d.code) == ("deny", OUTSIDE_PARENT_SCOPE)


def test_child_bash_path_arguments_outside_its_reach_are_denied(child, tree) -> None:
    v = view(child)
    inside = A.check("bash", None, v, 1, command=f'cat "{tree["ro"] / "a.py"}"', shell_class="read_only")
    assert inside.allowed
    d = A.check("bash", None, v, 1, command=f'cat "{tree["outside"] / "a.py"}"', shell_class="read_only")
    assert (d.verdict, d.code) == ("deny", OUTSIDE_PARENT_SCOPE)
    assert A.check("bash", None, v, 1, command="cat ../../elsewhere/a.py", shell_class="read_only").code == (
        OUTSIDE_PARENT_SCOPE
    )


# --------------------------------------------------------------------------------------------
# bash
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_bash_read_only_allowed_in_every_mode(tree, mode) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    assert A.check("bash", None, v, mode, command="ls -la", shell_class="read_only").allowed


@pytest.mark.parametrize("cls", ["verify", "mutating", "destructive", None])
@pytest.mark.parametrize("mode", MODES)
def test_bash_non_read_only_asks_only_at_mode_0(tree, mode, cls) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    d = A.check("bash", None, v, mode, command="python -m pytest", shell_class=cls)
    if mode == 0:
        assert (d.verdict, d.category) == ("ask", "shell")
    else:
        assert d.allowed


@pytest.mark.parametrize("mode", MODES)
def test_bash_command_policy_runs_first(tree, mode) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    d = A.check("bash", None, v, mode, command="rm -rf /", shell_class="read_only")
    assert (d.verdict, d.code) == ("deny", A.COMMAND_DENIED)
    assert A.check("bash", None, v, mode, command="   ").code == A.COMMAND_DENIED


def test_bash_cwd_follows_the_read_rule(tree, child) -> None:
    root_v = view(A.Scope.over(str(tree["root"])))
    d = A.check("bash", str(tree["outside"]), root_v, 1, command="ls", shell_class="read_only")
    assert d.category == "access_outside"
    d = A.check("bash", str(tree["outside"]), view(child), 1, command="ls", shell_class="read_only")
    assert d.code == OUTSIDE_PARENT_SCOPE


def test_out_of_range_modes_read_as_unknown(tree) -> None:
    v = view(A.Scope.over(str(tree["root"])))
    for mode in (True, 7, -1, "0"):
        assert A.check("bash", None, v, mode, command="make", shell_class="mutating").allowed  # type: ignore[arg-type]


def test_codes_are_pinned_error_codes() -> None:
    assert {ACCESS_CONTRACT_REQUIRED, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH, INVALID_PATH} <= ERROR_CODES
    assert A.COMMAND_DENIED not in ERROR_CODES  # moves to interfaces in Wave 5; update this test then


# --------------------------------------------------------------------------------------------
# authorize(): broker, persisted mode, telemetry
# --------------------------------------------------------------------------------------------


@pytest.fixture()
def denies(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(A.events, "emit_authority_deny", lambda **kw: seen.append(kw))
    return seen


def run(coro):
    return asyncio.run(coro)


def test_authorize_allow_skips_broker(tree, denies) -> None:
    calls: list = []

    async def broker(req):
        calls.append(req)
        return X.BrokerAnswer(allowed=False)

    X.install(broker=broker)
    d = run(
        A.authorize(
            "write", str(tree["sub"] / "a.py"), view(A.Scope.over(str(tree["root"]))), tool_name="code_write_file"
        )
    )
    assert d.allow and not calls and not denies


def test_authorize_stub_broker_denies_with_code_and_event(tree, denies) -> None:
    d = run(
        A.authorize(
            "write", str(tree["outside"] / "a.py"), view(A.Scope.over(str(tree["root"]))), tool_name="code_write_file"
        )
    )
    assert not d.allow
    assert d.reason.startswith(ACCESS_CONTRACT_REQUIRED + ":")
    assert "permission broker not available" in d.reason
    assert denies == [{"session_id": "s1", "op": "write", "reason": ACCESS_CONTRACT_REQUIRED}]


def test_authorize_broker_grant_allows_and_sees_the_request(tree, denies) -> None:
    seen: list[X.BrokerRequest] = []

    async def broker(req):
        seen.append(req)
        return X.BrokerAnswer(allowed=True)

    X.install(broker=broker, mode=lambda sid: 1)
    target = str(tree["sib"] / "a.py")
    d = run(A.authorize("write", target, view(A.Scope.over(str(tree["sub"]))), tool_name="code_edit"))
    assert d.allow and not denies
    (req,) = seen
    assert (req.category, req.tool_name, req.path, req.session_id) == (
        "access_outside",
        "code_edit",
        os.path.normpath(target),
        "s1",
    )


def test_authorize_reads_persisted_mode(tree, denies) -> None:
    async def broker(req):
        return X.BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="user said no")

    v = view(A.Scope.over(str(tree["root"])))
    X.install(broker=broker, mode=lambda sid: 0)
    d = run(A.authorize("bash", None, v, tool_name="bash", command="make", shell_class="mutating"))
    assert not d.allow and "user said no" in d.reason
    X.install(mode=lambda sid: 2)
    assert run(A.authorize("bash", None, v, tool_name="bash", command="make", shell_class="mutating")).allow


def test_authorize_hard_deny_never_asks(tree, denies) -> None:
    async def broker(req):  # would allow anything
        return X.BrokerAnswer(allowed=True)

    X.install(broker=broker)
    child = A.Scope.over(str(tree["sub"]), is_child=True)
    d = run(A.authorize("write", str(tree["outside"] / "a.py"), view(child), tool_name="code_edit", mode=3))
    assert not d.allow and d.reason.startswith(OUTSIDE_PARENT_SCOPE)
    assert denies[0]["reason"] == OUTSIDE_PARENT_SCOPE


def test_check_result_is_not_a_policy_decision() -> None:
    from scigent.kernel.policy_types import Decision

    assert not isinstance(A._ALLOW, Decision)
    assert not hasattr(A.AuthorityDecision("ask"), "allow")
