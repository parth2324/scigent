"""Active-directory path semantics for the code-dev runtime (plan 01 3.2, item WS1).

Pure module: standard library plus the code-dev pins only, so the buffer, graph, devd, state and
share layers can import it without cycles. Nothing here raises on bad input except
:func:`make_active_dir` (a programming error at a trusted seam); everything else returns a
:class:`ResolvedPath` with ``ok=False`` or a :class:`Refusal`.

Semantics, stated once
----------------------
* **cwd, not jail.** :func:`resolve_path` resolves any spelling (relative, absolute, ``..``); WHO may
  touch the result is ``code_dev.authority``'s decision (owner decisions Q1/Q2), not this module's.
* **Logical vs real.** ``..`` collapses LEXICALLY first (like ``cd -L`` in bash), so ``..`` from a
  symlinked directory goes where the user expects. Identity (equal-or-subdir checks, daemon-group
  and lock keys) uses ``key = normcase(realpath(logical))``, the same value as
  :func:`scigent.code_dev.interfaces.dir_key`, so a symlink or junction can never be used to escape
  a bound and two sessions in one tree always agree on identity.
* **FUSE mounts are refused by string analysis only**, before any ``realpath``: probing a sick
  ``/dbfs`` mount can wedge the probing process in D-state (see ``kernel/fuse_scope.py``, whose
  ``MOUNT_ROOTS`` :data:`MOUNT_ROOTS` mirrors; a test pins the two equal).
* **Children** start at their parent's current directory or a descendant of it
  (:func:`validate_child_dir`). Later ``cd`` above the spawn directory is bounded by the parent's
  privileges (Q2); that bound is supplied by the caller to :func:`change_dir` as a predicate
  (normally ``authority.check("cd", ...)``), so the privilege model has one home.
* **Windows.** ``\\\\?\\`` prefixes are stripped, the ``\\\\.\\`` device namespace, reserved device
  names (``NUL``, ``con.txt``, ``COM1``...), drive-relative spellings (``D:foo``), alternate data
  streams and characters Windows forbids in names are refused. Case-insensitivity comes from
  ``normcase`` in the key.

Refusals carry an :mod:`~scigent.code_dev.interfaces` error code plus structured detail
(``reason``, ``path``...), never prose: the wording lives with the tool that renders them.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass

from scigent.code_dev.interfaces import (
    ACTIVE_DIR_MISSING,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
    ActiveDir,
    DirKey,
)
from scigent.code_dev.workspace.step_policy import Refusal

__all__ = [
    "MOUNT_ROOTS",
    "OUTSIDE_SHARE_PREFIX",
    "ActiveDir",
    "Refusal",
    "ResolvedPath",
    "change_dir",
    "check_active_dir",
    "display",
    "is_within",
    "make_active_dir",
    "relativize_for_share",
    "resolve_path",
    "validate_child_dir",
]

_IS_WINDOWS = os.name == "nt"

MOUNT_ROOTS: tuple[str, ...] = ("/dbfs",)
"""FUSE mount roots never resolved or entered; equal to ``kernel.fuse_scope.MOUNT_ROOTS`` (pinned by
a test; not imported because ``scigent.kernel`` eagerly imports the whole agent)."""

OUTSIDE_SHARE_PREFIX = "<outside>"
"""What :func:`relativize_for_share` puts in place of the directories of a path outside the root."""

# Windows reserved device names: a component whose stem (before the first dot, trailing spaces and
# dots ignored) is one of these names a device, not a file, whatever the extension.
_WIN_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{c}" for c in "123456789\u00b9\u00b2\u00b3"}
    | {f"LPT{c}" for c in "123456789\u00b9\u00b2\u00b3"}
)
_WIN_BAD_CHARS = re.compile(r'[<>"|?*:\x01-\x1f]')


# --------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResolvedPath:
    """Outcome of :func:`resolve_path`. When ``ok`` the three path fields are set and ``refusal`` is
    ``None``; otherwise only ``raw`` and ``refusal`` are meaningful."""

    raw: str
    logical: str = ""  # absolute, normpath'd, symlinks unresolved: what is stored and shown
    real: str = ""  # os.path.realpath(logical)
    key: DirKey = ""  # os.path.normcase(real): the identity used for every comparison
    refusal: Refusal | None = None

    @property
    def ok(self) -> bool:
        return self.refusal is None

    @property
    def code(self) -> str | None:
        return None if self.refusal is None else self.refusal.code

    def as_active_dir(self) -> ActiveDir:
        """The resolved path as an :class:`ActiveDir` (only valid when ``ok``)."""
        if self.refusal is not None:
            raise ValueError(f"unresolved path cannot be an active directory: {self.refusal.code}")
        return ActiveDir(logical=self.logical, real=self.real, key=self.key)


def _refuse(code: str, reason: str, raw: str = "", **detail: object) -> Refusal:
    return Refusal(code, {"reason": reason, "path": raw, **detail})


def _bad(raw: str, reason: str, **detail: object) -> ResolvedPath:
    return ResolvedPath(raw=raw, refusal=_refuse(INVALID_PATH, reason, raw, **detail))


# --------------------------------------------------------------------------------------------
# String-only predicates (never touch the filesystem)
# --------------------------------------------------------------------------------------------


def _is_mount_spelling(path: str) -> bool:
    """Whether ``path`` names a FUSE mount root or anything under it. String analysis only."""
    p = path.replace("\\", "/")
    if not p.startswith("/"):
        return False
    p = posixpath.normpath("/" + p.lstrip("/"))
    return any(p == root or p.startswith(root + "/") for root in MOUNT_ROOTS)


def _strip_win_namespace(raw: str) -> str | None:
    """Strip a ``\\\\?\\`` prefix (``\\\\?\\UNC\\srv\\share`` -> ``\\\\srv\\share``); ``None`` for the
    ``\\\\.\\`` device namespace, which never names a directory tree."""
    p = raw.replace("/", "\\")
    if p.startswith("\\\\.\\"):
        return None
    if p[:8].upper() == "\\\\?\\UNC\\":
        return "\\\\" + raw[8:]
    if p.startswith("\\\\?\\"):
        return raw[4:]
    return raw


def _win_component_problem(logical: str) -> str | None:
    """The reason a normalised absolute Windows path is unusable, or ``None``."""
    drive, rest = os.path.splitdrive(logical)
    for part in re.split(r"[\\/]", rest):
        if not part:
            continue
        if _WIN_BAD_CHARS.search(part):
            return "forbidden_character"
        stem = part.split(".", 1)[0].rstrip(" .").upper()
        if stem in _WIN_RESERVED:
            return "device_name"
    return None


def _expand_home(raw: str) -> str:
    """Expand a leading ``~`` (alone or followed by a separator); ``~user`` is left as written."""
    if raw == "~" or raw.startswith("~/") or (_IS_WINDOWS and raw.startswith("~\\")):
        return os.path.expanduser(raw)
    return raw


def _seps() -> tuple[str, ...]:
    return ("\\", "/") if _IS_WINDOWS else ("/",)


def is_within(child_key: str, parent_key: str) -> bool:
    """Whether ``child_key`` equals ``parent_key`` or lies under it, compared component-wise.

    Both arguments are keys (:func:`scigent.code_dev.interfaces.dir_key` / ``ActiveDir.key``), so case
    and symlinks are already resolved; ``/a/bc`` is NOT within ``/a/b``."""
    if not child_key or not parent_key:
        return False
    if child_key == parent_key:
        return True
    prefix = parent_key if parent_key.endswith(_seps()) else parent_key + os.sep
    if child_key.startswith(prefix):
        return True
    return _IS_WINDOWS and child_key.replace("/", "\\").startswith(prefix.replace("/", "\\"))


def _lexical_rel(path: str, root: str) -> str | None:
    """``path`` relative to ``root`` with ``/`` separators ('' when equal), or ``None`` when outside.
    Lexical only (normpath + normcase), no ``realpath``."""
    p, r = os.path.normpath(path), os.path.normpath(root)
    pk, rk = os.path.normcase(p), os.path.normcase(r)
    if not is_within(pk, rk):
        return None
    rest = p[len(r) :] if pk != rk else ""
    parts = [c for c in re.split(r"[\\/]" if _IS_WINDOWS else "/", rest) if c]
    return "/".join(parts)


# --------------------------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------------------------


def _resolve(base: str | None, raw: object) -> ResolvedPath:
    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str):
        return _bad("", "not_a_string")
    shown = raw
    if not raw.strip():
        return _bad(shown, "empty")
    if "\x00" in raw:
        return _bad(shown.replace("\x00", "\\0"), "nul_byte")
    raw = _expand_home(raw)
    if _IS_WINDOWS:
        stripped = _strip_win_namespace(raw)
        if stripped is None:
            return _bad(shown, "device_namespace")
        raw = stripped
    if _is_mount_spelling(raw):
        return _bad(shown, "fuse_mount")
    if base is None:
        if not os.path.isabs(raw):
            return _bad(shown, "not_absolute")
        joined = raw
    else:
        joined = os.path.join(base, raw)
    logical = os.path.normpath(joined)
    if not _IS_WINDOWS and logical.startswith("//"):
        logical = "/" + logical.lstrip("/")  # POSIX keeps a leading '//'; on Linux it is '/'
    if not os.path.isabs(logical):
        return _bad(shown, "drive_relative" if _IS_WINDOWS else "not_absolute")
    if _IS_WINDOWS:
        problem = _win_component_problem(logical)
        if problem is not None:
            return _bad(shown, problem)
    if _is_mount_spelling(logical):  # a relative path from a cwd under a mount
        return _bad(shown, "fuse_mount")
    try:
        real = os.path.realpath(logical)
    except (OSError, ValueError):
        return _bad(shown, "unresolvable")
    # Same value as interfaces.dir_key(logical) (abspath is a no-op here); pinned by a test.
    return ResolvedPath(raw=shown, logical=logical, real=real, key=os.path.normcase(real))


def resolve_path(cwd: ActiveDir, raw: str | os.PathLike[str]) -> ResolvedPath:
    """Resolve ``raw`` against ``cwd``: absolute stays absolute, relative joins ``cwd.logical``; ``..``
    collapses lexically, then ``realpath`` gives ``real`` and ``key``. Never raises.

    Refused (``INVALID_PATH``, ``detail["reason"]``): ``not_a_string``, ``empty``, ``nul_byte``,
    ``fuse_mount``, ``unresolvable``, and on Windows ``device_namespace``, ``drive_relative``,
    ``device_name``, ``forbidden_character``. Existence is not checked."""
    return _resolve(cwd.logical, raw)


def make_active_dir(path: str | os.PathLike[str]) -> ActiveDir:
    """An :class:`ActiveDir` for an absolute ``path`` (no existence check). Raises ``ValueError`` on a
    relative or unusable path: callers pass stored or user-picked absolute paths."""
    res = _resolve(None, path)
    if res.refusal is not None:
        raise ValueError(f"invalid active directory ({res.refusal.detail.get('reason')}): {res.raw!r}")
    return res.as_active_dir()


def check_active_dir(cur: ActiveDir, *, is_dir: Callable[[str], bool] = os.path.isdir) -> Refusal | None:
    """``ACTIVE_DIR_MISSING`` when the session's directory no longer exists; nothing auto-moves."""
    if is_dir(cur.real):
        return None
    return _refuse(ACTIVE_DIR_MISSING, "missing", cur.logical)


