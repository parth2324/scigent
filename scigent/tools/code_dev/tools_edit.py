"""Edits addressed by node id, through the region buffer (plan 04 section 3.8, item GR8).

``code_edit``, ``code_replace``, ``code_insert`` and ``code_delete`` are thin wrappers: they resolve
an id with the graph (aliases followed, so a renamed id still works), then call the buffer's write
API. The buffer owns region locks, flush-ASAP and anchor movement. ``code_refactor`` (owner
decision 2026-12-24) is a regex match -> replace across files, previewed first and applied
all-or-nothing through the same buffer.

Addressing and locks
--------------------
* An id names a region (``f.py::f``, ``f.py::C::m``, ``f.py::C::@shell``, ``f.py::@global``, a
  class ``f.py::C``) or a node nested inside one (``f.py::C::m/inner``). Ids are relative to the
  caller's active directory (``..`` allowed) or absolute, the same spelling the read tools render.
* Before reading, an edit claims ``X`` on the region it writes. **A nested node locks its holding
  region** (its text is a slice of that region's text). Other regions of the same file stay
  writable by other agents, so two writers on two functions of one file both land.
* The write is a ``ReplaceRegion`` of the whole holding region with ``base_version`` set to the
  version read under the lock (a second guard), or a structural op (``InsertRegion`` /
  ``DeleteRegion``) for whole member regions.

Optimistic concurrency
----------------------
``expect_gen`` (the 8-hex ``gen`` the read tools show) is optional. Given and stale, the call is
refused ``STALE`` with the node's current text and current ``gen``. Omitted, ``code_edit``'s
scoped ``old`` match is the guard: ``old`` must occur exactly once in the node (not the file),
unless ``all``.

Writes are acked after their flush (owner decision Q7), like the file tools: the result carries
``flushed`` and a ``notice`` when the flush failed or is still pending. Mode 0 (step-by-step)
charges every write call against the per-turn caps; ``code_refactor`` charges one call touching
every file it changes, and a refactor above the caps asks the user (the broker) before applying.

Result shapes (pinned)::

    edit tools   -> {"ok": True, "id", "gen", "diff", "file_version", "flushed",
                     ["renamed_from"], ["unchanged"], ["ids"], ["notice"], ["lost_to_external"], ["file_gone"]}
    code_refactor dry run -> {"ok": True, "dry_run": True, "plan_id", "matches", "files": [...], "diff",
                              ["skipped"], ["over_limit"], ["needs_approval"], ["diff_truncated"]}
    code_refactor apply   -> {"ok": True, "dry_run": False, "applied", "files", "changed", "flushed", ...}
    any refusal  -> {"ok": False, "error": "<CODE>", "hint": "...", "id": "...", ...}

Seam: :class:`EditToolsBackend` (the file tools' backend plus the session's graph). Wave 5 wires it
with :func:`install`; until then the tools refuse ``CODE_DEV_UNAVAILABLE``. Without a graph the
tools still work for region ids (resolved by the buffer); nested ids then need the graph.
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import hashlib
import json
import os
import re
import textwrap
import threading
from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from scigent.tools.wrap import wrap_tool
from scigent.code_dev import authority, x4_adapters
from scigent.code_dev.buffer.segment_text import split_lines
from scigent.code_dev.buffer.textcodec import split_trail
from scigent.code_dev.buffer.types import (
    GLOBAL_SEGMENT,
    BufferErrorCode,
    BufferRefError,
    BufferRegistry,
    DeleteRegion,
    FileSnapshot,
    InsertRegion,
    Position,
    RegionId,
    RegionView,
    ReplaceRegion,
    Unbufferable,
    WriteOp,
    WriteResult,
    parse_region_id,
    region_id,
)
from scigent.tools.code_dev.file_tools import (
    INVALID_PATTERN,
    SKIP_DIRS,
    FileToolsBackend,
    _authorize,
    _Ctx,
    _flush_notice,
    _glob_match,
    _notices,
    _read_disk_text,
)
from scigent.tools.code_dev.file_tools import _context as _file_context
from scigent.code_dev.graph.ids import NESTED_SEP, IdError, IdKind, parse, same_id, to_canonical, to_region_id
from scigent.code_dev.graph.model import RegionRef, content_gen
from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    ACTIVE_DIR_MISSING,
    AMBIGUOUS,
    BARRIER_TIMEOUT_TOOL_S,
    BROKER_DENIED,
    BUSY,
    CODE_DELETE,
    CODE_EDIT,
    CODE_INSERT,
    CODE_REPLACE,
    FILE_GONE,
    FLUSH_FAILED,
    INVALID_PATH,
    NEEDS_LOCK,
    NOT_FOUND,
    OUTSIDE_PARENT_SCOPE,
    PROTECTED_PATH,
    RENAMED,
    STALE,
    STEP_MODE_LIMIT,
    SYNTAX,
    TIMEOUT,
    UNBUFFERABLE,
    BarrierOutcome,
    FlushTicket,
    Owner,
    dir_key,
)
from scigent.code_dev.workspace.active_dir import resolve_path
from scigent.tools.code_dev.cd_tool import CODE_DEV_UNAVAILABLE, _run_sync
from scigent.code_dev.workspace.step_policy import StepBudget

__all__ = [
    "CODE_REFACTOR",
    "INVALID_ARGUMENT",
    "EditGraph",
    "EditToolsBackend",
    "code_delete",
    "code_delete_async",
    "code_edit",
    "code_edit_async",
    "code_insert",
    "code_insert_async",
    "code_refactor",
    "code_refactor_async",
    "code_replace",
    "code_replace_async",
    "install",
    "is_stubbed",
    "plan_id_for",
    "reset",
]

CODE_REFACTOR = "code_refactor"
"""Tool name of the regex refactor (owner decision 2026-12-24). Not yet among ``interfaces``'
tool-name constants (K0's file); Wave 5 moves it there and into ``GRAPH_EDIT_TOOLS``."""

INVALID_ARGUMENT = "INVALID_ARGUMENT"
"""An argument outside its allowed values (``where``, ``flags``, empty text). Not yet in
``interfaces.ERROR_CODES``; Wave 5 moves it there."""

# Caps (each manifest's ``max_result_size_chars`` is the backstop above these).
CURRENT_TEXT_MAX_CHARS = 6000
REFACTOR_DEFAULT_MAX_MATCHES = 500
REFACTOR_MAX_MATCHES = 5000
REFACTOR_MAX_FILES = 20_000
REFACTOR_DIFF_MAX_LINES = 120
REFACTOR_DIFF_MAX_CHARS = 8000
REFACTOR_LIST_MAX = 50
_PREFILTER_MAX_BYTES = 4 * 1024 * 1024
_FLAG_NAMES = ("ignorecase", "multiline", "dotall", "word")
_MEMBER_KINDS = frozenset({"function", "class", "section"})
_HEADER_RE = re.compile(r"^[ \t]*(?:async[ \t]+def|def|class)[ \t]+([A-Za-z_]\w*)")


# --------------------------------------------------------------------------------------------
# Seams
# --------------------------------------------------------------------------------------------


@runtime_checkable
class EditGraph(Protocol):
    """The slice of GR6's ``GraphService`` the edit tools use."""

    root: str

    def resolve(self, node_id: str) -> RegionRef: ...


@runtime_checkable
class EditToolsBackend(FileToolsBackend, Protocol):
    """The file tools' backend plus the calling session's graph (``None``: buffer-only ids)."""

    def graph(self, session_id: str) -> EditGraph | None: ...


class _UnwiredBackend:
    def access_view(self, session_id: str) -> authority.AccessView | None:
        return None

    def buffer(self) -> BufferRegistry:
        raise RuntimeError("edit tools backend is not wired")

    def owner(self, session_id: str) -> Owner:
        raise RuntimeError("edit tools backend is not wired")

    def turn_id(self, session_id: str) -> Hashable | None:
        return None

    async def await_flush(self, ticket: Any, *, timeout_s: float) -> Any:
        raise RuntimeError("edit tools backend is not wired")

    async def write_through(self, path: str, data: bytes) -> Any:
        raise RuntimeError("edit tools backend is not wired")

    def graph(self, session_id: str) -> EditGraph | None:
        return None


def _kernel_session_id() -> str:
    from scigent.kernel.session_context import get_active_session_id  # lazy: scigent.kernel is heavy

    return get_active_session_id()


_STUB_BACKEND = _UnwiredBackend()
_LOCK = threading.Lock()
_backend: EditToolsBackend = _STUB_BACKEND  # type: ignore[assignment]
_session_id_fn: Callable[[], str] = _kernel_session_id
_budget = StepBudget()


def install(
    *,
    backend: EditToolsBackend | None = None,
    session_id: Callable[[], str] | None = None,
    budget: StepBudget | None = None,
) -> None:
    """Wire the real backend (or a test fake). Arguments left ``None`` keep their binding. Pass
    the same :class:`StepBudget` the file tools use so mode-0 caps count every write tool."""
    global _backend, _session_id_fn, _budget
    with _LOCK:
        if backend is not None:
            _backend = backend
        if session_id is not None:
            _session_id_fn = session_id
        if budget is not None:
            _budget = budget


def reset() -> None:
    """Restore the unwired stubs (test hook)."""
    global _backend, _session_id_fn, _budget
    with _LOCK:
        _backend, _session_id_fn, _budget = _STUB_BACKEND, _kernel_session_id, StepBudget()  # type: ignore[assignment]


def is_stubbed() -> bool:
    return _backend is _STUB_BACKEND


# --------------------------------------------------------------------------------------------
# Model-facing wording (its one authored home)
# --------------------------------------------------------------------------------------------

_HINTS: dict[str, str] = {
    CODE_DEV_UNAVAILABLE: "the code edit tools work only in a code-dev session with an active directory",
    ACTIVE_DIR_MISSING: "your active directory is unusable; ask the user to set one",
    INVALID_PATH: "not a usable path; pass a path relative to your active directory (.. allowed) or an absolute one",
    NOT_FOUND: "no such node; find its id with code_find or code_open on the file",
    ACCESS_CONTRACT_REQUIRED: (
        "that file is outside your directory and the user has not granted access to it; "
        "stay in scope or ask the user to grant access to that folder"
    ),
    OUTSIDE_PARENT_SCOPE: "that file is outside what you (or your parent) may touch; stay inside it or report back",
    PROTECTED_PATH: "that path is protected and can never be written",
    BROKER_DENIED: "that change was not approved",
    STEP_MODE_LIMIT: "step-by-step mode allows only a few writes per turn; finish the turn and let the user review",
    UNBUFFERABLE: "this file cannot be edited by id (binary, too large or not text); use code_write_file",
    STALE: "the node changed since you read it; its current text and gen are attached, edit against them",
    BUSY: "another agent is editing that part of the file; work elsewhere and retry in a few seconds",
    NEEDS_LOCK: "another agent holds the enclosing class or file; retry in a few seconds",
    SYNTAX: "the new text does not parse; fix the syntax error and retry (nothing was changed)",
    AMBIGUOUS: "`old` occurs more than once in that node; include more surrounding text, or pass all=true",
    RENAMED: "that node was renamed; use the new id",
    FILE_GONE: "the file was deleted on disk; re-check with list_dir",
    FLUSH_FAILED: "the change could not be written to disk; re-read the node before trying again",
    TIMEOUT: "the disk write did not finish in time; re-read the node before redoing anything",
    INVALID_PATTERN: "not a valid Python regular expression or replacement; fix it and retry",
    INVALID_ARGUMENT: "an argument is outside its allowed values; see the tool description",
}
_BAD_ID_HINT = "not a node id; ids look like path/to/file.py::func, file.py::Class::method or file.py::@global"
_NOT_REGION_HINT = "that is a file or directory; address a def, class, @global or @shell inside a file"
_NESTED_NEEDS_GRAPH_HINT = "nested ids need the code graph, which is not available here; edit the enclosing region"
_OLD_NOT_FOUND_HINT = (
    "`old` does not occur in that node (it is matched against the node's text as code_open shows it, "
    "indentation relative to the node); the current text and gen are attached"
)
_EMPTY_OLD_HINT = "`old` must be non-empty text taken from the node"
_EMPTY_TEXT_HINT = "the new text is empty; use code_delete to remove a node"
_DELETE_REGION_HINT = "@global and @shell hold module-level or class-level code; change them with code_edit"
_WHERE_HINT = "`where` is one of: before, after, end_of"
_END_OF_HINT = "end_of takes a class or a file (or its @global); to add code inside a function use code_edit"
_BEFORE_AFTER_HINT = "before/after take a function, method or class id; for module-level code use code_edit"
_STALE_PLAN_HINT = "the code changed since the dry run (or the arguments differ); re-run with dry_run=true"
_NO_PLAN_HINT = "applying needs the plan_id of a dry run with the same arguments; run with dry_run=true first"
_OVER_LIMIT_HINT = "more matches than max_matches; narrow the pattern or scope, or raise max_matches"
_EMPTY_MATCH_HINT = "the pattern matches empty text; make it match at least one character"
_FLAGS_HINT = "flags are any of: ignorecase, multiline, dotall, word"
_REFACTOR_STEP_HINT = (
    "step-by-step mode: this refactor touches more files or writes than one turn allows and the user did "
    "not approve it; show the user the preview, or narrow the scope"
)
_REFACTOR_STALE_WRITE_HINT = "a region changed while applying; nothing was written; re-run with dry_run=true"


def _refuse(code: str, shown_id: str, hint: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, "hint": hint or _HINTS.get(code, "refused"), "id": shown_id, **extra}


def _cap(text: str, limit: int = CURRENT_TEXT_MAX_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n[... {len(text) - limit} more chars]"


# --------------------------------------------------------------------------------------------
# Context and id resolution
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Call:
    ctx: _Ctx
    be: EditToolsBackend
    graph: EditGraph | None
    reg: BufferRegistry
    owner: Owner


@dataclass(frozen=True, slots=True)
class _Target:
    rid: RegionId  # the buffer region to lock and write (the holding region for a nested node)
    path: str  # OS path of the file
    nested: tuple[str, ...] = ()  # rendered nested segments below the region ("inner", ...)
    slice: tuple[int, int] | None = None  # [start, end) in the region text, nested nodes only
    renamed_from: str | None = None  # the id asked for, when an alias led here


def _call(sid: str | None, backend: EditToolsBackend | None) -> _Call | dict[str, Any]:
    be = backend if backend is not None else _backend
    sid = sid if sid is not None else _session_id_fn()
    ctx = _file_context(sid, be)
    if isinstance(ctx, dict):
        return _refuse(ctx["error"], "", _HINTS.get(ctx["error"]))
    try:
        graph = be.graph(ctx.sid)
    except Exception:  # noqa: BLE001 - a broken graph seam degrades to buffer-only ids
        graph = None
    return _Call(ctx, be, graph, be.buffer(), be.owner(ctx.sid))


def _show_target(call: _Call, rid: str, nested: Sequence[str] = ()) -> str:
    shown = call.ctx.show_id(rid)
    return shown + "".join(NESTED_SEP + s for s in nested)


def _os_path(rid_path: str) -> str:
    return os.path.normpath(rid_path)


def _resolve_id(call: _Call, raw: object, *, allow_file: bool = False) -> _Target | str | dict[str, Any]:
    """An id -> its :class:`_Target`; with ``allow_file`` a file id gives its OS path (a ``str``)."""
    shown_raw = raw if isinstance(raw, str) else ""
    if not isinstance(raw, str) or not raw.strip():
        return _refuse(NOT_FOUND, shown_raw, _BAD_ID_HINT)
    cur = call.ctx.cur.logical
    root = call.graph.root if call.graph is not None else cur
    try:
        canon = to_canonical(raw, cur, root)
        node = parse(canon)
    except IdError as exc:
        return _refuse(NOT_FOUND, shown_raw, f"{_BAD_ID_HINT} ({exc})")
    if node.kind is IdKind.FILE and allow_file:
        try:
            gid = to_region_id(canon + "::" + GLOBAL_SEGMENT, root)
        except IdError as exc:
            return _refuse(NOT_FOUND, shown_raw, f"{_BAD_ID_HINT} ({exc})")
        return _os_path(parse_region_id(gid).path)
    if node.kind in (IdKind.DIR, IdKind.FILE, IdKind.EXTERNAL):
        return _refuse(NOT_FOUND, shown_raw, _NOT_REGION_HINT)
    if call.graph is None:
        if node.nested:
            return _refuse(NOT_FOUND, shown_raw, _NESTED_NEEDS_GRAPH_HINT)
        try:
            rid = to_region_id(canon, root)
        except IdError as exc:
            return _refuse(NOT_FOUND, shown_raw, f"{_BAD_ID_HINT} ({exc})")
        return _Target(rid, _os_path(parse_region_id(rid).path))
    from scigent.code_dev.graph.service import GraphRefError  # lazy: the service pulls the resolver

    try:
        ref = call.graph.resolve(canon)
    except GraphRefError as exc:
        hint = _NOT_REGION_HINT if exc.reason == "not_region" else (_BAD_ID_HINT if exc.reason == "bad_id" else None)
        return _refuse(NOT_FOUND, shown_raw, hint)
    got = parse(ref.node_id)
    nested = tuple(s.render() for s in got.nested)
    renamed = None if same_id(ref.node_id, canon) else shown_raw
    return _Target(ref.region_id, _os_path(parse_region_id(ref.region_id).path), nested, ref.slice, renamed)


async def _authorize_write(call: _Call, path: str, tool: str, shown: str) -> dict[str, Any] | None:
    denied = await _authorize(call.ctx, "write", path, tool)
    if denied is None:
        return None
    return _refuse(denied["error"], shown)


def _buffer_refusal(exc: BufferRefError, shown: str) -> dict[str, Any]:
    code = str(exc.code)
    if exc.code is BufferErrorCode.UNBUFFERABLE:
        return _refuse(UNBUFFERABLE, shown, reason=exc.detail.get("reason"))
    if exc.code is BufferErrorCode.FILE_GONE:
        return _refuse(FILE_GONE, shown)
    return _refuse(code if code in _HINTS else NOT_FOUND, shown)


# --------------------------------------------------------------------------------------------
# Reading a node under its lock
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Read:
    view: RegionView
    region_text: str  # the holding region's text (a class: its dedented extent)
    scope: str  # the addressed node's text (the region text, or the nested slice)
    gen: str  # content_gen as the graph computes it for the addressed node
    snap: FileSnapshot


def _class_text(snap: FileSnapshot, view: RegionView) -> str:
    lines = split_lines(snap.content)[view.start_line - 1 : view.end_line]
    return "\n".join(split_trail(line)[0] for line in lines)


def _class_gen(snap: FileSnapshot, view: RegionView) -> str:
    """The graph's class gen: every region text below the class, in buffer order (GR6)."""
    by_id = {r.id: r for r in snap.regions}
    texts: list[str] = []
    for r in snap.regions:
        p = r.parent
        while p is not None and p in by_id:
            if p == view.id:
                texts.append(r.text)
                break
            p = by_id[p].parent
    return content_gen("\x00".join(texts))


def _claim(call: _Call, rid: RegionId, shown: str) -> dict[str, Any] | None:
    """Take the read-then-write lock on ``rid`` as a sticky implicit lease (owner decision Q6:
    held while used, dropped after the idle window or at turn end), not an explicit claim."""
    res = call.reg.hold([rid], call.owner, "X")
    if res.ok:
        return None
    code = NEEDS_LOCK if res.code is BufferErrorCode.NEEDS_LOCK else BUSY
    extra: dict[str, Any] = {"holders": len(res.holders)}
    idle = [h.idle_for for h in res.holders]
    if idle:
        extra["idle_for_s"] = round(float(min(idle)), 1)
    return _refuse(code, shown, **extra)


def _read(call: _Call, target: _Target, shown: str) -> _Read | dict[str, Any]:
    try:
        view = call.reg.resolve(target.rid)
        snap = call.reg.snapshot(target.path)
    except BufferRefError as exc:
        return _buffer_refusal(exc, shown)
    current = snap.region(view.id) or view
    if current.kind == "class":
        region_text = _class_text(snap, current)
    else:
        region_text = current.text
    if target.slice is not None:
        a, b = target.slice
        if not (0 <= a <= b <= len(region_text)):
            return _refuse(STALE, shown, current_text=_cap(region_text), gen=content_gen(region_text))
        scope = region_text[a:b]
        gen = content_gen(scope)
    else:
        scope = region_text
        gen = _class_gen(snap, current) if current.kind == "class" else content_gen(region_text)
    return _Read(current, region_text, scope, gen, snap)


def _stale(shown: str, got: _Read) -> dict[str, Any]:
    return _refuse(STALE, shown, current_text=_cap(got.scope), gen=got.gen)


def _splice(got: _Read, target: _Target, new_scope: str) -> str:
    if target.slice is None:
        return new_scope
    a, b = target.slice
    return got.region_text[:a] + new_scope + got.region_text[b:]


def _diffstat(old: str, new: str) -> str:
    plus = minus = 0
    for line in difflib.ndiff(old.split("\n"), new.split("\n")):
        if line.startswith("+ "):
            plus += 1
        elif line.startswith("- "):
            minus += 1
    return f"+{plus} -{minus}"


def _reindent_nested(scope: str, text: str) -> str:
    """Model text for a nested node, re-indented to the node's own indentation in its region."""
    prefix = scope[: len(scope) - len(scope.lstrip(" \t"))]
    body = textwrap.dedent(text.rstrip("\n"))
    return textwrap.indent(body, prefix) if prefix else body


# --------------------------------------------------------------------------------------------
# Write and result
# --------------------------------------------------------------------------------------------


def _write_failure(call: _Call, shown: str, result: WriteResult, *, stale_hint: str | None = None) -> dict[str, Any]:
    code = str(result.code)
    d = result.detail
    extra: dict[str, Any] = {}
    hint = None
    if result.code is BufferErrorCode.STALE:
        text = str(d.get("current_text", ""))
        extra.update(current_text=_cap(text), gen=content_gen(text))
        hint = stale_hint
    elif result.code is BufferErrorCode.SYNTAX:
        extra.update(line=d.get("line"), msg=d.get("msg"))
    elif result.code in (BufferErrorCode.BUSY, BufferErrorCode.NEEDS_LOCK):
        extra["holders"] = len(d.get("holders") or ())
    elif result.code is BufferErrorCode.RENAMED:
        new_id = d.get("new_id")
        if isinstance(new_id, str):
            extra["new_id"] = call.ctx.show_id(new_id)
    elif result.code is BufferErrorCode.UNBUFFERABLE:
        extra["reason"] = d.get("reason")
    elif result.code is BufferErrorCode.AMBIGUOUS:
        extra["count"] = d.get("count")
    elif result.code is BufferErrorCode.NOT_FOUND and d.get("reason"):
        extra["reason"] = d.get("reason")
    _notices(call.ctx, d, extra)
    return _refuse(code if code in _HINTS else NOT_FOUND, shown, hint, **extra)


def _step_check(call: _Call, path_keys: Iterable[str]) -> tuple[Hashable | None, dict[str, Any] | None]:
    turn = call.be.turn_id(call.ctx.sid)
    if turn is None:
        return None, None
    refusal = _budget.check_batch(call.ctx.sid, turn, tuple(path_keys))
    if refusal is None:
        return turn, None
    return turn, {"limit": refusal.limit, "max": refusal.detail.get("max")}


async def _commit(
    call: _Call,
    tool: str,
    shown: str,
    ops: Sequence[WriteOp],
    path_keys: Sequence[str],
    *,
    charge: bool = True,
    stale_hint: str | None = None,
) -> tuple[WriteResult, dict[str, Any]] | dict[str, Any]:
    """Step check, apply all-or-nothing, charge, wait for the flush (Q7)."""
    turn, step = _step_check(call, path_keys) if charge else (None, None)
    if step is not None:
        return _refuse(STEP_MODE_LIMIT, shown, **step)
    result = call.reg.write_batch(list(ops), call.owner) if len(ops) != 1 else call.reg.apply(ops[0], call.owner)
    if not result.ok:
        return _write_failure(call, shown, result, stale_hint=stale_hint)
    if turn is not None:
        _budget.charge_batch(call.ctx.sid, turn, tuple(path_keys))
    out: dict[str, Any] = {"ok": True, "id": shown, "file_version": result.file_version}
    if result.changed:
        flush = await _await_write(call, result)
        out["flushed"] = flush.ok
        notice = _flush_notice(flush)  # the file tools author the flush notices
        if notice is not None:
            out["notice"] = notice
    else:
        out["flushed"] = True
        out["unchanged"] = True
    _notices(call.ctx, result.detail, out)
    return result, out


async def _await_write(call: _Call, result: WriteResult) -> BarrierOutcome:
    """The write's ack (Q7): its newest ticket, then (already resolved by then) each other file's
    ticket of a multi-file write. Every wait reports only its own file's failures."""
    first = await call.be.await_flush(result.flush_ticket, timeout_s=BARRIER_TIMEOUT_TOOL_S)
    if first.timed_out or result.flush_ticket is None:
        return first
    failed = list(first.failed)
    for seq in result.detail.get("flush_seqs", ()):
        if seq == result.flush_ticket.seq:
            continue
        more = await call.be.await_flush(FlushTicket(seq), timeout_s=BARRIER_TIMEOUT_TOOL_S)
        failed += [f for f in more.failed if f not in failed]
        if more.timed_out:
            return dataclasses.replace(first, failed=tuple(failed), timed_out=True, pending=more.pending)
    return dataclasses.replace(first, failed=tuple(failed))


def _new_gen(call: _Call, rid: RegionId, path: str, target: _Target, new_scope: str) -> tuple[RegionId, str]:
    """(region id after the write, gen of the addressed node) read back from the buffer."""
    try:
        view = call.reg.resolve(rid)  # follows the rename alias when the header changed
        snap = call.reg.snapshot(path)
    except BufferRefError:
        return rid, content_gen(new_scope)
    if target.slice is not None:
        return view.id, content_gen(new_scope)
    current = snap.region(view.id) or view
    if current.kind == "class":
        return view.id, _class_gen(snap, current)
    return view.id, content_gen(current.text)


# --------------------------------------------------------------------------------------------
# Shared prologue for the id-addressed tools
# --------------------------------------------------------------------------------------------


_Body = Callable[[_Call, _Target, _Read, str], Awaitable[dict[str, Any]]]


async def _locked(
    tool: str, raw_id: object, expect_gen: object, sid: str | None, backend: EditToolsBackend | None, body: _Body
) -> dict[str, Any]:
    """Resolve, authorize, lock the holding region, read, check ``expect_gen``, then run ``body``.
    A refused call (here or in ``body``) gives back a lease it newly took, so a refusal never
    leaves the region locked against other owners."""
    call = _call(sid, backend)
    if isinstance(call, dict):
        return call
    target = _resolve_id(call, raw_id)
    if not isinstance(target, _Target):
        return target  # type: ignore[return-value]
    shown = _show_target(call, target.rid, target.nested)
    denied = await _authorize_write(call, target.path, tool, shown)
    if denied is not None:
        return denied
    fresh = not call.reg.holds(target.rid, call.owner)
    busy = _claim(call, target.rid, shown)
    if busy is not None:
        return busy
    out: dict[str, Any] | None = None
    try:
        got = _read(call, target, shown)
        if isinstance(got, dict):
            out = got
        elif expect_gen is not None and expect_gen != "" and str(expect_gen) != got.gen:
            out = _stale(shown, got)
        else:
            out = await body(call, target, got, shown)
        return out
    finally:
        if fresh and (out is None or out.get("ok") is not True):
            with contextlib.suppress(Exception):
                call.reg.release([target.rid], call.owner)


def _with_rename(out: dict[str, Any], target: _Target) -> dict[str, Any]:
    if target.renamed_from is not None:
        out["renamed_from"] = target.renamed_from
    return out


# --------------------------------------------------------------------------------------------
# code_edit
# --------------------------------------------------------------------------------------------


async def code_edit_async(
    id: str,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    old: str,
    new: str,
    expect_gen: str | None = None,
    all: bool = False,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: string replace scoped to the node's text; ``old`` unique within the node."""
    if not isinstance(old, str) or not old:
        return _refuse(INVALID_ARGUMENT, str(id), _EMPTY_OLD_HINT)
    if not isinstance(new, str):
        return _refuse(INVALID_ARGUMENT, str(id), "`new` must be a string")
    return await _locked(
        CODE_EDIT, id, expect_gen, session_id, backend, lambda *a: _code_edit_body(*a, old=old, new=new, all=all)
    )


async def _code_edit_body(
    call: _Call,
    target: _Target,
    got: _Read,
    shown: str,
    *,
    old: str,
    new: str,
    all: bool,  # noqa: A002
) -> dict[str, Any]:
    count = got.scope.count(old)
    if count == 0:
        return _refuse(NOT_FOUND, shown, _OLD_NOT_FOUND_HINT, current_text=_cap(got.scope), gen=got.gen)
    if count > 1 and not all:
        return _refuse(AMBIGUOUS, shown, count=count)
    new_scope = got.scope.replace(old, new) if all else got.scope.replace(old, new, 1)
    new_region = _splice(got, target, new_scope)
    op = ReplaceRegion(got.view.id, new_region, base_version=got.view.version)
    done = await _commit(call, CODE_EDIT, shown, [op], [dir_key(target.path)])
    if isinstance(done, dict):
        return done
    _result, out = done
    _rid, gen = _new_gen(call, got.view.id, target.path, target, new_scope)
    out.update(gen=gen, diff=_diffstat(got.scope, new_scope))
    if all:
        out["replaced"] = count
    return _with_rename(out, target)


@wrap_tool()
def code_edit(
    id: str,  # noqa: A002
    old: str,
    new: str,
    expect_gen: str | None = None,
    all: bool = False,  # noqa: A002
) -> dict[str, Any]:
    """Replace text inside one node (function, method, class, region) addressed by id."""
    return _run_sync(lambda: code_edit_async(id, old, new, expect_gen, all))


# --------------------------------------------------------------------------------------------
# code_replace
# --------------------------------------------------------------------------------------------


async def code_replace_async(
    id: str,  # noqa: A002
    text: str,
    expect_gen: str | None = None,
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: replace the node's whole text (its header may change: a rename)."""
    if not isinstance(text, str) or not text.strip():
        return _refuse(INVALID_ARGUMENT, str(id), _EMPTY_TEXT_HINT)
    return await _locked(
        CODE_REPLACE, id, expect_gen, session_id, backend, lambda *a: _code_replace_body(*a, text=text)
    )


async def _code_replace_body(call: _Call, target: _Target, got: _Read, shown: str, *, text: str) -> dict[str, Any]:
    if target.slice is not None:
        new_scope = _reindent_nested(got.scope, text)
    elif got.view.kind in ("function", "class"):
        new_scope = textwrap.dedent(text)
    else:
        new_scope = text
    new_scope = new_scope.rstrip("\n") if new_scope.endswith("\n") else new_scope
    new_region = _splice(got, target, new_scope)
    op = ReplaceRegion(got.view.id, new_region, base_version=got.view.version)
    done = await _commit(call, CODE_REPLACE, shown, [op], [dir_key(target.path)])
    if isinstance(done, dict):
        return done
    _result, out = done
    new_rid, gen = _new_gen(call, got.view.id, target.path, target, new_scope)
    nested = target.nested
    if nested:
        m = _HEADER_RE.match(new_scope)
        if m is not None and m.group(1) != nested[-1].partition("#")[0]:
            nested = (*nested[:-1], m.group(1))
    new_shown = _show_target(call, new_rid, nested)
    out.update(id=new_shown, gen=gen, diff=_diffstat(got.scope, new_scope))
    if new_shown != shown:
        out["renamed_from"] = shown
    return _with_rename(out, target)


@wrap_tool()
def code_replace(id: str, text: str, expect_gen: str | None = None) -> dict[str, Any]:  # noqa: A002
    """Replace the whole text of one node addressed by id (may rename it)."""
    return _run_sync(lambda: code_replace_async(id, text, expect_gen))


# --------------------------------------------------------------------------------------------
# code_delete
# --------------------------------------------------------------------------------------------


def _cut_nested(region_text: str, a: int, b: int) -> str:
    """Remove a nested slice ``[a, b)`` (line start .. last code char) and its line break."""
    end = b + 1 if region_text[b : b + 1] == "\n" else b
    start = a
    if end == len(region_text) and start > 0 and region_text[start - 1] == "\n":
        start -= 1
    return region_text[:start] + region_text[end:]


async def code_delete_async(
    id: str,  # noqa: A002
    expect_gen: str | None = None,
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: delete a def/class (a member region) or a nested node."""
    return await _locked(CODE_DELETE, id, expect_gen, session_id, backend, _code_delete_body)


async def _code_delete_body(call: _Call, target: _Target, got: _Read, shown: str) -> dict[str, Any]:
    if target.slice is not None:
        new_region = _cut_nested(got.region_text, *target.slice)
        op: WriteOp = ReplaceRegion(got.view.id, new_region, base_version=got.view.version)
    elif got.view.kind in _MEMBER_KINDS:
        op = DeleteRegion(got.view.id)
    else:
        return _refuse(INVALID_ARGUMENT, shown, _DELETE_REGION_HINT)
    done = await _commit(call, CODE_DELETE, shown, [op], [dir_key(target.path)])
    if isinstance(done, dict):
        return done
    _result, out = done
    out.update(deleted=True, diff=_diffstat(got.scope, ""))
    return _with_rename(out, target)


@wrap_tool()
def code_delete(id: str, expect_gen: str | None = None) -> dict[str, Any]:  # noqa: A002
    """Delete one node (function, method, class, or a nested def) addressed by id."""
    return _run_sync(lambda: code_delete_async(id, expect_gen))


# --------------------------------------------------------------------------------------------
# code_insert
# --------------------------------------------------------------------------------------------


async def code_insert_async(
    anchor_id: str,
    where: Literal["before", "after", "end_of"],
    text: str,
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: new region(s) before/after a member, or at the end of a class or file."""
    shown_raw = str(anchor_id)
    if where not in ("before", "after", "end_of"):
        return _refuse(INVALID_ARGUMENT, shown_raw, _WHERE_HINT)
    if not isinstance(text, str) or not text.strip():
        return _refuse(INVALID_ARGUMENT, shown_raw, "the text to insert is empty")
    call = _call(session_id, backend)
    if isinstance(call, dict):
        return call
    target = _resolve_id(call, anchor_id, allow_file=where == "end_of")
    if isinstance(target, dict):
        return target
    if isinstance(target, str):  # a file id: append at the end of its module level
        path = target
        shown = call.ctx.show(path)
        container: RegionId = region_id(path.replace("\\", "/"), GLOBAL_SEGMENT)
        position = Position("end")
    else:
        path = target.path
        shown = _show_target(call, target.rid, target.nested)
        if target.slice is not None:
            return _refuse(INVALID_ARGUMENT, shown, _END_OF_HINT if where == "end_of" else _BEFORE_AFTER_HINT)
        try:
            view = call.reg.resolve(target.rid)
        except BufferRefError as exc:
            return _buffer_refusal(exc, shown)
        parts = parse_region_id(view.id)
        if where == "end_of":
            if parts.is_global:
                container, position = view.id, Position("end")
            elif view.kind == "class":
                container, position = view.id, Position("end")
            elif parts.is_shell and parts.container is not None:
                container, position = parts.container.render(), Position("end")
            else:
                return _refuse(INVALID_ARGUMENT, shown, _END_OF_HINT)
        else:
            if view.kind not in _MEMBER_KINDS:
                return _refuse(INVALID_ARGUMENT, shown, _BEFORE_AFTER_HINT)
            holder = parts.container
            container = holder.render() if holder is not None else region_id(parts.path, GLOBAL_SEGMENT)
            position = Position(where, view.id)
    denied = await _authorize_write(call, path, CODE_INSERT, shown)
    if denied is not None:
        return denied
    try:
        before = {r.id for r in call.reg.snapshot(path).regions}
    except BufferRefError as exc:
        return _buffer_refusal(exc, shown)
    body = textwrap.dedent(text)
    op = InsertRegion(container, position, body)
    done = await _commit(call, CODE_INSERT, shown, [op], [dir_key(path)])
    if isinstance(done, dict):
        return done
    result, out = done
    try:
        snap_after: FileSnapshot | None = call.reg.snapshot(path)
    except BufferRefError:
        snap_after = None
    after = snap_after.regions if snap_after is not None else ()
    changed = set(result.changed)
    added = [r for r in after if r.id not in before and r.id in changed] or [r for r in after if r.id not in before]
    if added:
        out["ids"] = [call.ctx.show_id(r.id) for r in added]
        first = added[0]
        out["gen"] = _class_gen(snap_after, first) if first.kind == "class" and snap_after else content_gen(first.text)
    out["diff"] = _diffstat("", body.rstrip("\n"))
    return out if isinstance(target, str) else _with_rename(out, target)


@wrap_tool()
def code_insert(anchor_id: str, where: Literal["before", "after", "end_of"], text: str) -> dict[str, Any]:
    """Insert new code before/after a node, or at the end of a class or file."""
    return _run_sync(lambda: code_insert_async(anchor_id, where, text))


# --------------------------------------------------------------------------------------------
# code_refactor
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Hit:
    rid: RegionId
    path: str
    version: int
    gen: str
    old: str
    new: str
    count: int


@dataclass(slots=True)
class _Plan:
    hits: list[_Hit]
    skipped: list[dict[str, str]]
    total: int = 0
    over_limit: bool = False
    files_scanned: int = 0


def _parse_flags(flags: object) -> tuple[str, ...] | None:
    if flags is None or flags == "":
        return ()
    if isinstance(flags, str):
        items = [f.strip().lower() for f in re.split(r"[,\s|]+", flags) if f.strip()]
    elif isinstance(flags, (list, tuple)):
        items = [str(f).strip().lower() for f in flags if str(f).strip()]
    else:
        return None
    if any(f not in _FLAG_NAMES for f in items):
        return None
    return tuple(sorted(set(items)))


def _compile(pattern: str, flags: tuple[str, ...]) -> re.Pattern[str]:
    bits = 0
    if "ignorecase" in flags:
        bits |= re.IGNORECASE
    if "multiline" in flags:
        bits |= re.MULTILINE
    if "dotall" in flags:
        bits |= re.DOTALL
    return re.compile(rf"\b(?:{pattern})\b" if "word" in flags else pattern, bits)


def _scope_items(scope: object) -> list[str] | None:
    if scope is None or scope == "":
        return []
    if isinstance(scope, str):
        return [scope]
    if isinstance(scope, (list, tuple)) and all(isinstance(s, str) for s in scope):
        return [s for s in scope if s.strip()]
    return None


def plan_id_for(
    pattern: str, replacement: str, scope: Sequence[str], flags: Sequence[str], gens: Iterable[tuple[str, str]]
) -> str:
    """The refactor plan id: a hash of the arguments and the matched regions' current gens."""
    blob = json.dumps(
        [pattern, replacement, sorted(scope), sorted(flags), sorted(gens)], ensure_ascii=True, separators=(",", ":")
    )
    return hashlib.sha256(blob.encode("ascii")).hexdigest()[:16]


def _walk(root: str) -> Iterator[str]:
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield os.path.join(dirpath, name)


def _expand_scope(
    call: _Call, items: list[str]
) -> tuple[dict[str, set[RegionId] | None], list[dict[str, str]]] | dict[str, Any]:
    """Scope entries -> ``{path key: (path, region filter or None)}`` and refused entries."""
    files: dict[str, tuple[str, set[RegionId] | None]] = {}
    bad: list[dict[str, str]] = []

    def add(path: str, rid: RegionId | None) -> None:
        key = dir_key(path)
        have = files.get(key)
        if rid is None:
            files[key] = (path, None)
        elif have is None:
            files[key] = (path, {rid})
        elif have[1] is not None:
            have[1].add(rid)

    cur = call.ctx.cur.logical
    for item in items or ["."]:
        if "::" in item:
            target = _resolve_id(call, item)
            if not isinstance(target, _Target):
                bad.append({"scope": item, "reason": NOT_FOUND})
                continue
            add(target.path, target.rid)  # a nested id covers its holding region
        elif any(c in item for c in "*?["):
            pattern = item.replace("\\", "/")
            for p in _walk(cur):
                rel = os.path.relpath(p, cur).replace("\\", "/")
                if _glob_match(rel, pattern):
                    add(p, None)
                    if len(files) > REFACTOR_MAX_FILES:
                        break
        else:
            res = resolve_path(call.ctx.cur, item)
            if res.refusal is not None:
                bad.append({"scope": item, "reason": INVALID_PATH})
            elif os.path.isdir(res.real):
                for p in _walk(res.logical):
                    add(p, None)
                    if len(files) > REFACTOR_MAX_FILES:
                        break
            elif os.path.isfile(res.real) or dir_key(res.logical) in {dir_key(p) for p in _resident(call.reg)}:
                add(res.logical, None)
            else:
                bad.append({"scope": item, "reason": NOT_FOUND})
    return {path: only for _key, (path, only) in sorted(files.items())}, bad


def _resident(reg: BufferRegistry) -> list[str]:
    fn = getattr(reg, "resident", None)
    try:
        return list(fn()) if callable(fn) else []
    except Exception:  # noqa: BLE001 - a listing aid only
        return []


# Constructs that can see a line break, a line edge or the indentation a region view drops. A
# pattern free of them matches a region's (dedented, trailing-space-trimmed) line only where it also
# matches the file's line, so a miss on the disk text proves a miss in every region of the file.
_PREFILTER_UNSAFE = ("^", "$", "\\A", "\\Z", "\n", "\r", "\\n", "\\r", "\\s", "\\W", "\\D", "[^", "(?<", "(?s", "(?m",
                     "\\x", "\\0", "\\u", "\\U", "\\N")  # fmt: skip


def _prefilter_safe(rx: re.Pattern[str]) -> bool:
    return not rx.flags & (re.DOTALL | re.MULTILINE) and not any(t in rx.pattern for t in _PREFILTER_UNSAFE)


def _may_skip_by_prefilter(rx: re.Pattern[str], path: str, resident: set[str]) -> bool:
    """Cheap disk pre-check so a wide scope does not load every non-matching file into the buffer."""
    if dir_key(path) in resident or not _prefilter_safe(rx):
        return False
    text = _read_disk_text(path, _PREFILTER_MAX_BYTES)
    return text is not None and rx.search(text) is None


def _build_plan(
    call: _Call, rx: re.Pattern[str], replacement: str, files: Mapping[str, set[RegionId] | None], max_matches: int
) -> _Plan | dict[str, Any]:
    plan = _Plan([], [])
    mode = x4_adapters.get_mode(call.ctx.sid)
    resident = {dir_key(p) for p in _resident(call.reg)}
    for path, only in files.items():
        shown = call.ctx.show(path)
        decision = authority.check("write", path, call.ctx.view, mode)
        if decision.verdict != "allow":
            plan.skipped.append({"path": shown, "reason": decision.code or BROKER_DENIED})
            continue
        if only is None and _may_skip_by_prefilter(rx, path, resident):
            continue
        got = call.reg.open(path)
        if isinstance(got, Unbufferable):
            if got.reason != "missing":
                plan.skipped.append({"path": shown, "reason": f"{UNBUFFERABLE}: {got.reason}"})
            continue
        try:
            snap = call.reg.snapshot(path)
        except BufferRefError as exc:
            plan.skipped.append({"path": shown, "reason": str(exc.code)})
            continue
        plan.files_scanned += 1
        wanted = None if only is None else {call.reg.resolve(r).id for r in only if _resolvable(call.reg, r)}
        for r in snap.regions:
            if r.kind == "class" or not r.text or (wanted is not None and r.id not in wanted):
                continue
            n = sum(1 for _ in rx.finditer(r.text))
            if n == 0:
                continue
            try:
                new = rx.sub(replacement, r.text)
            except (re.error, IndexError) as exc:
                return _refuse(INVALID_PATTERN, "", detail=str(exc))
            if new == r.text:
                continue
            plan.total += n
            if plan.total > max_matches:
                plan.over_limit = True
                return plan
            plan.hits.append(_Hit(r.id, path, r.version, content_gen(r.text), r.text, new, n))
    return plan


def _resolvable(reg: BufferRegistry, rid: RegionId) -> bool:
    try:
        reg.resolve(rid)
    except BufferRefError:
        return False
    return True


def _preview_files(call: _Call, plan: _Plan) -> list[dict[str, Any]]:
    by_path: dict[str, dict[str, Any]] = {}
    for h in plan.hits:
        entry = by_path.setdefault(h.path, {"path": call.ctx.show(h.path), "matches": 0, "regions": {}})
        entry["matches"] += h.count
        entry["regions"][call.ctx.show_id(h.rid)] = h.count
    files = list(by_path.values())
    return files[:REFACTOR_LIST_MAX]


def _preview_diff(call: _Call, plan: _Plan) -> tuple[str, bool]:
    out: list[str] = []
    used = 0
    for h in plan.hits:
        label = call.ctx.show_id(h.rid)
        chunk = list(
            difflib.unified_diff(h.old.split("\n"), h.new.split("\n"), f"a/{label}", f"b/{label}", n=1, lineterm="")
        )
        for line in chunk:
            if len(out) >= REFACTOR_DIFF_MAX_LINES or used + len(line) + 1 > REFACTOR_DIFF_MAX_CHARS:
                return "\n".join(out), True
            out.append(line)
            used += len(line) + 1
    return "\n".join(out), False


async def code_refactor_async(
    pattern: str,
    replacement: str,
    scope: list[str] | str | None = None,
    flags: list[str] | str | None = None,
    max_matches: int = REFACTOR_DEFAULT_MAX_MATCHES,
    dry_run: bool = True,
    plan_id: str | None = None,
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: preview (default) or apply a regex replace across files, through the buffer."""
    if not isinstance(pattern, str) or not pattern:
        return _refuse(INVALID_PATTERN, "")
    if not isinstance(replacement, str):
        return _refuse(INVALID_PATTERN, "", "`replacement` must be a string")
    parsed_flags = _parse_flags(flags)
    if parsed_flags is None:
        return _refuse(INVALID_ARGUMENT, "", _FLAGS_HINT)
    items = _scope_items(scope)
    if items is None:
        return _refuse(INVALID_ARGUMENT, "", "`scope` is a path, glob or id, or a list of them")
    try:
        rx = _compile(pattern, parsed_flags)
    except re.error as exc:
        return _refuse(INVALID_PATTERN, "", detail=str(exc))
    if rx.fullmatch("") is not None or rx.search("") is not None:
        return _refuse(INVALID_PATTERN, "", _EMPTY_MATCH_HINT)
    try:
        rx.sub(replacement, "")  # template syntax errors only surface on a match; probe below too
        if rx.groups == 0 and re.search(r"\\(?:[1-9]|g<)", replacement):
            raise re.error("the replacement refers to a group the pattern does not have")
    except (re.error, IndexError) as exc:
        return _refuse(INVALID_PATTERN, "", detail=str(exc))
    cap = max_matches if isinstance(max_matches, int) and not isinstance(max_matches, bool) else 0
    cap = max(1, min(REFACTOR_MAX_MATCHES, cap or REFACTOR_DEFAULT_MAX_MATCHES))
    call = _call(session_id, backend)
    if isinstance(call, dict):
        return call
    expanded = _expand_scope(call, items)
    if isinstance(expanded, dict):
        return expanded
    files, bad_scope = expanded
    plan = _build_plan(call, rx, replacement, files, cap)
    if isinstance(plan, dict):
        return plan
    skipped = bad_scope + plan.skipped
    path_keys = sorted({dir_key(h.path) for h in plan.hits})
    pid = (
        None
        if plan.over_limit
        else plan_id_for(pattern, replacement, items, parsed_flags, ((h.rid, h.gen) for h in plan.hits))
    )
    if dry_run is not False:
        diff, truncated = _preview_diff(call, plan)
        out: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "plan_id": pid,
            "matches": plan.total,
            "files": _preview_files(call, plan),
            "diff": diff,
        }
        if truncated:
            out["diff_truncated"] = True
        if len({h.path for h in plan.hits}) > REFACTOR_LIST_MAX:
            out["files_more"] = len({h.path for h in plan.hits}) - REFACTOR_LIST_MAX
        if plan.over_limit:
            out.update(over_limit=True, hint=_OVER_LIMIT_HINT)
        if skipped:
            out["skipped"] = skipped[:REFACTOR_LIST_MAX]
        if path_keys:
            _turn, step = _step_check(call, path_keys)
            if step is not None:
                out["needs_approval"] = True
        return out
    if not isinstance(plan_id, str) or not plan_id:
        return _refuse(STALE, "", _NO_PLAN_HINT)
    if plan.over_limit:
        return _refuse(STALE, "", _OVER_LIMIT_HINT, matches=plan.total)
    if pid != plan_id:
        return _refuse(STALE, "", _STALE_PLAN_HINT)
    if not plan.hits:
        return {"ok": True, "dry_run": False, "applied": 0, "files": [], "changed": [], "flushed": True}
    turn, step = _step_check(call, path_keys)
    charge = True
    if step is not None:
        answer = await x4_adapters.broker_ask(
            x4_adapters.BrokerRequest(
                session_id=call.ctx.sid,
                category="code_write",
                tool_name=CODE_REFACTOR,
                path=call.ctx.cur.logical,
                agent_id=call.ctx.view.agent_id,
                detail={"files": len(path_keys), "matches": plan.total, "plan_id": plan_id},
            )
        )
        if not answer.allowed:
            diff, _trunc = _preview_diff(call, plan)
            return _refuse(
                STEP_MODE_LIMIT, "", _REFACTOR_STEP_HINT, files=_preview_files(call, plan), diff=diff, **step
            )
        charge = False  # the user approved this refactor explicitly
    ops = [ReplaceRegion(h.rid, h.new, base_version=h.version) for h in plan.hits]
    done = await _commit(call, CODE_REFACTOR, "", ops, path_keys, charge=charge, stale_hint=_REFACTOR_STALE_WRITE_HINT)
    if isinstance(done, dict):
        done.pop("current_text", None)  # one region's text is noise for a multi-file refactor
        done.pop("gen", None)
        return done
    result, out = done
    out.pop("id", None)
    out.update(
        dry_run=False,
        applied=plan.total,
        files=sorted({call.ctx.show(h.path) for h in plan.hits}),
        changed=[call.ctx.show_id(r) for r in result.changed[:REFACTOR_LIST_MAX]],
    )
    if skipped:
        out["skipped"] = skipped[:REFACTOR_LIST_MAX]
    return out


@wrap_tool()
def code_refactor(
    pattern: str,
    replacement: str,
    scope: list[str] | str | None = None,
    flags: list[str] | str | None = None,
    max_matches: int = REFACTOR_DEFAULT_MAX_MATCHES,
    dry_run: bool = True,
    plan_id: str | None = None,
) -> dict[str, Any]:
    """Regex find-and-replace across files through the edit buffer (dry run first)."""
    return _run_sync(lambda: code_refactor_async(pattern, replacement, scope, flags, max_matches, dry_run, plan_id))
