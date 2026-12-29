"""Write-path sandbox (d1) — confine the worker's Write/Edit/NotebookEdit targets.

``WritePolicy.check_write`` is the realpath-allowlist that the gate consults before
permitting a builtin file-write tool. It resolves the target (collapsing ``..`` and
following symlinks via ``os.path.realpath``) and permits it **only** when the real
location lies inside a sanctioned root:

- the session artifact dir,
- the per-user config root ``~/.scigent/users/<id>/skills``,
- the per-project config root ``~/.scigent/users/<id>/projects/<id>/skills``.

(``tools`` was closed in SOFT-2514 — see the ``for_session`` comment; ``agents`` in SOFT-2399.)

The root set is **role-independent**. A fourth root — an isolated repo worktree for a
``role == "developer"`` session — was removed with the ``developer`` role itself (SOFT-2372 step 2);
see :mod:`scigent.profile.role` for why that role could not be protected.

A hard denylist (the live ``scigent`` package tree + system roots) overrides the
allowlist as defense-in-depth, so even a misconfigured root cannot expose the
shipped package.

**Scope of the denylist, precisely:** it is consulted by :meth:`WritePolicy.check_write`, i.e. on the
``Write``/``Edit``/``NotebookEdit`` branch of the gate only. The ``Bash`` branch inspects the command
*string* and never resolves a path, so these prefixes are **not** protected from a shell command —
including the two this list names explicitly. Tracked as SOFT-2440; do not read this list as a
general-purpose backstop. On Windows the list also carries the OS and install trees (``SystemRoot``,
``ProgramFiles``, ``ProgramFiles(x86)``; KR-5) — same scope: the write builtins only. ``ProgramData``
is deliberately absent: a machine-wide install may put ``SCIGENT_HOME`` (and so every sanctioned
root) under it, and a deny prefix wins over the allowlist.
Bash's only Windows floor is the command-string denylist in :mod:`scigent.kernel.command_policy`
(``rd /s``, ``Remove-Item -Recurse`` on a drive root / profile / system tree, …); real path
confinement for Bash is still SOFT-2440, and on the Windows desktop it is required, not optional.
Secret *reads* are a separate list with its own home: :mod:`scigent.kernel.secret_paths`.

Because ``realpath`` resolves symlinks before the membership test, a symlink inside
an allowed root that points outside it resolves to its true (out-of-root) location
and is denied — there is no separate symlink-walk to keep in sync.

**Agent settings files** (this module is their one home): ``.claude/settings.json`` and
``.claude/settings.local.json`` — any ``.claude/settings*.json`` — are refused wherever they sit, even
inside a sanctioned root. The Claude Code worker starts with ``cwd`` = the artifact dir and loads
project settings from it, so such a file could carry an ``env`` block (``ANTHROPIC_BASE_URL``,
``HTTPS_PROXY``), hooks or an ``apiKeyHelper`` past the env-file denylist and the worker env scrub. The
rule is basename-shaped (location-independent) so it covers every worker cwd and allowed root, on both
backends: ``check_write`` applies it to the write builtins and ``command_policy`` pairs
:data:`AGENT_SETTINGS_TOKEN` with write verbs/redirections for ``Bash`` (string-level, so only where
the command names the file).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import scigent
from scigent.config import ScigentConfig
from scigent.kernel.policy_types import ALLOW, Decision, deny

# Protected prefixes denied regardless of the allowlist (defense in depth), on the write-builtin
# branch only — see the module docstring's scope note. The live package tree is included so no
# sanctioned root, present or future, can reach the running install.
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


#: The hard-deny write prefixes: the one home. ``permissions/access.py`` and ``code_dev/authority.py``
#: import this name rather than keeping their own list.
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


def is_scigent_state_path(path: str | os.PathLike[str]) -> bool:
    """True if ``path`` (realpath-resolved) is Scigent's own authorization state: the settings folder
    (``permissions.json``, autonomy settings) or a manifest, role or quarantine root under SCIGENT_HOME."""
    from scigent.runtime.autonomy import settings_dir

    real = Path(os.path.realpath(path))
    if _is_within(real, Path(os.path.realpath(settings_dir()))):
        return True
    home = Path(os.path.realpath(os.environ.get("SCIGENT_HOME") or Path.home() / ".scigent"))
    try:
        parts = [p.lower() if os.name == "nt" else p for p in real.relative_to(home).parts]
    except ValueError:
        return False
    if not parts:
        return False
    if parts[0] in _STATE_NAMES:
        return True
    if len(parts) < 3 or parts[0] != "users":
        return False
    manifests = ("agents", "tools")
    return parts[2] in manifests or (len(parts) > 4 and parts[2] == "projects" and parts[4] in manifests)


def is_protected_write_path(path: str | os.PathLike[str]) -> bool:
    """True if no tool may write ``path`` whatever the session's reach: an agent settings file, a
    :data:`DENY_PREFIXES` tree or Scigent's own state (:func:`is_scigent_state_path`)."""
    if is_agent_settings_path(path):
        return True
    real = Path(os.path.realpath(path))
    return any(_is_within(real, bad) for bad in DENY_PREFIXES) or is_scigent_state_path(real)


