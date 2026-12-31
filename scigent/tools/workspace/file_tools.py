"""Buffered file tools of every session with a workspace (owner decisions Q1/Q2/Q3/Q7).

``contract_read``, ``contract_search``, ``contract_list_dir``, ``contract_write_file`` and ``contract_create``
replace the SDK file builtins (Q3). Every path resolves against the caller's active directory (``..``
allowed, absolute accepted); every access goes through :func:`scigent.workspace.authority.authorize`
(read for the three readers, write for the writers), so the Q1/Q2 boundary has one home. Before that,
every READ consults :mod:`scigent.kernel.secret_paths` (TL-1): a protected secret is refused
``SECRET_DENIED`` with that module's one refusal text, and ``contract_search`` skips secret files
under its root silently.

- Reads always show the BUFFERED state: a file resident in the region buffer is served from its
  snapshot (including accepted edits not yet on disk); other files come from disk. Images and PDF pages
  come back as image blocks and notebooks as cells with their outputs (:mod:`.media`); other files the
  buffer cannot hold are read from disk as text; other binaries are refused.
- Writes go through the buffer (``WriteFile`` / ``CreateFile``) and are acked AFTER their flush
  (Q7): the result says ``flushed: true``, or carries a ``notice`` when the flush failed or is still
  pending. A file the buffer cannot hold is written through (barrier, atomic write, notify).
- Mode 0 (step-by-step): each write call is charged against the per-turn caps
  (:class:`~scigent.workspace.step_mode.StepBudget`); a refused charge writes nothing.
- ``contract_write_file`` passes the region versions the same caller last saw through ``contract_read``
  as ``base_versions``, so overwriting a region someone else changed since is ``STALE`` unless ``force``.

Result shapes (pinned)::

    contract_read                    -> str (header line, then content), or
                                        {"ok": True, "images": [text and image blocks]} for images, PDFs
                                        and notebooks with image outputs
    contract_search / contract_list_dir -> str (header line, then content) on success
    contract_write_file / contract_create -> {"ok": True, "path", "changed", "file_version", "flushed",
                                              ["unchanged"], ["notice"], ["lost_to_external"], ["file_gone"]}
    any refusal                      -> {"ok": False, "error": "<CODE>", "hint": "...", "path": "..."}

Seams (until wired the tools refuse ``WORKSPACE_UNAVAILABLE``): :class:`FileToolsBackend` (the caller's
``workspace.authority.view``, the buffer registry, the caller's ``Owner``, the turn id for step caps, the
flush wait and the write-through). Install with :func:`install`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import fnmatch
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Hashable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from scigent.kernel.secret_paths import SECRET_DENIED, SecretPaths
from scigent.tools.workspace import media
from scigent.tools.wrap import wrap_tool
from scigent.workspace import authority
from scigent.workspace.active_dir import ActiveDir, ResolvedPath, dir_key, make_active_dir, resolve_path
from scigent.workspace.buffer.segment_text import BINARY_SUFFIXES, split_lines
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    BufferRegistry,
    CreateFile,
    FileSnapshot,
    FlushOutcome,
    RegionId,
    Unbufferable,
    WriteFile,
    WriteOp,
    WriteResult,
)
from scigent.workspace.context import active_dir_or_none
from scigent.workspace.errors import (
    ACCESS_CONTRACT_REQUIRED,
    ACTIVE_DIR_MISSING,
    AMBIGUOUS,
    BROKER_DENIED,
    BUSY,
    FILE_GONE,
    FLUSH_FAILED,
    INVALID_PATH,
    NEEDS_LOCK,
    NOT_FOUND,
    OUTSIDE_PARENT_SCOPE,
    PROTECTED_PATH,
    STALE,
    STEP_MODE_LIMIT,
    SYNTAX,
    UNBUFFERABLE,
)
from scigent.workspace.interfaces import (
    BARRIER_TIMEOUT_TOOL_S,
    CONTRACT_CREATE,
    CONTRACT_LIST_DIR,
    CONTRACT_READ,
    CONTRACT_SEARCH,
    CONTRACT_WRITE_FILE,
    BarrierOutcome,
    FlushTicket,
    Owner,
)
from scigent.workspace.step_mode import StepBudget

__all__ = [
    "INVALID_PATTERN",
    "RENDER_FAILED",
    "SECRET_DENIED_CODE",
    "WORKSPACE_UNAVAILABLE",
    "FileToolsBackend",
    "contract_create",
    "contract_create_async",
    "contract_list_dir",
    "contract_list_dir_async",
    "contract_read",
    "contract_read_async",
    "contract_search",
    "contract_search_async",
    "contract_write_file",
    "contract_write_file_async",
    "install",
    "is_stubbed",
    "reset",
    "secret_refusal",
]

WORKSPACE_UNAVAILABLE = "WORKSPACE_UNAVAILABLE"
"""No session workspace is bound to this call (no base directory, or the seams are not wired)."""

INVALID_PATTERN = "INVALID_PATTERN"
"""``contract_search`` got a pattern ``re`` cannot compile, or neither a pattern nor a glob."""

RENDER_FAILED = "RENDER_FAILED"
"""An image, PDF page or notebook could not be rendered; the hint carries the renderer's reason."""

