"""Active-directory path semantics and the session-level directory rules.

Pure at import time (standard library plus :mod:`scigent.workspace.errors`), so every layer can import
it without cycles. Nothing here raises on bad input except :func:`make_active_dir` (a programming error
at a trusted seam) and the session-level calls, which refuse with :class:`ActiveDirError`; everything
else returns a :class:`ResolvedPath` with ``ok=False`` or a :class:`Refusal`.

Semantics, stated once
----------------------
* **cwd, not jail.** :func:`resolve_path` resolves any spelling (relative, absolute, ``..``); WHO may
  touch the result is :mod:`scigent.workspace.access`'s decision, not this module's.
* **Logical vs real.** ``ActiveDir.logical`` is what is stored and shown (absolute, ``normpath``'d,
  symlinks unresolved); ``..`` collapses LEXICALLY first (like ``cd -L`` in bash). Identity (equal-or-
  subdir checks, daemon-group and lock keys) uses ``key = normcase(realpath(logical))`` (:func:`dir_key`),
  so a symlink or junction can never be used to escape a bound and two sessions in one tree agree.
* **FUSE mounts are refused by string analysis only**, before any ``realpath``: probing a sick
  ``/dbfs`` mount can wedge the probing process in D-state (see ``kernel/command_policy.py``, whose
  ``MOUNT_ROOTS`` :data:`MOUNT_ROOTS` mirrors; a test pins the two equal).
* **Children** start at their parent's current directory or a descendant of it
  (:func:`validate_child_dir`); their directory is fixed for their whole run.
* **Windows.** ``\\\\?\\`` prefixes are stripped, the ``\\\\.\\`` device namespace, reserved device
  names (``NUL``, ``con.txt``, ``COM1``...), drive-relative spellings (``D:foo``), alternate data
  streams and characters Windows forbids in names are refused. Case-insensitivity comes from
  ``normcase`` in the key.

Refusals carry a :mod:`scigent.workspace.errors` code plus structured detail (``reason``, ``path``...),
never prose: the wording lives with the tool that renders them.
"""

from __future__ import annotations

import logging
import os
import posixpath
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, TypeAlias

from scigent.workspace.errors import ACTIVE_DIR_MISSING, INVALID_PATH, OUTSIDE_PARENT_SCOPE, PROTECTED_PATH

__all__ = [
    "ACTIVE_DIR_NOT_SAVED",
    "ACTIVE_DIR_REQUIRED",
    "ACTIVE_DIR_UNEXPECTED",
    "MOUNT_ROOTS",
    "OUTSIDE_SHARE_PREFIX",
    "ActiveDir",
    "ActiveDirError",
    "DirKey",
    "Refusal",
    "ResolvedPath",
    "can_persist",
    "check_active_dir",
    "dir_key",
    "display",
    "is_within",
    "make_active_dir",
    "move_session",
    "on_dir_change",
    "persist_root_dir",
    "relativize_for_share",
    "resolve_path",
    "row_active_dir",
    "validate_child_dir",
    "validate_root_dir",
]

# --------------------------------------------------------------------------------------------
# Directory identity
# --------------------------------------------------------------------------------------------

DirKey: TypeAlias = str
"""``os.path.normcase(os.path.realpath(p))``: the identity of a directory (Windows-safe)."""


def dir_key(path: str | os.PathLike[str]) -> DirKey:
    """The :data:`DirKey` of ``path``: ``normcase(realpath(abspath(path)))``; a missing path still yields a key."""
    return os.path.normcase(realpath(os.path.abspath(os.fspath(path))))


def realpath(path: str) -> str:
    """``os.path.realpath`` of an absolute ``path``, with one filesystem query on Windows where the stdlib makes
    two (it re-resolves the unprefixed spelling); any spelling that could differ takes the stdlib route."""
    if not _IS_WINDOWS or not os.path.isabs(path) or path.startswith("\\\\"):
        return os.path.realpath(path)
    path = os.path.normpath(path)
    try:
        final = _getfinalpathname(path)
    except FileNotFoundError:
        head, name = os.path.split(path)
        if not name or os.path.lexists(path):  # a dangling link resolves through its target
            return os.path.realpath(path)
        try:
            final = os.path.join(_getfinalpathname(head), name)
        except (OSError, ValueError):
            return os.path.realpath(path)
    except (OSError, ValueError):
        return os.path.realpath(path)
    if not final.startswith("\\\\?\\") or final.startswith("\\\\?\\UNC\\"):
        return os.path.realpath(path)
    plain = final[4:]
    if len(plain) >= 260 or _win_component_problem(plain) is not None or any(
        c.endswith((".", " ")) for c in plain.split("\\")[1:]
    ):
        return os.path.realpath(path)
    return plain