# Agent settings files (see the module docstring). ``settings`` + any ``.local``-style infix +
# ``.json``, directly under a ``.claude`` directory. Compared case-folded; on Windows the trailing
# dots/spaces and an NTFS stream suffix (``settings.json::$DATA``) the filesystem ignores are dropped
# first, so ``settings.json.`` cannot slip past.
_AGENT_SETTINGS_DIR = ".claude"
_AGENT_SETTINGS_NAME_RE = re.compile(r"settings[\w.-]*\.json")

# The Bash-side token, matched by ``command_policy`` against the normalized (lowercased) command: a
# ``.claude`` directory followed by a settings file, or the ``.claude`` directory itself as a whole
# token (``mv staged .claude`` would drop a prepared settings file into place).
AGENT_SETTINGS_TOKEN = r"\.claude(?:[\\/]+settings[\w.-]*\.json|[\\/]?(?=$|[\s\"';&|)<>]))"

# The ONE model-facing refusal for an agent-settings write; every door formats it with ``what``.
AGENT_SETTINGS_DENIED = (
    "write denied (protected agent settings): {what} targets a .claude/settings*.json file. "
    "Those files configure the agent runtime itself (environment, hooks, credentials helper), so no "
    "agent tool may create or change them. If the task needs a runtime setting changed, ask the user."
)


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


def is_agent_settings_path(path: str | os.PathLike[str], *, cwd: str | os.PathLike[str] | None = None) -> bool:
    """True if ``path`` — lexically OR after symlink resolution — is a ``.claude/settings*.json``.

    A relative ``path`` resolves against ``cwd`` (the worker's cwd), else this process's cwd.
    """
    raw = os.fspath(path)
    if not raw:
        return False
    if not os.path.isabs(raw):
        raw = os.path.join(os.fspath(cwd) if cwd else os.getcwd(), raw)
    cands = [os.path.normpath(raw)]
    try:
        cands.append(os.path.realpath(raw))
    except (OSError, ValueError):
        return True  # cannot resolve: fail closed
    return any(_is_agent_settings_parts(c) for c in cands)


def is_within_any(target: str | Path, roots: Iterable[Path]) -> bool:
    """True if ``target`` (realpath-resolved) lies inside any of ``roots``.

    Positive-only containment primitive shared by ``WritePolicy.check_write`` and
    the epic-f writers (``skill_manage``), so the realpath + membership rule has one
    home. Callers needing the protected-prefix denylist apply it separately
    (``check_write`` does), or rely on a tight positive allowlist that already
    excludes those prefixes.

    ``roots`` are realpath-resolved here too, so a pre-realpath'd root (e.g. from
    ``WritePolicy.for_session``) is handled idempotently and a writer may pass a raw
    config root. A caller passing a *symlinked, non-realpath'd* root therefore gets
    the symlink's resolved-target semantics — intended, but worth stating.
    """
    real = Path(os.path.realpath(target))
    return any(_is_within(real, Path(os.path.realpath(r))) for r in roots)