SECRET_DENIED_CODE = "SECRET_DENIED"
"""A read door was aimed at a protected secret location (:mod:`scigent.kernel.secret_paths`). The
hint is that module's ``SECRET_DENIED`` text."""

SearchMode = Literal["content", "files", "count"]

# Caps (the manifests' ``max_result_size_chars`` is the backstop above these).
READ_DEFAULT_LINES = 2000
READ_MAX_CHARS = 20_000
LINE_MAX_CHARS = 2000
SEARCH_DEFAULT_RESULTS = 100
SEARCH_MAX_RESULTS = 500
SEARCH_MAX_CONTEXT = 10
SEARCH_LINE_CHARS = 240
SEARCH_MAX_FILES = 20_000
SEARCH_MAX_FILE_BYTES = 4 * 1024 * 1024
SEARCH_MODES: tuple[str, ...] = ("content", "files", "count")
LIST_DEFAULT_DEPTH = 1
LIST_MAX_DEPTH = 4
LIST_MAX_ENTRIES = 1000
CHANGED_SHOWN = 50
_READ_MEMO_CAP = 4096
_SNIFF_BYTES = 8192

SKIP_DIRS: frozenset[str] = frozenset(
    {".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache",
     ".ruff_cache", ".tox", ".nox", ".idea", ".eggs"}
)  # fmt: skip
"""Directories ``contract_search`` never enters and ``contract_list_dir`` lists but never expands."""


# --------------------------------------------------------------------------------------------
# Seams
# --------------------------------------------------------------------------------------------


@runtime_checkable
class FileToolsBackend(Protocol):
    """What the tools need from the rest of the runtime."""

    def access_view(self, session_id: str) -> authority.AccessView | None:
        """The session's directory and reach (``workspace.authority.view``); ``None`` = no workspace."""
        ...

    def buffer(self) -> BufferRegistry:
        """The process buffer registry (BUF8)."""
        ...

    def owner(self, session_id: str) -> Owner:
        """The calling session/agent as a stable buffer :class:`Owner` (same ``born_at`` every call)."""
        ...

    def turn_id(self, session_id: str) -> Hashable | None:
        """The current user turn (for mode-0 caps); ``None`` when unknown (no charge is made)."""
        ...

    async def await_flush(self, ticket: FlushTicket | None, *, timeout_s: float) -> BarrierOutcome:
        """Wait until ``ticket``'s flush resolved (Q7: ack after flush). ``None`` = nothing to wait for."""
        ...

    async def write_through(self, path: str, data: bytes) -> FlushOutcome:
        """Barrier, then an atomic disk write of a file the buffer cannot hold, then notify the buffer."""
        ...


class _UnwiredBackend:
    def access_view(self, session_id: str) -> authority.AccessView | None:
        return None

    def buffer(self) -> BufferRegistry:
        raise RuntimeError("file tools backend is not wired")

    def owner(self, session_id: str) -> Owner:
        raise RuntimeError("file tools backend is not wired")

    def turn_id(self, session_id: str) -> Hashable | None:
        return None

    async def await_flush(self, ticket: FlushTicket | None, *, timeout_s: float) -> BarrierOutcome:
        raise RuntimeError("file tools backend is not wired")

    async def write_through(self, path: str, data: bytes) -> FlushOutcome:
        raise RuntimeError("file tools backend is not wired")


def _kernel_session_id() -> str:
    from scigent.kernel.session_context import get_active_session_id  # lazy: scigent.kernel is heavy

    return get_active_session_id()


T = TypeVar("T")


def _run_sync(make: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run a coroutine from sync code: directly when no loop runs in this thread, else on a helper thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make())
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, make()).result()


_STUB_BACKEND = _UnwiredBackend()
_LOCK = threading.Lock()
_backend: FileToolsBackend = _STUB_BACKEND
_session_id_fn: Callable[[], str] = _kernel_session_id
_budget = StepBudget()


def install(
    *,
    backend: FileToolsBackend | None = None,
    session_id: Callable[[], str] | None = None,
    budget: StepBudget | None = None,
) -> None:
    """Wire the real backend (or a test fake). Arguments left ``None`` keep their binding."""
    global _backend, _session_id_fn, _budget
    with _LOCK:
        if backend is not None:
            _backend = backend
        if session_id is not None:
            _session_id_fn = session_id
        if budget is not None:
            _budget = budget


def reset() -> None:
    """Restore the unwired stubs and forget remembered read versions (test hook)."""
    global _backend, _session_id_fn, _budget
    with _LOCK:
        _backend, _session_id_fn, _budget = _STUB_BACKEND, _kernel_session_id, StepBudget()
    _READS.clear()


def is_stubbed() -> bool:
    return _backend is _STUB_BACKEND


# --------------------------------------------------------------------------------------------
# Model-facing wording (its one authored home)
# --------------------------------------------------------------------------------------------

