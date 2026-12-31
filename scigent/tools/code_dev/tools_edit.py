"""``code_refactor``: a regex match -> replace across files, previewed first and applied all-or-nothing.

It runs through the same region buffer, call context and step budget as the workspace edit tools
(:mod:`scigent.tools.workspace.edit_tools`, owner decision 2026-12-24). Matching runs on each region
separately; a refactor above the mode-0 caps asks the user (the broker) before applying.

Result shapes (pinned)::

    dry run -> {"ok": True, "dry_run": True, "plan_id", "matches", "files": [...], "diff",
                ["skipped"], ["over_limit"], ["needs_approval"], ["diff_truncated"]}
    apply   -> {"ok": True, "dry_run": False, "applied", "files", "changed", "flushed", ...}
    refusal -> {"ok": False, "error": "<CODE>", "hint": "...", "id": "", ...}
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from scigent.code_dev.interfaces import CODE_REFACTOR
from scigent.tools.workspace.edit_tools import (
    INVALID_ARGUMENT,
    EditToolsBackend,
    _Call,
    _call,
    _commit,
    _refuse,
    _resolve_id,
    _step_check,
    _Target,
)
from scigent.tools.workspace.file_tools import (
    INVALID_PATTERN,
    _glob_match,
    _read_disk_text,
    _resident,
    _run_sync,
    _walk_files,
)
from scigent.tools.wrap import wrap_tool
from scigent.workspace import authority, step_mode
from scigent.workspace.active_dir import dir_key, resolve_path
from scigent.workspace.buffer.ids import content_gen
from scigent.workspace.buffer.types import BufferRefError, BufferRegistry, RegionId, ReplaceRegion, Unbufferable
from scigent.workspace.errors import BROKER_DENIED, INVALID_PATH, NOT_FOUND, STALE, STEP_MODE_LIMIT, UNBUFFERABLE

__all__ = ["code_refactor", "code_refactor_async", "plan_id_for"]

REFACTOR_DEFAULT_MAX_MATCHES = 500
REFACTOR_MAX_MATCHES = 5000
REFACTOR_MAX_FILES = 20_000
REFACTOR_DIFF_MAX_LINES = 120
REFACTOR_DIFF_MAX_CHARS = 8000
REFACTOR_LIST_MAX = 50
_PREFILTER_MAX_BYTES = 4 * 1024 * 1024
_FLAG_NAMES = ("ignorecase", "multiline", "dotall", "word")

# Model-facing wording (its one authored home).
_PATTERN_HINT = "not a valid Python regular expression or replacement; fix it and retry"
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
            for p in _walk_files(cur):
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
                for p in _walk_files(res.logical):
                    add(p, None)
                    if len(files) > REFACTOR_MAX_FILES:
                        break
            elif os.path.isfile(res.real) or dir_key(res.logical) in {dir_key(p) for p in _resident(call.reg)}:
                add(res.logical, None)
            else:
                bad.append({"scope": item, "reason": NOT_FOUND})
    return {path: only for _key, (path, only) in sorted(files.items())}, bad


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
    mode = step_mode.mode_of(call.ctx.sid)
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
                return _refuse(INVALID_PATTERN, "", _PATTERN_HINT, detail=str(exc))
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
        return _refuse(INVALID_PATTERN, "", _PATTERN_HINT)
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
        return _refuse(INVALID_PATTERN, "", _PATTERN_HINT, detail=str(exc))
    if rx.fullmatch("") is not None or rx.search("") is not None:
        return _refuse(INVALID_PATTERN, "", _EMPTY_MATCH_HINT)
    try:
        rx.sub(replacement, "")  # template syntax errors only surface on a match; probe below too
        if rx.groups == 0 and re.search(r"\\(?:[1-9]|g<)", replacement):
            raise re.error("the replacement refers to a group the pattern does not have")
    except (re.error, IndexError) as exc:
        return _refuse(INVALID_PATTERN, "", _PATTERN_HINT, detail=str(exc))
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
        allowed, _why = await authority.ask_broker(
            call.ctx.sid,
            "code_write",
            tool_name=CODE_REFACTOR,
            detail={"files": len(path_keys), "matches": plan.total, "plan_id": plan_id},
        )
        if not allowed:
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
