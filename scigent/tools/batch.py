"""The ``batch`` tool: ordered and mixed batches of registry tool calls (DECISIONS 2026-12-24).

A batch is a list of steps; a step is one call ``{tool, args}`` or a parallel group
``{parallel: [{tool, args}, ...]}``. Steps run in order; a group's calls run concurrently and the
batch waits for the whole group before the next step. ``on_error`` is ``stop`` (later steps are
reported ``skipped``) or ``continue``. Arguments are fixed when the batch is sent (no chaining).

This module holds the transport-free parts: the input schema, the up-front validation
(:func:`parse_batch`), the step scheduler (:func:`run_batch`) and the one validate-run-render
sequence both seams call (:func:`execute_batch`). It never decides or executes a call itself: the
caller hands it two callables. The MCP worker seam (``scigent.bio_tools.mcp_server``) and the kernel
tool loop (``scigent.kernel.agent``) each pass the same decision and execution path a direct call of
each tool gets on that seam, so a batch can never do what its calls could not do one by one.

Live progress: :func:`run_batch` can report each call starting and finishing through a
``progress(display_name, status)`` callback, named by :func:`sub_call_display_name`, so a UI shows a
batched call like a direct one.

The model-facing description of the tool lives in its manifest
(``scigent/tools/_bundled/batch.yaml``); the short refusal and status strings below are their one
home.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

__all__ = [
    "BATCH_TOOL_NAME",
    "INPUT_SCHEMA",
    "MAX_BATCH_CALLS",
    "MAX_PARALLEL_CALLS",
    "NOT_BATCHABLE_TEXT",
    "BatchCall",
    "BatchError",
    "BatchOutcome",
    "BatchPlan",
    "CallOutcome",
    "Progress",
    "batch",
    "execute_batch",
    "outcome_from_content",
    "parse_batch",
    "render_result",
    "run_batch",
    "sub_call_display_name",
]

BATCH_TOOL_NAME = "batch"
#: Most calls one batch may hold, parallel-group members included.
MAX_BATCH_CALLS = 32
#: Most calls of one parallel group that execute at the same time (the rest wait for a slot). Same
#: bound as the kernel tool loop's concurrent dispatch.
MAX_PARALLEL_CALLS = 8

OnError = Literal["stop", "continue"]
Status = Literal["ok", "error", "skipped"]

_CALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool": {"type": "string"},
        "args": {"type": "object", "additionalProperties": True},
    },
    "required": ["tool"],
    "additionalProperties": False,
}

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "minItems": 1,
            "items": {
                "anyOf": [
                    _CALL_SCHEMA,
                    {
                        "type": "object",
                        "properties": {"parallel": {"type": "array", "minItems": 1, "items": _CALL_SCHEMA}},
                        "required": ["parallel"],
                        "additionalProperties": False,
                    },
                ]
            },
        },
        "on_error": {"type": "string", "enum": ["stop", "continue"]},
    },
    "required": ["steps"],
    "additionalProperties": False,
}

# Refusal / status wording (model-facing; this module is its one home).
_NOT_RUN = "the batch was rejected and no step was run"
SKIPPED_TEXT = "not run: an earlier step failed and on_error is stop"
UNAVAILABLE_TEXT = (
    "batch: this caller has no permission gate bound for batched calls, so nothing was executed; "
    "call the tools directly instead"
)
#: The ``permits`` reason a seam gives for a name it will not batch (unknown, builtin, out of scope).
NOT_BATCHABLE_TEXT = "is not one of your scigent tools that can run in a batch"
#: A call not started because the user interrupted the turn mid-batch.
INTERRUPTED_TEXT = "not run: the turn was interrupted before this call started"


def sub_call_display_name(tool: str) -> str:
    """The live-progress name of a batched call of ``tool`` (UI only, never model-facing)."""
    return f"{BATCH_TOOL_NAME} \u203a {tool}"


class BatchError(ValueError):
    """The batch is malformed or names a tool it may not run; nothing was executed."""


@dataclass(frozen=True)
class BatchCall:
    """One call of a batch: ``step`` is its 1-based step number, ``call`` its 1-based position in a
    parallel group (``None`` for a single-call step)."""

    tool: str
    args: dict[str, Any]
    step: int
    call: int | None = None


@dataclass(frozen=True)
class BatchPlan:
    steps: tuple[tuple[BatchCall, ...], ...]
    parallel: tuple[bool, ...]
    on_error: OnError = "stop"

    @property
    def n_calls(self) -> int:
        return sum(len(s) for s in self.steps)


@dataclass(frozen=True)
class CallOutcome:
    """What one executed (or refused) call produced: ``ok`` and the tool's result text, plus any
    non-text MCP content blocks (images) the tool returned."""

    ok: bool
    text: str
    extra_content: tuple[dict[str, Any], ...] = field(default=())


def outcome_from_content(ok: bool, content: list[dict[str, Any]]) -> CallOutcome:
    """A call's outcome from its result content blocks: the text blocks joined, plus a note naming any
    non-text (image) blocks, which ride after the batch's results."""
    texts = [str(b.get("text", "")) for b in content if b.get("type") == "text"]
    images = tuple(b for b in content if b.get("type") != "text")
    text = "\n".join(texts)
    if images:
        text = (text + "\n" if text else "") + f"[{len(images)} image block(s) attached after the results]"
    return CallOutcome(ok=ok, text=text, extra_content=images)


