"""A delegated child's run_python sees only its reach, secrets stay closed in the sandbox for everyone,
and a child's Bash cannot leave its reach with ``cd ..`` or a variable-led path. No model, no CLI."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.bio_tools.code.sandbox import PythonSandbox, _make_safe_open
from scigent.code_dev import authority as A
from scigent.code_dev.interfaces import OUTSIDE_PARENT_SCOPE
from scigent.kernel.command_policy import path_arguments
from scigent.kernel.fs_policy import WritePolicy
from scigent.kernel.gates import ToolGate
from scigent.permissions.access import AccessResolver
from scigent.permissions.state import PermissionState


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    d = {name: (tmp_path / name).resolve() for name in ("cwd", "art", "ext", "outside", "home")}
    for p in d.values():
        p.mkdir()
    monkeypatch.chdir(d["cwd"])
    monkeypatch.setenv("SCIGENT_HOME", str(d["home"]))
    monkeypatch.setenv("SCIGENT_ARTIFACTS_ROOT", str(d["outside"]))
    for name in ("cwd", "outside", "ext"):
        (d[name] / "f.txt").write_text(name, encoding="utf-8")
    return d


def _open(sandbox: PythonSandbox):
    return sandbox._namespace["__builtins__"]["open"]  # noqa: SLF001


def test_child_sandbox_reads_and_writes_only_its_reach(world) -> None:
    reach = lambda: ((), (str(world["ext"]),))  # noqa: E731
    child = _open(PythonSandbox(artifact_dir=str(world["art"]), reach=reach, child=True))
    with child(world["ext"] / "f.txt") as fh:
        assert fh.read() == "ext"
    with child(world["art"] / "out.txt", "w") as fh:
        fh.write("ok")
    for denied in (world["cwd"] / "f.txt", world["outside"] / "f.txt", world["home"] / "x"):
        with pytest.raises(PermissionError):
            child(denied)
    with pytest.raises(PermissionError):
        child(world["ext"] / "new.txt", "w")


def test_root_sandbox_keeps_its_fixed_read_roots(world) -> None:
    root = _open(PythonSandbox(artifact_dir=str(world["art"]), reach=lambda: ((), ())))
    with root(world["cwd"] / "f.txt") as fh:
        assert fh.read() == "cwd"
    with root(world["outside"] / "f.txt") as fh:
        assert fh.read() == "outside"


def test_sandbox_refuses_secret_paths_even_inside_its_reach(world) -> None:
    (world["ext"] / ".env").write_text("TOKEN=x", encoding="utf-8")
    safe_open = _make_safe_open([world["art"]], [], lambda: ((str(world["ext"]),), (str(world["ext"]),)))
    with pytest.raises(PermissionError, match="secret"):
        safe_open(world["ext"] / ".env")
    with pytest.raises(PermissionError, match="secret"):
        safe_open(world["ext"] / ".env", "w")


def test_path_arguments_see_parent_dirs_and_variable_led_paths() -> None:
    anchor = os.path.abspath(os.sep)
    assert path_arguments("cd .. && cd .. && type secrets.txt") == ("..",)
    assert path_arguments("pushd up; ls ..") == ("up", "..")
    assert path_arguments("cat $HOME/notes.txt") == (os.path.join(anchor, "$HOME/notes.txt"),)
    assert path_arguments(r"type %USERPROFILE%\x.txt") == (os.path.join(anchor, r"%USERPROFILE%\x.txt"),)
    assert path_arguments("cd $HOME") == (os.path.join(anchor, "$HOME"),)
    assert path_arguments("for f in *.csv; do wc -l $f; done") == ()


def _resolver(world: dict[str, Path]) -> AccessResolver:
    res = AccessResolver(
        PermissionState.memory(),
        ancestors=lambda sid: ["root"] if sid == "kid" else [],
        active_dir_of=lambda sid: str(world["art"]),
    )
    res.grant("session", "root", str(world["ext"]), write=False, granted_by="user")
    return res


@pytest.mark.parametrize("command", ["cd .. && cat f.txt", "cat $HOME/f.txt", "cd %USERPROFILE%"])
def test_child_bash_cannot_escape_through_parent_dirs_or_variables(world, command: str) -> None:
    res = _resolver(world)
    gate = ToolGate(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["art"],), cwd=world["art"]),
        reach=lambda path, write: res.check("kid", path, write=write),
    )
    d = gate.decide("Bash", {"command": command})
    assert (d.allow, d.result_summary) == (False, "layer0:reach-deny")

    scope = A.Scope.over(str(world["art"]), is_child=True)
    view = A.AccessView(session_id="kid", active_dir=str(world["art"]), scope=scope)
    decision = A.check("bash", None, view, 3, command=command, shell_class="read_only")
    assert decision.verdict == "deny" and decision.code == OUTSIDE_PARENT_SCOPE


def test_root_bash_with_variable_paths_is_not_refused_by_reach(world) -> None:
    res = _resolver(world)
    gate = ToolGate(
        consequential=set(),
        reviewer_enabled=False,
        write_policy=WritePolicy(roots=(world["art"],), cwd=world["art"]),
        reach=lambda path, write: res.check("root", path, write=write),
    )
    assert gate.decide("Bash", {"command": "cd .. && cat $HOME/f.txt"}).allow
