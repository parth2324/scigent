"""Protected secret locations: the ONE authoritative home (TL-1).

Every agent-facing read door consults this module to decide whether a path is a secret the agent
may never read: a worker provider's own ``Read``/``Glob``/``Grep`` builtins through
:func:`secret_read_denial` (the worker's PreToolUse hook in
:mod:`scigent.model.providers.claude_code`, which runs even for auto-allowed tools, and the gate's
Layer 0s in :mod:`scigent.kernel.gates`), and the Bash command floor
(:mod:`scigent.kernel.command_policy`, via :data:`SECRET_FILE_TOKEN` / :data:`SECRET_DOTGLOB_TOKEN`).
No caller keeps its own list; add a location here and every door picks it up. The model-facing
refusal (:data:`SECRET_DENIED`) lives here too, so every door says the same thing.

Deliberately a leaf: stdlib only at import time (config / worker_env are imported lazily), so the
provider layer can use it without pulling in the kernel loop.

What is protected, and where each location comes from:

- ``<scigent_home>/.env`` — the install's env file with API keys and the DB password
  (:func:`scigent.onboarding.env_file_path`; written by ``write_env_file``, read by
  ``load_env_file`` / ``apply_env_file_to_environ``). ``scigent_home`` is resolved through
  :class:`~scigent.config.ScigentConfig`, never hardcoded.
- any file whose basename is ``.env`` or ``.env.<suffix>`` — covers the worktree-root ``.env``
  written by :mod:`scigent.worktree` (``env_file=path / ".env"``) and the ``write_env_file`` temp
  file. Template names (``.env.example`` / ``.env.sample`` / ``.env.template``) are exempt: they are
  documentation, not secrets.
- the Claude CLI credential stores: ``~/.claude/.credentials.json`` (``claude login``) and
  ``resolve_worker_config_dir()/.credentials.json`` (the scigent-owned ``CLAUDE_CONFIG_DIR`` from
  :mod:`scigent.model.providers.worker_env`). Any ``.credentials.json`` basename is treated as
  secret, wherever it sits.
- ``<scigent_home>/quarantine`` — :attr:`ScigentConfig.quarantine_dir`, where
  ``extension_guard.quarantine`` parks scan reports for critical authored extensions.

This is a deny predicate over PATHS. It is not a sandbox: a process that can run arbitrary code can
still open a file by a name no rule here sees. It raises the floor for the agent's own tools.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_WINDOWS = os.name == "nt"

_ENV_BASENAME = ".env"
_ENV_TEMPLATE_SUFFIXES = frozenset({"example", "sample", "template"})
_CREDENTIALS_BASENAME = ".credentials.json"


def _norm(path: str) -> str:
    """Comparison form: absolute, ``..``-collapsed, case-folded on Windows."""
    return os.path.normcase(os.path.abspath(path))


def is_secret_basename(name: str) -> bool:
    """True for ``.env``, ``.env.<suffix>`` (templates exempt) and ``.credentials.json``.

    Case-insensitive on every platform: a ``.ENV`` on a case-sensitive filesystem is still
    obviously an env file, and refusing it costs nothing.
    """
    low = name.lower()
    if low == _CREDENTIALS_BASENAME or low == _ENV_BASENAME:
        return True
    if low.startswith(_ENV_BASENAME + "."):
        suffix = low[len(_ENV_BASENAME) + 1 :]
        return bool(suffix) and suffix not in _ENV_TEMPLATE_SUFFIXES
    return False


def _scigent_home() -> Path:
    """``ScigentConfig.scigent_home``; falls back to the same default if config cannot build."""
    try:
        from scigent.config import ScigentConfig

        return Path(ScigentConfig.from_env().scigent_home).expanduser()
    except Exception:  # noqa: BLE001 — a broken config must not open the secret door
        raw = (os.environ.get("SCIGENT_HOME") or "").strip()
        return Path(raw).expanduser() if raw else Path.home() / ".scigent_v2"


def _worker_config_dir() -> Path | None:
    try:
        from scigent.model.providers.worker_env import resolve_worker_config_dir

        return resolve_worker_config_dir()
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True, slots=True)
class SecretPaths:
    """A snapshot of the protected locations, in comparison form (see :func:`_norm`).

    Build once per tool call with :meth:`current` and reuse :meth:`matches` across a directory walk,
    so a Grep over many files does not rebuild config per file.
    """

    files: tuple[str, ...]
    dirs: tuple[str, ...]

    @classmethod
    def current(cls) -> SecretPaths:
        home = _scigent_home()
        files: list[Path] = [home / _ENV_BASENAME, Path.home() / ".claude" / _CREDENTIALS_BASENAME]
        wcd = _worker_config_dir()
        if wcd is not None:
            files.append(wcd / _CREDENTIALS_BASENAME)
        dirs: list[Path] = [home / "quarantine"]
        f: list[str] = []
        for p in files:
            f.extend({_norm(str(p)), _norm(os.path.realpath(p))})
        d: list[str] = []
        for p in dirs:
            d.extend({_norm(str(p)), _norm(os.path.realpath(p))})
        return cls(files=tuple(dict.fromkeys(f)), dirs=tuple(dict.fromkeys(d)))

    def _one(self, normed: str) -> bool:
        if is_secret_basename(os.path.basename(normed)):
            return True
        if normed in self.files:
            return True
        for d in self.dirs:
            if normed == d or normed.startswith(d.rstrip(os.sep) + os.sep):
                return True
        return False

    def matches(self, path: str | os.PathLike[str]) -> bool:
        """True if ``path`` — lexically OR after symlink resolution — is a protected location."""
        try:
            raw = os.path.expanduser(os.fspath(path))
        except TypeError:
            return False
        if not raw:
            return False
        if self._one(_norm(raw)):
            return True
        try:
            real = os.path.realpath(raw)
        except (OSError, ValueError):
            return True  # cannot resolve: fail closed
        return self._one(_norm(real))

    def is_ancestor_of_secret_file(self, path: str | os.PathLike[str]) -> bool:
        """True if ``path`` is a directory that (recursively) contains a fixed secret file.

        Used to refuse a recursive search rooted above the env file / credential stores when the
        searcher cannot filter per file (the Claude Code CLI's own Grep).
        """
        try:
            raw = os.path.expanduser(os.fspath(path))
        except TypeError:
            return False
        if not raw:
            return False
        cands = {_norm(raw)}
        try:
            cands.add(_norm(os.path.realpath(raw)))
        except (OSError, ValueError):
            pass
        for c in cands:
            prefix = c.rstrip(os.sep) + os.sep
            for f in self.files + self.dirs:
                if f.startswith(prefix):
                    return True
        return False


def is_secret_path(path: str | os.PathLike[str]) -> bool:
    """Pure predicate: is ``path`` a protected secret location? (realpath; case-folded on Windows)."""
    return SecretPaths.current().matches(path)


# ---------------------------------------------------------------- command strings
#
# Matched by ``command_policy`` against the NORMALIZED (lowercased, NFKC) command. A token is a
# secret basename preceded by a path/word boundary (start, whitespace, quote, ``=``, a separator, a
# drive colon, or a ``*`` glob) and followed by the end of the token. ``.env.example`` and friends
# are exempt, mirroring :func:`is_secret_basename`.
# A backslash counts as a path separator only after a path character, so a regex escape such as
# ``grep "\\.env"`` is not read as a path to ``.env``.
_TOK_START = r"(?:^|(?<=[\s\"'=/:*(])|(?<=[^\s\"'\\]\\))"
_TOK_END = r"(?=$|[\s\"';&|)<>,`])"
SECRET_FILE_TOKEN = (
    r"(?:"
    + _TOK_START
    + r"\.env(?:\.(?!(?:example|sample|template)"
    + _TOK_END
    + r")[\w.-]+)?"
    + _TOK_END
    + r"|"
    + _TOK_START
    + r"\.credentials\.json"
    + _TOK_END
    # A wildcard aimed at a secret home dir (``cat ~/.scigent_v2/*``, ``type .claude\*.json``).
    + r"|(?:\.scigent_v2|\.claude|claude_config)[\\/]+[^\s\"';&|]*[*?]"
    + r")"
)
SECRET_FILE_TOKEN_RE = re.compile(SECRET_FILE_TOKEN, re.IGNORECASE)

# A dotfile GLOB that can expand to ``.env`` (``cat .e*``, ``cat ./.en?``, ``cat .*``). A whole token
# (whitespace or a path separator before it, end of token after it). Kept apart from
# :data:`SECRET_FILE_TOKEN` because ``.*`` is also the commonest regex there is: ``command_policy``
# matches this one only where a shell would actually expand it — outside quotes for the
# regex-taking verbs (``grep '^def .*'`` is a pattern, not a glob).
SECRET_DOTGLOB_TOKEN = r"(?<=[\s/\\])\.(?:e|en|env)?[*?\[][^\s\"';&|]*" + _TOK_END


def command_mentions_secret_file(command: str) -> bool:
    """True if a (normalized or raw) command string names a protected secret file token."""
    return bool(SECRET_FILE_TOKEN_RE.search(command or ""))


# ---------------------------------------------------------------- builtin read tools
#
# The ONE model-facing refusal for a protected secret location (TL-1). Every door formats it with a
# short ``what`` (the path or the search); none keeps its own wording.
SECRET_DENIED = (
    "PERMISSION DENIED — {what} targets a protected secret location (an env file, a credential "
    "store, or the extension quarantine). No agent tool may read it, and its contents will not be "
    "returned. Do not try to reach it another way (Bash, a copy, a glob, or a symlink); if a task "
    "truly needs a credential, say so to the user."
)

_SECRET_READ_TOOLS = frozenset({"Read", "Glob", "Grep"})
# Representative secret basenames a filename glob is tested against (fnmatch), so ``.env*``,
# ``.e*``, ``{.env,x}``, ``[.]env`` and ``.credentials.*`` are caught, not just a literal ``.env``.
_SECRET_PROBE_NAMES = (_ENV_BASENAME, _ENV_BASENAME + ".local", _CREDENTIALS_BASENAME)
_WILDCARD_CHARS = frozenset("*?[]")


def _expand_braces(pattern: str, _depth: int = 0) -> list[str]:
    """``a{b,c}d`` → ``[abd, acd]`` (ripgrep / CLI glob syntax; fnmatch has no braces). Bounded."""
    m = re.search(r"\{([^{}]*)\}", pattern)
    if m is None or _depth > 4:
        return [pattern]
    out: list[str] = []
    for alt in m.group(1).split(","):
        out.extend(_expand_braces(pattern[: m.start()] + alt + pattern[m.end() :], _depth + 1))
    return out[:64]


def _glob_targets_secret(pattern: str) -> bool:
    """True if a filename glob's last component can name a secret basename.

    A bare wildcard (``*``, ``**``, ``*.*``) is not "aimed" at a secret: it is the same as no filter,
    which the root checks already judge. A component that starts with ``.`` / ``[`` or spells
    ``env`` / ``cred`` and still matches a secret name is aimed at one (``.env*``, ``*.env``).
    """
    for alt in _expand_braces(pattern or ""):
        comp = alt.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if not comp or set(comp) <= _WILDCARD_CHARS:
            continue
        low = comp.lower()
        if not (low.startswith((".", "[")) or "env" in low or "cred" in low):
            continue
        if any(fnmatch.fnmatchcase(name, low) for name in _SECRET_PROBE_NAMES):
            return True
    return False


def _literal_prefix(pattern: str) -> str:
    """The leading wildcard-free directory components of a glob (``quarantine/*`` → ``quarantine``)."""
    parts = (pattern or "").replace("\\", "/").split("/")
    keep: list[str] = []
    for part in parts[:-1]:
        if any(c in part for c in "*?[{"):
            break
        keep.append(part)
    return "/".join(keep)


def _resolve_against(raw: str, cwd: str | os.PathLike[str] | None) -> str:
    """``raw`` made absolute against the WORKER's cwd (not this process's); ``""`` means the cwd."""
    expanded = os.path.expanduser(raw or "")
    if os.path.isabs(expanded):
        return expanded
    base = os.fspath(cwd) if cwd else os.getcwd()
    return os.path.join(base, expanded) if expanded else base


def secret_read_denial(
    tool_name: str, args: dict[str, Any], *, cwd: str | os.PathLike[str] | None = None
) -> str | None:
    """A refusal (``SECRET_DENIED``) when a Read/Glob/Grep call targets a secret, else ``None``.

    Pure over ``(tool_name, args, cwd)`` plus :class:`SecretPaths`. ``cwd`` is the WORKER's working
    directory — a relative or omitted ``path`` resolves against it, as the tool itself would resolve
    it (``None`` falls back to this process's cwd). Judged per tool:

    * ``Read`` — ``file_path`` is a secret path.
    * ``Glob`` — the search root (or the pattern's literal directory prefix under it) is a secret
      path, or the pattern's last component is aimed at a secret basename (``**/.env*``).
    * ``Grep`` — the root is a secret path; the ``glob`` filter is aimed at a secret basename; or the
      root is an ANCESTOR of a fixed secret file (the install ``.env``, a CLI credential store). The
      CLI's Grep cannot be filtered per file the way ``read_tools`` filters, so a recursive search
      that can reach the secret store is refused whole and the model is told to narrow it. (On the
      api backend the gate applies the same rule before ``read_tools`` runs, so a home-rooted Grep
      is refused there too; ``read_tools``' per-file skip covers the remaining basename matches.)
    """
    if tool_name not in _SECRET_READ_TOOLS:
        return None
    args = args or {}
    secrets = SecretPaths.current()

    def _arg(key: str) -> str:
        v = args.get(key)
        return v if isinstance(v, str) else ""

    if tool_name == "Read":
        fp = _arg("file_path")
        if fp and secrets.matches(_resolve_against(fp, cwd)):
            return SECRET_DENIED.format(what=f"Read of '{fp}'")
        return None
    raw_root = _arg("path")
    root = _resolve_against(raw_root, cwd)
    shown = raw_root or "the working directory"
    if secrets.matches(root):
        return SECRET_DENIED.format(what=f"{tool_name} rooted at '{shown}'")
    if tool_name == "Glob":
        pattern = _arg("pattern")
        prefix = _literal_prefix(pattern)
        if prefix and secrets.matches(_resolve_against(prefix, root)):
            return SECRET_DENIED.format(what=f"Glob pattern '{pattern}'")
        if pattern and _glob_targets_secret(pattern):
            return SECRET_DENIED.format(what=f"Glob pattern '{pattern}'")
        return None
    glob_filter = _arg("glob")
    if glob_filter and _glob_targets_secret(glob_filter):
        return SECRET_DENIED.format(what=f"Grep glob '{glob_filter}'")
    if secrets.is_ancestor_of_secret_file(root):
        return SECRET_DENIED.format(
            what=f"Grep rooted at '{shown}' (it contains the secret store; name a narrower subdirectory)"
        )
    return None


__all__ = [
    "SECRET_DENIED",
    "SECRET_DOTGLOB_TOKEN",
    "SECRET_FILE_TOKEN",
    "SECRET_FILE_TOKEN_RE",
    "SecretPaths",
    "command_mentions_secret_file",
    "is_secret_basename",
    "is_secret_path",
    "secret_read_denial",
]