@dataclass(frozen=True, slots=True)
class ActiveDir:
    """A session's current directory. ``logical`` is shown and stored, ``key`` compared."""

    logical: str  # absolute, os.path.normpath'd, no trailing separator, symlinks unresolved
    real: str  # os.path.realpath(logical)
    key: DirKey  # os.path.normcase(real)


@dataclass(frozen=True, slots=True)
class Refusal:
    """A refusal: an error code plus structured detail (no prose); ``detail["limit"]`` names a limit hit."""

    code: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def limit(self) -> str | None:
        value = self.detail.get("limit")
        return value if isinstance(value, str) else None

log = logging.getLogger(__name__)

_IS_WINDOWS = os.name == "nt"
if _IS_WINDOWS:
    from nt import _getfinalpathname

MOUNT_ROOTS: tuple[str, ...] = ("/dbfs",)
"""FUSE mount roots never resolved or entered; equal to ``kernel.command_policy.MOUNT_ROOTS`` (pinned by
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

    Both arguments are keys (:func:`dir_key` / ``ActiveDir.key``), so case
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
        real = realpath(logical)
    except (OSError, ValueError):
        return _bad(shown, "unresolvable")
    # Same value as dir_key(logical) (abspath is a no-op here); pinned by a test.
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


# --------------------------------------------------------------------------------------------
# Session-level rules (the gateway, the host tool and the UI call these)
# --------------------------------------------------------------------------------------------

ACTIVE_DIR_REQUIRED: Final = "active_dir_required"
ACTIVE_DIR_UNEXPECTED: Final = "active_dir_unexpected"
ACTIVE_DIR_NOT_SAVED: Final = "active_dir_not_saved"

DirChangeListener: TypeAlias = Callable[[str, ActiveDir], None]
_listeners: list[DirChangeListener] = []


class ActiveDirError(ValueError):
    """A refused active-directory request. ``code`` is a stable machine string."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def row_active_dir(row: Mapping[str, Any] | None) -> ActiveDir | None:
    """The session row's active directory, or ``None`` (unset or unusable)."""
    raw = (row or {}).get("active_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return make_active_dir(raw)
    except ValueError:
        return None


def validate_root_dir(raw: object) -> ActiveDir:
    """The :class:`ActiveDir` for a user-picked directory; refuses a missing value, an unusable path, a
    directory that does not exist and a protected system path (contracts govern access elsewhere)."""
    from scigent.workspace.access import is_system_path

    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str) or not raw.strip():
        raise ActiveDirError(ACTIVE_DIR_REQUIRED, "This session needs a directory.")
    try:
        active_dir = make_active_dir(raw)
    except ValueError as exc:
        raise ActiveDirError(INVALID_PATH, f"Not a usable directory path: {raw!r}.") from exc
    if check_active_dir(active_dir) is not None:
        raise ActiveDirError(ACTIVE_DIR_MISSING, f"The directory does not exist: {active_dir.logical}.")
    if is_system_path(active_dir.logical):
        raise ActiveDirError(PROTECTED_PATH, f"A system directory cannot be a session directory: {active_dir.logical}.")
    return active_dir


def _setter(state_db: Any, name: str) -> Callable[..., object] | None:
    fn = getattr(state_db, name, None)
    return fn if callable(fn) else None


def can_persist(state_db: Any) -> bool:
    """Whether the State DB can store a session's active directory."""
    return _setter(state_db, "set_session_active_dir") is not None


def on_dir_change(listener: DirChangeListener) -> Callable[[], None]:
    """Call ``listener(session_id, new_dir)`` after every stored directory change; returns its unsubscribe."""
    _listeners.append(listener)
    return lambda: _listeners.remove(listener) if listener in _listeners else None


def _changed(session_id: str, new_dir: ActiveDir) -> None:
    from scigent.workspace.access import invalidate

    invalidate(session_id)
    for listener in tuple(_listeners):
        try:
            listener(session_id, new_dir)
        except Exception:  # noqa: BLE001 - a listener must not undo a stored move
            log.warning("active directory listener failed for %s", session_id, exc_info=True)


def persist_root_dir(state_db: Any, session_id: str, active_dir: ActiveDir) -> None:
    """Store a new root's starting directory as its active directory."""
    bind = _setter(state_db, "bind_root_session_dir") or _setter(state_db, "set_session_active_dir")
    if bind is None:
        raise ActiveDirError(ACTIVE_DIR_NOT_SAVED, "This install cannot store session directories yet.")
    bind(session_id, active_dir.logical)
    _changed(session_id, active_dir)


def move_session(state_db: Any, session_id: str, new_dir: ActiveDir) -> None:
    """A user-driven directory change: persist it, then tell every listener."""
    set_dir = _setter(state_db, "set_session_active_dir")
    if set_dir is None:
        raise ActiveDirError(ACTIVE_DIR_NOT_SAVED, "This install cannot store session directories yet.")
    set_dir(session_id, new_dir.logical)
    _changed(session_id, new_dir)