_HINTS: dict[str, str] = {
    WORKSPACE_UNAVAILABLE: "the file tools work only in a session with a workspace (an active directory or a scratchpad)",
    ACTIVE_DIR_MISSING: "your active directory is unusable; ask the user to set one",
    INVALID_PATH: "not a usable path; pass a path relative to your active directory (.. allowed) or an absolute one",
    NOT_FOUND: "no such file; check the path with contract_list_dir or contract_search",
    ACCESS_CONTRACT_REQUIRED: (
        "that path is outside your directory and the user has not granted access to it; "
        "stay in scope or ask the user to grant access to that folder"
    ),
    OUTSIDE_PARENT_SCOPE: ("that path is outside what you (or your parent) may touch; stay inside it or report back"),
    PROTECTED_PATH: "that path is protected and can never be written",
    BROKER_DENIED: "that access was not approved",
    STEP_MODE_LIMIT: "step-by-step mode allows only a few writes per turn; finish the turn and let the user review",
    UNBUFFERABLE: (
        "this file is binary; contract_read shows text, images, PDFs and notebooks "
        "(use process_document for .docx, .pptx, .xlsx and similar documents)"
    ),
    STALE: "the file changed since you last read it; re-read it with contract_read, then write again",
    BUSY: "another agent is editing that part of the file; work elsewhere and retry in a few seconds",
    NEEDS_LOCK: "another agent holds the enclosing class or file; retry in a few seconds",
    SYNTAX: "the new text does not parse; fix the syntax error and write again (nothing was changed)",
    AMBIGUOUS: "the change is ambiguous; re-read the file and write again",
    FILE_GONE: "the file was deleted on disk; re-check with contract_list_dir",
    FLUSH_FAILED: "the change could not be written to disk; re-read the file before trying again",
    INVALID_PATTERN: "not a valid Python regular expression; fix it, or pass literal=true",
}
_EXISTS_HINT = "the file already exists; read it with contract_read and use contract_write_file to change it"
_IS_DIR_HINT = "that is a directory; use contract_list_dir"
_NOT_DIR_HINT = "that is a file, not a directory; use contract_read"
_NO_DIR_HINT = "no such directory; check the path with contract_list_dir"
_NO_QUERY_HINT = "pass a pattern to search contents, a glob to find files, or both"
_MODE_HINT = "mode is one of: content, files, count"
_FLUSH_FAILED_NOTICE = (
    "accepted in the buffer but NOT yet on disk: the flush failed ({error}); re-read the file before redoing anything"
)
_FLUSH_PENDING_NOTICE = "accepted in the buffer; the disk write is still pending (shell commands wait for it)"


def _refuse(code: str, path: str, hint: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, "hint": hint or _HINTS.get(code, "refused"), "path": path, **extra}


def secret_refusal(
    secrets: SecretPaths, tool: str, path: str, shown: str, *, key: str = "path"
) -> dict[str, Any] | None:
    """The TL-1 refusal when ``path`` is a protected secret location, else ``None``.

    Every workspace read door (file tools and graph reads) calls this before authority or I/O, so a
    secret is refused with the one ``SECRET_DENIED`` text whatever reach the caller holds."""
    if not secrets.matches(path):
        return None
    hint = SECRET_DENIED.format(what=f"{tool} of '{shown}'")
    return {"ok": False, "error": SECRET_DENIED_CODE, "hint": hint, key: shown}


def _split_denial(reason: str) -> tuple[str, str]:
    """``authorize`` denies with ``"<CODE>: <reason>"``; return ``(code, reason)``."""
    code, sep, rest = reason.partition(":")
    code = code.strip()
    if sep and code.isupper():
        return code, rest.strip()
    return BROKER_DENIED, reason


# --------------------------------------------------------------------------------------------
# Call context
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Ctx:
    sid: str
    view: authority.AccessView
    cur: ActiveDir
    be: FileToolsBackend

    def show(self, path: str) -> str:
        """``path`` as the model should see it: relative to the active dir (``../`` allowed)."""
        try:
            rel = os.path.relpath(path, self.cur.logical)
        except ValueError:  # another drive
            return path.replace("\\", "/")
        return path.replace("\\", "/") if os.path.isabs(rel) else rel.replace("\\", "/")

    def show_id(self, rid: str) -> str:
        path, sep, sym = rid.partition("::")
        return self.show(path) + sep + sym if sep else rid


def _context(sid: str | None, backend: FileToolsBackend | None) -> _Ctx | dict[str, Any]:
    be = backend if backend is not None else _backend
    sid = sid if sid is not None else _session_id_fn()
    view = be.access_view(sid) if sid else None
    if view is None:
        return _refuse(WORKSPACE_UNAVAILABLE, "")
    cur = active_dir_or_none()
    if cur is None:
        try:
            cur = make_active_dir(view.active_dir)
        except ValueError:
            return _refuse(ACTIVE_DIR_MISSING, view.active_dir)
    return _Ctx(sid, view, cur, be)


def _resolve(ctx: _Ctx, raw: object) -> ResolvedPath | dict[str, Any]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = "."
    if not isinstance(raw, (str, os.PathLike)):
        return _refuse(INVALID_PATH, "")
    res = resolve_path(ctx.cur, raw)
    if res.refusal is not None:
        return _refuse(INVALID_PATH, str(res.refusal.detail.get("path") or raw))
    return res


async def _authorize(ctx: _Ctx, op: authority.Op, path: str, tool: str) -> dict[str, Any] | None:
    decision = await authority.authorize(op, path, ctx.view, tool_name=tool)
    if decision.allow:
        return None
    code, _ = _split_denial(decision.reason)
    return _refuse(code, ctx.show(path))