# --------------------------------------------------------------------------------------------
# Children and cd
# --------------------------------------------------------------------------------------------


def validate_child_dir(
    parent: ActiveDir,
    requested: str | os.PathLike[str] | None = None,
    *,
    is_dir: Callable[[str], bool] = os.path.isdir,
) -> ActiveDir | Refusal:
    """The child's starting directory: ``requested`` (relative to the parent's CURRENT directory, or
    absolute) must resolve to the parent's directory itself or a descendant, by key, so ``..`` and
    symlink/junction escapes are refused. Empty/``None`` inherits the parent's directory.

    Refusals: ``INVALID_PATH`` (unusable spelling, or ``reason="not_a_directory"``) and
    ``OUTSIDE_PARENT_SCOPE`` (``reason="child_outside_parent"``, with ``parent``)."""
    if requested is None or (isinstance(requested, str) and not requested.strip()):
        return parent
    res = resolve_path(parent, requested)
    if res.refusal is not None:
        return res.refusal
    if not is_within(res.key, parent.key):
        return _refuse(OUTSIDE_PARENT_SCOPE, "child_outside_parent", res.logical, parent=parent.logical)
    if not is_dir(res.real):
        return _refuse(INVALID_PATH, "not_a_directory", res.logical)
    return res.as_active_dir()


