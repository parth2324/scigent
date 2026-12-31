"""Edits through the region buffer: by node id, or a string replace in a whole file (plan 04 section 3.8, GR8).

``contract_edit``, ``contract_replace``, ``contract_insert`` and ``contract_delete`` are thin wrappers:
they resolve an id with the graph (aliases followed, so a renamed id still works), then call the
buffer's write API. The buffer owns region locks, flush-ASAP and anchor movement. ``contract_edit`` given
a file path instead of an id replaces text in the whole file (a ``WriteFile`` diffed into region ops).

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
refused ``STALE`` with the node's current text and current ``gen``. Omitted, ``contract_edit``'s
scoped ``old`` match is the guard: ``old`` must occur exactly once in the node (or file), unless ``all``.

Writes are acked after their flush (owner decision Q7), like the file tools: the result carries
``flushed`` and a ``notice`` when the flush failed or is still pending. Mode 0 (step-by-step)
charges every write call against the per-turn caps.

Result shapes (pinned)::

    edit tools   -> {"ok": True, "id", "gen", "diff", "file_version", "flushed",
                     ["renamed_from"], ["unchanged"], ["ids"], ["replaced"], ["notice"], ["lost_to_external"],
                     ["file_gone"]}
    any refusal  -> {"ok": False, "error": "<CODE>", "hint": "...", "id": "...", ...}

Seam: :class:`EditToolsBackend` (the file tools' backend plus, optionally, the session's code graph),
wired with :func:`install`; until then the tools refuse ``WORKSPACE_UNAVAILABLE``. Without a graph the
tools still work for region ids (resolved by the buffer); nested ids then need the graph.
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import os
import re
import textwrap
import threading
from collections.abc import Awaitable, Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from scigent.tools.workspace.file_tools import (
    WORKSPACE_UNAVAILABLE,
    FileToolsBackend,
    _authorize,
    _Ctx,
    _flush_notice,
    _notices,
    _read_disk_text,
    _resolve,
    _run_sync,
)
from scigent.tools.workspace.file_tools import _context as _file_context
from scigent.tools.wrap import wrap_tool
from scigent.workspace import authority
from scigent.workspace.active_dir import dir_key
from scigent.workspace.buffer.ids import (
    NESTED_SEP,
    GraphRefError,
    IdError,
    IdKind,
    RegionRef,
    content_gen,
    parse,
    same_id,
    to_canonical,
    to_region_id,
)
from scigent.workspace.buffer.segment_text import split_lines
from scigent.workspace.buffer.textcodec import split_trail
from scigent.workspace.buffer.types import (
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
    WriteFile,
    WriteOp,
    WriteResult,
    parse_region_id,
    region_id,
)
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
    RENAMED,
    STALE,
    STEP_MODE_LIMIT,
    SYNTAX,
    TIMEOUT,
    UNBUFFERABLE,
)
from scigent.workspace.interfaces import (
    BARRIER_TIMEOUT_TOOL_S,
    CONTRACT_DELETE,
    CONTRACT_EDIT,
    CONTRACT_INSERT,
    CONTRACT_REPLACE,
    BarrierOutcome,
    FlushTicket,
    Owner,
)
from scigent.workspace.step_mode import StepBudget

__all__ = [
    "INVALID_ARGUMENT",
    "EditGraph",
    "EditToolsBackend",
    "contract_delete",
    "contract_delete_async",
    "contract_edit",
    "contract_edit_async",
    "contract_insert",
    "contract_insert_async",
    "contract_replace",
    "contract_replace_async",
    "install",
    "is_stubbed",
    "reset",
]

INVALID_ARGUMENT = "INVALID_ARGUMENT"
"""An argument outside its allowed values (``where``, ``flags``, empty text)."""

# Caps (each manifest's ``max_result_size_chars`` is the backstop above these).
CURRENT_TEXT_MAX_CHARS = 6000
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
    """Wire the real backend (or a test fake); pass the file tools' :class:`StepBudget` so mode-0 caps count every write."""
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
    WORKSPACE_UNAVAILABLE: "the edit tools work only in a session with a workspace (an active directory or a scratchpad)",
    ACTIVE_DIR_MISSING: "your active directory is unusable; ask the user to set one",
    INVALID_PATH: "not a usable path; pass a path relative to your active directory (.. allowed) or an absolute one",
    NOT_FOUND: "no such node or file; find a node's id with code_find or code_open, or edit the file by its path",
    ACCESS_CONTRACT_REQUIRED: (
        "that file is outside your directory and the user has not granted access to it; "
        "stay in scope or ask the user to grant access to that folder"
    ),
    OUTSIDE_PARENT_SCOPE: "that file is outside what you (or your parent) may touch; stay inside it or report back",
    PROTECTED_PATH: "that path is protected and can never be written",
    BROKER_DENIED: "that change was not approved",
    STEP_MODE_LIMIT: "step-by-step mode allows only a few writes per turn; finish the turn and let the user review",
    UNBUFFERABLE: "this file cannot be edited by id (binary, too large or not text); use contract_write_file",
    STALE: "the node changed since you read it; its current text and gen are attached, edit against them",
    BUSY: "another agent is editing that part of the file; work elsewhere and retry in a few seconds",
    NEEDS_LOCK: "another agent holds the enclosing class or file; retry in a few seconds",
    SYNTAX: "the new text does not parse; fix the syntax error and retry (nothing was changed)",
    AMBIGUOUS: "`old` occurs more than once there; include more surrounding text, or pass all=true",
    RENAMED: "that node was renamed; use the new id",
    FILE_GONE: "the file was deleted on disk; re-check with contract_list_dir",
    FLUSH_FAILED: "the change could not be written to disk; re-read the node before trying again",
    TIMEOUT: "the disk write did not finish in time; re-read the node before redoing anything",
    INVALID_ARGUMENT: "an argument is outside its allowed values; see the tool description",
}
_BAD_ID_HINT = "not a node id; ids look like path/to/file.py::func, file.py::Class::method or file.py::@global"
_NOT_REGION_HINT = "that is a file or directory; address a def, class, @global or @shell inside a file"
_NESTED_NEEDS_GRAPH_HINT = "nested ids need the code graph, which is not available here; edit the enclosing region"
_OLD_NOT_FOUND_HINT = (
    "`old` does not occur in that node (it is matched against the node's text as code_open shows it, "
    "indentation relative to the node); the current text and gen are attached"
)
_OLD_NOT_IN_FILE_HINT = "`old` does not occur in that file; re-read it with contract_read and copy the text exactly"
_IS_DIR_HINT = "that is a directory; edit a file or a node inside one"
_FILE_STALE_HINT = "the file changed while it was being edited; nothing was written, retry the edit"
_EMPTY_OLD_HINT = "`old` must be non-empty text taken from the node or file"
_EMPTY_TEXT_HINT = "the new text is empty; use contract_delete to remove a node"
_DELETE_REGION_HINT = "@global and @shell hold module-level or class-level code; change them with contract_edit"
_WHERE_HINT = "`where` is one of: before, after, end_of"
_END_OF_HINT = "end_of takes a class or a file (or its @global); to add code inside a function use contract_edit"
_BEFORE_AFTER_HINT = "before/after take a function, method or class id; for module-level code use contract_edit"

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
# contract_edit
# --------------------------------------------------------------------------------------------


