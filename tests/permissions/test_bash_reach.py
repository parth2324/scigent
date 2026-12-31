"""A delegated child's shell cannot leave its reach with ``cd ..`` or a variable-led path. No model, no CLI."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.kernel import command_policy
from scigent.kernel.command_policy import path_arguments
from scigent.permissions.state import PermissionState
from scigent.workspace import authority as A
from scigent.workspace.access import AccessResolver
from scigent.workspace.errors import COMMAND_DENIED, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH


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
    view = A.AccessView(session_id="kid", active_dir=str(world["art"]), resolver=res)
    decision = A.check("bash", None, view, 3, command=command)
    assert decision.verdict == "deny" and decision.code == OUTSIDE_PARENT_SCOPE


def test_root_bash_with_variable_paths_is_not_refused_by_reach(world) -> None:
    view = A.AccessView(session_id="root", active_dir=str(world["art"]), resolver=_resolver(world))
    assert A.check("bash", None, view, 3, command="cd .. && cat $HOME/f.txt").verdict != "deny"


def test_bash_path_arguments_are_best_effort() -> None:
    args = path_arguments('grep -r foo "/data/a b.txt" ./rel ../up --out=/x/y 2>/dev/null https://h/p plain')
    assert args == ("/data/a b.txt", "./rel", "../up", "/x/y")


def test_child_bash_writes_and_reads_back_its_artifact_dir(world) -> None:
    root_art = world["outside"] / "root"
    arts = {"root": root_art, "kid": root_art / "kid"}
    arts["kid"].mkdir(parents=True)
    res = AccessResolver(
        PermissionState.memory(),
        ancestors=lambda sid: ["root"] if sid == "kid" else [],
        active_dir_of=lambda sid: str(world["art"]),
        artifact_dir_of=lambda sid: str(arts[sid]),
    )
    out = arts["kid"] / "x.csv"
    view = A.AccessView(session_id="kid", active_dir=str(world["art"]), resolver=res)
    assert A.check("bash", None, view, 3, command=f"python make.py --out {out}").allowed
    assert A.check("read", str(out), view, 3).allowed
    assert A.check("write", str(out), view, 3).allowed
    assert A.check("read", str(root_art / "y.csv"), view, 3).code == OUTSIDE_PARENT_SCOPE


@pytest.mark.parametrize(
    "command",
    ["cat {home}/quarantine/report.txt", "python -c \"open('{home}/.env').read()\"", "cp '{home}/.env' ."],
)
def test_root_bash_never_reaches_a_secret_path(world, command: str) -> None:
    view = A.AccessView(session_id="root", active_dir=str(world["art"]), resolver=_resolver(world))
    decision = A.check("bash", None, view, 3, command=command.format(home=world["home"].as_posix()))
    assert decision.verdict == "deny" and decision.code == PROTECTED_PATH


def test_bash_soul_violation_is_denied_even_when_command_policy_allows(world) -> None:
    view = A.AccessView(session_id="root", active_dir=str(world["art"]), resolver=_resolver(world))
    command = 'python -c "import matplotlib.pyplot as plt; plt.plot([1]); plt.show()"'
    assert command_policy.evaluate_command(command, allowed_roots=view.write_roots()).allow
    decision = A.check("bash", None, view, 3, command=command)
    assert decision.verdict == "deny" and decision.code == COMMAND_DENIED and "ARTIFACT_DIR" in decision.reason
    assert A.check("bash", None, view, 3, command="python plot.py").allowed
