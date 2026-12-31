"""The delegation tools over the public entry points of ``scigent.delegation.spawn``, reached as ``spawn.<name>``."""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any, Literal

from scigent.delegation import spawn
from scigent.delegation.child_contract import child_contract_schema
from scigent.delegation.query import (
    EvidenceCursorError,
    page_artifact_evidence,
    page_tool_evidence,
    page_transcript_evidence,
)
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
) -> dict[str, Any]:
    """Spawn a child Mind, run the brief, return the result dict.

    Parameters
    ----------
    task_brief
        The user-style instruction the child should follow. Be specific —
        children have NO conversation history, only this brief.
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
        ``{ok, background, background_task_id, status:"running"}`` IMMEDIATELY so the host stays free;
        a brief done-notice folds into its next turn and ``get_delegation_result(child_session_id=…)``
        returns the full synthesis) and ``False`` at depth>0 (a child cannot background — a
        backgrounded grandchild is an orphan). Pass ``background=False`` explicitly to run INLINE and
        get the child's full result in this call's return value — do this only when the very next step
        hard-depends on it, since it blocks the host until the child finishes. Validation
        (persona / allowlist) runs synchronously either way, so a malformed delegation errors
        immediately. ``launch_campaign`` (``scigent/tools/campaign.py``) passes ``background=False``.
    active_dir
        The child's fixed active directory, resolved against the parent's; empty inherits it. Bounded
        by the parent's reach and refused synchronously otherwise (:meth:`ChildContract.for_child`).
    contract
        A :class:`ChildContract` argument (``{access: [{path, access}]}``) that narrows the reach the
        child inherits. A code-dev persona child always runs on the fan-out substrate
        (:func:`_delegate_code_dev_child`), never the legacy rail.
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
def read_delegation_evidence(
    child_session_id: str,
    view: Literal["transcript", "tools", "artifacts"],
    cursor: str | None = None,
    roles: list[Literal["assistant", "user"]] | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Read one lineage-gated, byte-bounded page of a descendant's recorded evidence."""
    refused, db, row = spawn.owned_delegation(child_session_id, tool_name="read_delegation_evidence")
    if refused is not None:
        return refused
    child_session_id = str(child_session_id)

    if view not in {"transcript", "tools", "artifacts"}:
        return {"ok": False, "error": "invalid_parameter", "parameter": "view"}
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        return {"ok": False, "error": "invalid_parameter", "parameter": "cursor"}
    if view == "transcript":
        requested_roles: object = ["assistant"] if roles is None else roles
        if not isinstance(requested_roles, list) or not requested_roles:
            return {"ok": False, "error": "invalid_parameter", "parameter": "roles"}
        if any(role not in {"assistant", "user"} for role in requested_roles):
            return {"ok": False, "error": "invalid_parameter", "parameter": "roles"}
        normalized_roles = tuple(role for role in ("assistant", "user") if role in requested_roles)
    else:
        if roles not in (None, []):
            return {"ok": False, "error": "invalid_parameter", "parameter": "roles"}
        normalized_roles = ()

    trusted_projection = {
        "ok": True,
        "child_session_id": child_session_id,
        "view": view,
        "roles": list(normalized_roles),
        "read_only": True,
    }

    try:
        from scigent.config import ScigentConfig, resolve_delegation_evidence_byte_limit

        config = ScigentConfig.from_env()
        limit = resolve_delegation_evidence_byte_limit(config, requested=max_bytes)
    except Exception:  # noqa: BLE001 — invalid operator config fails closed without child bytes
        return {
            "ok": False,
            "error": "reader_configuration_invalid",
            "child_session_id": child_session_id,
        }
    if not limit.ok or limit.byte_limit is None:
        return {
            "ok": False,
            "error": limit.error or "reader_configuration_invalid",
            "child_session_id": child_session_id,
        }

    try:
        if view == "transcript":
            page = page_transcript_evidence(
                db=db,
                child_session_id=child_session_id,
                roles=normalized_roles,
                cursor=cursor,
                byte_limit=limit.byte_limit,
            )
        elif view == "tools":
            page = page_tool_evidence(
                db=db,
                child_session_id=child_session_id,
                cursor=cursor,
                byte_limit=limit.byte_limit,
            )
        else:
            page = page_artifact_evidence(
                child_session_id=child_session_id,
                artifact_dir=row.get("artifact_dir"),
                cursor=cursor,
                byte_limit=limit.byte_limit,
            )
    except EvidenceCursorError:
        return {
            "ok": False,
            "error": "invalid_cursor",
            "child_session_id": child_session_id,
        }
    except (OSError, RuntimeError, ValueError):
        return {
            "ok": False,
            "error": "evidence_read_failed",
            "child_session_id": child_session_id,
        }

    from scigent.kernel.content_guard import envelope

    return {
        **trusted_projection,
        "content": envelope(
            page["body"],
            source=f"read_delegation_evidence:{view}",
            truncated=page["has_more"],
        ),
        "cursor": cursor,
        "next_cursor": page["next_cursor"],
        "has_more": page["has_more"],
        "page_bytes": page["page_bytes"],
        "byte_limit": limit.byte_limit,
        "clamped": limit.clamped,
    }


