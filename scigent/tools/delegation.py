"""The delegation tools over the public entry points of ``scigent.delegation.spawn``, reached as ``spawn.<name>``."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Mapping
from typing import Any

from scigent.delegation import spawn
from scigent.delegation.child_contract import child_contract_schema
from scigent.reasoning.delegation_sink import (
    clear_delegation_sink,
    current_delegation_sink,
    emit_delegation,
    set_delegation_sink,
)
from scigent.tools.wrap import wrap_tool

logger = logging.getLogger(__name__)


# --- Structured delegation-outcome capture (SOFT-2060) ----------------------------------------------
# The read seam (scigent/livetest/report.py child_delegations) attributes a delegated child by its
# child_session_id. Recovering it by regex over the 200-char tool_exec result_preview breaks on the
# claude_code MCP guard envelope and on delegate_parallel fan-outs (later ids past the window). Instead the
# delegate wrappers report the STRUCTURED outcome to a ContextVar sink the kernel publishes, captured as a
# ``delegation`` trace BEFORE the guard/truncation. See scigent/reasoning/delegation_sink.py.


def _delegation_children_meta(tool_name: str, result: Any) -> dict[str, Any] | None:
    """Structured ``delegation`` trace meta from a delegate RESULT dict — pure, type-safe (SOFT-2060).

    Maps ``delegate_task`` / ``delegate_parallel`` output to
    ``{tool_name, children:[{child_session_id, ok}], ok, background_task_id, background_task_ids}``.

    Three input shapes, in the order they are discriminated:

    ``tasks`` (SOFT-2871)
        A ``delegate_parallel`` LAUNCH envelope. The fan-out no longer joins, so at capture time there
        are no child session ids and no per-child ``ok`` to record — only N handles. Those go into the
        new ``background_task_ids`` list (``background_task_id`` stays ``None``: there is no single
        one), and ``children`` is empty. The children are attributed later, when each publishes its
        own ``ChildFinishedEvent``.
    ``results`` (legacy fan-out join)
        Retained for any caller still producing it. Per-child ``ok`` (from each ``results[i]``) so a
        partially-failed batch — aggregate ``ok=True`` with a timed-out child ``ok=False`` — keeps the
        failed child (``child_session_id=None, ok=False``) rather than folding it as complete (F4).
    otherwise
        A single ``delegate_task``: a child id only on foreground success; background/failed carry none.

    Tolerates early-failure shapes that carry neither key (F3) and any garbage entry without raising.
    Returns ``None`` when ``result`` is not a dict (nothing to record).
    """
    if not isinstance(result, dict):
        return None
    payload_ok = bool(result.get("ok"))
    bg = result.get("background_task_id")
    background_task_id = bg if isinstance(bg, str) and bg else None
    background_task_ids: list[str] | None = None
    children: list[dict[str, Any]] = []
    tasks = result.get("tasks")
    results = result.get("results")
    if isinstance(tasks, list):  # SOFT-2871 delegate_parallel launch envelope — handles, no children yet
        background_task_ids = [
            t["background_task_id"]
            for t in tasks
            if isinstance(t, dict) and isinstance(t.get("background_task_id"), str) and t["background_task_id"]
        ]
    elif isinstance(results, list):  # legacy fan-out join — one entry per child (some may have failed)
        for r in results:
            if not isinstance(r, dict):
                continue
            cid = r.get("child_session_id")
            children.append(
                {"child_session_id": cid if isinstance(cid, str) and cid else None, "ok": bool(r.get("ok"))}
            )
    else:  # single delegate_task — a child id only on foreground success; background/failed carry none
        cid = result.get("child_session_id")
        if isinstance(cid, str) and cid:
            children.append({"child_session_id": cid, "ok": payload_ok})
    return {
        "tool_name": tool_name,
        "children": children,
        "ok": payload_ok,
        "background_task_id": background_task_id,
        "background_task_ids": background_task_ids,
    }


def _emit_delegation_result(sink: Any, tool_name: str, result: Any) -> None:
    """Build the structured delegation meta and report it to the PRE-CAPTURED ``sink`` (SOFT-2060).

    Wholly best-effort (H2): meta-building AND the emit are inside one try/except, so a malformed ``result``
    or a raising sink can never turn a successful delegation into a tool error.
    """
    try:
        meta = _delegation_children_meta(tool_name, result)
        if meta is None:
            return
        emit_delegation(sink, **meta)  # meta's keys are exactly emit_delegation's keyword params
    except Exception:  # noqa: BLE001 — delegation telemetry must never break the delegation/tool/turn
        # warning (not debug): _delegation_children_meta is pure/total and emit_delegation swallows a raising
        # sink itself, so reaching here means the builder's purity broke — a code bug, not a telemetry fault.
        logger.warning("delegation-outcome capture failed for %r", tool_name, exc_info=True)


def _emitting_delegation(tool_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator: after the wrapped delegate runs, emit its outcome to the sink snapshotted at ENTRY.

    The snapshot (C1) is taken BEFORE the child runs, so a child whose own ``_call_llm`` republishes its
    sink into the (foreground-inline) context cannot redirect the record to the child's session. The
    ``finally`` restores the entry sink into the possibly-clobbered context so a SEQUENTIAL delegate in the
    same worker turn isn't poisoned. Applied UNDER ``@wrap_tool`` — ``functools.wraps`` preserves the
    signature/annotations/docstring the tool-schema derivation reads.
    """

    def deco(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            sink = current_delegation_sink()  # host sink, BEFORE the impl runs the child that republishes it
            try:
                try:
                    result = func(*args, **kwargs)
                except Exception:
                    # A RAISING delegate (e.g. a crash inside launch_campaign, which catches it and reports
                    # a soft failure) would otherwise emit no record and hide the failed delegation entirely.
                    # Emit a failed outcome, then re-raise so the real boundary failure still reaches the tool
                    # boundary (the read seam then marks it (delegation failed), never a false complete).
                    _emit_delegation_result(sink, tool_name, {"ok": False})
                    raise
            finally:
                # C1: undo any clobber the spawned child left in THIS context (foreground-inline path), so a
                # sequential delegate in the same turn snapshots the host sink, not the prior child's.
                if sink is not None:
                    set_delegation_sink(sink)
                else:
                    clear_delegation_sink()
            _emit_delegation_result(sink, tool_name, result)
            return result

        return wrapper

    return deco


_PUBLIC_COST_KEYS = frozenset({"cost_usd", "total_cost_usd"})


def _without_public_costs(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _without_public_costs(child) for key, child in value.items() if key not in _PUBLIC_COST_KEYS}
    if isinstance(value, list):
        return [_without_public_costs(child) for child in value]
    return value


def _redact_public_delegation_costs(func: Callable[..., Any]) -> Callable[..., Any]:
    """Copy a delegation result while removing spent-dollar keys at every depth."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _without_public_costs(func(*args, **kwargs))

    return wrapper


@wrap_tool()
@_redact_public_delegation_costs
@_emitting_delegation("delegate_task")
def delegate_task(
    task_brief: str,
    persona: str = "",
    tool_allowlist: str = "",
    max_iterations: int = 64,
    background: bool | None = None,
    active_dir: str = "",
    contract: dict | None = None,
    context: str = "fresh",
    placement: str = "same_process",
) -> dict[str, Any]:
    """Spawn a child Mind, run the brief, return the result dict.

    Parameters
    ----------
    task_brief
        The user-style instruction the child should follow. Be specific — a ``fresh`` child has NO
        conversation history, only this brief.
    persona
        Name of a registered specialist persona (e.g. ``"librarian"``, ``"analyst"``).
        When set, the child is scoped to that persona's ``tool_scope`` (resolved from the
        registry, NOT the parent's tools) and adopts its identity. Takes precedence over
        ``tool_allowlist``.
    tool_allowlist
        Comma-separated tool names the child is allowed to call (subset of the parent's
        tools). Used only when ``persona`` is empty. If empty too, the child inherits the
        parent's full tool list (minus delegate_task).
    max_iterations
        Cap on the child's kernel loop iterations. Defaults to 64; silently clamped to
        [8, ``ScigentConfig.max_delegate_iterations``] — shipped ceiling 120 (SOFT-2792). Values below 8
        floor to 8; values above the ceiling clamp DOWN to it. The ceiling is operator-owned config,
        never caller-settable: a caller can only ever request LESS than it.
    background
        **Defaults to background at the host; opt out only when the next step needs the result inline
        (SOFT-2844 / SOFT-2871).** OMITTED → ``True`` at depth 0 (a host delegation returns a handle
        ``{ok, background, background_task_id, child_session_id, status}`` IMMEDIATELY so the host stays free;
        a brief done-notice folds into its next turn and ``get_delegation_result(child_session_id=…)``
        returns the full synthesis) and ``False`` at depth>0 (a child cannot background — a
        backgrounded grandchild is an orphan). Pass ``background=False`` explicitly to wait for the
        child and get its result in this call's return value — do this only when the very next step
        hard-depends on it, since it blocks the host until the child finishes. Validation
        (persona / allowlist) runs synchronously either way, so a malformed delegation errors
        immediately. ``launch_campaign`` (``scigent/tools/campaign.py``) passes ``background=False``.
    active_dir
        The child's fixed active directory, resolved against the parent's; empty inherits it. Bounded
        by the parent's reach and refused synchronously otherwise (:meth:`ChildContract.for_child`).
    contract
        A :class:`ChildContract` argument (``{access: [{path, access}]}``) that narrows the reach the
        child inherits.
    context
        ``"fresh"`` (default) or ``"inherit"`` (a fork of this conversation), per decision 2.
    placement
        ``"same_process"`` (default, a subagent of the caller's live process) or ``"new_process"``;
        ``spawn.route_brief`` decides the fallbacks.
    Notes
    -----
    SOFT-2291: this docstring is call-mechanics only. WHEN to prefer a specialist over an ad-hoc
    ``tool_allowlist``, and when to background rather than block, are delegation POLICY and are authored
    once in the ``scigent_host`` L2 identity prompt. Note also that this docstring is developer-facing: the
    description the model sees is built from ``delegate_task.yaml`` (see ``scigent/tools/registry.py``), not
    from ``__doc__``.
    """
    return spawn.delegate(
        task_brief=task_brief,
        persona=persona,
        tool_allowlist=tool_allowlist,
        max_iterations=max_iterations,
        background=background,
        active_dir=active_dir,
        contract=contract,
        context=context,
        placement=placement,
    )


# SOFT-2871 review (Q1): `background` is MODEL-FACING. An earlier SOFT-2844 cut popped it from the
# advertised schema to force always-background, but that silently broke the bundled `brainstorm` skill,
# whose dependent tracks pass `background=false` to get a result inline for the next step (the strip did
# not even reliably force background — there is no jsonschema enforcement on the kernel dispatch path, so a
# model that still emitted the param was honored, making the behaviour model-dependent). The knob is left
# on the derived schema; the manifest documents "defaults to background; pass false only when the next
# step hard-depends on the result." Depth still governs orphan safety in the body regardless.


@wrap_tool()
@_redact_public_delegation_costs
def check_delegations() -> dict[str, Any]:
    """Read-only snapshot of the CURRENT host session's delegation tree (h7 query reuse, SOFT-1514).

    Resolves the live host session via the parent-context ContextVar (the same one delegate_task reads),
    walks DOWN ``parent_session_id`` with the h7 query layer, and reports the host's DIRECT children (the
    host root itself is always unstamped/'active' — the long-lived-host invariant — so it is excluded).
    Cost remains in the operator tree and ledger, but is omitted from this model-facing snapshot.
    """
    parent_ctx = spawn.resolve_parent_context()
    if not parent_ctx:
        return {
            "ok": False,
            "error": "no_parent_context",
            "hint": "check_delegations must be invoked from inside a ScigentAgent conversation.",
        }
    host_session_id = str(parent_ctx["parent_session_id"])

    from scigent.delegation.query import build_delegation_tree, tree_to_dict
    from scigent.state.db import get_state_db

    root = build_delegation_tree(get_state_db(), host_session_id)
    if root is None:
        return {"ok": True, "count": 0, "delegations": []}
    children = [tree_to_dict(c) for c in root.children]

    return {
        "ok": True,
        "count": len(children),
        "delegations": children,
    }


@wrap_tool()
@_redact_public_delegation_costs
def get_delegation_result(child_session_id: str) -> dict[str, Any]:
    """Read-only retrieval of a delegated child's FULL final text (SOFT-1514 fast-follow).

    Lineage-guarded: only a descendant of the CURRENT host session is readable (never the host's own
    transcript, never an unrelated session). Reuses the durable child transcript (``load_transcript``).
    """
    return spawn.delegation_result(child_session_id)


@wrap_tool()
def stop_delegation(child_session_id: str) -> dict[str, Any]:
    """Stop a delegated child through the process that runs it and return its partial work and honest stop state."""
    return spawn.stop_delegation(child_session_id)


@wrap_tool()
@_redact_public_delegation_costs
@_emitting_delegation("delegate_parallel")
def delegate_parallel(briefs: list, max_iterations: int = 64) -> dict[str, Any]:
    """Fan out N child Minds concurrently (one per brief) and return HANDLES immediately (SOFT-2871).

    Each brief is a dict ``{task, persona?, tool_allowlist?, active_dir?, contract?, context?, placement?,
    max_iterations?}`` mirroring delegate_task. Each brief is routed by ``spawn.route_brief``: a
    ``same_process`` brief becomes a subagent of the host's own live process, the ``new_process`` briefs
    share one fan-out process. There is no join: each child delivers itself later through
    ``ChildFinishedEvent``. Scope resolution runs synchronously per brief, so a malformed brief comes back
    in ``refusals`` at once. ``max_delegation_tree_s`` is the one wall-clock ceiling shared by the
    call's children. A delegated child's call waits for its children and returns their results.

    Returns ``{ok, background, n_launched, tasks:[{brief_index, background_task_id, child_session_id,
    status, dispatch_directive?}], n_refused, refusals:[...], warnings?}``.
    """
    return spawn.delegate_batch(briefs, max_iterations)


# h4: @wrap_tool derives {"type": "array"} from the bare `list` annotation but CANNOT infer the per-item
# shape, so the brief item schema is advertised explicitly.
def _placement_properties() -> dict[str, Any]:
    """The ``context`` and ``placement`` properties shared by ``delegate_task`` and every ``delegate_parallel`` brief."""
    return {
        "context": {
            "type": "string",
            "enum": ["fresh", "inherit"],
            "description": (
                '"inherit" gives the child a copy of this conversation\'s history; '
                '"fresh" (default) starts it with only its brief.'
            ),
        },
        "placement": {
            "type": "string",
            "enum": ["same_process", "new_process"],
            "description": (
                '"same_process" (default) runs the child as a subagent inside your own process; '
                '"new_process" runs it in a separate process. An inherit brief, a foreground call, or a '
                "brief your process cannot host runs in a new process, and the result carries a warning."
            ),
        },
    }


def delegate_parallel_briefs_schema() -> dict[str, Any]:
    """The advertised ``briefs`` schema."""
    properties: dict[str, Any] = {
        "task": {"type": "string", "description": "The sub-task instruction (required)."},
        "persona": {"type": "string", "description": "Optional registered specialist persona name."},
        "tool_allowlist": {"type": "string", "description": "Optional comma-separated tool names (ad-hoc child)."},
        "active_dir": {"type": "string", "description": "Optional child active directory (as in delegate_task)."},
        "contract": child_contract_schema(),
        **_placement_properties(),
    }
    return {
        "type": "array",
        "description": "List of sub-task briefs to run concurrently.",
        "items": {"type": "object", "properties": properties, "required": ["task"]},
    }


delegate_parallel.input_schema["properties"]["briefs"] = delegate_parallel_briefs_schema()  # type: ignore[attr-defined]


delegate_task.input_schema["properties"]["contract"] = child_contract_schema()  # type: ignore[attr-defined]
delegate_task.input_schema["properties"].update(_placement_properties())  # type: ignore[attr-defined]