async def _prepare(
    tool: str, op: authority.Op, raw: object, sid: str | None, backend: FileToolsBackend | None
) -> tuple[_Ctx, ResolvedPath] | dict[str, Any]:
    ctx = _context(sid, backend)
    if isinstance(ctx, dict):
        return ctx
    res = _resolve(ctx, raw)
    if isinstance(res, dict):
        return res
    if op == "read":  # TL-1: a secret is refused before authority is even asked (no prompt for it)
        secrets = SecretPaths.current()
        for candidate in (res.logical, res.real):
            refused = secret_refusal(secrets, tool, candidate, ctx.show(res.logical))
            if refused is not None:
                return refused
    denied = await _authorize(ctx, op, res.logical, tool)
    if denied is not None:
        return denied
    return ctx, res


def _int_arg(value: object, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            return default
    return max(lo, min(hi, value))


# --------------------------------------------------------------------------------------------
# Remembered read versions (what each caller last saw, for contract_write_file's STALE check)
# --------------------------------------------------------------------------------------------


class _ReadMemo:
    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._lock = threading.Lock()
        self._data: OrderedDict[tuple[Owner, str], dict[RegionId, int]] = OrderedDict()

    def note(self, owner: Owner, path: str, versions: Mapping[RegionId, int]) -> None:
        key = (owner, dir_key(path))
        with self._lock:
            merged = self._data.pop(key, {})
            merged.update(versions)
            self._data[key] = merged
            while len(self._data) > self._cap:
                self._data.popitem(last=False)

    def get(self, owner: Owner, path: str) -> dict[RegionId, int] | None:
        with self._lock:
            got = self._data.get((owner, dir_key(path)))
            return dict(got) if got else None

    def forget(self, owner: Owner, path: str) -> None:
        with self._lock:
            self._data.pop((owner, dir_key(path)), None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_READS = _ReadMemo(_READ_MEMO_CAP)


def _seen_versions(snap: FileSnapshot, first: int, last: int) -> dict[RegionId, int]:
    """Versions of the text-bearing regions overlapping lines ``first..last``."""
    return {r.id: r.version for r in snap.regions if r.kind != "class" and r.start_line <= last and r.end_line >= first}


# --------------------------------------------------------------------------------------------
# Disk helpers (files the buffer does not hold)
# --------------------------------------------------------------------------------------------


def _read_disk_text(path: str, max_bytes: int | None = None) -> str | None:
    """Text of a non-resident file (``None`` for binary / unreadable). Undecodable bytes are replaced."""
    if os.path.splitext(path)[1].lower() in BINARY_SUFFIXES:
        return None
    try:
        with open(path, "rb") as fh:
            data = fh.read() if max_bytes is None else fh.read(max_bytes + 1)
    except OSError:
        return None
    if max_bytes is not None and len(data) > max_bytes:
        return None
    if b"\x00" in data[:_SNIFF_BYTES] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            if not data.startswith((b"\xff\xfe", b"\xfe\xff")):
                break
    return data.decode("utf-8", errors="replace")


def _resident(reg: BufferRegistry) -> list[str]:
    fn = getattr(reg, "resident", None)
    try:
        return list(fn()) if callable(fn) else []
    except Exception:  # noqa: BLE001 - a listing aid only
        return []


def _resident_snapshot(reg: BufferRegistry, path: str, resident_keys: Mapping[str, str]) -> FileSnapshot | None:
    if dir_key(path) not in resident_keys:
        return None
    try:
        return reg.snapshot(path)
    except Exception:  # noqa: BLE001 - evicted or gone meanwhile: fall back to disk
        return None


# --------------------------------------------------------------------------------------------
# contract_read
# --------------------------------------------------------------------------------------------


def _render_lines(lines: list[str], first: int, limit: int) -> tuple[list[str], int]:
    """Numbered lines from 1-based ``first``; returns (rendered, last line shown)."""
    out: list[str] = []
    used = 0
    last = first - 1
    for n in range(first, min(len(lines), first + limit - 1) + 1):
        text = lines[n - 1]
        if len(text) > LINE_MAX_CHARS:
            text = text[:LINE_MAX_CHARS] + " [line truncated]"
        row = f"{n:>6}\t{text}"
        if out and used + len(row) + 1 > READ_MAX_CHARS:
            break
        out.append(row)
        used += len(row) + 1
        last = n
    return out, last


def _read_media(
    kind: media.MediaKind, path: str, shown: str, first: int, count: int, pages: str | None
) -> dict[str, Any] | str | None:
    """An image, PDF or notebook read; ``None`` sends a notebook that is not valid JSON to the text path."""
    if kind == "image":
        got = media.read_image(path, shown)
    elif kind == "pdf":
        got = media.read_pdf(path, shown, pages)
    else:
        raw = _read_disk_text(path)
        parsed = media.notebook_lines(raw) if raw is not None else None
        if parsed is None:
            return None
        lines, images = parsed
        if first > len(lines):
            return f"# {shown} (notebook, {len(lines)} lines): no lines at offset {first}"
        rows, last = _render_lines(lines, first, count)
        return media.read_notebook(shown, first, last, len(lines), rows, images)
    if isinstance(got, str) and got.startswith("error: "):
        return _refuse(RENDER_FAILED, shown, got.removeprefix("error: "))
    return got


async def contract_read_async(
    path: str,
    offset: int = 1,
    limit: int = READ_DEFAULT_LINES,
    pages: str | None = None,
    *,
    session_id: str | None = None,
    backend: FileToolsBackend | None = None,
) -> str | dict[str, Any]:
    """The tool body. ``session_id``/``backend`` default to the installed seams."""
    prep = await _prepare(CONTRACT_READ, "read", path, session_id, backend)
    if isinstance(prep, dict):
        return prep
    ctx, res = prep
    shown = ctx.show(res.logical)
    if os.path.isdir(res.real):
        return _refuse(INVALID_PATH, shown, _IS_DIR_HINT)
    first = _int_arg(offset, 1, 1, 10**9)
    count = _int_arg(limit, READ_DEFAULT_LINES, 1, READ_DEFAULT_LINES)
    kind = media.kind_of(res.logical)
    if kind is not None and os.path.isfile(res.real):
        got = await asyncio.to_thread(_read_media, kind, res.logical, shown, first, count, pages)
        if got is not None:
            return got
    reg = ctx.be.buffer()
    opened = reg.open(res.logical)
    snap: FileSnapshot | None = None
    status = ""
    if isinstance(opened, Unbufferable):
        if opened.reason == "missing":
            return _refuse(NOT_FOUND, shown)
        if opened.reason == "binary":
            return _refuse(UNBUFFERABLE, shown)
        text = _read_disk_text(res.logical)
        if text is None:
            return _refuse(UNBUFFERABLE, shown)
        status = f", from disk: {opened.reason}"
    else:
        snap = reg.snapshot(res.logical)
        text = snap.content
        if snap.dirty:
            status = ", includes edits pending flush"
    lines = split_lines(text)
    total = len(lines)
    if total == 0:
        return f"# {shown} (empty file{status})"
    if first > total:
        return f"# {shown} ({total} lines{status}): no lines at offset {first}"
    rows, last = _render_lines(lines, first, count)
    if snap is not None:
        _READS.note(ctx.be.owner(ctx.sid), res.logical, _seen_versions(snap, first, last))
    header = f"# {shown} (lines {first}-{last} of {total}{status})"
    tail = [f"# ... more: continue with offset={last + 1}"] if last < total else []
    return "\n".join([header, *rows, *tail])


@wrap_tool()
def contract_read(
    path: str, offset: int = 1, limit: int = READ_DEFAULT_LINES, pages: str | None = None
) -> str | dict[str, Any]:
    """Read a file (buffered view): text with line numbers, images, PDF pages or a notebook."""
    return _run_sync(lambda: contract_read_async(path, offset, limit, pages))


# --------------------------------------------------------------------------------------------
# contract_search
# --------------------------------------------------------------------------------------------


def _braces(pattern: str) -> list[str]:
    """``a{b,c}d`` -> ``[abd, acd]`` (recursively; a pattern without braces is itself)."""
    m = re.search(r"\{([^{}]*)\}", pattern)
    if m is None:
        return [pattern]
    head, tail = pattern[: m.start()], pattern[m.end() :]
    return [x for alt in m.group(1).split(",") for x in _braces(head + alt + tail)]


def _glob_match(rel: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    for pat in _braces(pattern):
        if "/" in pat:
            if fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(rel, pat.removeprefix("**/")):
                return True
        elif fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pat):
            return True
    return False


def _walk_files(root: str) -> Iterator[str]:
    """Files under ``root`` in a stable order; never follows directory symlinks, skips :data:`SKIP_DIRS`."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield os.path.join(dirpath, name)


def _under(path: str, root: str) -> bool:
    rk, pk = os.path.normcase(os.path.normpath(root)), os.path.normcase(os.path.normpath(path))
    return pk == rk or pk.startswith(rk.rstrip("\\/") + os.sep)


def _clip(line: str) -> str:
    body = line.strip()
    return body[:SEARCH_LINE_CHARS] + " [...]" if len(body) > SEARCH_LINE_CHARS else body


def _matches(rx: re.Pattern[str], text: str, multiline: bool) -> list[tuple[int, str]]:
    """``(line, shown text)`` per match: per line, or across lines with ``multiline``."""
    if not multiline:
        return [(n, _clip(line)) for n, line in enumerate(split_lines(text), 1) if rx.search(line) is not None]
    out: list[tuple[int, str]] = []
    for m in rx.finditer(text):
        first, _, rest = m.group(0).partition("\n")
        extra = rest.count("\n") + 1 if rest or m.group(0).endswith("\n") else 0
        out.append((text.count("\n", 0, m.start()) + 1, _clip(first) + (f" [+{extra} lines]" if extra else "")))
    return out


def _content_rows(shown: str, lines: list[str], hits: list[tuple[int, str]], context: int) -> list[str]:
    """``path:line: text`` per hit; with ``context``, ``path-line- text`` around them and ``--`` between groups."""
    if context <= 0:
        return [f"{shown}:{n}: {body}" for n, body in hits]
    rows: list[str] = []
    hit_lines = {n: body for n, body in hits}
    last = 0
    for n, _ in hits:
        lo, hi = max(1, n - context, last + 1), min(len(lines), n + context)
        if rows and lo > last + 1:
            rows.append("--")
        for k in range(lo, hi + 1):
            rows.append(f"{shown}:{k}: {hit_lines[k]}" if k in hit_lines else f"{shown}-{k}- {_clip(lines[k - 1])}")
        last = max(last, hi)
    return rows




def _search_header(mode: str, rows: int, files: int, where: str, more: str) -> str:
    if mode == "files":
        return f"# {rows} files under {where}{more}"
    if mode == "count":
        return f"# {rows} files with matches under {where}{more}"
    return f"# {rows} matches in {files} files under {where}{more}"


async def contract_search_async(
    pattern: str | None = None,
    root: str | None = None,
    glob: str | None = None,
    mode: SearchMode = "content",
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
    multiline: bool = False,
    max_results: int = SEARCH_DEFAULT_RESULTS,
    offset: int = 0,
    *,
    session_id: str | None = None,
    backend: FileToolsBackend | None = None,
) -> str | dict[str, Any]:
    """The tool body. Searches the buffered view of resident files and disk for the rest."""
    if pattern is not None and not isinstance(pattern, str):
        return _refuse(INVALID_PATTERN, "")
    if not pattern and not glob:
        return _refuse(INVALID_PATTERN, "", _NO_QUERY_HINT)
    if mode not in SEARCH_MODES:
        return _refuse(INVALID_PATTERN, "", _MODE_HINT)
    rx: re.Pattern[str] | None = None
    if pattern:
        flags = (re.IGNORECASE if ignore_case else 0) | (re.MULTILINE | re.DOTALL if multiline else 0)
        try:
            rx = re.compile(re.escape(pattern) if literal else pattern, flags)
        except re.error as exc:
            return _refuse(INVALID_PATTERN, "", detail=str(exc))
    prep = await _prepare(CONTRACT_SEARCH, "read", root, session_id, backend)
    if isinstance(prep, dict):
        return prep
    ctx, res = prep
    cap = _int_arg(max_results, SEARCH_DEFAULT_RESULTS, 1, SEARCH_MAX_RESULTS)
    skip = _int_arg(offset, 0, 0, 10**9)
    around = _int_arg(context, 0, 0, SEARCH_MAX_CONTEXT)
    shown_mode = mode if rx is not None else "files"
    base = res.logical
    if os.path.isfile(res.real):
        candidates: list[str] = [base]
    elif os.path.isdir(res.real):
        candidates = []
    else:
        return _refuse(NOT_FOUND, ctx.show(base), _NO_DIR_HINT)
    reg = ctx.be.buffer()
    resident = {dir_key(p): p for p in _resident(reg)}
    root_key = dir_key(base)
    secrets = SecretPaths.current()  # TL-1: secret files under the root are skipped silently
    rows: list[str] = []
    units = shown_units = files_shown = scanned = 0
    end = skip + cap
    truncated = False
    seen: set[str] = set()

    def sources() -> Iterator[str]:
        yield from candidates
        if not candidates:
            yield from _walk_files(base)
            for key, p in sorted(resident.items()):  # buffered files not yet on disk
                if _under(key, root_key):
                    yield p

    for path in sources():
        key = dir_key(path)
        if key in seen:
            continue
        seen.add(key)
        rel = os.path.relpath(path, base).replace("\\", "/") if not candidates else os.path.basename(path)
        if not _glob_match(rel, glob):
            continue
        if not _under(key, root_key):  # a symlinked file escaping the searched tree
            continue
        if secrets.matches(path):
            continue
        scanned += 1
        if scanned > SEARCH_MAX_FILES:
            truncated = True
            break
        shown = ctx.show(path)
        text: str | None = None
        hits: list[tuple[int, str]] = []
        if rx is not None:
            snap = _resident_snapshot(reg, path, resident)
            text = snap.content if snap is not None else _read_disk_text(path, SEARCH_MAX_FILE_BYTES)
            if text is None:
                continue
            hits = _matches(rx, text, multiline)
            if not hits:
                continue
        n = len(hits) if shown_mode == "content" else 1
        lo, hi = max(0, skip - units), max(0, end - units)
        units += n
        if lo < min(n, hi):
            files_shown += 1
            if shown_mode == "content":
                picked = hits[lo:hi]
                if rows and around:
                    rows.append("--")
                rows += _content_rows(shown, split_lines(text or ""), picked, around)
                shown_units += len(picked)
            else:
                rows.append(f"{shown}: {len(hits)}" if shown_mode == "count" else shown)
                shown_units += 1
        if units > end:
            truncated = True
            break
    where = ctx.show(base)
    if not rows:
        what = repr(pattern) if rx is not None else f"glob {glob!r}"
        at = f" at offset {skip}" if skip and units else ""
        return f"# no matches for {what}{at} under {where} ({scanned} files searched)"
    more = f"; more results exist: continue with offset={end}, or narrow the search" if truncated else ""
    return "\n".join([_search_header(shown_mode, shown_units, files_shown, where, more), *rows])


@wrap_tool()
def contract_search(
    pattern: str | None = None,
    root: str | None = None,
    glob: str | None = None,
    mode: SearchMode = "content",
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
    multiline: bool = False,
    max_results: int = SEARCH_DEFAULT_RESULTS,
    offset: int = 0,
) -> str | dict[str, Any]:
    """Regex search over files, or a file listing by glob (buffered view), rooted at the active directory."""
    return _run_sync(
        lambda: contract_search_async(
            pattern, root, glob, mode, ignore_case, literal, context, multiline, max_results, offset
        )
    )


# --------------------------------------------------------------------------------------------
# contract_list_dir
# --------------------------------------------------------------------------------------------


def _ignored(name: str, ignore: list[str] | str | None) -> bool:
    pats = [ignore] if isinstance(ignore, str) else list(ignore or ())
    return any(_glob_match(name, str(p)) for p in pats if p)


async def contract_list_dir_async(
    path: str | None = None,
    depth: int = LIST_DEFAULT_DEPTH,
    ignore: list[str] | str | None = None,
    *,
    session_id: str | None = None,
    backend: FileToolsBackend | None = None,
) -> str | dict[str, Any]:
    """The tool body. Disk listing plus buffered files not yet on disk; pending flushes marked."""
    prep = await _prepare(CONTRACT_LIST_DIR, "read", path, session_id, backend)
    if isinstance(prep, dict):
        return prep
    ctx, res = prep
    shown = ctx.show(res.logical)
    if os.path.isfile(res.real):
        return _refuse(INVALID_PATH, shown, _NOT_DIR_HINT)
    if not os.path.isdir(res.real):
        return _refuse(NOT_FOUND, shown, _NO_DIR_HINT)
    levels = _int_arg(depth, LIST_DEFAULT_DEPTH, 1, LIST_MAX_DEPTH)
    reg = ctx.be.buffer()
    resident: dict[str, dict[str, str]] = {}  # parent dir key -> {name: mark}
    for p in _resident(reg):
        try:
            snap = reg.snapshot(p)
        except Exception:  # noqa: BLE001 - evicted meanwhile
            continue
        on_disk = os.path.exists(p)
        mark = "" if on_disk and not snap.dirty else (" (pending flush)" if on_disk else " (new, pending flush)")
        resident.setdefault(dir_key(os.path.dirname(p)), {})[os.path.basename(p)] = mark

    out: list[str] = []
    truncated = False

    def walk(directory: str, level: int) -> None:
        nonlocal truncated
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            out.append("  " * level + "[unreadable]")
            return
        pending = dict(resident.get(dir_key(directory), {}))
        names = {e.name for e in entries}
        rows: list[tuple[str, bool, os.DirEntry[str] | None]] = [
            (e.name, e.is_dir(follow_symlinks=False), e) for e in entries
        ]
        rows += [(n, False, None) for n in pending if n not in names]
        rows.sort(key=lambda r: r[0].lower())
        for name, is_dir, entry in rows:
            if _ignored(name, ignore):
                continue
            if len(out) >= LIST_MAX_ENTRIES:
                truncated = True
                return
            pad = "  " * level
            if is_dir:
                skipped = name in SKIP_DIRS
                out.append(f"{pad}{name}/" + (" (not expanded)" if skipped and level + 1 < levels else ""))
                if level + 1 < levels and not skipped and entry is not None:
                    walk(entry.path, level + 1)
            else:
                out.append(f"{pad}{name}{pending.get(name, '')}")

    walk(res.logical, 0)
    more = f"; truncated at {LIST_MAX_ENTRIES} entries, list a subdirectory" if truncated else ""
    header = f"# {shown}/ ({len(out)} entries, depth {levels}{more})"
    return "\n".join([header, *out]) if out else f"# {shown}/ (empty)"


@wrap_tool()
def contract_list_dir(
    path: str | None = None, depth: int = LIST_DEFAULT_DEPTH, ignore: list[str] | None = None
) -> str | dict[str, Any]:
    """List a directory (default: your active directory)."""
    return _run_sync(lambda: contract_list_dir_async(path, depth, ignore))


# --------------------------------------------------------------------------------------------
# contract_write_file / contract_create
# --------------------------------------------------------------------------------------------


def _write_failure(ctx: _Ctx, shown: str, result: WriteResult) -> dict[str, Any]:
    code = str(result.code)
    d = result.detail
    extra: dict[str, Any] = {}
    hint = None
    if result.code is BufferErrorCode.STALE and d.get("reason") == "exists":
        hint = _EXISTS_HINT
    elif result.code is BufferErrorCode.STALE and d.get("region"):
        extra["region"] = ctx.show_id(str(d["region"]))
        hint = _HINTS[STALE] + " (or pass force=true to overwrite their change)"
    elif result.code is BufferErrorCode.SYNTAX:
        extra.update(line=d.get("line"), msg=d.get("msg"))
    elif result.code in (BufferErrorCode.BUSY, BufferErrorCode.NEEDS_LOCK):
        extra["holders"] = len(d.get("holders") or ())
        idle = d.get("idle_for")
        if isinstance(idle, (int, float)):
            extra["idle_for_s"] = round(float(idle), 1)
    elif result.code is BufferErrorCode.UNBUFFERABLE:
        extra["reason"] = d.get("reason")
    _notices(ctx, d, extra)
    return _refuse(code, shown, hint, **extra)


def _notices(ctx: _Ctx, detail: Mapping[str, Any], into: dict[str, Any]) -> None:
    """Owner notices the store attaches to the next result (Q8 lost edits, deleted files)."""
    lost = detail.get("lost_to_external")
    if lost:
        into["lost_to_external"] = [
            {"region": ctx.show_id(str(x.get("region", ""))), "our_text": x.get("our_text", "")}
            for x in lost
            if isinstance(x, Mapping)
        ]
    gone = detail.get("file_gone")
    if gone:
        into["file_gone"] = [ctx.show(str(x.get("path", ""))) for x in gone if isinstance(x, Mapping)]


def _flush_notice(outcome: BarrierOutcome) -> str | None:
    if outcome.ok:
        return None
    if outcome.failed:
        return _FLUSH_FAILED_NOTICE.format(error=outcome.failed[0].error)
    return _FLUSH_PENDING_NOTICE


async def _write(
    tool: str,
    raw_path: str,
    text: str,
    make_op: Callable[[str, Mapping[RegionId, int] | None], WriteOp],
    *,
    create: bool,
    session_id: str | None,
    backend: FileToolsBackend | None,
) -> dict[str, Any]:
    if not isinstance(text, str):
        return _refuse(INVALID_PATH, str(raw_path), "text must be a string")
    prep = await _prepare(tool, "write", raw_path, session_id, backend)
    if isinstance(prep, dict):
        return prep
    ctx, res = prep
    shown = ctx.show(res.logical)
    if os.path.isdir(res.real):
        return _refuse(INVALID_PATH, shown, _IS_DIR_HINT)
    turn = ctx.be.turn_id(ctx.sid)
    pkey = dir_key(res.logical)
    if turn is not None:
        refusal = _budget.check_batch(ctx.sid, turn, (pkey,))
        if refusal is not None:
            return _refuse(STEP_MODE_LIMIT, shown, limit=refusal.limit, max=refusal.detail.get("max"))
    parent = os.path.dirname(res.logical)
    if not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            return _refuse(INVALID_PATH, shown, "cannot create the parent directory")
    reg = ctx.be.buffer()
    owner = ctx.be.owner(ctx.sid)
    got = reg.open(res.logical)
    if isinstance(got, Unbufferable) and got.reason != "missing":
        if create:
            return _refuse(STALE, shown, _EXISTS_HINT)
        if got.reason == "binary":
            return _refuse(UNBUFFERABLE, shown)
        outcome = await ctx.be.write_through(res.logical, text.encode("utf-8"))
        if outcome.status != "ok":
            return _refuse(FLUSH_FAILED, shown, error=outcome.error or outcome.status)
        if turn is not None:
            _budget.charge(ctx.sid, turn, pkey)
        return {"ok": True, "path": shown, "changed": [], "file_version": 0, "flushed": True, "write_through": True}
    result = reg.apply(make_op(res.logical, _READS.get(owner, res.logical)), owner)
    if not result.ok:
        return _write_failure(ctx, shown, result)
    if turn is not None:
        _budget.charge(ctx.sid, turn, pkey)
    _READS.forget(owner, res.logical)  # the caller now knows the current text: it wrote it
    out: dict[str, Any] = {
        "ok": True,
        "path": shown,
        "changed": [ctx.show_id(r) for r in result.changed[:CHANGED_SHOWN]],
        "file_version": result.file_version,
    }
    if len(result.changed) > CHANGED_SHOWN:
        out["changed_more"] = len(result.changed) - CHANGED_SHOWN
    if not result.changed:
        out["unchanged"] = True
    flush = await ctx.be.await_flush(result.flush_ticket, timeout_s=BARRIER_TIMEOUT_TOOL_S)
    out["flushed"] = flush.ok
    notice = _flush_notice(flush)
    if notice is not None:
        out["notice"] = notice
    _notices(ctx, result.detail, out)
    return out


async def contract_write_file_async(
    path: str,
    text: str,
    force: bool = False,
    *,
    session_id: str | None = None,
    backend: FileToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: whole-file write, diffed into region ops by the buffer."""
    return await _write(
        CONTRACT_WRITE_FILE,
        path,
        text,
        lambda p, seen: WriteFile(p, text, base_versions=seen, force=bool(force)),
        create=False,
        session_id=session_id,
        backend=backend,
    )


async def contract_create_async(
    path: str,
    text: str,
    *,
    session_id: str | None = None,
    backend: FileToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: create a new file (refused when it exists)."""
    return await _write(
        CONTRACT_CREATE,
        path,
        text,
        lambda p, _seen: CreateFile(p, text),
        create=True,
        session_id=session_id,
        backend=backend,
    )


@wrap_tool()
def contract_write_file(path: str, text: str, force: bool = False) -> dict[str, Any]:
    """Write a whole file through the edit buffer."""
    return _run_sync(lambda: contract_write_file_async(path, text, force))


@wrap_tool()
def contract_create(path: str, text: str) -> dict[str, Any]:
    """Create a new file through the edit buffer."""
    return _run_sync(lambda: contract_create_async(path, text))