# ``wrap_tool`` cannot infer item enums from ``list[Literal[...]]``.
read_delegation_evidence.input_schema["properties"]["roles"]["items"] = {  # type: ignore[attr-defined]
    "type": "string",
    "enum": ["assistant", "user"],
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
    """Stop a delegated child AND hand its work back (SOFT-3071 #3, extended by SOFT-3118).

    Before this existed there was no way to stop a child at all: the only cancel signal was the host
    TURN's Event, and ``run_conversation`` mints a fresh one per turn, so a background child (the
    ``delegate_task`` default at depth 0) held a stale reference no later stop could reach. A stop
    request therefore did nothing until the child's 3600s wall-clock seatbelt fired.

    SOFT-3118: setting that Event was ALL this did, which stranded the child's work twice over — its
    partial findings were never reported, and any background run it had submitted kept executing with
    nobody left to read it. A stop now performs five things, in this order:

    1. **Abort its in-flight model IO** (:func:`_abort_child_inflight_io`) — the one part of "stop
       now" that is actually enforceable rather than cooperative.
    2. **Record the stop durably** in ``sessions.stop_requested_at`` before signalling. This is the
       only effect that survives the child's thread and reaches a child parked on background work.
    3. **Deliver the cooperative Event and latch ``_interrupt_requested``.** Both happen through
       ``stop_registry.request_stop``: the Event stops the next loop while the latch abandons the
       rest of an in-flight tool batch, and the child's registered stop resources are cancelled. CPython
       cannot kill in-process compute, so this remains cooperative at the current call boundary.
    4. **Schedule ONE bounded wind-down turn** (:func:`_run_winddown_turn`), with only non-heavy tools —
       ``compute_class == "local"``, read from the manifests — so the
       child hands back what it has. The filter is load-bearing, not cosmetic: a child that submits a
       NEW job during its own teardown is strictly worse than a hard stop. One-shot, on its own
       thread, and skipped entirely for a PARKED child, which has no turn to wind down.
    5. **Return the honest envelope** containing partial text, stop state,
       and any degradation information. A missing effect is reported rather than hidden.

    This is deliberately ONE verb, not a second "stop harder". Two stop verbs with different
    semantics would fork the honest-reporting contract below and make the model choose.

    **What it reports.** The stop is still partly cooperative, so honesty is still the point, and the
    state machine now has a middle value:

    * ``state="stopping"``     — signalled, the child's own run has not returned yet.
    * ``state="winding_down"`` — its run is over and the hand-back turn is executing. **Work is still
      in flight.** Not stopped.
    * ``state="stopped"``      — nothing of this child is running any more.
    * ``state="unreachable"``  — no live child here and a non-terminal row: nothing was signalled.

    A caller must not collapse the first two into the third. Reporting "stopped" for a child still
    working is exactly the dishonesty this tool exists to eliminate.
    """
    return spawn.stop_delegation(child_session_id)


@wrap_tool()
@_redact_public_delegation_costs
def resume_delegation(child_session_id: str) -> dict[str, Any]:
    """Public tool wrapper for the claimed resume implementation."""
    return spawn.resume_delegation(child_session_id)


@wrap_tool()
@_redact_public_delegation_costs
@_emitting_delegation("delegate_parallel")
def delegate_parallel(briefs: list, max_iterations: int = 64) -> dict[str, Any]:
    """Fan out N child Minds concurrently (one per brief) and return HANDLES immediately (SOFT-2871).

    Each brief is a dict ``{task, persona?, tool_allowlist?, active_dir?, contract?, max_iterations?}``
    mirroring delegate_task.
    Host-only (refused at depth>0).

    **There is no join.** This used to run the children on a ThreadPoolExecutor and block the host tool
    call until they all finished or timed out — which silently LOST work: the kernel's
    ``_dispatch_tools_concurrent`` abandons any tool at ``tool_dispatch_timeout_s`` (300 s by default),
    returning an is_error string and calling ``shutdown(wait=False, cancel_futures=True)``. The fan-out
    kept executing on an orphaned thread and returned into a future nobody held, and because no
    ``ChildFinishedEvent`` was ever published for a fan-out child, the results existed ONLY as that
    discarded return value. The children's session rows were durable the whole time; the parent just
    lost every handle to them.

    So each brief is now launched on the SAME per-session background rail ``delegate_task`` uses
    (``_launch_background_child``), and each child delivers itself later via ``CHILD_FINISHED`` ->
    the gateway/daemon wake rail. Consequences worth knowing:

    * Every child gets its OWN ``uuid4`` task id. The gateway batches pending children per parent and
      dedups them by field equality, so a shared batch id would fold two identically-failing siblings
      into one notice. Distinct ids also let the drain fold a whole wave into ONE wake turn without
      losing any of them.
    * Capacity is the ONE per-session background pool (``max_background_delegates``, default 4).
      Over capacity a launch QUEUES (bounded by ``_BG_MAX_QUEUED_PER_SESSION``) rather than being
      refused, so a fan-out wider than the cap still launches every brief. ``max_inflight_delegates``
      no longer governs this path.
    * ``max_delegation_tree_s`` (h6/SOFT-2103) survives as the ONE cooperative deadline SHARED by the
      batch's children — the half of ``tree_deadline`` that bounded the join is gone with the join.
    * Scope resolution (persona / ``tool_allowlist``) runs SYNCHRONOUSLY per brief, exactly as
      ``delegate_task`` does, so a malformed brief comes back in ``refusals`` at once instead of as a
      deferred failure notice.
    * ``max_iterations`` (top-level AND per-brief, default 64) is still clamped to
      [8, ``ScigentConfig.max_delegate_iterations``] — shipped ceiling 120 (SOFT-2792) — at the SAME
      ``_run_one_brief`` site delegate_task uses, so both entry points resolve one ceiling.
      ``exit_reason`` is forwarded opaquely from each child (the kernel/h5 owns it).

    Returns ``{ok, background, n_launched, tasks:[{brief_index, background_task_id, status}],
    n_refused, refusals:[...]}``. Full per-child output is reachable via ``get_delegation_result``.
    """
    return spawn.delegate_batch(briefs, max_iterations)


# h4: @wrap_tool derives {"type": "array"} from the bare `list` annotation but CANNOT infer the per-item
# shape — advertise the brief item schema ({task, persona?, tool_allowlist?, active_dir?, contract?}) so the
# worker passes well-formed objects (a generic `list[dict]` annotation would instead fall through to the string
# default).
def delegate_parallel_briefs_schema(fanout_mode: str) -> dict[str, Any]:
    """The advertised ``briefs`` schema. Wave 2 (WAVE2_INTERFACES.md §5.D): the optional per-brief
    ``context`` property exists ONLY when ``fanout_mode`` is ``auto`` or ``fork`` — the modes in which
    an ``inherit`` brief can actually receive the host's history (``tests/spawn_fanout/test_flags_off.py``)."""
    properties: dict[str, Any] = {
        "task": {"type": "string", "description": "The sub-task instruction (required)."},
        "persona": {"type": "string", "description": "Optional registered specialist persona name."},
        "tool_allowlist": {"type": "string", "description": "Optional comma-separated tool names (ad-hoc child)."},
        "active_dir": {"type": "string", "description": "Optional child active directory (as in delegate_task)."},
        "contract": child_contract_schema(),
    }
    if fanout_mode in {"auto", "fork"}:
        properties["context"] = {
            "type": "string",
            "enum": ["fresh", "inherit"],
            "description": (
                'Optional. "inherit" gives this child a copy of this conversation\'s history; '
                '"fresh" (default) starts it with only its brief.'
            ),
        }
    return {
        "type": "array",
        "description": "List of sub-task briefs to run concurrently.",
        "items": {"type": "object", "properties": properties, "required": ["task"]},
    }


# The kill switch is read from the environment at import, exactly as ScigentConfig._choice_env parses
# it (the tool registry snapshots ``input_schema`` when it builds the ToolSpec, so a mode change
# needs a restart like every other wave-2 kill switch).
delegate_parallel.input_schema["properties"]["briefs"] = delegate_parallel_briefs_schema(  # type: ignore[attr-defined]
    os.environ.get("SCIGENT_FANOUT_MODE", "legacy").strip().lower() or "legacy"
)


delegate_task.input_schema["properties"]["contract"] = child_contract_schema()  # type: ignore[attr-defined]
