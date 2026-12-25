"""Session workspace filesystem helpers, rooted at a session's ``artifact_dir`` (SOFT-1893).

Framework-free reads over the session's local ``artifact_dir`` (plain local FS — no SDK
round-trip): a directory listing, a bounded file read and a filename search. The desktop core
resolves the dir via :func:`scigent.state.sessions.ensure_session_artifact_dir` and calls these;
keeping the shape + traversal-safety logic here makes it unit-testable on its own.

Security: every path is resolved through :func:`resolve_within`, which realpath-resolves the
candidate (following symlinks) and confirms it stays inside the artifact root — so ``..`` traversal
and symlink-escape both fail closed to ``None`` (the caller maps that to "not found").
"""

from __future__ import annotations

import base64
import fnmatch
import mimetypes
import os
from pathlib import Path
from typing import Any

# Cap a single file-content read so one giant artifact can't blow the response / daemon memory.
_MAX_CONTENT_BYTES = 2 * 1024 * 1024  # 2 MiB


def resolve_within(root: Path, rel: str) -> Path | None:
    """Resolve workspace-relative ``rel`` under ``root``, returning the realpath ONLY if it stays
    inside ``root`` — else ``None`` (``..`` traversal or a symlink escaping the root). ``rel`` empty
    → the root itself."""
    root_real = root.resolve()
    try:
        candidate = (root_real / rel).resolve() if rel else root_real
    except (OSError, ValueError):
        # ValueError: an embedded NUL in ``rel`` (Path.resolve raises "embedded null byte").
        # Both fail closed to None → 404, never a 500.
        return None
    if candidate == root_real:
        return candidate
    try:
        candidate.relative_to(root_real)
    except ValueError:
        return None
    return candidate


def _entry(root_real: Path, p: Path) -> dict[str, Any] | None:
    """One filesystem list entry, or ``None`` if it can't be stat'd (a broken symlink)."""
    try:
        is_dir = p.is_dir()
        size = None if is_dir else p.stat().st_size
        mtime = int(p.stat().st_mtime)
    except OSError:
        return None
    rel = p.relative_to(root_real).as_posix()
    return {
        "id": rel,
        "name": p.name,
        "path": rel,
        "type": "directory" if is_dir else "file",
        "bytes": size,
        "modified_at": mtime,
    }


def dir_entries(root: Path, rel: str, *, limit: int, order: str) -> tuple[list[dict[str, Any]], bool] | None:
    """List the entries of directory ``rel`` under ``root`` (non-recursive), sorted by name.

    Returns ``(entries, has_more)`` or ``None`` when ``rel`` escapes the root, is missing, or names
    a file (the route then either 404s or, for a file, serves :func:`file_content` instead)."""
    target = resolve_within(root, rel)
    if target is None or not target.is_dir():
        return None
    root_real = root.resolve()
    children = sorted(target.iterdir(), key=lambda p: p.name.lower(), reverse=(order == "desc"))
    entries = [e for p in children if (e := _entry(root_real, p)) is not None]
    return entries[:limit], len(entries) > limit


def file_content(root: Path, rel: str, *, max_bytes: int = _MAX_CONTENT_BYTES) -> dict[str, Any] | None:
    """Read file ``rel`` under ``root`` as the omnigent file-content payload.

    UTF-8 text is returned inline (``encoding: "utf-8"``); anything that isn't valid UTF-8 is
    base64 (``encoding: "base64"``). Reads at most ``max_bytes`` and flags ``truncated``. Returns
    ``None`` when ``rel`` escapes the root, is missing, or names a directory."""
    target = resolve_within(root, rel)
    if target is None or not target.is_file():
        return None
    try:
        # Read at most max_bytes+1 (NOT the whole file) so a multi-GB artifact can't OOM the
        # daemon just to return a 2 MiB slice; the +1 byte is how we detect truncation.
        with target.open("rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        # Unreadable (perms / odd inode) → 404, consistent with how _entry skips such files in a
        # listing (rather than a 500).
        return None
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    content_type = mimetypes.guess_type(target.name)[0]
    try:
        encoding, content = "utf-8", raw.decode("utf-8")
    except UnicodeDecodeError:
        # A truncation cut can land INSIDE a multibyte UTF-8 char — that's still a text file, not
        # binary. Back off up to 3 bytes (max UTF-8 char is 4) to the last valid boundary and, if
        # the prefix decodes, keep it as text. Only genuinely-undecodable bytes fall to base64.
        decoded = None
        if truncated:
            for k in (1, 2, 3):
                try:
                    decoded = raw[:-k].decode("utf-8")
                    break
                except UnicodeDecodeError:
                    continue
        if decoded is not None:
            encoding, content = "utf-8", decoded
        else:
            encoding, content = "base64", base64.b64encode(raw).decode("ascii")
    return {
        "object": "session.environment.filesystem.file_content",
        "content_type": content_type,
        "encoding": encoding,
        "content": content,
        "truncated": truncated,
    }


def _walk_files(root_real: Path):
    """Yield every regular file under ``root_real`` (symlinks NOT followed — no loop/escape)."""
    for dirpath, _dirnames, filenames in os.walk(root_real, followlinks=False):
        for name in filenames:
            yield Path(dirpath) / name


def _globs(spec: str) -> list[str]:
    return [g.strip() for g in spec.split(",") if g.strip()]


def _matches_any(rel: str, name: str, patterns: list[str]) -> bool:
    """True if the rel path OR its basename matches any comma-split glob (VSCode-style)."""
    return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(name, g) for g in patterns)


def search(root: Path, *, q: str, include: str, exclude: str, limit: int) -> list[dict[str, Any]]:
    """Recursive file search under ``root``: keep files whose rel-path contains ``q`` (case-
    insensitive; empty ``q`` matches all), that match any ``include`` glob (empty = all), and that
    match no ``exclude`` glob. ``include``/``exclude`` are comma-separated globs."""
    root_real = root.resolve()
    q_l = q.lower()
    inc, exc = _globs(include), _globs(exclude)
    out: list[dict[str, Any]] = []
    for p in sorted(_walk_files(root_real), key=lambda p: p.as_posix()):
        e = _entry(root_real, p)
        if e is None:
            continue
        rel, name = e["path"], e["name"]
        if q_l and q_l not in rel.lower():
            continue
        if inc and not _matches_any(rel, name, inc):
            continue
        if exc and _matches_any(rel, name, exc):
            continue
        out.append(e)
        if len(out) >= limit:
            break
    return out