def _parse_call(
    raw: Any, where: str, permits: Callable[[str], str | None], normalize: Callable[[str], str]
) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        raise BatchError(f"{where}: a call must be an object {{tool, args}}")
    extra = set(raw) - {"tool", "args"}
    if "parallel" in raw:
        raise BatchError(f"{where}: parallel groups cannot be nested")
    if extra:
        raise BatchError(f"{where}: unknown keys {sorted(extra)}")
    tool = raw.get("tool")
    if not isinstance(tool, str) or not tool:
        raise BatchError(f"{where}: 'tool' must be a tool name")
    tool = normalize(tool)
    args = raw.get("args", {})
    if args is None:
        args = {}
    if not isinstance(args, Mapping):
        raise BatchError(f"{where}: 'args' must be an object")
    if tool == BATCH_TOOL_NAME:
        raise BatchError(f"{where}: a batch cannot contain another batch")
    reason = permits(tool)
    if reason is not None:
        raise BatchError(f"{where}: {tool!r} {reason}")
    return tool, dict(args)


def parse_batch(
    args: Mapping[str, Any] | None,
    *,
    permits: Callable[[str], str | None],
    normalize: Callable[[str], str] = lambda name: name,
) -> BatchPlan:
    """Validate the whole batch before anything runs.

    ``permits(tool)`` returns ``None`` when the caller may batch ``tool``, else a short reason (an
    unknown name, a CLI builtin, a tool outside the caller's scope). Any problem raises
    :class:`BatchError` and the batch is rejected with no step run. ``normalize`` maps a transport
    spelling of a tool name (an MCP-prefixed one) onto the registry name first."""
    args = args or {}
    extra = set(args) - {"steps", "on_error"}
    if extra:
        raise BatchError(f"unknown keys {sorted(extra)}; {_NOT_RUN}")
    on_error = args.get("on_error", "stop") or "stop"
    if on_error not in ("stop", "continue"):
        raise BatchError(f"on_error must be 'stop' or 'continue'; {_NOT_RUN}")
    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise BatchError(f"'steps' must be a non-empty list; {_NOT_RUN}")
    steps: list[tuple[BatchCall, ...]] = []
    parallel: list[bool] = []
    try:
        for i, raw in enumerate(raw_steps, start=1):
            if isinstance(raw, Mapping) and "parallel" in raw:
                if set(raw) != {"parallel"}:
                    raise BatchError(f"step {i}: a parallel step holds only 'parallel'")
                group = raw["parallel"]
                if not isinstance(group, list) or not group:
                    raise BatchError(f"step {i}: 'parallel' must be a non-empty list of calls")
                calls = []
                for j, member in enumerate(group, start=1):
                    tool, call_args = _parse_call(member, f"step {i}.{j}", permits, normalize)
                    calls.append(BatchCall(tool, call_args, i, j))
                steps.append(tuple(calls))
                parallel.append(True)
            else:
                tool, call_args = _parse_call(raw, f"step {i}", permits, normalize)
                steps.append((BatchCall(tool, call_args, i),))
                parallel.append(False)
    except BatchError as exc:
        raise BatchError(f"{exc}; {_NOT_RUN}") from None
    plan = BatchPlan(tuple(steps), tuple(parallel), on_error)  # type: ignore[arg-type]
    if plan.n_calls > MAX_BATCH_CALLS:
        raise BatchError(f"a batch holds at most {MAX_BATCH_CALLS} calls (got {plan.n_calls}); {_NOT_RUN}")
    return plan


Decide = Callable[[BatchCall], Awaitable[tuple[str | None, dict[str, Any]]]]
Execute = Callable[[BatchCall, dict[str, Any]], Awaitable[CallOutcome]]
#: ``(display_name, status)`` with status ``starting`` / ``done`` / ``error``: the tool_progress shape.
Progress = Callable[[str, str], Any]


def _row(call: BatchCall, status: Status, result: str) -> dict[str, Any]:
    row: dict[str, Any] = {"step": call.step}
    if call.call is not None:
        row["call"] = call.call
    row.update(tool=call.tool, status=status, result=result)
    return row


async def _decide(decide: Decide, call: BatchCall) -> tuple[str | None, dict[str, Any]]:
    try:
        return await decide(call)
    except Exception as exc:  # noqa: BLE001 — a gate fault denies the call (fail closed)
        return f"{call.tool}: the permission check failed ({exc!r}); the call was not run", call.args


async def _execute(execute: Execute, call: BatchCall, args: dict[str, Any]) -> CallOutcome:
    try:
        return await execute(call, args)
    except Exception as exc:  # noqa: BLE001 — surface as this step's error, never crash the batch
        return CallOutcome(False, f"Tool {call.tool} failed: {exc!r}")


