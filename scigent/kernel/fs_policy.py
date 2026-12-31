"""Protected write paths: the hard-deny trees, Scigent's own state and agent settings files.

:func:`is_protected_write_path` is the floor the session reach (:mod:`scigent.workspace.access`)
applies to every write, whatever a session was granted: the live ``scigent`` package tree and the
system roots (:data:`DENY_PREFIXES`; on Windows also ``SystemRoot``, ``ProgramFiles`` and
``ProgramFiles(x86)``, KR-5), Scigent's own authorization state (:func:`is_scigent_state_path`) and
agent settings files. ``ProgramData`` is deliberately absent: a machine-wide install may put
``SCIGENT_HOME`` under it. Secret *reads* are a separate list with its own home:
:mod:`scigent.kernel.secret_paths`.

**Agent settings files** (this module is their one home): ``.claude/settings.json`` and
``.claude/settings.local.json`` — any ``.claude/settings*.json`` — are refused wherever they sit. The
Claude Code worker loads project settings from its cwd, so such a file could carry an ``env`` block
(``ANTHROPIC_BASE_URL``, ``HTTPS_PROXY``), hooks or an ``apiKeyHelper`` past the env-file denylist and
the worker env scrub. The rule is basename-shaped (location-independent); ``command_policy`` pairs
:data:`AGENT_SETTINGS_TOKEN` with write verbs/redirections for the shell (string-level, so only where
the command names the file).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

import scigent

# Protected prefixes denied regardless of any grant (defense in depth). The live package tree is
# included so no reach, present or future, can write into the running install.
_POSIX_DENY_PREFIXES: tuple[Path, ...] = (
    Path("/etc"),
    Path("/private/etc"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/boot"),
    Path("/System"),
)


def _windows_deny_prefixes(environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """KR-5: the Windows system trees, from the live environment where it names them.

    ``SystemRoot``/``windir`` locate the OS tree and ``ProgramFiles``/``ProgramFiles(x86)``/
    ``ProgramW6432`` the install trees; the conventional ``C:\\`` spellings are kept as a
    floor so a scrubbed environment still protects them. Only meaningful on Windows (``os.name ==
    "nt"``) — on POSIX a ``C:\\Windows`` string is a relative path and never a system root.
    """
    env = os.environ if environ is None else environ
    # No ``ProgramData``: it may legitimately hold a machine-wide SCIGENT_HOME (see module docstring).
    raw = [r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)"]
    for name in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        val = (env.get(name) or "").strip()
        if val:
            raw.append(val)
    out: list[Path] = []
    for r in raw:
        p = Path(os.path.realpath(r))
        if p not in out:
            out.append(p)
    return tuple(out)


#: The hard-deny write prefixes: the one home. ``workspace/access.py`` imports this name rather than
#: keeping its own list.
DENY_PREFIXES: tuple[Path, ...] = (
    Path(os.path.realpath(Path(scigent.__file__).parent)),  # the installed scigent/ package
    *_POSIX_DENY_PREFIXES,
    *(_windows_deny_prefixes() if os.name == "nt" else ()),
)
#: Former private spelling, kept as an alias of the same object for existing importers.
_DENY_PREFIXES = DENY_PREFIXES


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


# Scigent's own authorization and config state under SCIGENT_HOME: persona and tool manifests (home,
# per-user and per-project), the role marker, quarantine and the home env file. Skill roots stay writable.
_STATE_NAMES = frozenset({"agents", "tools", "role", "quarantine", ".env"})


# The environment the state roots come from; they are re-resolved only when one of these changes.
_STATE_ROOTS_ENV = ("SCIGENT_HOME", "SCIGENT_LAUNCHER_DATA_DIR", "APPDATA", "XDG_CONFIG_HOME", "HOME", "USERPROFILE")
_state_keys_cache: tuple[tuple[str | None, ...], tuple[str, str]] | None = None
_deny_keys_cache: tuple[tuple[Path, ...], tuple[str, ...]] | None = None


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(path))


def _key_within(key: str, root: str) -> bool:
    return key == root or key.startswith(root.rstrip(os.sep) + os.sep)


def _state_keys() -> tuple[str, str]:
    """The settings folder and SCIGENT_HOME as realpath'd, case-folded keys, cached per environment."""
    global _state_keys_cache
    env = tuple(os.environ.get(k) for k in _STATE_ROOTS_ENV)
    hit = _state_keys_cache
    if hit is not None and hit[0] == env:
        return hit[1]
    from scigent.runtime.autonomy import settings_dir

    keys = (_key(settings_dir()), _key(os.environ.get("SCIGENT_HOME") or Path.home() / ".scigent"))
    _state_keys_cache = (env, keys)
    return keys


def deny_keys() -> tuple[str, ...]:
    """:data:`DENY_PREFIXES` as case-folded keys, both as written and realpath'd (resolved once)."""
    global _deny_keys_cache
    hit = _deny_keys_cache
    if hit is None or hit[0] is not DENY_PREFIXES:
        keys = dict.fromkeys(k for p in DENY_PREFIXES for k in (os.path.normcase(os.path.abspath(p)), _key(p)))
        hit = _deny_keys_cache = (DENY_PREFIXES, tuple(keys))
    return hit[1]


