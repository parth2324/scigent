"""Find the shell the bash daemon drives, and convert paths for it (plan 03 3.4, build item DV4).

Windows: Git Bash, the same shell Claude Code's own Bash tool uses, so model habits carry over.
Search order: ``CLAUDE_CODE_GIT_BASH_PATH``, then the Git install (next to ``git`` on ``PATH``, then
the usual install folders), then ``bash`` on ``PATH``. ``%SystemRoot%\\System32\\bash.exe`` is the WSL
launcher, not Git Bash, and is never chosen. PowerShell is not offered.

POSIX: ``/bin/bash``, falling back to ``/bin/sh`` (flavor ``sh``: the framing is POSIX, only the
commands a model writes lose their bashisms).

No shell found means the ``contract_bash`` tool is hidden ("works or hidden"); :func:`discover_shell`
returns ``None`` and never raises.

Paths: Git Bash (MSYS) accepts ``C:/x`` in most places, but ``/c/x`` is its native spelling and
is what :func:`to_shell_path` produces for every path the daemon itself puts on a command line.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Literal

ShellFlavor = Literal["bash", "sh"]

GIT_BASH_ENV = "CLAUDE_CODE_GIT_BASH_PATH"

_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/]?(.*)$", re.DOTALL)
_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?:/(.*))?$", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ShellSpec:
    """One usable shell executable."""

    path: str
    flavor: ShellFlavor
    msys: bool  # Git Bash / MSYS: paths are converted with :func:`to_shell_path`
    source: str  # how it was found: "env", "git", "install", "path", "posix"

    @property
    def argv(self) -> list[str]:
        """The command line that starts one persistent, non-interactive, profile-free shell."""
        if self.flavor == "bash":
            return [self.path, "--noprofile", "--norc"]
        return [self.path]


def _is_wsl_launcher(path: str, env: Mapping[str, str]) -> bool:
    root = env.get("SystemRoot") or env.get("SYSTEMROOT") or r"C:\Windows"
    try:
        p = os.path.normcase(os.path.abspath(path))
        r = os.path.normcase(os.path.abspath(root))
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r + os.sep)


def _git_install_candidates(env: Mapping[str, str], which: Callable[[str], str | None]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    git = which("git")
    if git:
        # <Git>\cmd\git.exe or <Git>\bin\git.exe or <Git>\mingw64\bin\git.exe
        p = PureWindowsPath(git)
        for up in (p.parent.parent, p.parent.parent.parent):
            out.append((str(up / "bin" / "bash.exe"), "git"))
    for var in ("ProgramFiles", "PROGRAMFILES", "ProgramW6432", "ProgramFiles(x86)", "PROGRAMFILES(X86)"):
        base = env.get(var)
        if base:
            out.append((str(PureWindowsPath(base) / "Git" / "bin" / "bash.exe"), "install"))
    local = env.get("LOCALAPPDATA")
    if local:
        out.append((str(PureWindowsPath(local) / "Programs" / "Git" / "bin" / "bash.exe"), "install"))
    out.append((r"C:\Program Files\Git\bin\bash.exe", "install"))
    return out


def discover_shell(
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    is_file: Callable[[str], bool] | None = None,
) -> ShellSpec | None:
    """Return the shell to use, or ``None`` when there is none. Pure apart from the injected probes."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if which is None:
        path_var = env.get("PATH")

        def which(name: str) -> str | None:
            return shutil.which(name, path=path_var)

    is_file = os.path.isfile if is_file is None else is_file

    if platform == "win32":
        explicit = (env.get(GIT_BASH_ENV) or "").strip().strip('"')
        if explicit and is_file(explicit):
            return ShellSpec(explicit, "bash", True, "env")
        seen: set[str] = set()
        for cand, source in _git_install_candidates(env, which):
            key = cand.lower()
            if key in seen:
                continue
            seen.add(key)
            if is_file(cand):
                return ShellSpec(cand, "bash", True, source)
        found = which("bash")
        if found and is_file(found) and not _is_wsl_launcher(found, env):
            return ShellSpec(found, "bash", True, "path")
        return None

    for cand, flavor in (("/bin/bash", "bash"), ("/usr/bin/bash", "bash"), ("/bin/sh", "sh")):
        if is_file(cand):
            return ShellSpec(cand, flavor, False, "posix")  # type: ignore[arg-type]
    found = which("bash")
    if found and is_file(found):
        return ShellSpec(found, "bash", False, "path")
    return None


_cache_lock = threading.Lock()
_cached: tuple[ShellSpec | None] | None = None


def cached_shell() -> ShellSpec | None:
    """:func:`discover_shell` against the live environment, computed once per process."""
    global _cached
    with _cache_lock:
        if _cached is None:
            _cached = (discover_shell(),)
        return _cached[0]


def reset_cache() -> None:
    global _cached
    with _cache_lock:
        _cached = None


def to_shell_path(path: str | os.PathLike[str], spec: ShellSpec) -> str:
    """Spell a native path the way the shell wants it on a command line.

    MSYS: ``C:\\a\\b`` -> ``/c/a/b``, ``\\\\srv\\share\\x`` -> ``//srv/share/x``, other backslashes
    become slashes. POSIX shells get the path unchanged.
    """
    s = os.fspath(path)
    if not spec.msys:
        return s
    if s.startswith(("\\\\", "//")):
        return "//" + s[2:].replace("\\", "/")
    m = _DRIVE_RE.match(s)
    if m:
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return f"/{m.group(1).lower()}/{rest}" if rest else f"/{m.group(1).lower()}/"
    return s.replace("\\", "/")


def from_shell_path(path: str, spec: ShellSpec) -> str:
    """Inverse of :func:`to_shell_path` for ``/c/...`` and ``//srv/...`` spellings (MSYS only)."""
    if not spec.msys:
        return path
    m = _MSYS_DRIVE_RE.match(path)
    if m:
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{m.group(1).upper()}:\\{rest}"
    if path.startswith("//"):
        return "\\\\" + path[2:].replace("/", "\\")
    if _DRIVE_RE.match(path):
        return path.replace("/", "\\")
    return path


__all__ = [
    "GIT_BASH_ENV",
    "ShellFlavor",
    "ShellSpec",
    "cached_shell",
    "discover_shell",
    "from_shell_path",
    "reset_cache",
    "to_shell_path",
]
