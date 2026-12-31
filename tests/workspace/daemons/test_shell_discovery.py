"""DV4: shell discovery and path conversion (pure, no shell needed)."""

from __future__ import annotations

import pytest

from scigent.workspace.daemons.shell_discovery import (
    GIT_BASH_ENV,
    ShellSpec,
    discover_shell,
    from_shell_path,
    to_shell_path,
)

MSYS = ShellSpec(r"C:\Git\bin\bash.exe", "bash", True, "env")
POSIX = ShellSpec("/bin/bash", "bash", False, "posix")


def _probe(files: set[str], which_map: dict[str, str] | None = None):
    which_map = which_map or {}
    lowered = {f.lower() for f in files}
    return {"which": which_map.get, "is_file": lambda p: p.lower() in lowered}


def test_windows_env_var_wins():
    env = {GIT_BASH_ENV: r'"D:\tools\git\bin\bash.exe"', "ProgramFiles": r"C:\Program Files"}
    spec = discover_shell(
        env, platform="win32", **_probe({r"D:\tools\git\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"})
    )
    assert spec == ShellSpec(r"D:\tools\git\bin\bash.exe", "bash", True, "env")
    assert spec.argv == [r"D:\tools\git\bin\bash.exe", "--noprofile", "--norc"]


def test_windows_env_var_missing_file_falls_through_to_git_on_path():
    env = {GIT_BASH_ENV: r"D:\nope\bash.exe"}
    probe = _probe({r"E:\PortableGit\bin\bash.exe"}, {"git": r"E:\PortableGit\cmd\git.exe"})
    spec = discover_shell(env, platform="win32", **probe)
    assert spec is not None and spec.path.lower() == r"e:\portablegit\bin\bash.exe" and spec.source == "git"


def test_windows_git_under_mingw64_bin():
    probe = _probe({r"E:\G\bin\bash.exe"}, {"git": r"E:\G\mingw64\bin\git.exe"})
    spec = discover_shell({}, platform="win32", **probe)
    assert spec is not None and spec.path.lower() == r"e:\g\bin\bash.exe"


def test_windows_install_folders():
    env = {"LOCALAPPDATA": r"C:\Users\u\AppData\Local"}
    probe = _probe({r"C:\Users\u\AppData\Local\Programs\Git\bin\bash.exe"})
    spec = discover_shell(env, platform="win32", **probe)
    assert spec is not None and spec.source == "install" and spec.msys


def test_windows_never_picks_the_wsl_launcher():
    env = {"SystemRoot": r"C:\Windows"}
    probe = _probe({r"C:\Windows\System32\bash.exe"}, {"bash": r"C:\Windows\System32\bash.exe"})
    assert discover_shell(env, platform="win32", **probe) is None


def test_windows_bash_on_path_last():
    env = {"SystemRoot": r"C:\Windows"}
    probe = _probe({r"C:\msys64\usr\bin\bash.exe"}, {"bash": r"C:\msys64\usr\bin\bash.exe"})
    spec = discover_shell(env, platform="win32", **probe)
    assert spec is not None and spec.source == "path"


def test_windows_nothing_found_is_none():
    assert discover_shell({}, platform="win32", **_probe(set())) is None


def test_posix_bash_then_sh():
    spec = discover_shell({}, platform="linux", **_probe({"/bin/bash", "/bin/sh"}))
    assert spec == ShellSpec("/bin/bash", "bash", False, "posix")
    sh = discover_shell({}, platform="linux", **_probe({"/bin/sh"}))
    assert sh is not None and sh.flavor == "sh" and sh.argv == ["/bin/sh"]
    assert discover_shell({}, platform="linux", **_probe(set())) is None


@pytest.mark.parametrize(
    ("native", "shell"),
    [
        (r"C:\Users\me\repo", "/c/Users/me/repo"),
        ("D:/x/y z", "/d/x/y z"),
        ("C:\\", "/c/"),
        (r"\\srv\share\dir", "//srv/share/dir"),
        ("rel\\path", "rel/path"),
    ],
)
def test_msys_path_conversion(native, shell):
    assert to_shell_path(native, MSYS) == shell


def test_msys_round_trip_and_pwd_w_form():
    assert from_shell_path("/c/Users/me/repo", MSYS) == r"C:\Users\me\repo"
    assert from_shell_path("//srv/share/dir", MSYS) == r"\\srv\share\dir"
    assert from_shell_path("C:/Users/me", MSYS) == r"C:\Users\me"  # `pwd -W` spelling
    assert from_shell_path("/usr/bin", MSYS) == "/usr/bin"


def test_posix_paths_unchanged():
    assert to_shell_path("/home/u/x", POSIX) == "/home/u/x"
    assert from_shell_path("/home/u/x", POSIX) == "/home/u/x"