def is_scigent_state_path(path: str | os.PathLike[str], *, real: str | None = None) -> bool:
    """True if ``path`` (realpath-resolved, or ``real`` when the caller already resolved it) is Scigent's own
    authorization state: the settings folder (``permissions.json``, autonomy settings) or a manifest, role or
    quarantine root under SCIGENT_HOME."""
    settings, home = _state_keys()
    key = os.path.normcase(os.path.realpath(path) if real is None else real)
    if _key_within(key, settings):
        return True
    if key == home or not _key_within(key, home):
        return False
    parts = [p for p in re.split(r"[\\/]+", key[len(home.rstrip(os.sep)) :]) if p]
    if parts[0] in _STATE_NAMES:
        return True
    if len(parts) < 3 or parts[0] != "users":
        return False
    manifests = ("agents", "tools")
    return parts[2] in manifests or (len(parts) > 4 and parts[2] == "projects" and parts[4] in manifests)


def is_protected_write_path(path: str | os.PathLike[str], *, real: str | None = None) -> bool:
    """True if no tool may write ``path`` whatever the session's reach: an agent settings file, a
    :data:`DENY_PREFIXES` tree or Scigent's own state (:func:`is_scigent_state_path`); ``real`` is the
    caller's ``realpath(path)`` when it has one."""
    if real is None:
        try:
            real = os.path.realpath(path)
        except (OSError, ValueError):
            return True  # cannot resolve: fail closed
    if is_agent_settings_path(path, real=real):
        return True
    key = os.path.normcase(real)
    return any(_key_within(key, bad) for bad in deny_keys()) or is_scigent_state_path(real, real=real)


# Agent settings files (see the module docstring). ``settings`` + any ``.local``-style infix +
# ``.json``, directly under a ``.claude`` directory. Compared case-folded; on Windows the trailing
# dots/spaces and an NTFS stream suffix (``settings.json::$DATA``) the filesystem ignores are dropped
# first, so ``settings.json.`` cannot slip past.
_AGENT_SETTINGS_DIR = ".claude"
_AGENT_SETTINGS_NAME_RE = re.compile(r"settings[\w.-]*\.json")

# The shell-side token, matched by ``command_policy`` against the normalized (lowercased) command: a
# ``.claude`` directory followed by a settings file, or the ``.claude`` directory itself as a whole
# token (``mv staged .claude`` would drop a prepared settings file into place).
AGENT_SETTINGS_TOKEN = r"\.claude(?:[\\/]+settings[\w.-]*\.json|[\\/]?(?=$|[\s\"';&|)<>]))"


def _canon_component(name: str) -> str:
    low = name.lower()
    if os.name == "nt":
        low = low.split(":", 1)[0].rstrip(" .")
    return low


def _is_agent_settings_parts(path: str) -> bool:
    parts = re.split(r"[\\/]+", path.rstrip("\\/"))
    if len(parts) < 2:
        return False
    return _canon_component(parts[-2]) == _AGENT_SETTINGS_DIR and bool(
        _AGENT_SETTINGS_NAME_RE.fullmatch(_canon_component(parts[-1]))
    )


def is_agent_settings_path(
    path: str | os.PathLike[str], *, cwd: str | os.PathLike[str] | None = None, real: str | None = None
) -> bool:
    """True if ``path`` — lexically OR after symlink resolution — is a ``.claude/settings*.json``.

    A relative ``path`` resolves against ``cwd`` (the worker's cwd), else this process's cwd; ``real`` is
    the caller's ``realpath`` of an absolute ``path`` when it has one.
    """
    raw = os.fspath(path)
    if not raw:
        return False
    if not os.path.isabs(raw):
        raw = os.path.join(os.fspath(cwd) if cwd else os.getcwd(), raw)
        real = None
    cands = [os.path.normpath(raw)]
    try:
        cands.append(os.path.realpath(raw) if real is None else real)
    except (OSError, ValueError):
        return True  # cannot resolve: fail closed
    return any(_is_agent_settings_parts(c) for c in cands)


def is_within_any(target: str | Path, roots: Iterable[Path]) -> bool:
    """True if ``target`` (realpath-resolved) lies inside any of ``roots``.

    Positive-only containment primitive for the epic-f writers (``skill_manage``), so the
    realpath + membership rule has one home. Callers needing the protected-prefix denylist
    apply :func:`is_protected_write_path` separately.

    ``roots`` are realpath-resolved here too, so a pre-realpath'd root is handled idempotently
    and a writer may pass a raw config root. A caller passing a *symlinked, non-realpath'd* root therefore gets
    the symlink's resolved-target semantics — intended, but worth stating.
    """
    real = Path(os.path.realpath(target))
    return any(_is_within(real, Path(os.path.realpath(r))) for r in roots)
