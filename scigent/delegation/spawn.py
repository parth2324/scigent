"""Delegation entry points: route each brief to a Claude Code subagent in the host process or a fan-out process."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from scigent.agents.capability_policy import HOST_ONLY_TOOL_NAMES
from scigent.artifacts import home_of_row, scratchpad_dir
from scigent.delegation import depth as _depth
from scigent.delegation import stop_registry
from scigent.delegation.child_contract import ChildContract, ChildContractError
from scigent.delegation.query import classify_exit, partial_result_descriptor

if TYPE_CHECKING:  # type-only — avoid the agents/config/kernel import cycle at runtime
    from scigent.agents.registry import AgentManifest
    from scigent.config import ScigentConfig
    from scigent.kernel.agent import ToolSpec
    from scigent.profile import LocalProfile

logger = logging.getLogger(__name__)


# SOFT-2844 (D2): the envelope's ``ok`` is ``classify_exit(...).delivered_ok`` — the MERIT facet of the
# single delegation-exit classifier (scigent/delegation/query.py). There is no longer a second local
# success function to drift from ``terminal_status`` (the glyph facet); both derive from one verdict.


_LATE_RETURN_PENDING_STATUS = "awaiting_late_return"


# The floor of a delegated child's iteration budget; ``ScigentConfig.max_delegate_iterations`` validates against it.
_CHILD_ITERATION_FLOOR = 8
# Delegation state lives in ContextVars, NOT thread-locals (SOFT-1259 / h1). The worker reaches
# delegate_task through the in-process scigent_tools MCP server, whose handler offloads the sync tool
# body via ``asyncio.to_thread`` — which snapshots the current ``contextvars.Context`` and runs the
# body inside it. A ``threading.local`` set on the event-loop frame is invisible on that worker
# thread; a ``ContextVar`` propagates across the hop (and across the nested asyncio.run / to_thread
# copies of delegated children), so depth + parent linkage survive worker- and host-initiated
# delegation alike.
_depth_var: contextvars.ContextVar[int] = contextvars.ContextVar("scigent_delegation_depth", default=0)
_parent_ctx_var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "scigent_delegation_parent_ctx", default=None
)

# h4 (SOFT-1514): tools a delegated child must NEVER receive — both delegation entry points. The
# ad-hoc allowlist path filters on this; persona scopes never list them; and delegate_parallel
# additionally hard-refuses at depth>0 (the load-bearing backstop covering the request_tool path too).
_NO_CHILD_TOOLS = {"delegate_task", "delegate_parallel"}


def _strip_non_advertisable(tools: list[Any], *, parent_declared_tool_scope: list[str] | None = None) -> list[Any]:
    """Drop every tool no delegated child may be ADVERTISED, whichever path built the list.

    One application site for both floors, because ``_resolve_child_scope`` builds ``child_tools``
    twice — once from the registry by a persona's declared ``tool_scope``, once by filtering the
    parent's advertised set — and a containment set applied to only one of them is not containment.

    ``_NO_CHILD_TOOLS`` already had both call sites (its persona-path filter says "on the PERSONA path
    too", which is the same lesson learned once already). SOFT-2570's first cut added
    ``HOST_ONLY_TOOL_NAMES`` to the ad-hoc path alone, leaving the persona path defended only by the fact
    that no specialist manifest happens to scope one of the four — i.e. by manifest CONTENT, which is
    exactly the thing a boundary is supposed to not depend on. Caught in review; the fix is one
    function so a name added to either set cannot be forgotten on one path again.

    On the ad-hoc inheritance path, ``parent_declared_tool_scope`` also removes tools that reached the
    parent only through direct registration. Direct advertisement is parent-local authority, not an
    inheritable grant. ``None`` preserves the legacy/manual-context behavior; ``["*"]`` declares every
    registry name and therefore adds no parent-relative exclusion. Persona children omit the argument
    and keep their independently resolved grants.

    Deliberately NOT the ad-hoc path's other exclusion: ``META_TOOL_NAMES`` is stripped there because
    that path INHERITS the parent's ToolSpec objects, whose ``func`` closures are bound to the parent's
    manifest. A persona-scoped child resolves
    fresh from the registry and installs its own, so stripping them there would remove tools it is
    entitled to.
    """
    excluded = _NO_CHILD_TOOLS | HOST_ONLY_TOOL_NAMES
    if parent_declared_tool_scope is not None and parent_declared_tool_scope != ["*"]:
        from scigent.tools.registry import get_tools_registry

        directly_registered = {
            manifest.name for manifest in get_tools_registry().list_all() if manifest.always_available
        }
        # Universal per-session tools (the session ledger) are not parent-local authority: every
        # tool-bearing session holds them for its OWN state, so an ad-hoc child keeps them.
        excluded = excluded | (directly_registered - set(parent_declared_tool_scope) - {"ledger"})
    return [t for t in tools if t.name not in excluded]


def _bounded_persona_manifest(manifest: Any) -> Any:
    """Copy a delegated persona manifest with child-only recovery authority.

    Advertisement filtering alone is insufficient: ``request_tool`` reads the returned
    manifest's ``tool_reachable`` independently. Expand the trusted wildcard when necessary,
    then remove both delegated-child exclusion sets while preserving every other manifest field.
    """
    reachable = manifest.tool_reachable
    if reachable == ["*"]:
        from scigent.tools.registry import get_tools_registry

        reachable = [tool.name for tool in get_tools_registry().list_all()]
    forbidden = _NO_CHILD_TOOLS | HOST_ONLY_TOOL_NAMES
    return manifest.model_copy(update={"tool_reachable": [name for name in reachable if name not in forbidden]})


# SOFT-2400 (Task 7): the ad-hoc delegated child's kernel-capability profile, stamped onto its
# synthetic manifest by ``_adhoc_child_manifest``.
_ADHOC_CHILD_PROFILE = "analyst"


# h8 (SOFT-1514) / SOFT-2871: ALL process state for background-delegation admission, capacity, and
# cooperative cancel lives behind ONE object and ONE lock. It replaces what were four per-session maps
# + a live-children registry + a process-wide ceiling, each with its own lock and hand-rolled counter
# bookkeeping — a surface whose delicacy produced a deadlock (the reclaim-by-probe) and a dual-pool
# cap-bypass (the get-then-reserve gap) during review. Collapsing them makes "admit", "take a slot",
# "reclaim", and "cancel the tree" methods on one lock rather than cross-cutting comment-enforced
# ordering.


def _current_depth() -> int:
    return _depth_var.get()


def _delegation_depth(parent_ctx: Mapping[str, Any]) -> int:
    """X3: the delegating session's depth on the ONE counter: the value stored at its creation /
    its delegate lineage, cross-checked with this Context's runtime copy (``_depth_var``)."""
    return _depth.session_depth(str(parent_ctx.get("parent_session_id") or ""), observed=_current_depth())


def _state_db() -> Any:
    """The process ``StateDB`` (lazy import keeps the delegation layer free of an eager state import)."""
    from scigent.state.db import get_state_db

    return get_state_db()


def _child_profile(parent_session_id: str) -> LocalProfile:
    """Build a delegated child's profile by INHERITING its parent session's owner (SOFT-2818).

    A child must never fall back to ``get_profile()``: that process-global is only ever the bare
    ``LocalProfile()`` default, so the child would be owned by ``local`` while its parent belongs
    to the real caller — invisible to that caller behind ``_assert_owned``, with its memory,
    library paths and artifact dir mis-tenanted too.

    Always returns a FRESH ``LocalProfile``, never the parent's object: ``ScigentAgent.__init__``
    writes ``user_id_int``/``project_id_int`` onto the profile in place, so sharing one across the
    delegation thread hop would let a child mutate its parent's identity.

    Args:
        parent_session_id: The delegating parent's session id. Its durable row is the
            authoritative owner.

    Returns:
        A ``LocalProfile`` carrying the parent's ``user_id``/``project_id`` name strings.
        ``ScigentAgent.__init__`` re-derives the integer FKs from them.

    Raises:
        RuntimeError: The parent session row does not exist. Fail loud rather than invent an
            owner — silently defaulting to the ``local`` partition is the bug this closes, and
            ``local`` owns all pre-auth data (see ``_caller_user_id``'s same fail-closed rule).
    """
    from scigent.profile import LocalProfile
    from scigent.state.db import get_state_db

    identity = get_state_db().get_session_identity(parent_session_id)
    if identity is None:
        raise RuntimeError(
            f"delegate spawn: parent session not found: {parent_session_id!r} — cannot resolve the "
            "child's owner. Refusing to mint a child under the default 'local' partition."
        )
    return LocalProfile(user_id=identity["user_id"], project_id=identity["project_id"])


def resolve_parent_context() -> dict[str, Any] | None:
    """Pull parent-session context out of the ContextVar stash, if any.

    The kernel publishes parent context (``set_parent_context``) before a direct tool dispatch
    AND before invoking the worker; ``delegate_task`` reads it to wire the child's lineage +
    inheritable tools.
    """
    return _parent_ctx_var.get()


def _autonomy_refusal(parent_ctx: Mapping[str, Any]) -> dict[str, Any] | None:
    """Q5 / throttling plan §C: autonomy mode 0 (step-by-step) allows NO children at all.

    Checked by every spawn entry point (``delegate_task``, ``delegate_parallel``)
    right after the parent context resolves, at any depth (the mode is inherited down the delegation
    chain). The fan-out and in-host ``Agent`` dispatches need a brief these tools minted first, so this
    is the single choke point. ``None`` = spawning is allowed by the mode (depth/capacity still apply).
    """
    from scigent.runtime import autonomy

    return autonomy.spawn_refusal(str(parent_ctx["parent_session_id"]))


def _autonomy_mode(session_id: str) -> int | None:
    """The session's effective autonomy mode (``runtime.autonomy``, inherited down the chain), or
    ``None`` when the lookup fails (a broken store never wedges delegation; depth still applies)."""
    from scigent.runtime import autonomy

    try:
        return autonomy.effective_mode(session_id)
    except Exception:  # noqa: BLE001
        logger.warning("autonomy: mode lookup failed for %s", session_id, exc_info=True)
        return None


def _spawn_gate(parent_ctx: Mapping[str, Any], config: Any) -> tuple[int, dict[str, Any] | None]:
    """``(depth, refusal)`` for a spawn by the parent session: the ONE rule ``delegation.depth.may_delegate``
    (mode 0 has no children at all, Q5; then the depth cap, X3), fed the depth from
    ``delegation.depth.session_depth`` (stored at creation + lineage + this Context's runtime copy) and the
    mode from ``runtime.autonomy.effective_mode``.

    The refusal payloads keep their wording homes: ``runtime.autonomy`` for the mode,
    ``delegation.depth`` for the depth cap."""
    session_id = str(parent_ctx["parent_session_id"])
    depth = _delegation_depth(parent_ctx)
    refusal = _depth.may_delegate(depth, config, _autonomy_mode(session_id))
    if refusal is None:
        return depth, None
    if refusal.code == _depth.STEP_MODE_NO_CHILDREN:
        return depth, _autonomy_refusal(parent_ctx) or {"ok": False, "error": "autonomy_mode_forbids_delegation"}
    return depth, _depth.depth_refusal(depth, config) or {
        "ok": False,
        "error": "recursion_cap_exceeded",
        "depth": depth,
        **{k: v for k, v in dict(refusal.detail).items() if k != "limit"},
    }


# -- the child's fixed active directory and contract (owner decision Q2): fixed at spawn by its
# ``ChildContract`` (``scigent.delegation.child_contract``).


def _brief_scope(brief: Mapping[str, Any], *, parent_ctx: Mapping[str, Any], config: Any) -> dict[str, Any]:
    """One brief's child scope (persona / allowlist and the child's contract), or ``{"error": payload}``.
    Synchronous: a malformed brief is refused before anything is minted."""
    try:
        contract = ChildContract.for_child(
            str(parent_ctx.get("parent_session_id") or ""),
            active_dir=brief.get("active_dir"),
            contract=brief.get("contract"),
        )
    except ChildContractError as exc:
        return {"error": exc.refusal()}
    scope = _resolve_child_scope(
        persona=str(brief.get("persona", "")),
        tool_allowlist=str(brief.get("tool_allowlist", "")),
        parent_tools=parent_ctx["parent_tools"],
        parent_declared_tool_scope=parent_ctx.get("parent_declared_tool_scope"),
        config=config,
    )
    if "error" in scope:
        return scope
    return {**scope, "child_contract": contract}


def set_parent_context(
    *,
    parent_session_id: str,
    parent_tools: list[Any],
    parent_declared_tool_scope: list[str] | None = None,
    cancel_event: Any = None,
) -> None:
    """Publish parent context for delegation. Set kernel-side before a direct tool dispatch
    (``_invoke_tool``) and before invoking the worker (``_call_llm``) so a ``delegate_task`` call on
    either path resolves the parent's session + tools.

    ``parent_declared_tool_scope`` is the delegating manifest's raw ``tool_scope``. A copy is carried
    so ad-hoc inheritance can distinguish declared grants from parent-local direct registrations;
    manifest-less/manual callers may omit it.

    ``cancel_event`` (h6, SOFT-1514) is the host's ``threading.Event`` cooperative-cancel signal; a
    nested delegation's wait reads it (shared by reference across ``copy_context``).

    Optional + keyword-only → back-compat with existing 2-arg callers/tests."""
    _parent_ctx_var.set(
        {
            "parent_session_id": parent_session_id,
            "parent_tools": parent_tools,
            "parent_declared_tool_scope": (
                list(parent_declared_tool_scope) if parent_declared_tool_scope is not None else None
            ),
            "cancel_event": cancel_event,
        }
    )


def clear_parent_context() -> None:
    _parent_ctx_var.set(None)


def resolve_persona_tools(manifest: AgentManifest, config: ScigentConfig) -> list[ToolSpec]:
    """Resolve a persona's ``tool_scope`` to ToolSpecs from the FULL registry.

    A persona-scoped child is seeded from the registry by its DECLARED scope, not from the
    parent's (now-narrow) advertised tools. ``resolve_scope`` applies the creds gate + import
    resilience.

    Parameters
    ----------
    manifest
        An :class:`~scigent.agents.registry.AgentManifest` whose ``tool_scope`` names the
        tools the child may call.
    config
        The active :class:`~scigent.config.ScigentConfig` (threaded into ``resolve_scope`` so the
        creds gate sees the same env).

    Returns
    -------
    list
        The resolved ``ToolSpec`` objects for the persona's scope.
    """
    from scigent.agents.registry import effective_tool_scope
    from scigent.tools.registry import get_tools_registry

    # effective_tool_scope, not manifest.tool_scope — a delegated ORCHESTRATOR persona advertises
    # always_available tools directly, and the kernel narrows against the same function.
    return get_tools_registry(config).resolve_scope(effective_tool_scope(manifest), config=config)


def _final_assistant_text(transcript: list[dict[str, Any]]) -> str:
    """Plain text of the LAST assistant message in a persisted transcript (SOFT-1514).

    Persisted ``content`` has two shapes: the normal terminal turn stores a JSON-encoded block list
    ``[{"type":"text","text":…}, …]`` (possibly with a trailing tool_use block); older rows may hold a
    plain string. Decode both; "" when there is no assistant text.
    """
    import json

    for row in reversed(transcript):
        if row.get("role") != "assistant":
            continue
        content = row.get("content") or ""
        if not isinstance(content, str):
            return ""
        try:
            blocks = json.loads(content)
        except (ValueError, TypeError):
            return content  # plain string (older rows)
        # Join ONLY a genuine content-block list (elements that look like {"type": …} blocks). A JSON
        # scalar, a list-of-strings, or an object falls through to the RAW stored text — never silently
        # drop a structured-but-not-block result (the worker is prompted toward "a structured result").
        if isinstance(blocks, list) and any(isinstance(b, dict) and "type" in b for b in blocks):
            return "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        return content
    return ""


def _is_delegation_descendant(db: Any, child_session_id: str, host_session_id: str) -> bool:
    """True iff ``child_session_id`` is a delegation descendant of ``host_session_id`` (the lineage gate
    of :func:`owned_delegation`).

    Bounded UP-walk over ``parent_session_id`` following ONLY ``'delegate'`` edges (``build_delegation_tree``
    walks DOWN). A session's ``spawn_kind`` describes its edge to its parent, so EVERY hop from the child up
    to the host must be a delegation — a ``/fork`` or ``/detach`` edge (pure lineage, not a delegation)
    breaks the chain and fails the gate. ``_MAX_DEPTH`` (12) is a generous backstop over the real
    ``max_delegation_depth`` (3) — it only has to outlast a legitimate lineage, not match it exactly.
    """
    from scigent.delegation.query import _MAX_DEPTH

    node: dict[str, Any] | None = db.get_session(child_session_id)
    seen = {child_session_id}
    for _ in range(_MAX_DEPTH):
        if node is None or node.get("spawn_kind") != "delegate":
            return False  # the child (or an ancestor) was not spawned as a delegation — chain broken
        parent = node.get("parent_session_id")
        if not parent or parent in seen:
            return False
        if parent == host_session_id:
            return True
        seen.add(parent)
        node = db.get_session(parent)
    return False


# NO ``cost_usd``, and its absence is the honest answer rather than an omission. The dollars
# spent on this session are the SHARER's: the caller neither authorized nor was billed for
# them, and reporting another account's spend through a read granted by a link is a disclosure
# the link never made. It would also reach nobody — ``_redact_public_delegation_costs`` strips
# every cost key from this function's return before the model sees it — so computing it would
# be a cross-account financial read with no reader at all.


def _child_home(db: Any, child_session_id: str, row: Mapping[str, Any] | None = None) -> str | None:
    """The child's home folder (its scratchpad, artifacts and child_sessions), or None when it has none."""
    try:
        child_row = row if row is not None else db.get_session(child_session_id)
        home = home_of_row(child_row) if isinstance(child_row, Mapping) else None
    except Exception:  # noqa: BLE001
        return None
    return str(home) if home is not None else None


def _abort_child_inflight_io(child_session_id: str) -> tuple[bool, str | None]:
    """Abort the session's in-flight model IO and return ``(aborted, degraded_reason)``."""
    try:
        from scigent.model.inflight import abort_inflight
    except ImportError:
        return False, "inflight_abort_unavailable"
    try:
        return bool(abort_inflight(child_session_id)), None
    except Exception:  # noqa: BLE001
        logger.warning("stop: abort_inflight failed for %s", child_session_id, exc_info=True)
        return False, "inflight_abort_failed"


@dataclass(frozen=True)
class ChildStopOutcome:
    """What one session's teardown achieved: an aborted stream, a signalled stop resource, and the
    effects it could not attempt."""

    inflight_io_aborted: bool
    signalled: bool
    degraded: list[str]


def stop_child_execution(child_session_id: str) -> ChildStopOutcome:
    """Record a durable stop, signal the session's stop resources and abort its in-flight model IO; never raises."""
    degraded: list[str] = []
    try:
        from scigent.state.db import get_state_db

        get_state_db().mark_session_stop_requested(child_session_id)
    except Exception:  # noqa: BLE001
        logger.warning("stop: could not durably mark %s stopped", child_session_id, exc_info=True)
        degraded.append("durable stop marker not written")
    signalled = stop_registry.request_stop(child_session_id)
    io_aborted, io_degraded = _abort_child_inflight_io(child_session_id)
    if io_degraded:
        degraded.append(io_degraded)
    return ChildStopOutcome(inflight_io_aborted=io_aborted, signalled=signalled, degraded=degraded)


def delegated_descendant_states(parent_session_id: str, *, max_depth: int = 8) -> dict[str, str]:
    """``{session_id: status}`` for every delegated descendant of ``parent_session_id``, read from the
    durable lineage."""
    try:
        from scigent.state.db import get_state_db

        db = get_state_db()
    except Exception:  # noqa: BLE001 — an unreachable DB must degrade the stop, never fail it
        logger.warning("could not reach the state DB to enumerate delegated descendants of %s", parent_session_id)
        return {}
    seen: set[str] = set()
    states: dict[str, str] = {}
    frontier = [parent_session_id]
    for _ in range(max_depth):
        if not frontier:
            break
        next_frontier: list[str] = []
        for sid in frontier:
            try:
                rows = db.list_child_sessions(sid, spawn_kind="delegate")
            except Exception:  # noqa: BLE001 — a lineage read must never fail the stop
                logger.warning("could not list delegated children of %s during a stop", sid, exc_info=True)
                continue
            for row in rows:
                child_sid = str(row.get("id") or "")
                if not child_sid or child_sid in seen or child_sid == parent_session_id:
                    continue
                seen.add(child_sid)
                next_frontier.append(child_sid)
                states[child_sid] = str(row.get("status") or "")
        frontier = next_frontier
    return states


def _stop_fanout_child(supervisor: Any, db: Any, row: Mapping[str, Any], child_session_id: str) -> dict[str, Any]:
    """``stop_delegation`` for a live fan-out / in-host child (WAVE2 §5.D "Stop").

    Durable marker first (``stop_requested_at``), then
    ``FanoutSupervisor.stop_child`` → ``stop_task``. The CLI's terminal ``TaskUpdated{killed}`` lands
    through the bridge as ``stopped``/``fanout_stopped`` (one CAS winner); ``stop_task`` leaves the
    partial transcript (S5), so the partial text stays readable. Honest state: ``stopping`` until that
    terminal lands — never ``stopped`` for a child whose process may still be running it."""
    try:
        db.mark_session_stop_requested(child_session_id)
    except Exception:  # noqa: BLE001 — the in-process stop below is still the effective one
        logger.warning("durable stop marker failed for fan-out child %s", child_session_id, exc_info=True)
    try:
        requested = bool(supervisor.stop_child(child_session_id, "fanout_stopped"))
    except Exception:  # noqa: BLE001
        logger.exception("fan-out stop failed for %s", child_session_id)
        requested = False
    return {
        "ok": True,
        "child_session_id": child_session_id,
        "stop_requested": True,
        "stopped": False,
        "state": "stopping" if requested else "unreachable",
        "status": row.get("status") or "active",
        "text": _child_partial_text(db, child_session_id),
        "note": (
            "stop sent to the child's fan-out process; it is NOT stopped until its row turns terminal "
            "(exit_reason fanout_stopped). Its partial work stays readable via get_delegation_result."
            if requested
            else "the fan-out process no longer holds this child; nothing was signalled."
        ),
    }


def stop_delegated_descendants(parent_session_id: str) -> list[str]:
    """Ask the fan-out supervisor to stop every child of ``parent_session_id`` it holds and return their ids."""
    try:
        from scigent.delegation.fanout import current_fanout_supervisor

        supervisor = current_fanout_supervisor()
        if supervisor is None:
            return []
        owned = [sid for sid in delegated_descendant_states(parent_session_id) if supervisor.owns_child(sid)]
        if not owned:
            return []
        supervisor.stop_host(parent_session_id, "fanout_stopped")
        return owned
    except Exception:  # noqa: BLE001 — a Stop button must stop what it can
        logger.warning("fan-out teardown failed for host %s", parent_session_id, exc_info=True)
        return []


def _child_partial_text(db: Any, child_session_id: str) -> str:
    """The child's partial findings as durably persisted so far. "" on any read fault.

    Best-effort by design: the point of the envelope is that the host learns what the child HAD, and
    a transcript read that fails must degrade to "no text yet", never to a failed stop.
    """
    try:
        return _final_assistant_text(db.load_transcript(child_session_id))
    except Exception:  # noqa: BLE001 — a transcript read must not break the stop
        logger.warning("stop_delegation: partial-text read failed for %s", child_session_id, exc_info=True)
        return ""


def _release_child_runtime(session_id: str | None) -> None:
    """Release child-only stream/span state after an invocation has ended."""
    if not session_id:
        return
    from scigent.kernel.activity import live_span_index

    live_span_index.discard(session_id)
    # SOFT-3017: the same lifetime as the span-index reap — this is where a child becomes terminal, so
    # it is where the platform's per-child stream state is reclaimed.
    from scigent.delegation.child_streams import release_child_stream

    release_child_stream(session_id)
    # A child attached itself lazily (``workspace.integration.ensure_attached``) on its first workspace
    # tool call, so its end is where that hold on the daemon group is dropped. Idempotent and never
    # raises.
    from scigent.workspace import integration as workspace_integration

    workspace_integration.detach(session_id)


def _child_parked_status(session_id: str | None) -> str | None:
    """The ``paused_*`` status the child's row holds, else ``None``.

    Throttling plan B.3: a park writes ``paused_*`` BEFORE it interrupts, so the interrupted run's
    unwind must not stamp over it (a terminal stamp would hide the park). Every spawn-side stamp consults this first. A
    run that finishes on its own inside the park's grace window (row still ``active``) stamps as
    usual and the park then reports it ``ended_during_park``."""
    if not session_id:
        return None
    from scigent.runtime import park

    try:
        from scigent.state.db import get_state_db

        status = (get_state_db().get_session(session_id) or {}).get("status")
    except Exception:  # noqa: BLE001 — an unreadable row is not parked (stamp as before)
        return None
    return str(status) if park.is_parked_status(status) else None


def _stamp_child_outcome(
    session_id: str | None,
    *,
    status: str,
    exit_reason: str | None,
    iterations_used: int | None = None,
) -> None:
    """h7 (SOFT-1514): best-effort persist and release a CHILD's terminal outcome.

    A PARKED child (``paused_*``) keeps its park: its run ended because the park stopped it, so the
    outcome is not stamped."""
    if not session_id:
        return
    _release_child_runtime(session_id)
    if (parked := _child_parked_status(session_id)) is not None:
        logger.info("delegation: child %s is %s; not stamping %s over the park", session_id, parked, status)
        return
    try:
        from scigent.state.db import get_state_db

        get_state_db().set_session_outcome(
            session_id, status=status, exit_reason=exit_reason, iterations_used=iterations_used
        )
    except Exception:  # noqa: BLE001 — best-effort; mirrors the cost-rollup contract
        pass


# The status of a child whose process was lost mid-run (the gateway's startup reconcile stamps it).
_INTERRUPTED_STATUS = "interrupted"


def _persist_delegate_runtime(
    session_id: str | None,
    *,
    tool_grant: list[str],
    brief: str,
    bg_review_enabled: bool,
    worker_model_override: str | None,
    child_iteration_cap: int,
    background_task_id: str | None = None,
    rollup_cost_to_parent: bool = False,
) -> None:
    """Persist the child's spawn-time runtime state to its session row (``StateDB.set_delegate_runtime``).

    tool_grant is stored as a real list (``[]`` is a meaningful "resolved-to-empty" grant, kept
    distinct from a NULL column). ``background_task_id`` (background path only; None for foreground) is
    carried so the deferred ChildFinishedEvent reuses the SAME handle the initial "delegated" narration
    showed, keeping the two correlated in transcripts/logs (PR #487 review). Best-effort for the
    caller."""
    if not session_id:
        return
    from scigent.state.db import get_state_db

    runtime = {
        "tool_grant": tool_grant,
        "brief": brief,
        "bg_review_enabled": bg_review_enabled,
        "worker_model_override": worker_model_override,
        "child_iteration_cap": child_iteration_cap,
        "background_task_id": background_task_id,
        # SOFT-2871 review: a PARKED (background-run) child rolls up only PARK-TIME cost at launch; its
        # real spend accrues post-wake, when the gateway wake-completion hook — not this thread —
        # delivers it. Persisting the fan-out rollup flag lets that hook match the non-parked path
        # (roll the woken child's cost up to the parent) instead of dropping it (cost_usd=0.0).
        "rollup_cost_to_parent": rollup_cost_to_parent,
    }
    # X3: the child's depth on the ONE counter, stored at creation (its row was just minted under
    # its parent, so the delegate lineage is authoritative here). Read back by ``depth.session_depth``.
    try:
        runtime[_depth.DEPTH_RUNTIME_KEY] = _depth.session_depth(session_id, observed=1)
    except Exception:  # noqa: BLE001 - the lineage still answers when the stored copy is missing
        logger.warning("could not compute the delegation depth of %s", session_id, exc_info=True)
    get_state_db().set_delegate_runtime(
        session_id,
        runtime,
    )


def _persona_tool_availability(
    manifest: Any,
    resolved_tools: list[ToolSpec],
    config: Any,
) -> tuple[list[str], str | None]:
    """Describe known declared tools lost to deployment availability before child construction."""
    from scigent.tools.registry import credential_env_present, get_tools_registry

    try:
        from scigent.credentials.resolve import effective_credential_env_name
    except Exception:  # noqa: BLE001 — resolver import failure is itself deployment unavailability
        effective_credential_env_name = None  # type: ignore[assignment]

    registry = get_tools_registry(config)
    if manifest.tool_scope == ["*"]:
        declared = {candidate.name for candidate in registry.list_all()}
    else:
        declared = {name for name in manifest.tool_scope if registry.get(name) is not None}
    resolved = {tool.name for tool in resolved_tools}
    unavailable_tools = sorted(declared - resolved)
    if not unavailable_tools:
        return [], None

    missing_credentials: set[str] = set()
    other_drop = False
    for name in unavailable_tools:
        tool_manifest = registry.get(name)
        missing_for_tool: set[str] = set()
        if (
            tool_manifest is not None
            and tool_manifest.scope_gate_credentials
            and effective_credential_env_name is not None
        ):
            for credential_id in tool_manifest.requires_credentials:
                try:
                    effective_name = effective_credential_env_name(credential_id, config)
                except Exception:  # noqa: BLE001 — malformed config is a non-credential-classified drop
                    effective_name = ""
                if effective_name and not credential_env_present(effective_name):
                    missing_for_tool.add(effective_name)
        if missing_for_tool:
            missing_credentials.update(missing_for_tool)
        else:
            other_drop = True

    reasons: list[str] = []
    if missing_credentials:
        reasons.append(f"missing credentials: {', '.join(sorted(missing_credentials))}")
    if other_drop:
        reasons.append("deployment gate or import unavailable")
    advisory = (
        f"Unavailable this session ({'; '.join(reasons)}): {', '.join(unavailable_tools)}. "
        "Use the remaining tools and state which unavailable capability was not used; "
        "do not claim evidence from unavailable tools."
    )
    return unavailable_tools, advisory


def _resolve_child_scope(
    *,
    persona: str,
    tool_allowlist: str,
    parent_tools: list[ToolSpec],
    parent_declared_tool_scope: list[str] | None = None,
    config: Any,
) -> dict[str, Any]:
    """Resolve a child's tool scope + identity, OR a structured error — pure + synchronous (no child built,
    no LLM, no DB/contextvar writes).

    Run for every brief before its child is minted, so a malformed delegation (unknown / non-specialist
    persona, empty scope, bad allowlist) returns a structured error before anything is dispatched.
    Returns ``{"error": {...}}`` or a resolved child payload that also carries deterministic ``unavailable_tools`` and ``child_advisory`` availability state.

    The ``"specialist"`` gate MUST stay BEFORE ``resolve_persona_tools`` (a non-specialist is refused without
    resolving anything — pinned by ``test_non_specialist_gate_fires_before_tool_resolution``).
    """
    # Persona (registry) takes precedence over allowlist (parent). A persona-scoped child is seeded from the
    # FULL registry by its DECLARED tool_scope (so a host-spawned specialist can reach tools the now-narrow
    # parent never advertised) and adopts the persona's identity. The empty-persona path is the ad-hoc
    # worker: it filters the PARENT's tools.
    if persona:
        from scigent.agents.registry import get_agents_registry

        manifest = get_agents_registry().get(persona)
        if manifest is None:
            return {
                "error": {
                    "ok": False,
                    "error": "unknown_persona",
                    "persona": persona,
                    "available": sorted(m.name for m in get_agents_registry().delegatable_specialists()),
                }
            }
        # Root personas own sessions; they are never delegation targets. Refuse BEFORE resolving tools.
        from scigent.kernel.host_session import ROOT_PERSONAS

        if manifest.name in ROOT_PERSONAS:
            return {
                "error": {
                    "ok": False,
                    "error": "persona_not_delegatable",
                    "persona": persona,
                    "available": sorted(m.name for m in get_agents_registry().delegatable_specialists()),
                    "hint": (
                        f"{persona!r} is a root persona and cannot be delegated to; "
                        "delegate to one of the available personas."
                    ),
                }
            }
        child_tools = resolve_persona_tools(manifest, config)  # FULL registry, by scope
        # Compute deployment losses BEFORE the authority strip. Delegation/host-only tools removed
        # below are policy-ineligible, not unavailable in this environment, and must not be warned as
        # credential/import failures.
        unavailable_tools, child_advisory = _persona_tool_availability(manifest, child_tools, config)
        # h4 recursion floor + SOFT-2570's persona-authority floor, on the PERSONA path too — strip any
        # delegation tool a persona might scope, and any host-only tool it might scope.
        child_tools = _strip_non_advertisable(child_tools)
        if not child_tools:
            # Empty scope or every tool gated out (missing creds / import failure) — fail loud, don't spawn a
            # useless zero-tool worker.
            return {
                "error": {
                    "ok": False,
                    "error": "persona_no_tools_resolved",
                    "persona": persona,
                    "hint": "All tools in this persona's scope were gated out (missing credentials or import failure).",
                }
            }
        return {
            "child_tools": child_tools,
            "child_agent_id": persona,
            "child_manifest": _bounded_persona_manifest(manifest),
            "unavailable_tools": unavailable_tools,
            "child_advisory": child_advisory,
        }

    # Legacy ad-hoc worker. Four filters, in order:
    #   1. SOFT-2345 (review) — the d6.A ROLE exposure filter, applied to the PARENT set FIRST so every
    #      step below (the allowlist validation AND the derived manifest) sees the same tools. Ordering
    #      is load-bearing twice over: it keeps ``tool_reachable`` from ever naming a tool the child may
    #      not see, and it keeps an allowlist that role-filtering empties from spawning a "successful"
    #      zero-tool child instead of returning the structured error below. ``ScigentAgent`` re-applies this
    #      at construction (``agent.py:407``) from the same ``config``, so it is idempotent — doing it
    #      here is what makes "reachable ⊆ advertised" hold UNCONDITIONALLY rather than only because the
    #      host's ``parent_tools`` happen to be pre-filtered.
    #   2. h4 recursion floor — drop both delegation tools.
    #   3. SOFT-2345 — drop the AGENT-LOCAL meta tools. ``find_tools``/``request_tool`` are built per
    #      agent, in the kernel-loop meta append inside ``ScigentAgent.__init__`` (a provider that does
    #      not own its tool loop), as closures over THAT agent's own
    #      ``_reachable_specs``/``_run_tool_on_behalf`` methods (which themselves close over the
    #      agent's own manifest), then appended to its ``self.tools`` — which is exactly what gets
    #      published as ``parent_tools``. Inheriting those ToolSpec objects would hand the child the
    #      PARENT's closure, and because that append's duplicate-name guard in ``ScigentAgent.__init__``
    #      installs its own meta tools only when the name is still free, the child would never get a
    #      self-bound pair — its escalation would resolve against the parent's OPEN manifest and the
    #      bound below would be silently bypassed. Strip them so the child installs its own.
    #   4. the caller's allowlist.
    from scigent.kernel.agent import META_TOOL_NAMES
    from scigent.profile.role import resolve_access_context
    from scigent.skills.exposure import visible_tool_specs

    visible_parent = visible_tool_specs(list(parent_tools), ctx=resolve_access_context())
    allow = {n.strip() for n in tool_allowlist.split(",") if n.strip()}
    child_tools = [
        t
        # SOFT-2570: both floors applied via the shared helper, so neither can be forgotten on one of
        # the two paths that build child_tools. Applied BEFORE the allowlist clause below, and so
        # unconditionally — the clause is `(not allow or t.name in allow)`, which RETAINS a tool an
        # explicit allowlist names, so a containment check placed after it would leak.
        for t in _strip_non_advertisable(visible_parent, parent_declared_tool_scope=parent_declared_tool_scope)
        if t.name not in META_TOOL_NAMES and (not allow or t.name in allow)
    ]
    if not child_tools and allow:
        return {
            "error": {
                "ok": False,
                "error": "no_tools_match_allowlist",
                "allowlist": sorted(allow),
                # Role-visible names only: reporting a tool this caller may not see would both mislead
                # the retry and leak the existence of a hidden tool.
                "available_tool_names": sorted(t.name for t in visible_parent),
            }
        }
    return {
        "child_tools": child_tools,
        "child_agent_id": "delegated_worker",
        "child_manifest": _adhoc_child_manifest(child_tools),
        "unavailable_tools": [],
        "child_advisory": None,
    }


def _adhoc_child_manifest(child_tools: list[ToolSpec]) -> AgentManifest:
    """Synthesize the bounded manifest for an ad-hoc (persona-less) delegated child — SOFT-2345.

    The ad-hoc path used to hand the kernel ``child_manifest=None``, and ``_reachable_lookup`` reads a
    ``None`` manifest as a full-registry passthrough (the deliberate depth-0/host default), so the child
    could ``request_tool`` any of the 208 registry tools no matter how narrow its ``tool_allowlist`` was.
    Giving it a real manifest expresses the bound in the SAME vocabulary every persona uses, and closes
    all three escalation seams at once — they all resolve through ``ScigentAgent._reachable_specs``, the
    one chokepoint that reads ``self._agent_manifest`` (SOFT-2360): the api append's meta-tool
    construction, the worker-seam ``registry_lookup`` wiring, and ``_run_tool_on_behalf``'s
    execute-on-behalf resolve.

    ``tool_reachable`` MIRRORS ``tool_scope`` — the hard-bound convention the analyst personas use — so
    the child's reachable set is a subset of its advertised set. Both are the already-resolved
    ``child_tools``, which makes ``apply_tool_scope`` in the kernel an identity filter.

    ``model=""`` keeps the ad-hoc child on the configured worker model; ``skill_scope=[]`` bounds its
    skill index to nothing.

    ``capability_profile=_ADHOC_CHILD_PROFILE`` (``"analyst"``, SOFT-2400): per the ratified
    capability matrix, an ad-hoc delegated child gets the ``analyst`` kernel-capability posture —
    the same meta grant as the analysis specialists. ``capability_policy.resolve_capability`` reads
    this straight off the manifest.
    """
    from scigent.agents.registry import AgentManifest

    names = [t.name for t in child_tools]
    return AgentManifest(
        name="delegated_worker",
        tool_scope=names,
        tool_reachable=names,
        model="",
        skill_scope=[],
        capability_profile=_ADHOC_CHILD_PROFILE,
        review_gates=["pre_exec"],
    )


def _child_brief_prefix(parent_session_id: str, child_advisory: str | None) -> str:
    """The child brief prefix (L8 ``system_prompt_extras``) for the mint path. Its ONE authored home is
    ``delegation/prompts/child_brief_prefix.md``, composed by
    ``agent_defs.compose_child_brief`` (byte-identical to the wave-1 inline text, pinned by
    ``tests/prompt_assembly/test_agent_defs.py``)."""
    from scigent.delegation.agent_defs import compose_child_brief

    return compose_child_brief(parent_session_id, advisory=child_advisory)


def _specialist_runtime_snapshot(*, config: Any, parent_session_id: str, child_manifest: Any, runtime_db: Any) -> Any:
    """The delegate's immutable launch-time ``WorkerRuntimeRoute`` (model + effort), on every provider.

    Snapshot immediately before construction. A ScigentAgent-created delegate writes this full
    effective pair into its own session row in the same INSERT; the null-pair sentinel is reserved
    for delegates that predate these columns. Later root PATCHes cannot reroute the child.

    Provider-relative (X1): an explicit root selection wins; on a root still holding the product
    seed, the persona's declared ``model`` tier hint is used when the worker provider serves it, else
    the resolved specialist default. No model id is authored here.
    """
    from scigent.model.providers.registry import worker_provider
    from scigent.model.runtime_controls import (
        WorkerRuntimeRoute,
        default_initial_runtime_controls,
        pinnable_worker_runtime,
        resolve_runtime_controls,
        runtime_controls_stored_from_row,
    )

    controlling_host = runtime_db.get_runtime_control_host(parent_session_id)
    stored = runtime_controls_stored_from_row(controlling_host)
    effective = resolve_runtime_controls(stored, config)
    product_default = default_initial_runtime_controls(config)
    # The persisted product seed doubles as a sentinel ("the user never chose a specialist model").
    has_untouched_product_seed = stored.specialist_model in (None, product_default["specialist_model"])
    model = effective.specialist_model
    persona_model = str(getattr(child_manifest, "model", "") or "")
    if has_untouched_product_seed and persona_model and worker_provider(config).accepts_model(persona_model):
        model = persona_model
    return pinnable_worker_runtime(WorkerRuntimeRoute(model=model, effort=effective.specialist_effort), config)


def _coerce_iterations(value: Any, fallback: int) -> int:
    """A brief's ``max_iterations`` as an int, falling back rather than raising (SOFT-2871)."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback


# ================================================================================================
# Wave 2 (workstream D): spawn-path routing for the fan-out process B and the Q-11 in-host child.
#
# Every ``delegate_parallel`` brief routes here; ``delegate_task`` reaches the Q-11 in-host path when
# ``SCIGENT_PERSISTENT_SESSIONS`` is on. Contract: scigent/delegation/WAVE2_INTERFACES.md §5.D and
# plan §3.2.0.
# ================================================================================================

#: The MCP tool-name prefix of the one scigent server inside B / the live host (plan §3.2.3).
_SCIGENT_MCP_PREFIX = "mcp__scigent_tools__"


#: Handle statuses B returns for a child it finalized at submit (over the queue bounds, plan §3.2.5):
#: the caller reports them as refusals (``FanoutSupervisor.submit`` docstring).
FANOUT_REFUSED_TASK_STATUSES = frozenset({"fanout_capacity_timeout", "fanout_dispatch_failed"})

#: The CLI's built-in fork subagent type (always offered by the CLI; plan §3.2.3). Only an
#: ``inherit`` brief dispatches it; the gate denies it for every other brief.
FORK_SUBAGENT_TYPE = "fork"


Placement = Literal["same_process", "new_process"]


@dataclass(frozen=True)
class BriefRoute:
    """Where one brief runs (decision 2), and why a ``same_process`` request fell back, if it did."""

    brief_index: int
    placement: Placement
    context: Literal["fresh", "inherit"]
    fallback: str | None = None


class _FanoutMintRefused(Exception):
    """A brief could not be minted; ``payload`` is its ``refusals`` entry (no compute ran)."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(str(payload.get("error")))
        self.payload = payload


def _brief_context(brief: Mapping[str, Any]) -> Literal["fresh", "inherit"]:
    """The brief's requested context. Only the exact string ``"inherit"`` asks for the parent's history."""
    return "inherit" if brief.get("context") == "inherit" else "fresh"


def _brief_placement(brief: Mapping[str, Any]) -> Placement:
    """The brief's requested placement; anything but ``"new_process"`` asks for the parent's own process."""
    return "new_process" if brief.get("placement") == "new_process" else "same_process"


def _live_host_session(host_session_id: str) -> Any | None:
    """The host's live ``LiveSession`` if the persistent manager holds one; never creates the manager."""
    try:
        from scigent.model.providers import worker_process

        manager = worker_process.current_manager()
        if manager is None:
            return None
        live = manager.get(host_session_id)
    except Exception:  # noqa: BLE001 — a failed probe means "no live host"
        logger.debug("live host probe failed for %s", host_session_id, exc_info=True)
        return None
    if live is None:
        return None
    alive = getattr(live, "alive", True)
    if callable(alive):
        alive = alive()
    return live if alive else None


def _same_process_blocker(
    scope: Mapping[str, Any], *, host_session_id: str, context: str, foreground: bool
) -> str | None:
    """Why this brief cannot run as a subagent of the parent's own live process, or None when it can."""
    if foreground:
        return "a foreground call waits inside this tool call, so the parent's process cannot start it"
    if context == "inherit":
        return "an inherit brief runs as a fork of this conversation in a new process"
    live = _live_host_session(host_session_id)
    if live is None:
        return "this session has no live Claude Code process"
    from scigent.delegation.agent_defs import MCP_TOOL_PREFIX, agent_type_name

    agents = getattr(getattr(live, "options", None), "agents", None) or {}
    definition = agents.get(agent_type_name(str(scope.get("child_agent_id") or "")))
    offered = set(getattr(definition, "tools", None) or ())
    needed = {f"{MCP_TOOL_PREFIX}{name}" for name in _child_mcp_tool_names(scope)}
    if definition is None or not needed <= offered:
        return "no subagent definition registered in this session's process covers this brief's tools"
    return None


def route_brief(
    brief: Mapping[str, Any],
    *,
    scope: Mapping[str, Any],
    host_session_id: str,
    foreground: bool,
    brief_index: int = 0,
) -> BriefRoute:
    """Route one brief by its ``placement``, falling back to a new process when the parent's own cannot run it."""
    context = _brief_context(brief)
    if _brief_placement(brief) == "new_process":
        return BriefRoute(brief_index, "new_process", context)
    reason = _same_process_blocker(scope, host_session_id=host_session_id, context=context, foreground=foreground)
    return BriefRoute(brief_index, "same_process" if reason is None else "new_process", context, reason)


def _fallback_warning(route: BriefRoute) -> str:
    """The result warning for a ``same_process`` brief that runs in a new process instead."""
    return f"brief {route.brief_index}: placement same_process fell back to new_process ({route.fallback})"


def _short_description(task: str, persona: str, limit: int = 60) -> str:
    """The <= 60-char Task description / panel title for one brief (``CoordinatorBriefRow``)."""
    first = " ".join(str(task or "").split())
    label = f"{persona}: {first}" if persona else first
    label = label or (persona or "delegate")
    return label if len(label) <= limit else label[: limit - 1].rstrip() + "…"


def _child_seatbelt(child_deadline: float, tree_deadline: float | None) -> Callable[[], str | None]:
    """The per-call seatbelt clock for ``ChildGateEntry.seatbelt``: the child's and the tree's wall-clock bounds."""

    def check() -> str | None:
        now = time.monotonic()
        if now >= child_deadline:
            return "child_timeout"
        if tree_deadline is not None and now >= tree_deadline:
            return "tree_deadline"
        return None

    return check


def _child_dispatch_ctx(
    child_session_id: str, child: Any = None, depth: int = 1, active_dir: Any = None
) -> contextvars.Context:
    """A copy of the delegating Context rebound to the child's session, depth, directory and spec values."""
    from scigent.kernel.session_context import set_active_session_id
    from scigent.workspace.context import set_active_dir

    ctx = contextvars.copy_context()

    def prime() -> None:
        set_active_session_id(child_session_id)
        set_active_dir(active_dir)
        _depth_var.set(max(1, _current_depth() + 1, int(depth)))
        if child is None:
            return
        child.publish_dispatch_context()
        from scigent.kernel import suspension
        from scigent.kernel.agent import _TOOL_GATE_CONTEXT
        from scigent.skills.scope_sink import push_skill_scope

        suspension._brief_ctx_var.set(None)
        _TOOL_GATE_CONTEXT.set(None)
        push_skill_scope(child.skill_scope)

    ctx.run(prime)
    return ctx


def _child_run_tool_on_behalf(child: Any, tool_gate: Any, ctx: contextvars.Context) -> Callable[[str, dict], Any]:
    """``DispatchContext.run_tool_on_behalf`` for a child's ``request_tool``, gated by its own gate, off the loop."""

    def call(name: str, args: dict[str, Any]) -> str:
        return child.run_tool_on_behalf(name, dict(args or {}), tool_gate)

    async def run(name: str, args: dict[str, Any]) -> str:
        import asyncio

        return await asyncio.get_running_loop().run_in_executor(None, ctx.copy().run, call, name, args)

    return run


def _child_mcp_tool_names(scope: Mapping[str, Any]) -> list[str]:
    """The child's scoped scigent tools a definition may name: never host-only; the delegation tools
    only when :func:`_with_delegation_grant` granted them (X3: the child holds a depth budget)."""
    granted = frozenset(scope.get("delegation_granted") or ())
    return [
        t.name
        for t in scope.get("child_tools") or ()
        if t.name not in HOST_ONLY_TOOL_NAMES and (t.name not in _NO_CHILD_TOOLS or t.name in granted)
    ]


def _with_delegation_grant(scope: Mapping[str, Any], *, config: Any, child_depth: int) -> dict[str, Any]:
    """X3: a copy of ``scope`` granting the delegation tools iff a child at ``child_depth`` may still delegate."""
    out = dict(scope)
    out["child_depth"] = int(child_depth)
    if not _depth.may_grant_delegation(child_depth, config):
        return out
    have = {t.name for t in out.get("child_tools") or ()}
    want = sorted(_depth.DELEGATION_TOOLS - have)
    extra: list[Any] = []
    if want:
        try:
            from scigent.tools.registry import get_tools_registry

            extra = [t for t in get_tools_registry(config).resolve_scope(want, config=config) if t.name in want]
        except Exception:  # noqa: BLE001 - no grant beats a broken child
            logger.warning("delegation tools unavailable for a depth-%s child", child_depth, exc_info=True)
            return out
    out["child_tools"] = [*(out.get("child_tools") or ()), *extra]
    out["delegation_granted"] = sorted(_depth.DELEGATION_TOOLS & ({t.name for t in out["child_tools"]}))
    return out


def _fanout_child_parts(
    *,
    child: Any,
    scope: Mapping[str, Any],
    config: Any,
    brief_id: str,
    child_session_id: str,
    dispatch_prompt: str,
    description: str,
    context: Literal["fresh", "inherit"],
    run_in_background: bool,
    bounded: int,
    brief_row_id: int | None,
    tree_deadline: float | None,
    depth: int = 1,
) -> tuple[Any, Any, Any]:
    """``(definition, dispatch, gate_entry)`` for one minted child, built from its ``ChildSpec`` and ``agent_defs``."""
    from scigent.delegation import agent_defs
    from scigent.delegation.fanout_gate import ChildGateEntry, DispatchSpec
    from scigent.tools.dispatch_binding import DispatchContext

    manifest = scope.get("child_manifest")
    kw = child.dispatch_kwargs()
    tool_names = agent_defs.definition_tool_names(
        scigent_tool_names=_child_mcp_tool_names(scope),
        meta=kw.get("registry_lookup") is not None,
    )
    mcp_names = frozenset(n[len(_SCIGENT_MCP_PREFIX) :] for n in tool_names if n.startswith(_SCIGENT_MCP_PREFIX))
    granted = tuple(scope.get("delegation_granted") or ())
    definition = agent_defs.build_agent_definition(
        manifest,
        brief=agent_defs.BriefContext(
            brief_id=brief_id,
            child_session_id=child_session_id,
            prompt_inputs=child.prompt_layer_inputs(),
            model=child.worker_model_override,
            max_turns=bounded,
        ),
        config=config,
        tools=tool_names,
        **({"delegation_granted": granted} if granted else {}),
    )
    if context == "inherit":
        # Plan §3.2.3: an inherit brief runs as the CLI's built-in ``fork`` subagent, which carries no
        # persona prompt, so the persona's composed prompt leads the dispatched directive.
        dispatch = DispatchSpec(
            brief_id=brief_id,
            subagent_type=FORK_SUBAGENT_TYPE,
            prompt=f"{definition.prompt}\n\n{dispatch_prompt}",
            description=description,
            run_in_background=run_in_background,
        )
    else:
        dispatch = DispatchSpec(
            brief_id=brief_id,
            subagent_type=definition.name,
            prompt=dispatch_prompt,
            description=description,
            run_in_background=run_in_background,
        )
    contract = scope.get("child_contract")
    child_dir = contract.active_dir if contract is not None else None
    child_ctx = _child_dispatch_ctx(child_session_id, child, depth=max(1, int(depth)), active_dir=child_dir)
    tool_gate = child.tool_gate(brief_text=dispatch_prompt, brief_row_id=brief_row_id)
    dispatch_ctx = DispatchContext(
        active_dir=child_dir,
        session_id=child_session_id,
        active_agent_id=str(scope.get("child_agent_id") or ""),
        tool_use_id=None,
        allowed_tools=mcp_names,
        tool_cache_resolver=kw.get("tool_cache_resolver"),
        tool_events=[],
        registry_lookup=kw.get("registry_lookup"),
        run_tool_on_behalf=(
            _child_run_tool_on_behalf(child, tool_gate, child_ctx) if kw.get("registry_lookup") is not None else None
        ),
        on_expand=kw.get("on_expand"),
        ctx=child_ctx,
    )
    gate_entry = ChildGateEntry(
        child_session_id=child_session_id,
        brief_id=brief_id,
        tool_gate=tool_gate,
        allowed_mcp_tools=mcp_names,
        dispatch=dispatch_ctx,
        allow_fork_subagent=context == "inherit",
        seatbelt=_child_seatbelt(time.monotonic() + float(config.delegate_child_timeout_s), tree_deadline),
        depth=max(1, int(depth)),
    )
    return definition, dispatch, gate_entry


def _in_host_dispatch(dispatch: Any, *, persona: str, child_agent_id: str, child_session_id: str, config: Any) -> Any:
    """The dispatch naming the host's per-persona definition, with the child's L10 block ahead of the brief."""
    from scigent.delegation import agent_defs

    runtime = agent_defs.render_child_runtime_block(
        child_session_id=child_session_id, persona=child_agent_id, config=config
    )
    return replace(
        dispatch,
        subagent_type=agent_defs.agent_type_name(persona),
        prompt=f"{runtime}\n\n{dispatch.prompt}",
        run_in_background=True,
    )


def _mint_child(
    *,
    brief: Mapping[str, Any],
    scope: Mapping[str, Any],
    parent_ctx: dict[str, Any],
    config: Any,
    context: Literal["fresh", "inherit"],
    run_in_background: bool,
    fanout_id: str,
    mode: str,
    max_iterations: int,
    tree_deadline: float | None,
    publish_finished: bool = True,
) -> tuple[Any, Any]:
    """Pre-mint one child and return ``(spec, new_process_dispatch)``, or raise :class:`_FanoutMintRefused`."""
    from scigent.delegation.child_spec import ChildSpec
    from scigent.delegation.child_streams import child_spawn_hook_registered, notify_child_spawned
    from scigent.delegation.fanout import FanoutChildSpec
    from scigent.delegation.fanout_bridge import FANOUT_BACKEND, STATE_MINTED

    parent_session_id = str(parent_ctx["parent_session_id"])
    child_tools = scope["child_tools"]
    child_agent_id = scope["child_agent_id"]
    bounded = max(_CHILD_ITERATION_FLOOR, min(int(max_iterations), int(config.max_delegate_iterations)))
    child_brief = _child_brief_prefix(parent_session_id, scope.get("child_advisory") or None)
    runtime_db = _state_db()
    child = ChildSpec.mint(
        config=config,
        state_db=runtime_db,
        parent_session_id=parent_session_id,
        agent_id=child_agent_id,
        manifest=scope["child_manifest"],
        tools=list(child_tools),
        brief_prefix=child_brief,
        worker_runtime=_specialist_runtime_snapshot(
            config=config,
            parent_session_id=parent_session_id,
            child_manifest=scope["child_manifest"],
            runtime_db=runtime_db,
        ),
    )
    child_session_id = child.session_id
    brief_id = uuid.uuid4().hex[:12]
    background_task_id = uuid.uuid4().hex[:12]

    def refuse(error: str, **extra: Any) -> _FanoutMintRefused:
        _stamp_child_outcome(child_session_id, status="error", exit_reason=error, iterations_used=0)
        return _FanoutMintRefused(
            {"ok": False, "error": error, "persona": child_agent_id, "child_session_id": child_session_id, **extra}
        )

    dispatch_prompt = str(brief.get("task", ""))
    try:
        _persist_delegate_runtime(
            child_session_id,
            tool_grant=[t.name for t in child_tools],
            brief=child_brief,
            bg_review_enabled=False,
            worker_model_override=child.worker_model_override,
            child_iteration_cap=bounded,
            background_task_id=background_task_id,
            rollup_cost_to_parent=True,
        )
        runtime_db.merge_delegate_runtime(
            child_session_id,
            {
                "fanout_id": fanout_id,
                "brief_id": brief_id,
                "fanout_state": STATE_MINTED,
                "backend": FANOUT_BACKEND,
                "mode": mode,
                "context": context,
            },
        )
        if (contract := scope.get("child_contract")) is not None:
            contract.bind(runtime_db, child_session_id)
    except Exception as exc:  # noqa: BLE001 — a child nobody can address durably is never dispatched
        logger.warning("child %s runtime persistence failed", child_session_id, exc_info=True)
        raise refuse("fanout_runtime_persistence_error") from exc
    brief_row_id: int | None = None
    try:
        ids = runtime_db.append_messages(child_session_id, [{"role": "user", "turn_id": 1, "content": dispatch_prompt}])
        brief_row_id = ids[-1] if ids else None
    except Exception:  # noqa: BLE001 — the transcript row is presentation; the brief rides the dispatch
        logger.warning("child %s brief row write failed", child_session_id, exc_info=True)
    if child_spawn_hook_registered():
        notify_child_spawned(child_session_id, parent_session_id, child_agent_id)
    try:
        definition, new_process_dispatch, gate_entry = _fanout_child_parts(
            child=child,
            scope=scope,
            config=config,
            brief_id=brief_id,
            child_session_id=child_session_id,
            dispatch_prompt=dispatch_prompt,
            description=_short_description(str(brief.get("task", "")), str(brief.get("persona", ""))),
            context=context,
            run_in_background=run_in_background,
            bounded=bounded,
            brief_row_id=brief_row_id,
            tree_deadline=tree_deadline,
            depth=_depth.session_depth(child_session_id, db=runtime_db, observed=int(scope.get("child_depth") or 1)),
        )
        dispatch = new_process_dispatch
        if mode == "in_host":
            dispatch = _in_host_dispatch(
                new_process_dispatch,
                persona=str(brief.get("persona", "")),
                child_agent_id=str(child_agent_id),
                child_session_id=child_session_id,
                config=config,
            )
    except Exception as exc:  # noqa: BLE001 — fail closed: an uncompilable child is never dispatched
        logger.exception("child %s could not be compiled", child_session_id)
        raise refuse("fanout_dispatch_failed", detail=repr(exc)[:200]) from exc
    spec = FanoutChildSpec(
        child_session_id=child_session_id,
        brief_id=brief_id,
        background_task_id=background_task_id,
        persona=str(brief.get("persona", "")),
        context=context,
        definition=definition,
        dispatch=dispatch,
        gate_entry=gate_entry,
        brief_row_id=brief_row_id,
        turn_id=1,
        user_id_int=int(child.user_id_int or 1),
        deadline_monotonic=time.monotonic() + float(config.delegate_child_timeout_s),
        tool_specs=tuple(t for t in child_tools if t.name in set(_child_mcp_tool_names(scope))),
        parent_session_id=parent_session_id,
        publish_finished=publish_finished,
    )
    return spec, new_process_dispatch


def _host_fork_inputs(parent_session_id: str) -> tuple[str | None, str | None, str]:
    """``(host_sdk_session_id, host_tool_use_id, cwd)`` for a ``FanoutRequest``, each best effort."""
    sdk_sid: str | None = None
    tool_use_id: str | None = None
    cwd = "."
    row: Mapping[str, Any] = {}
    try:
        row = _state_db().get_session(parent_session_id) or {}
        sdk_sid = row.get("worker_sdk_session_id") or None
    except Exception:  # noqa: BLE001 — fork inputs are best-effort
        logger.debug("host sdk session lookup failed for %s", parent_session_id, exc_info=True)
    try:
        from scigent.tools.dispatch_binding import current_tool_use_id

        tool_use_id = current_tool_use_id()
    except Exception:  # noqa: BLE001
        tool_use_id = None
    try:
        home = home_of_row(row)
        if home is not None:
            cwd = str(scratchpad_dir(home))
    except Exception:  # noqa: BLE001
        logger.debug("host cwd resolution failed for %s", parent_session_id, exc_info=True)
    return sdk_sid, tool_use_id, cwd


def _fail_minted_children(specs: list[tuple[int, Any]], error: str) -> list[dict[str, Any]]:
    """Stamp children nothing accepted terminal through the bridge's CAS and report each as a refusal."""
    from scigent.delegation.child_streams import release_child_stream

    refusals: list[dict[str, Any]] = []
    db = _state_db()
    for idx, spec in specs:
        try:
            db.finalize_deferred_delegate_outcome(
                spec.child_session_id,
                expected_status="active",
                status="error",
                exit_reason=error,
                iterations_used=None,
            )
        except Exception:  # noqa: BLE001 — the refusal below is what the host acts on
            logger.warning("could not stamp unlaunched child %s", spec.child_session_id, exc_info=True)
        release_child_stream(spec.child_session_id)
        refusals.append({"brief_index": idx, "ok": False, "error": error, "child_session_id": spec.child_session_id})
    return refusals


def _submit_minted(
    minted: list[tuple[int, Any]],
    *,
    parent_ctx: dict[str, Any],
    config: Any,
    fanout_id: str,
    mode: str,
    tree_deadline: float | None,
    nested: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Hand minted children to the supervisor as ONE ``FanoutRequest``; returns ``(tasks, refusals, warnings)``."""
    from scigent.delegation.fanout import FanoutRequest, get_fanout_supervisor
    from scigent.delegation.fanout_sink import SessionUpdatesFanoutSink

    parent_session_id = str(parent_ctx["parent_session_id"])
    host_sdk_sid, host_tool_use_id, cwd = _host_fork_inputs(parent_session_id)
    request = FanoutRequest(
        fanout_id=fanout_id,
        host_session_id=parent_session_id,
        children=[spec for _, spec in minted],
        mode=mode,
        cwd=cwd,
        host_sdk_session_id=host_sdk_sid,
        host_tool_use_id=host_tool_use_id,
        tree_deadline_monotonic=tree_deadline,
        claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR") or None,
        mute_children=bool(getattr(config, "mute_delegated_children", False)),
        sink=SessionUpdatesFanoutSink(parent_session_id),
        parent_depth=_delegation_depth(parent_ctx),
    )
    try:
        supervisor = get_fanout_supervisor()
        handle = supervisor.submit_nested(request) if nested else supervisor.submit(request)
    except Exception:  # noqa: BLE001 — B never took them: refuse synchronously, rows stamped terminal
        logger.exception("fan-out %s submit failed", fanout_id)
        return [], _fail_minted_children(minted, "fanout_dispatch_failed"), []
    by_child = {str(t.get("child_session_id")): t for t in handle.tasks if isinstance(t, Mapping)}
    tasks: list[dict[str, Any]] = []
    refusals: list[dict[str, Any]] = []
    for idx, spec in minted:
        status = str((by_child.get(spec.child_session_id) or {}).get("status") or "launching")
        if status in FANOUT_REFUSED_TASK_STATUSES:
            refusals.append(
                {"brief_index": idx, "ok": False, "error": status, "child_session_id": spec.child_session_id}
            )
            continue
        tasks.append(
            {
                "brief_index": idx,
                "background_task_id": spec.background_task_id,
                "child_session_id": spec.child_session_id,
                "status": "launching",
            }
        )
    return tasks, refusals, list(handle.warnings)


def _submit_fanout(
    *,
    routed: list[tuple[int, Mapping[str, Any], Mapping[str, Any], BriefRoute]],
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
    tree_deadline: float | None,
    nested: bool = False,
    publish_finished: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Mint a call's ``new_process`` briefs and submit them as one fan-out process (``submit_nested`` if nested)."""
    from scigent.delegation.fanout import select_fanout_mode

    mode = "fresh" if nested else select_fanout_mode([route.context for *_, route in routed])
    parent_depth = _delegation_depth(parent_ctx)
    fanout_id = f"fo_{uuid.uuid4().hex[:16]}"
    refusals: list[dict[str, Any]] = []
    minted: list[tuple[int, Any]] = []
    for idx, brief, scope, route in routed:
        scope = _with_delegation_grant(scope, config=config, child_depth=parent_depth + 1)
        try:
            spec, _ = _mint_child(
                brief=brief,
                scope=scope,
                parent_ctx=parent_ctx,
                config=config,
                context=route.context if mode == "fork" else "fresh",
                run_in_background=mode != "fork",
                fanout_id=fanout_id,
                mode=mode,
                max_iterations=_coerce_iterations(brief.get("max_iterations"), max_iterations),
                tree_deadline=tree_deadline,
                publish_finished=publish_finished,
            )
        except _FanoutMintRefused as refused:
            refusals.append({"brief_index": idx, **refused.payload})
            continue
        minted.append((idx, spec))
    if not minted:
        return [], refusals, []
    tasks, submit_refusals, warnings = _submit_minted(
        minted,
        parent_ctx=parent_ctx,
        config=config,
        fanout_id=fanout_id,
        mode=mode,
        tree_deadline=tree_deadline,
        nested=nested,
    )
    return tasks, refusals + submit_refusals, warnings


def _new_process_fallback(
    spec: Any, *, parent_ctx: dict[str, Any], config: Any, tree_deadline: float | None
) -> Callable[[], Any]:
    """The one-shot runner that moves an undispatched same-process child to a fresh fan-out process B."""
    launch_ctx = contextvars.copy_context()
    fired = threading.Lock()

    def run() -> dict[str, Any] | None:
        if not fired.acquire(blocking=False):
            return None
        tasks, refusals, _warnings = launch_ctx.run(
            functools.partial(
                _submit_minted,
                [(0, spec)],
                parent_ctx=parent_ctx,
                config=config,
                fanout_id=f"fo_{uuid.uuid4().hex[:16]}",
                mode="fresh",
                tree_deadline=tree_deadline,
            )
        )
        if tasks:
            return {"ok": True}
        first = refusals[0] if refusals else {"ok": False, "error": "fanout_dispatch_failed"}
        return {k: v for k, v in first.items() if k != "brief_index"}

    return run


def _launch_same_process(
    routed: list[tuple[int, Mapping[str, Any], Mapping[str, Any], BriefRoute]],
    *,
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
    tree_deadline: float | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Register each ``same_process`` brief on the host's ``InHostDelegates`` with a one-shot new-process fallback."""
    from scigent.delegation.fanout import get_fanout_supervisor
    from scigent.delegation.fanout_prompts import render_host_single_directive

    host_session_id = str(parent_ctx["parent_session_id"])
    tasks: list[dict[str, Any]] = []
    refusals: list[dict[str, Any]] = []
    warnings: list[str] = []
    for idx, brief, scope, route in routed:
        try:
            spec, new_process_dispatch = _mint_child(
                brief=brief,
                scope=scope,
                parent_ctx=parent_ctx,
                config=config,
                context="fresh",
                run_in_background=True,
                fanout_id=f"host:{host_session_id}",
                mode="in_host",
                max_iterations=_coerce_iterations(brief.get("max_iterations"), max_iterations),
                tree_deadline=tree_deadline,
            )
        except _FanoutMintRefused as refused:
            refusals.append({"brief_index": idx, **refused.payload})
            continue
        spec.fallback = _new_process_fallback(
            replace(spec, dispatch=new_process_dispatch),
            parent_ctx=parent_ctx,
            config=config,
            tree_deadline=tree_deadline,
        )
        task = {
            "brief_index": idx,
            "background_task_id": spec.background_task_id,
            "child_session_id": spec.child_session_id,
            "status": "running",
        }
        try:
            delegates = get_fanout_supervisor().in_host(host_session_id, create=True)
            if delegates is None:
                raise RuntimeError("no in-host delegates for a live host")
            delegates.mint(spec)
        except Exception:  # noqa: BLE001 — not registered in the host process: run the same row in a new one
            logger.exception("could not register %s in the host process; using a new one", spec.child_session_id)
            result = spec.fallback() or {"ok": False, "error": "fanout_dispatch_failed"}
            if result.get("ok") is False:
                refusals.append({"brief_index": idx, **result, "child_session_id": spec.child_session_id})
                continue
            warnings.append(
                _fallback_warning(replace(route, fallback="this session's process could not take the child"))
            )
            tasks.append({**task, "status": "launching"})
            continue
        directive = render_host_single_directive(brief_id=spec.brief_id, subagent_type=spec.dispatch.subagent_type)
        tasks.append({**task, "dispatch_directive": directive})
    return tasks, refusals, warnings


def _launch_background(
    scoped: list[tuple[int, Mapping[str, Any], Mapping[str, Any]]],
    *,
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
    tree_deadline: float | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Route and launch a host call's briefs in the background; returns ``(tasks, refusals, warnings)``."""
    if (refused := _depth.usage_refusal()) is not None:
        return [], [{"brief_index": idx, **refused} for idx, *_ in scoped], []
    host_session_id = str(parent_ctx["parent_session_id"])
    same: list[tuple[int, Mapping[str, Any], Mapping[str, Any], BriefRoute]] = []
    new: list[tuple[int, Mapping[str, Any], Mapping[str, Any], BriefRoute]] = []
    warnings: list[str] = []
    for idx, brief, scope in scoped:
        route = route_brief(brief, scope=scope, host_session_id=host_session_id, foreground=False, brief_index=idx)
        if route.fallback:
            warnings.append(_fallback_warning(route))
        (same if route.placement == "same_process" else new).append((idx, brief, scope, route))
    tasks, refusals, same_warnings = _launch_same_process(
        same, parent_ctx=parent_ctx, config=config, max_iterations=max_iterations, tree_deadline=tree_deadline
    )
    warnings.extend(same_warnings)
    if new:
        new_tasks, new_refusals, new_warnings = _submit_fanout(
            routed=new, parent_ctx=parent_ctx, config=config, max_iterations=max_iterations, tree_deadline=tree_deadline
        )
        tasks += new_tasks
        refusals += new_refusals
        warnings.extend(new_warnings)
    tasks.sort(key=lambda t: int(t["brief_index"]))
    refusals.sort(key=lambda r: int(r.get("brief_index", -1)))
    return tasks, refusals, warnings


#: How often a waiting delegator polls its children's durable status, and the grace past their deadline.
_NESTED_POLL_S = 0.5
_NESTED_GRACE_S = 60.0


def _nested_done(status: Any) -> bool:
    from scigent.runtime.park import PARK_STATUSES
    from scigent.state.db import SESSION_TERMINAL_STATUSES

    return status in SESSION_TERMINAL_STATUSES or status in PARK_STATUSES or status == _INTERRUPTED_STATUS


def _stop_nested_children(child_ids: list[str], reason: str) -> None:
    """Cascade: stop the children a delegator is no longer waiting for (each B cascades on)."""
    for csid in child_ids:
        sup = _fanout_supervisor_owning(csid)
        if sup is None:
            continue
        try:
            sup.stop_child(csid, reason)
        except Exception:  # noqa: BLE001 - one failed stop must not strand the rest
            logger.warning("delegation wait: stop of %s failed", csid, exc_info=True)


def _await_nested_children(
    child_ids: list[str], *, deadline: float, cancel_event: Any = None, delegator_session_id: str | None = None
) -> str | None:
    """Block until every child is settled; None, or ``"stopped"`` / ``"child_timeout"`` when the wait ended early."""
    with _nested_blocking():
        return _await_nested_children_blocking(
            child_ids, deadline=deadline, cancel_event=cancel_event, delegator_session_id=delegator_session_id
        )


def _nested_blocking() -> Any:
    """``worker_process.managed_blocking()`` (a no-op off a LoopThread executor thread)."""
    try:
        from scigent.model.providers.worker_process import managed_blocking
    except Exception:  # noqa: BLE001 - no provider layer (unit contexts): nothing to compensate
        return contextlib.nullcontext()
    return managed_blocking()


def _await_nested_children_blocking(
    child_ids: list[str], *, deadline: float, cancel_event: Any = None, delegator_session_id: str | None = None
) -> str | None:
    db = _state_db()
    pending = list(child_ids)
    while pending:
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            return "stopped"
        if delegator_session_id:
            try:
                own = (db.get_session(delegator_session_id) or {}).get("status")
            except Exception:  # noqa: BLE001
                own = None
            if own is not None and _nested_done(own):
                return "stopped"
        if time.monotonic() >= deadline:
            return "child_timeout"
        still: list[str] = []
        for csid in pending:
            try:
                row = db.get_session(csid) or {}
            except Exception:  # noqa: BLE001 - an unreadable row is still pending
                row = {"status": "active"}
            if not _nested_done(row.get("status")):
                still.append(csid)
        pending = still
        if pending:
            time.sleep(_NESTED_POLL_S)
    return None


def _scoped_briefs(
    briefs: list[Any], *, parent_ctx: dict[str, Any], config: Any
) -> tuple[list[tuple[int, dict[str, Any], dict[str, Any]]], list[dict[str, Any]]]:
    """Each well-formed brief with its resolved scope, and a refusal for every malformed or unscopable one."""
    scoped: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    refusals: list[dict[str, Any]] = []
    for idx, brief in enumerate(briefs):
        if not isinstance(brief, dict):
            refusals.append(
                {
                    "brief_index": idx,
                    "ok": False,
                    "error": "malformed_brief",
                    "hint": "each brief must be an object with a `task` string.",
                }
            )
            continue
        scope = _brief_scope(brief, parent_ctx=parent_ctx, config=config)
        if "error" in scope:
            refusals.append({"brief_index": idx, **scope["error"]})
            continue
        scoped.append((idx, brief, scope))
    return scoped, refusals


def _run_and_wait(
    scoped: list[tuple[int, dict[str, Any], dict[str, Any]]],
    *,
    parent_ctx: dict[str, Any],
    config: Any,
    max_iterations: int,
    nested: bool,
) -> dict[int, dict[str, Any]]:
    """Run the briefs in a new process, wait for each child's terminal result, and return them by brief index."""
    results: dict[int, dict[str, Any]] = {}
    warnings: dict[int, list[str]] = {}
    routed: list[tuple[int, Mapping[str, Any], Mapping[str, Any], BriefRoute]] = []
    host_session_id = str(parent_ctx["parent_session_id"])
    for idx, brief, scope in scoped:
        if nested:
            route = BriefRoute(idx, "new_process", _brief_context(brief))
        else:
            route = route_brief(brief, scope=scope, host_session_id=host_session_id, foreground=True, brief_index=idx)
        warnings[idx] = [_fallback_warning(route)] if route.fallback else []
        if nested and route.context == "inherit":
            warnings[idx].append(f"brief {idx}: context inherit runs fresh in a nested delegation")
        routed.append((idx, brief, scope, route))
    refused = _depth.capacity_refusal() if nested else _depth.usage_refusal()
    child_by_idx: dict[int, str] = {}
    process_warnings: list[str] = []
    if refused is not None:
        for idx, *_ in routed:
            results[idx] = dict(refused)
    elif routed:
        tasks, refusals, process_warnings = _submit_fanout(
            routed=routed,
            parent_ctx=parent_ctx,
            config=config,
            max_iterations=max_iterations,
            tree_deadline=None,
            nested=nested,
            publish_finished=nested,
        )
        for r in refusals:
            results[int(r.get("brief_index", -1))] = {k: v for k, v in r.items() if k != "brief_index"}
        child_by_idx = {int(t["brief_index"]): str(t["child_session_id"]) for t in tasks}
        for idx in child_by_idx:
            warnings[idx].extend(process_warnings)
    if child_by_idx:
        from scigent.delegation.fanout import WARN_WAITING_FOR_HOST_TURN

        ids = list(child_by_idx.values())
        if WARN_WAITING_FOR_HOST_TURN in process_warnings:
            _stop_nested_children(ids, "fanout_dispatch_failed")
        else:
            deadline = time.monotonic() + float(config.delegate_child_timeout_s) + _NESTED_GRACE_S
            early = _await_nested_children(
                ids,
                deadline=deadline,
                cancel_event=parent_ctx.get("cancel_event"),
                delegator_session_id=host_session_id if nested else None,
            )
            if early is not None:
                _stop_nested_children(ids, "fanout_stopped" if early == "stopped" else "child_timeout")
        for idx, csid in child_by_idx.items():
            results[idx] = delegation_result(csid)
    for idx, found in warnings.items():
        if idx in results and found:
            results[idx] = {**results[idx], "warnings": found}
    return results


def _fanout_supervisor_owning(child_session_id: str) -> Any | None:
    """The live supervisor iff it owns this child (a live B or in-host child); never creates one."""
    from scigent.delegation.fanout import current_fanout_supervisor

    supervisor = current_fanout_supervisor()
    if supervisor is None:
        return None
    try:
        return supervisor if supervisor.owns_child(child_session_id) else None
    except Exception:  # noqa: BLE001 — an unanswerable ownership probe falls through to the row-based answer
        logger.warning("fan-out ownership probe failed for %s", child_session_id, exc_info=True)
        return None


# -- the public entry points of the delegation tools (``scigent/tools/delegation.py``) ------------------


def owned_delegation(
    child_session_id: str, *, tool_name: str
) -> tuple[dict[str, Any] | None, Any, dict[str, Any] | None]:
    """``(refusal, db, row)`` for a child the current session may read: a descendant of it, never itself."""
    parent_ctx = resolve_parent_context()
    if not parent_ctx:
        return (
            {
                "ok": False,
                "error": "no_parent_context",
                "hint": f"{tool_name} must be invoked from inside a ScigentAgent conversation.",
            },
            None,
            None,
        )
    host_session_id = str(parent_ctx["parent_session_id"])
    child_session_id = str(child_session_id or "")
    if not child_session_id or child_session_id == host_session_id:
        # The host's own session id is published as parent_session_id — never let it reach itself.
        return (
            {
                "ok": False,
                "error": "not_your_delegation",
                "hint": "Pass the child_session_id of a sub-task you delegated this session.",
            },
            None,
            None,
        )

    from scigent.state.db import get_state_db

    db = get_state_db()
    row = db.get_session(child_session_id)
    if row is None:
        return {"ok": False, "error": "unknown_session", "child_session_id": child_session_id}, db, None
    # Only a descendant of THIS host is reachable, so a host can never reach into an unrelated session.
    if not _is_delegation_descendant(db, child_session_id, host_session_id):
        return (
            {
                "ok": False,
                "error": "not_your_delegation",
                "child_session_id": child_session_id,
                "hint": "That session is not a delegation under your current session.",
            },
            db,
            row,
        )
    return None, db, row


def _spawn_preflight(tool_name: str) -> tuple[Any, dict[str, Any] | None, int, dict[str, Any] | None]:
    """``(config, parent_ctx, depth, refusal)`` for a delegation call: the depth cap, parent context and spawn gate."""
    from scigent.config import ScigentConfig

    config = ScigentConfig.from_env()
    if (refused := _depth.depth_refusal(_current_depth(), config)) is not None:
        return config, None, 0, refused
    parent_ctx = resolve_parent_context()
    if not parent_ctx:
        return (
            config,
            None,
            0,
            {
                "ok": False,
                "error": "no_parent_context",
                "hint": f"{tool_name} must be invoked from inside a ScigentAgent conversation.",
            },
        )
    if (refused := _autonomy_refusal(parent_ctx)) is not None:
        return config, parent_ctx, 0, refused
    depth, refused = _spawn_gate(parent_ctx, config)
    return config, parent_ctx, depth, refused


def _with_warnings(out: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    """``out`` with a ``warnings`` list when there is any."""
    return {**out, "warnings": list(warnings)} if warnings else out


def delegate(
    *,
    task_brief: str,
    persona: str,
    tool_allowlist: str,
    max_iterations: int,
    background: bool | None,
    active_dir: str,
    contract: dict | None,
    context: str = "fresh",
    placement: str = "same_process",
) -> dict[str, Any]:
    """Launch one delegated child in the background, or run it in the foreground and return its result."""
    config, parent_ctx, depth, refused = _spawn_preflight("delegate_task")
    if refused is not None:
        return refused
    brief = {
        "task": task_brief,
        "persona": persona,
        "tool_allowlist": tool_allowlist,
        "active_dir": active_dir,
        "contract": contract,
        "context": context,
        "placement": placement,
    }
    scope = _brief_scope(brief, parent_ctx=parent_ctx, config=config)
    if "error" in scope:
        return dict(scope["error"])
    if background is None:
        # The host backgrounds by default; a child never does (its backgrounded child would be an orphan).
        background = depth == 0
    if background and depth > 0:
        return {
            "ok": False,
            "error": "background_requires_host",
            "hint": "delegate_task(background=True) is host-only; a delegated child cannot background work.",
        }
    if not background:
        result = _run_and_wait(
            [(0, brief, scope)], parent_ctx=parent_ctx, config=config, max_iterations=max_iterations, nested=depth > 0
        )[0]
        if result.get("ok") and "exit_reason" in result:
            result = {**result, "ok": classify_exit(result.get("exit_reason")).delivered_ok}
        return result
    tasks, refusals, warnings = _launch_background(
        [(0, brief, scope)], parent_ctx=parent_ctx, config=config, max_iterations=max_iterations, tree_deadline=None
    )
    if refusals or not tasks:
        first = refusals[0] if refusals else {"ok": False, "error": "fanout_dispatch_failed"}
        return _with_warnings({k: v for k, v in first.items() if k != "brief_index"}, warnings)
    task = {k: v for k, v in tasks[0].items() if k != "brief_index"}
    return _with_warnings({"ok": True, "background": True, **task}, warnings)


def delegate_batch(briefs: list, max_iterations: int) -> dict[str, Any]:
    """Launch one child per brief and return their handles and refusals at once (a child waits for results instead)."""
    config, parent_ctx, depth, refused = _spawn_preflight("delegate_parallel")
    if refused is not None:
        return refused
    scoped, refusals = _scoped_briefs(list(briefs or []), parent_ctx=parent_ctx, config=config)
    if depth > 0:
        waited = _run_and_wait(scoped, parent_ctx=parent_ctx, config=config, max_iterations=max_iterations, nested=True)
        rows = [{"brief_index": k, **r} for k, r in waited.items()] + refusals
        rows.sort(key=lambda r: r["brief_index"])
        done = [r for r in rows if r.get("ok") is not False]
        refused_rows = [r for r in rows if r.get("ok") is False]
        return {
            "ok": True,
            "background": False,
            "n_launched": len(done),
            "results": done,
            "n_refused": len(refused_rows),
            "refusals": refused_rows,
        }
    # h6: ONE cooperative wall-clock deadline shared by this call's children; 0 disables.
    tree_deadline = time.monotonic() + config.max_delegation_tree_s if config.max_delegation_tree_s > 0 else None
    tasks, launch_refusals, warnings = _launch_background(
        scoped, parent_ctx=parent_ctx, config=config, max_iterations=max_iterations, tree_deadline=tree_deadline
    )
    refusals = sorted([*refusals, *launch_refusals], key=lambda r: int(r.get("brief_index", -1)))
    envelope = {
        "ok": True,
        "background": True,
        "n_launched": len(tasks),
        "tasks": tasks,
        "n_refused": len(refusals),
        "refusals": refusals,
    }
    return _with_warnings(envelope, warnings)


def delegation_result(child_session_id: str) -> dict[str, Any]:
    """A descendant child's full final text, status and readiness, lineage-guarded to the current session."""
    refused, db, row = owned_delegation(child_session_id, tool_name="get_delegation_result")
    if refused is not None:
        return refused
    child_session_id = str(child_session_id)
    text_result = _final_assistant_text(db.load_transcript(child_session_id))
    exit_reason = row.get("exit_reason")
    partial_result = partial_result_descriptor(exit_reason, child_session_id)
    status = "stopped" if partial_result is not None else (row.get("status") or "active")
    interrupted = status == _INTERRUPTED_STATUS
    ready = status not in {"active", _LATE_RETURN_PENDING_STATUS}
    authorized_result: dict[str, Any] = {
        "ok": True,
        "child_session_id": child_session_id,
        "persona": row.get("active_agent_id") or "?",
        "status": status,
        "ready": ready,
        "exit_reason": exit_reason,
        "cost_usd": db.session_cost_usd(child_session_id),
        "text": text_result,
    }
    if ready:
        authorized_result["child_home"] = _child_home(db, child_session_id, row)
    if interrupted:
        authorized_result["note"] = (
            "child was lost mid-run; the text above is its PARTIAL work. Delegate the remainder as a new task."
        )
    elif partial_result is not None:
        authorized_result.update(
            {
                "complete": False,
                "partial": True,
                "stop_reason": exit_reason,
                "partial_result": partial_result,
                "note": (
                    "This is durable partial work from a stopped child. "
                    "Assess it explicitly or re-delegate the remainder; it is not a complete result."
                ),
            }
        )
    elif text_result == "":
        authorized_result["note"] = "child still running" if not ready else "no final assistant message"
    return authorized_result


def stop_delegation(child_session_id: str) -> dict[str, Any]:
    """Stop a descendant child through the process that runs it and report the honest stop state."""
    refused, db, row = owned_delegation(child_session_id, tool_name="stop_delegation")
    if refused is not None:
        return refused
    child_session_id = str(child_session_id)
    supervisor = _fanout_supervisor_owning(child_session_id)
    if supervisor is not None:
        return _stop_fanout_child(supervisor, db, row, child_session_id)
    status = row.get("status") or "active"
    finished = status not in {"active", _LATE_RETURN_PENDING_STATUS}
    return {
        "ok": True,
        "child_session_id": child_session_id,
        "stop_requested": False,
        "stopped": finished,
        "state": "stopped" if finished else "unreachable",
        "status": status,
        "text": _child_partial_text(db, child_session_id),
        "note": (
            "already finished: nothing was running to stop"
            if finished
            else "no process holds this child and its row is not terminal; nothing was signalled."
        ),
    }