CdBound = Callable[[ActiveDir], str | None]
"""Predicate bounding a ``cd``: returns ``None`` to allow, or the error code to refuse with (for a
child: ``OUTSIDE_PARENT_SCOPE`` beyond the parent's privileges, Q2; for a root:
``ACCESS_CONTRACT_REQUIRED`` outside its scope and contracts, Q1)."""


def change_dir(
    cur: ActiveDir,
    raw: str | os.PathLike[str],
    *,
    bound: CdBound | None = None,
    is_dir: Callable[[str], bool] = os.path.isdir,
) -> ActiveDir | Refusal:
    """The session's ``cd``: resolve ``raw`` against ``cur`` (``..`` allowed), apply ``bound``
    (``None`` = unbounded, used for a user-driven change from the UI), then require an existing
    directory. The bound is checked BEFORE existence so a refused path is never probed.

    Refusals: ``INVALID_PATH`` (spelling, or ``reason="not_a_directory"``) or the bound's code
    (``reason="outside_scope"``)."""
    res = resolve_path(cur, raw)
    if res.refusal is not None:
        return res.refusal
    target = res.as_active_dir()
    if bound is not None:
        code = bound(target)
        if code is not None:
            return _refuse(code, "outside_scope", res.logical)
    if not is_dir(target.real):
        return _refuse(INVALID_PATH, "not_a_directory", res.logical)
    return target


