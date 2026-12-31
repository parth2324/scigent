"""Protected secret locations: the ONE authoritative home (TL-1).

Every agent-facing read door consults this module to decide whether a path is a secret the agent
may never read: the workspace tools (:mod:`scigent.tools.workspace.file_tools`), the session reach
(:mod:`scigent.workspace.access`), and the shell command floor (:mod:`scigent.kernel.command_policy`,
via :data:`SECRET_FILE_TOKEN` / :data:`SECRET_DOTGLOB_TOKEN`).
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

import os
import re
from dataclasses import dataclass
from pathlib import Path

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
        return Path(raw).expanduser() if raw else Path.home() / ".scigent"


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

    def matches(self, path: str | os.PathLike[str], *, real: str | None = None) -> bool:
        """True if ``path`` — lexically OR after symlink resolution — is a protected location; ``real`` is
        the caller's ``realpath`` of an absolute ``path`` when it has one."""
        try:
            raw = os.path.expanduser(os.fspath(path))
        except TypeError:
            return False
        if not raw:
            return False
        if self._one(_norm(raw)):
            return True
        if real is None:
            try:
                real = os.path.realpath(raw)
            except (OSError, ValueError):
                return True  # cannot resolve: fail closed
        return self._one(_norm(real))


# The environment a snapshot is built from; :func:`snapshot` rebuilds only when one of these changes.
_SNAPSHOT_ENV = ("SCIGENT_HOME", "SCIGENT_CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")
_snapshot: tuple[tuple[str | None, ...], SecretPaths] | None = None


def snapshot() -> SecretPaths:
    """:meth:`SecretPaths.current`, cached until the environment it reads changes (hot per-call checks)."""
    global _snapshot
    env = tuple(os.environ.get(k) for k in _SNAPSHOT_ENV)
    hit = _snapshot
    if hit is not None and hit[0] == env:
        return hit[1]
    snap = SecretPaths.current()
    _snapshot = (env, snap)
    return snap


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
    # A wildcard aimed at a secret home dir (``cat ~/.scigent/*``, ``type .claude\*.json``).
    + r"|(?:\.scigent|\.claude|claude_config)[\\/]+[^\s\"';&|]*[*?]"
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


# ---------------------------------------------------------------- the refusal
#
# The ONE model-facing refusal for a protected secret location (TL-1). Every door formats it with a
# short ``what`` (the path or the search); none keeps its own wording.
SECRET_DENIED = (
    "PERMISSION DENIED — {what} targets a protected secret location (an env file, a credential "
    "store, or the extension quarantine). No agent tool may read it, and its contents will not be "
    "returned. Do not try to reach it another way (the shell, a copy, a glob, or a symlink); if a task "
    "truly needs a credential, say so to the user."
)

__all__ = [
    "SECRET_DENIED",
    "SECRET_DOTGLOB_TOKEN",
    "SECRET_FILE_TOKEN",
    "SECRET_FILE_TOKEN_RE",
    "SecretPaths",
    "command_mentions_secret_file",
    "is_secret_basename",
    "is_secret_path",
]