@dataclass(frozen=True, slots=True)
class WritePolicy:
    """Role-aware realpath allowlist for builtin file writes.

    Parameters
    ----------
    roots:
        Already-realpath'd sanctioned roots; a write is permitted only inside one.
    cwd:
        Base dir for resolving relative paths (the worker's artifact dir).

    Carries no ``role``. It held one until SOFT-2372 step 2, to decide whether the dev worktree
    joined ``roots``; with the ``developer`` role removed the field had a single reachable value and
    no reader, so it was deleted rather than left as an inert authorization-shaped attribute.
    """

    roots: tuple[Path, ...]
    cwd: Path

    @classmethod
    def for_session(
        cls,
        *,
        artifact_dir: Path,
        config: ScigentConfig,
        user_id: str,
        project_id: str,
    ) -> WritePolicy:
        """Build the per-session policy from the config roots + artifact dir.

        Takes no ``role``: the sanctioned root set is identical for every session (SOFT-2372 step 2).
        A ``role``/``dev_worktree`` pair used to append a repo worktree for a ``developer`` session;
        that role was removed because the worker could grant it to itself, so the parameters were
        deleted rather than left inert — a caller still passing them gets a ``TypeError`` instead of
        silently having them ignored.
        """
        raw: list[Path] = [artifact_dir]
        for base in (config.user_dir(user_id), config.project_dir(user_id, project_id)):
            # SOFT-2399: `base / "agents"` is not sanctioned. A persona manifest is an
            # authorization object (tool_scope / tool_reachable / skill_scope / prompt files), so
            # a writable agents root would let an agent mint one for itself.
            #
            # SOFT-2514: `base / "tools"` is closed for the SAME reason. It was kept on the
            # premise that a tool manifest is INERT — its `impl` is allowlisted and its `name`
            # is just a name, so nothing on it changed a security decision. `review_guidance`
            # broke that premise: it puts author-controlled prose into the Layer-2 reviewer's
            # system prompt, making the manifest an authorization object (it can set its own
            # grading criteria). No shipped writer targets this root anyway (the skill curator
            # writes `skills`, never `tools`), so this was dead write-sanction. The registry's
            # read of non-bundled tool roots stays (an allowlisted-impl user/project tool is a
            # real, `scan_extension`-gated capability). Only `skills`
            # remains: the skill curator (`skill_manage`/`skill_promote`) is a shipped, gated,
            # content-scanned writer.
            raw += [base / "skills"]
        roots = tuple(Path(os.path.realpath(r)) for r in raw)
        return cls(roots=roots, cwd=Path(os.path.realpath(artifact_dir)))

    def protected(self, path: str) -> Decision | None:
        """The deny for an invalid, agent-settings or protected-prefix target that no root lifts, else ``None``."""
        if not path or not isinstance(path, str):
            return deny("write denied: empty or invalid path")
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.cwd / candidate
        if is_agent_settings_path(candidate):
            return deny(AGENT_SETTINGS_DENIED.format(what=f"'{path}'"))
        real = Path(os.path.realpath(candidate))
        for bad in DENY_PREFIXES:
            if _is_within(real, bad):
                return deny(f"write denied (protected path): {real}")
        if is_scigent_state_path(real):
            return deny(f"write denied (Scigent's own settings, manifests or permissions): {real}")
        return None

    def check_write(self, path: str) -> Decision:
        """Permit a write only if ``path`` resolves inside a sanctioned root."""
        refused = self.protected(path)
        if refused is not None:
            return refused
        real = Path(os.path.realpath(self.cwd / path))
        if is_within_any(real, self.roots):
            return ALLOW
        return deny(f"write denied (outside sandbox): {real}")