def _beat(progress: Progress | None, call: BatchCall, status: str) -> None:
    if progress is None:
        return
    try:
        progress(sub_call_display_name(call.tool), status)
    except Exception:  # noqa: BLE001 — a progress beat must never break the batch
        pass


async def run_batch(
    plan: BatchPlan, *, decide: Decide, execute: Execute, progress: Progress | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run ``plan`` and return ``(rows, extra_content)``: one row per call in batch order, and the
    non-text content blocks (images) the calls returned, in the same order.

    Every call is decided first (in batch order, one at a time, as the CLI consults its gate) and
    executed only when allowed; a denial is that call's error. A parallel group's allowed calls then
    execute concurrently, at most :data:`MAX_PARALLEL_CALLS` at a time, and the group completes before
    the next step starts. With ``on_error="stop"`` the first step holding an error ends the batch and
    every later call is reported ``skipped``.

    ``progress`` (optional) gets a ``starting`` beat as each allowed call begins and a ``done`` /
    ``error`` beat as it ends; a denied call gets ``starting`` then ``error`` (as a denied direct call
    shows), a skipped call none."""
    rows: list[dict[str, Any]] = []
    extra: list[dict[str, Any]] = []
    gate = asyncio.Semaphore(MAX_PARALLEL_CALLS)
    stopped = False

    async def _run_one(call: BatchCall, args: dict[str, Any]) -> CallOutcome:
        _beat(progress, call, "starting")
        outcome = await _execute(execute, call, args)
        _beat(progress, call, "done" if outcome.ok else "error")
        return outcome

    async def _bounded(call: BatchCall, args: dict[str, Any]) -> CallOutcome:
        async with gate:
            return await _run_one(call, args)

    for calls, is_group in zip(plan.steps, plan.parallel, strict=True):
        if stopped:
            rows.extend(_row(c, "skipped", SKIPPED_TEXT) for c in calls)
            continue
        verdicts = [await _decide(decide, c) for c in calls]
        for c, (reason, _a) in zip(calls, verdicts, strict=True):
            if reason is not None:
                _beat(progress, c, "starting")
                _beat(progress, c, "error")
        allowed = [(c, a) for c, (reason, a) in zip(calls, verdicts, strict=True) if reason is None]
        if is_group:
            results = await asyncio.gather(*(_bounded(c, a) for c, a in allowed))
        else:
            results = [await _run_one(c, a) for c, a in allowed]
        by_call = {id(c): r for (c, _a), r in zip(allowed, results, strict=True)}
        step_failed = False
        for c, (reason, _a) in zip(calls, verdicts, strict=True):
            if reason is not None:
                rows.append(_row(c, "error", reason))
                step_failed = True
                continue
            outcome = by_call[id(c)]
            rows.append(_row(c, "ok" if outcome.ok else "error", outcome.text))
            extra.extend(outcome.extra_content)
            step_failed = step_failed or not outcome.ok
        if step_failed and plan.on_error == "stop":
            stopped = True
    return rows, extra


def render_result(rows: list[dict[str, Any]]) -> str:
    """The batch's result text: the ordered per-call rows plus counts (JSON)."""
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("ok", "error", "skipped")}
    return json.dumps(
        {"n_ok": counts["ok"], "n_error": counts["error"], "n_skipped": counts["skipped"], "results": rows},
        ensure_ascii=False,
    )


@dataclass(frozen=True)
class BatchOutcome:
    """What one ``batch`` call returns: ``error`` is set (and nothing ran) when the batch was rejected;
    ``text`` is the result text either way and ``extra_content`` the calls' image blocks."""

    text: str
    error: str | None = None
    extra_content: tuple[dict[str, Any], ...] = field(default=())


async def execute_batch(
    args: Mapping[str, Any] | None,
    *,
    permits: Callable[[str], str | None],
    decide: Decide,
    execute: Execute,
    normalize: Callable[[str], str] = lambda name: name,
    progress: Progress | None = None,
) -> BatchOutcome:
    """Validate, run and render one ``batch`` call: the one sequence both seams use (MCP worker and
    kernel tool loop), each passing its own direct-call ``permits`` / ``decide`` / ``execute``."""
    try:
        plan = parse_batch(args, permits=permits, normalize=normalize)
    except BatchError as exc:
        error = f"batch: {exc}"
        return BatchOutcome(json.dumps({"ok": False, "error": error}), error=error)
    rows, extra = await run_batch(plan, decide=decide, execute=execute, progress=progress)
    return BatchOutcome(render_result(rows), extra_content=tuple(extra))


def batch(**_kwargs: Any) -> dict[str, Any]:
    """Registry ``impl`` of ``batch``. The MCP worker seam (``mcp_server.bio_tools_to_sdk_tools``) and
    the kernel tool loop (``ScigentAgent._invoke_tool``) serve ``batch`` with their own handler that
    decides and runs each call like a direct one; a seam that calls this function directly has no such
    path, so it refuses and runs nothing."""
    return {"ok": False, "error": UNAVAILABLE_TEXT}


batch.input_schema = INPUT_SCHEMA  # type: ignore[attr-defined]