# --------------------------------------------------------------------------------------------
# Display and share
# --------------------------------------------------------------------------------------------


def display(
    cur: ActiveDir | str,
    *,
    relative_to: ActiveDir | None = None,
    home: str | None = None,
) -> str:
    """Short form for UI and prompts: ``.`` / ``./src/kernel`` under ``relative_to`` (lexically, else
    by key), ``~`` / ``~/proj`` under ``home`` (default: the user's home), else the logical path."""
    logical = cur.logical if isinstance(cur, ActiveDir) else os.path.normpath(cur)
    if relative_to is not None:
        rel = _lexical_rel(logical, relative_to.logical)
        if rel is None and isinstance(cur, ActiveDir) and is_within(cur.key, relative_to.key):
            rel = _lexical_rel(cur.real, relative_to.real)
        if rel is not None:
            return "./" + rel if rel else "."
    home_dir = os.path.expanduser("~") if home is None else home
    if home_dir and os.path.isabs(home_dir):
        rel = _lexical_rel(logical, home_dir)
        if rel is not None:
            return "~/" + rel if rel else "~"
    return logical


def relativize_for_share(path: str, root: ActiveDir | str) -> str:
    """A path as it may appear in a share export: ``./x/y`` (or ``.``) under ``root`` (the root
    session's active directory), ``<outside>/basename`` otherwise, so the user's home and layout are
    never revealed. Lexical only (exports never touch the filesystem); never raises."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return OUTSIDE_SHARE_PREFIX
    root_logical = root.logical if isinstance(root, ActiveDir) else root
    norm = os.path.normpath(path)
    if os.path.isabs(norm):
        rel = _lexical_rel(norm, root_logical) if root_logical and os.path.isabs(root_logical) else None
    else:
        parts = [c for c in re.split(r"[\\/]" if _IS_WINDOWS else "/", norm) if c and c != "."]
        rel = None if (parts and parts[0] == "..") or os.path.splitdrive(norm)[0] else "/".join(parts)
    if rel is not None:
        return "./" + rel if rel else "."
    base = os.path.basename(norm.rstrip("\\/"))
    return f"{OUTSIDE_SHARE_PREFIX}/{base}" if base else OUTSIDE_SHARE_PREFIX
