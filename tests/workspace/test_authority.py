"""The workspace authority matrix (op x inside/outside reach x protected path x mode; Q1/Q2/Q5)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from support.workspace_views import fixed_view

import scigent
from scigent.workspace import authority as A
from scigent.workspace import step_mode
from scigent.workspace.errors import (
    ACCESS_CONTRACT_REQUIRED,
    COMMAND_DENIED,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
    PROTECTED_PATH,
    WORKSPACE_ERROR_CODES,
)

MODES = (None, 0, 1, 2, 3)
PKG = os.path.realpath(Path(scigent.__file__).parent)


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


def view(root: Path | str, **kw) -> A.AccessView:
    return fixed_view("s1", root, **kw)


# --------------------------------------------------------------------------------------------
# Root session matrix
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", ["read", "write"])
def test_root_inside_its_reach_is_allowed_in_every_mode(tree, op, mode) -> None:
    v = view(tree["root"])
    for target in (tree["root"], tree["sub"], tree["deep"] / "f.py"):
        assert A.check(op, str(target), v, mode).verdict == "allow"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("op", ["read", "write"])
def test_root_outside_needs_a_user_contract_even_at_mode_3(tree, op, mode) -> None:
    d = A.check(op, str(tree["outside"] / "x.py"), view(tree["root"]), mode)
    assert (d.verdict, d.category, d.code) == ("ask", "access_outside", ACCESS_CONTRACT_REQUIRED)


def test_sibling_prefix_is_not_inside(tmp_path: Path) -> None:
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj2").mkdir()
    assert A.check("write", str(tmp_path / "proj2" / "a.py"), view(tmp_path / "proj"), 3).verdict == "ask"


@pytest.mark.parametrize("mode", MODES)
def test_contracts_cover_folder_and_subfolders(tree, mode) -> None:
    v = view(tree["root"], grants=[(tree["ro"], False), (tree["rw"], True)])
    nested_ro = tree["ro"] / "a" / "b" / "m.py"
    assert A.check("read", str(nested_ro), v, mode).allowed
    w = A.check("write", str(nested_ro), v, mode)
    assert (w.verdict, w.category) == ("ask", "access_outside")  # a read contract does not grant write
    assert A.check("write", str(tree["rw"] / "a" / "b" / "m.py"), v, mode).allowed


@pytest.mark.parametrize("mode", MODES)
def test_protected_prefix_write_is_denied_inside_the_reach(mode) -> None:
    repo = os.path.dirname(PKG)
    target = os.path.join(PKG, "kernel", "new_mod.py")
    d = A.check("write", target, view(repo), mode)
    assert (d.verdict, d.code) == ("deny", PROTECTED_PATH)
    assert A.check("read", target, view(repo), mode).allowed  # the prefix guards writes


@pytest.mark.skipif(os.name != "nt", reason="Windows system tree")
def test_windows_system_tree_write_denied(tree) -> None:
    windir = os.environ.get("SystemRoot") or r"C:\Windows"
    assert A.check("write", os.path.join(windir, "x.txt"), view(tree["root"]), 3).code == PROTECTED_PATH


@pytest.mark.skipif(os.name == "nt", reason="POSIX system tree")
def test_posix_system_tree_write_denied(tree) -> None:
    assert A.check("write", "/etc/passwd", view(tree["root"]), 3).code == PROTECTED_PATH


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_agent_settings_file_write_denied_inside_the_reach(tree, name) -> None:
    target = tree["root"] / ".claude" / name
    assert A.check("write", str(target), view(tree["root"]), 3).code == PROTECTED_PATH


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive paths")
def test_windows_case_is_ignored(tree) -> None:
    assert A.check("write", str(tree["sub"]).upper() + "\\a.py", view(tree["root"]), 1).allowed


def test_dotdot_escape_is_judged_after_normalization(tree) -> None:
    v = view(tree["root"])
    assert A.check("write", os.path.join(str(tree["sub"]), "..", "..", "elsewhere", "x.py"), v, 3).verdict == "ask"
    assert A.check("write", os.path.join(str(tree["sub"]), "..", "other", "x.py"), v, 3).allowed


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_symlink_out_of_the_reach_is_outside(tree) -> None:
    link = tree["root"] / "link_out"
    try:
        os.symlink(tree["outside"], link, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted")
    assert A.check("write", str(link / "x.py"), view(tree["root"]), 3).verdict == "ask"


@pytest.mark.parametrize("bad", ["", "relative/x.py", "a\x00b", None, 42])
@pytest.mark.parametrize("op", ["read", "write"])
def test_unusable_paths_deny_invalid_path(tree, op, bad) -> None:
    d = A.check(op, bad, view(tree["root"]), 1)
    assert (d.verdict, d.code) == ("deny", INVALID_PATH)


def test_unknown_op_denies(tree) -> None:
    assert A.check("delete", str(tree["root"]), view(tree["root"]), 1).verdict == "deny"  # type: ignore[arg-type]


def test_the_base_dir_never_widens_the_reach(tree) -> None:
    v = view(tree["root"], cur=tree["ro"], grants=[(tree["ro"], False)])
    assert A.check("write", str(tree["ro"] / "x.py"), v, 3).verdict == "ask"


def test_view_is_none_without_a_base_dir() -> None:
    from scigent.permissions.state import PermissionState
    from scigent.workspace.access import AccessResolver

    res = AccessResolver(PermissionState(None), ancestors=lambda _s: [], active_dir_of=lambda _s: None)
    assert A.view("s1", resolver=res) is None
    assert A.view("", resolver=res) is None


# --------------------------------------------------------------------------------------------
# Children: their reach arrives inherited and narrowed; outside it is denied, never asked
# --------------------------------------------------------------------------------------------


@pytest.fixture()
def child(tree) -> A.AccessView:
    return view(tree["sub"], child=True, grants=[(tree["ro"], False), (tree["rw"], True)])


@pytest.mark.parametrize("mode", MODES)
def test_child_inside_its_reach(child, tree, mode) -> None:
    for op in ("read", "write"):
        assert A.check(op, str(tree["deep"] / "x.py"), child, mode).allowed
        assert A.check(op, str(tree["rw"] / "x.py"), child, mode).allowed
    assert A.check("read", str(tree["ro"] / "a.py"), child, mode).allowed


@pytest.mark.parametrize("mode", MODES)
def test_child_outside_its_reach_is_denied_not_asked(child, tree, mode) -> None:
    for target in (tree["root"], tree["sib"] / "x.py", tree["outside"] / "x.py"):
        for op in ("read", "write"):
            d = A.check(op, str(target), child, mode)
            assert (d.verdict, d.code) == ("deny", OUTSIDE_PARENT_SCOPE)
    d = A.check("write", str(tree["ro"] / "x.py"), child, mode)
    assert (d.verdict, d.code) == ("deny", OUTSIDE_PARENT_SCOPE)


def test_child_bash_path_arguments_outside_its_reach_are_denied(child, tree) -> None:
    assert A.check("bash", None, child, 1, command=f'cat "{tree["ro"] / "a.py"}"').allowed
    d = A.check("bash", None, child, 1, command=f'cat "{tree["outside"] / "a.py"}"')
    assert (d.verdict, d.code) == ("deny", OUTSIDE_PARENT_SCOPE)
    assert A.check("bash", None, child, 1, command="cat ../../elsewhere/a.py").code == OUTSIDE_PARENT_SCOPE


# --------------------------------------------------------------------------------------------
# bash
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_bash_read_only_allowed_in_every_mode(tree, mode) -> None:
    assert A.check("bash", None, view(tree["root"]), mode, command="ls -la").allowed


@pytest.mark.parametrize("command", ["python -m pytest", "make", "ls > out.txt"])
@pytest.mark.parametrize("mode", MODES)
def test_bash_non_read_only_asks_only_at_mode_0(tree, mode, command) -> None:
    d = A.check("bash", None, view(tree["root"]), mode, command=command)
    if mode == 0:
        assert (d.verdict, d.category) == ("ask", "shell")
    else:
        assert d.allowed


@pytest.mark.parametrize("mode", MODES)
def test_bash_command_policy_runs_first(tree, mode) -> None:
    v = view(tree["root"])
    assert (A.check("bash", None, v, mode, command="rm -rf /").code) == COMMAND_DENIED
    assert A.check("bash", None, v, mode, command="   ").code == COMMAND_DENIED


def test_bash_is_fuse_scoped(tree) -> None:
    d = A.check("bash", None, view(tree["root"]), 3, command="find / -name '*.gmt'")
    assert d.code == COMMAND_DENIED and "FILESYSTEM SCOPE REFUSED" in d.reason


def test_bash_cwd_follows_the_read_rule(tree, child) -> None:
    assert A.check("bash", str(tree["outside"]), view(tree["root"]), 1, command="ls").category == "access_outside"
    assert A.check("bash", str(tree["outside"]), child, 1, command="ls").code == OUTSIDE_PARENT_SCOPE


def test_out_of_range_modes_read_as_unknown(tree) -> None:
    for mode in (True, 7, -1, "0"):
        assert A.check("bash", None, view(tree["root"]), mode, command="make").allowed  # type: ignore[arg-type]


def test_codes_are_workspace_error_codes() -> None:
    assert {ACCESS_CONTRACT_REQUIRED, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH, INVALID_PATH, COMMAND_DENIED} <= (
        WORKSPACE_ERROR_CODES
    )


# --------------------------------------------------------------------------------------------
# authorize(): broker, configured mode, telemetry
# --------------------------------------------------------------------------------------------


@pytest.fixture()
def denies(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(A.events, "emit_authority_deny", lambda **kw: seen.append(kw))
    return seen


@pytest.fixture()
def asks(monkeypatch):
    """Every broker ask, answered from ``answers`` (default: no)."""
    seen: list[dict] = []
    answers: list[tuple[bool, str]] = []

    async def ask(session_id, category, **kw):
        seen.append({"session_id": session_id, "category": category, **kw})
        return answers.pop(0) if answers else (False, "user said no")

    monkeypatch.setattr(A, "ask_broker", ask)
    return seen, answers


def run(coro):
    return asyncio.run(coro)


def test_authorize_allow_skips_the_broker(tree, denies, asks) -> None:
    d = run(A.authorize("write", str(tree["sub"] / "a.py"), view(tree["root"]), tool_name="contract_write_file", mode=1))
    assert d.allow and not asks[0] and not denies


def test_authorize_refused_ask_denies_with_code_and_event(tree, denies, asks) -> None:
    d = run(A.authorize("write", str(tree["outside"] / "a.py"), view(tree["root"]), tool_name="contract_write_file"))
    assert not d.allow and d.reason.startswith(ACCESS_CONTRACT_REQUIRED + ":") and "user said no" in d.reason
    assert denies == [{"session_id": "s1", "op": "write", "reason": ACCESS_CONTRACT_REQUIRED}]


def test_authorize_broker_grant_allows_and_sees_the_request(tree, denies, asks) -> None:
    seen, answers = asks
    answers.append((True, ""))
    target = str(tree["sib"] / "a.py")
    assert run(A.authorize("write", target, view(tree["sub"]), tool_name="contract_edit", mode=1)).allow and not denies
    (req,) = seen
    assert (req["category"], req["tool_name"], req["path"], req["session_id"], req["write"]) == (
        "access_outside",
        "contract_edit",
        os.path.normpath(target),
        "s1",
        True,
    )


def test_authorize_reads_the_configured_mode(tree, denies, asks, monkeypatch) -> None:
    v = view(tree["root"])
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    d = run(A.authorize("bash", None, v, tool_name="contract_bash", command="make"))
    assert not d.allow and "user said no" in d.reason and asks[0][0]["category"] == "shell"
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 2)
    assert run(A.authorize("bash", None, v, tool_name="contract_bash", command="make")).allow


def test_authorize_hard_deny_never_asks(tree, denies, asks) -> None:
    child = view(tree["sub"], child=True)
    d = run(A.authorize("write", str(tree["outside"] / "a.py"), child, tool_name="contract_edit", mode=3))
    assert not d.allow and d.reason.startswith(OUTSIDE_PARENT_SCOPE) and not asks[0]
    assert denies[0]["reason"] == OUTSIDE_PARENT_SCOPE


def test_check_result_is_not_a_policy_decision() -> None:
    from scigent.kernel.policy_types import Decision

    assert not isinstance(A._ALLOW, Decision)
    assert not hasattr(A.AuthorityDecision("ask"), "allow")