async def contract_edit_async(
    id: str,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    old: str,
    new: str,
    expect_gen: str | None = None,
    all: bool = False,  # noqa: A002 - the pinned tool argument name (plan 3.6)
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: string replace scoped to the node's text (or a whole file); ``old`` unique there."""
    if not isinstance(old, str) or not old:
        return _refuse(INVALID_ARGUMENT, str(id), _EMPTY_OLD_HINT)
    if not isinstance(new, str):
        return _refuse(INVALID_ARGUMENT, str(id), "`new` must be a string")
    if isinstance(id, str) and id.strip() and "::" not in id:
        call = _call(session_id, backend)
        return call if isinstance(call, dict) else await _edit_file(call, id, old, new, bool(all))
    return await _locked(
        CONTRACT_EDIT, id, expect_gen, session_id, backend, lambda *a: _contract_edit_body(*a, old=old, new=new, all=all)
    )


async def _edit_file(call: _Call, raw: str, old: str, new: str, all: bool) -> dict[str, Any]:  # noqa: A002
    """``old`` -> ``new`` in a whole file: a ``WriteFile`` through the buffer, or a write-through."""
    res = _resolve(call.ctx, raw)
    if isinstance(res, dict):
        return _refuse(res["error"], res["path"])
    shown = call.ctx.show(res.logical)
    if os.path.isdir(res.real):
        return _refuse(INVALID_PATH, shown, _IS_DIR_HINT)
    denied = await _authorize_write(call, res.logical, CONTRACT_EDIT, shown)
    if denied is not None:
        return denied
    got = call.reg.open(res.logical)
    snap: FileSnapshot | None = None
    if isinstance(got, Unbufferable):
        if got.reason == "missing":
            return _refuse(NOT_FOUND, shown)
        text = _read_disk_text(res.logical) if got.reason in ("too_large", "notebook") else None
        if text is None:
            return _refuse(UNBUFFERABLE, shown, reason=got.reason)
    else:
        snap = call.reg.snapshot(res.logical)
        text = snap.content
    if "\r\n" in text and "\r" not in old:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    count = text.count(old)
    if count == 0:
        return _refuse(NOT_FOUND, shown, _OLD_NOT_IN_FILE_HINT)
    if count > 1 and not all:
        return _refuse(AMBIGUOUS, shown, count=count)
    updated = text.replace(old, new) if all else text.replace(old, new, 1)
    pkey = dir_key(res.logical)
    if snap is None:
        turn, step = _step_check(call, [pkey])
        if step is not None:
            return _refuse(STEP_MODE_LIMIT, shown, **step)
        outcome = await call.be.write_through(res.logical, updated.encode("utf-8"))
        if outcome.status != "ok":
            return _refuse(FLUSH_FAILED, shown, error=outcome.error or outcome.status)
        if turn is not None:
            _budget.charge_batch(call.ctx.sid, turn, (pkey,))
        out: dict[str, Any] = {"ok": True, "id": shown, "file_version": 0, "flushed": True, "write_through": True}
    else:
        seen = {r.id: r.version for r in snap.regions if r.kind != "class"}
        op = WriteFile(res.logical, updated, base_versions=seen)
        done = await _commit(call, CONTRACT_EDIT, shown, [op], [pkey], stale_hint=_FILE_STALE_HINT)
        if isinstance(done, dict):
            done.pop("current_text", None)
            done.pop("gen", None)
            return done
        out = done[1]
    out["diff"] = _diffstat(text, updated)
    if all:
        out["replaced"] = count
    return out


async def _contract_edit_body(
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
    done = await _commit(call, CONTRACT_EDIT, shown, [op], [dir_key(target.path)])
    if isinstance(done, dict):
        return done
    _result, out = done
    _rid, gen = _new_gen(call, got.view.id, target.path, target, new_scope)
    out.update(gen=gen, diff=_diffstat(got.scope, new_scope))
    if all:
        out["replaced"] = count
    return _with_rename(out, target)


@wrap_tool()
def contract_edit(
    id: str,  # noqa: A002
    old: str,
    new: str,
    expect_gen: str | None = None,
    all: bool = False,  # noqa: A002
) -> dict[str, Any]:
    """Replace text inside one node (function, method, class, region) addressed by id."""
    return _run_sync(lambda: contract_edit_async(id, old, new, expect_gen, all))


# --------------------------------------------------------------------------------------------
# contract_replace
# --------------------------------------------------------------------------------------------


async def contract_replace_async(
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
        CONTRACT_REPLACE, id, expect_gen, session_id, backend, lambda *a: _contract_replace_body(*a, text=text)
    )


async def _contract_replace_body(call: _Call, target: _Target, got: _Read, shown: str, *, text: str) -> dict[str, Any]:
    if target.slice is not None:
        new_scope = _reindent_nested(got.scope, text)
    elif got.view.kind in ("function", "class"):
        new_scope = textwrap.dedent(text)
    else:
        new_scope = text
    new_scope = new_scope.rstrip("\n") if new_scope.endswith("\n") else new_scope
    new_region = _splice(got, target, new_scope)
    op = ReplaceRegion(got.view.id, new_region, base_version=got.view.version)
    done = await _commit(call, CONTRACT_REPLACE, shown, [op], [dir_key(target.path)])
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
def contract_replace(id: str, text: str, expect_gen: str | None = None) -> dict[str, Any]:  # noqa: A002
    """Replace the whole text of one node addressed by id (may rename it)."""
    return _run_sync(lambda: contract_replace_async(id, text, expect_gen))


# --------------------------------------------------------------------------------------------
# contract_delete
# --------------------------------------------------------------------------------------------


def _cut_nested(region_text: str, a: int, b: int) -> str:
    """Remove a nested slice ``[a, b)`` (line start .. last code char) and its line break."""
    end = b + 1 if region_text[b : b + 1] == "\n" else b
    start = a
    if end == len(region_text) and start > 0 and region_text[start - 1] == "\n":
        start -= 1
    return region_text[:start] + region_text[end:]


async def contract_delete_async(
    id: str,  # noqa: A002
    expect_gen: str | None = None,
    *,
    session_id: str | None = None,
    backend: EditToolsBackend | None = None,
) -> dict[str, Any]:
    """The tool body: delete a def/class (a member region) or a nested node."""
    return await _locked(CONTRACT_DELETE, id, expect_gen, session_id, backend, _contract_delete_body)


async def _contract_delete_body(call: _Call, target: _Target, got: _Read, shown: str) -> dict[str, Any]:
    if target.slice is not None:
        new_region = _cut_nested(got.region_text, *target.slice)
        op: WriteOp = ReplaceRegion(got.view.id, new_region, base_version=got.view.version)
    elif got.view.kind in _MEMBER_KINDS:
        op = DeleteRegion(got.view.id)
    else:
        return _refuse(INVALID_ARGUMENT, shown, _DELETE_REGION_HINT)
    done = await _commit(call, CONTRACT_DELETE, shown, [op], [dir_key(target.path)])
    if isinstance(done, dict):
        return done
    _result, out = done
    out.update(deleted=True, diff=_diffstat(got.scope, ""))
    return _with_rename(out, target)


@wrap_tool()
def contract_delete(id: str, expect_gen: str | None = None) -> dict[str, Any]:  # noqa: A002
    """Delete one node (function, method, class, or a nested def) addressed by id."""
    return _run_sync(lambda: contract_delete_async(id, expect_gen))


# --------------------------------------------------------------------------------------------
# contract_insert
# --------------------------------------------------------------------------------------------


async def contract_insert_async(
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
    denied = await _authorize_write(call, path, CONTRACT_INSERT, shown)
    if denied is not None:
        return denied
    try:
        before = {r.id for r in call.reg.snapshot(path).regions}
    except BufferRefError as exc:
        return _buffer_refusal(exc, shown)
    body = textwrap.dedent(text)
    op = InsertRegion(container, position, body)
    done = await _commit(call, CONTRACT_INSERT, shown, [op], [dir_key(path)])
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
def contract_insert(anchor_id: str, where: Literal["before", "after", "end_of"], text: str) -> dict[str, Any]:
    """Insert new code before/after a node, or at the end of a class or file."""
    return _run_sync(lambda: contract_insert_async(anchor_id, where, text))
